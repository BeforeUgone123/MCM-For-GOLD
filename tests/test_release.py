import datetime as dt
import json
import subprocess
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'skills/mcm-gold/templates'))
sys.path.insert(0, str(ROOT / 'tests'))
import verify_release as release
from rules_config import load_rules, rules_sha256
from test_stage_review import write_case, write_skill_usage, run_verifier


class ReleaseBindingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.rules = self.root / 'rules.json'
        self.rules.write_text(json.dumps({'disclosure': {'ai_used': False}}))
        self.paper, self.support = self.root / 'paper.pdf', self.root / 'support.zip'
        self.paper.write_bytes(b'paper-v1')
        self.support.write_bytes(b'support-v1')
        rules = load_rules(self.rules)
        self.common = {'release_id': 'release-1', 'rules_sha256': rules_sha256(rules)}
        self.packager = self.root / 'packager.json'
        self.write(self.packager, {'rules_sha256': rules_sha256(rules), 'status': 'PASS', 'errors': [],
                                  'ai_check': {'status': 'NOT_REQUIRED'},
                                  'attachment_slots': {'submission/paper.pdf': {'sha256': release.digest(self.paper)},
                                                       'submission/support.zip': {'sha256': release.digest(self.support)}}})
        self.manifest = self.root / 'release.json'
        self.write(self.manifest, {**self.common, 'rules_path': str(self.rules), 'effective_rules': rules,
                                  'created_at': dt.datetime.now(dt.timezone.utc).isoformat(),
                                  'packager_report': release.binding('packager_report', self.packager),
                                  'artifacts': [release.binding('paper', self.paper), release.binding('support', self.support)]})
        self.paper_report, self.repro_report = self.root / 'paper.json', self.root / 'repro.json'
        self.write(self.paper_report, {**self.common, 'status': 'PASS', 'errors': [],
                                     'inputs': [release.binding('submission', self.paper)],
                                     'iteration_check': {'status': 'PASS', 'workspace': str(self.root)}})
        self.write(self.repro_report, {**self.common, 'status': 'PASS', 'errors': [],
                                     'inputs': [release.binding('support_zip', self.support)],
                                     'results_verified': True, 'structure_only': False})
        # These tests isolate release version binding; iteration has its own real tests.
        self.iteration = patch('verify_iteration.evaluate_iteration', return_value={'status': 'PASS'})
        self.iteration.start()
        self.addCleanup(self.iteration.stop)

    @staticmethod
    def write(path, data):
        path.write_text(json.dumps(data), encoding='utf-8')

    def verify(self, **kwargs):
        return release.verify_release(self.manifest, self.paper_report, self.repro_report, **kwargs)

    def receipt(self):
        proof = self.root / 'platform-receipt.txt'
        proof.write_text('receipt fixture')
        path = self.root / 'receipt.json'
        self.write(path, {'release_id': 'release-1', 'manifest_sha256': release.digest(self.manifest),
                          'submitted_at': dt.datetime.now(dt.timezone.utc).isoformat(),
                          'platform': 'test fixture', 'receipt_id': 'fixture-only',
                          'receipt_file': release.binding('receipt', proof),
                          'downloads': [release.binding('paper', self.paper), release.binding('support', self.support)]})
        return path

    def test_pre_submit_is_needs_human(self):
        report = self.verify()
        self.assertEqual(report['errors'], [])
        self.assertEqual(report['status'], 'NEEDS_HUMAN')

    def test_downloads_bound_to_current_release(self):
        report = self.verify(mode='post_submit', receipt_path=self.receipt())
        self.assertEqual(report['errors'], [])
        self.assertEqual(report['status'], 'PASS')

    def test_changed_paper_and_zip_each_invalidate_old_reports(self):
        for path in (self.paper, self.support):
            with self.subTest(path=path.name):
                original = path.read_bytes()
                path.write_bytes(original + b' changed')
                self.assertIn('STALE', ' '.join(self.verify()['errors']))
                path.write_bytes(original)

    def test_changed_rules_invalidates_release(self):
        self.rules.write_text(json.dumps({'disclosure': {'ai_used': True}}))
        self.assertIn('STALE RELEASE_RULES', self.verify()['errors'])

    def test_old_receipt_fails(self):
        path = self.receipt()
        value = json.loads(path.read_text())
        value['release_id'] = 'previous-release'
        self.write(path, value)
        self.assertIn('STALE RECEIPT_RELEASE_BINDING', self.verify(mode='post_submit', receipt_path=path)['errors'])

    def test_missing_receipt_fails(self):
        self.assertIn('SUBMISSION_RECEIPT_MISSING', self.verify(mode='post_submit')['errors'])

    def test_receipt_cannot_predate_freeze(self):
        path = self.receipt()
        value = json.loads(path.read_text())
        value['submitted_at'] = '2020-01-01T00:00:00+00:00'
        self.write(path, value)
        self.assertIn('RECEIPT_TIMESTAMP_INVALID', self.verify(mode='post_submit', receipt_path=path)['errors'])

    def test_download_from_other_version_is_rejected(self):
        path = self.receipt()
        wrong = self.root / 'wrong-download.pdf'
        wrong.write_bytes(b'an earlier uploaded paper')
        value = json.loads(path.read_text())
        value['downloads'][0] = release.binding('paper', wrong)
        self.write(path, value)
        self.assertIn('STALE DOWNLOADED_ARTIFACT paper', self.verify(mode='post_submit', receipt_path=path)['errors'])

    def test_freeze_cli_copies_and_never_overwrites(self):
        target = self.root / 'frozen' / 'manifest.json'
        command = [sys.executable, str(ROOT / 'skills/mcm-gold/templates/verify_release.py'),
                   'freeze', '--release-id', 'r1', '--rules', str(self.rules),
                   '--packager-report', str(self.packager),
                   '--artifact', f'paper={self.paper}', '--artifact', f'support={self.support}',
                   '--output', str(target)]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        manifest = json.loads(target.read_text())
        frozen = Path(manifest['artifacts'][0]['path'])
        self.assertNotEqual(frozen, self.paper)
        self.paper.write_bytes(b'changed source after freeze')
        self.assertEqual(frozen.read_bytes(), b'paper-v1')
        snapshot = target.read_bytes()
        again = subprocess.run(command, capture_output=True, text=True)
        self.assertNotEqual(again.returncode, 0)
        self.assertEqual(target.read_bytes(), snapshot)

    def test_missing_ai_readability_cannot_be_accepted_by_release(self):
        value = json.loads(self.packager.read_text())
        value['ai_check']['status'] = 'UNVERIFIED'
        self.write(self.packager, value)
        manifest = json.loads(self.manifest.read_text())
        manifest['packager_report'] = release.binding('packager_report', self.packager)
        self.write(self.manifest, manifest)
        self.assertIn('PACKAGER_AI_DISCLOSURE_NOT_VERIFIED', self.verify()['errors'])

    def test_reproduction_without_result_assertions_is_rejected(self):
        value = json.loads(self.repro_report.read_text())
        value['results_verified'] = False
        self.write(self.repro_report, value)
        self.assertIn('REPRODUCTION_RESULTS_NOT_VERIFIED', self.verify()['errors'])

    def test_iteration_evidence_changed_after_paper_report(self):
        with patch('verify_iteration.evaluate_iteration', return_value={'status': 'FAIL_CONTRACT'}):
            self.assertIn('STALE PAPER_ITERATION_EVIDENCE', self.verify()['errors'])


class SubmissionStageCliTests(unittest.TestCase):
    def test_limited_pre_submit_score_is_still_waiting_for_human(self):
        from decimal import Decimal
        from verify_stage_review import expected_status
        status = expected_status({'stage': 'T8', 'run_mode': 'live', 'review_mode': 'pre_submit',
                                  'hard_gates': [{'status': 'PASS'}]},
                                 {'total': Decimal(80), 'universal': Decimal(24), 'stage_specific': Decimal(56)})
        self.assertEqual(status, 'NEEDS_HUMAN')

    def test_live_pre_submit_cannot_be_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            score, summary = write_case(root, 'T8', summary_override={
                'run_mode': 'live', 'review_mode': 'pre_submit', 'status': 'PASS'})
            usage = write_skill_usage(root, 'T8')
            result = run_verifier('T8', score, summary, usage)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('NEEDS_HUMAN', result.stdout)
            self.assertEqual(json.loads(result.stdout)['stage_status'], 'BLOCKED')
            value = json.loads(summary.read_text())
            value['status'] = 'NEEDS_HUMAN'
            summary.write_text(json.dumps(value))
            result = run_verifier('T8', score, summary, usage)
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertEqual(json.loads(result.stdout)['stage_status'], 'NEEDS_HUMAN')

    def test_live_post_submit_without_release_evidence_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            score, summary = write_case(root, 'T8', summary_override={
                'run_mode': 'live', 'review_mode': 'post_submit', 'status': 'PASS'})
            result = run_verifier('T8', score, summary, write_skill_usage(root, 'T8'))
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('T8_RELEASE_BINDING_MISSING', result.stdout)


if __name__ == '__main__':
    unittest.main()
