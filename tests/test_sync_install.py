import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'tooling/sync_install.sh'


@unittest.skipUnless(shutil.which('git') and shutil.which('rsync'), 'git and rsync required for isolated sync fixtures')
class SyncInstallTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.target = self.root / 'installed'
        self.git('init', '-b', 'main')
        self.git('config', 'user.name', 'Sync fixture')
        self.git('config', 'user.email', 'sync-fixture@example.invalid')
        self.names = ['mcm-gold'] + ['mcm-gold-t' + str(i) + '-fixture' for i in range(9)]
        for name in self.names:
            folder = self.repo / 'skills' / name
            folder.mkdir(parents=True)
            (folder / 'SKILL.md').write_text('old committed instructions\n', encoding='utf-8')
        self.git('add', *['skills/' + name + '/SKILL.md' for name in self.names])
        self.git('commit', '-m', 'feat: fixture baseline')
        shutil.copytree(self.repo / 'skills', self.target)
        (self.repo / 'skills/mcm-gold/SKILL.md').write_text('current committed instructions\n', encoding='utf-8')
        self.git('add', 'skills/mcm-gold/SKILL.md')
        self.git('commit', '-m', 'fix: fixture update')

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.repo), *args], capture_output=True, text=True, check=True).stdout

    def run_sync(self, *extra, targets=None):
        args = ['bash', str(SCRIPT), '--repo', str(self.repo)]
        for target in targets or [self.target]:
            args.extend(['--target', str(target)])
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1')
        return subprocess.run(args + list(extra), capture_output=True, text=True, env=env)

    @staticmethod
    def snapshot(root):
        return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob('*') if p.is_file()}

    def test_history_preflight_is_read_only_then_sync_matches(self):
        before = self.snapshot(self.target)
        result = self.run_sync('--check')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('HISTORICAL:', result.stdout)
        self.assertEqual(self.snapshot(self.target), before)
        self.assertFalse((self.repo / '.git/sync-install-backups').exists())
        result = self.run_sync()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('REVERSE_DIFF_EMPTY:', result.stdout)
        self.assertEqual(self.snapshot(self.target), self.snapshot(self.repo / 'skills'))
        backups = list((self.repo / '.git/sync-install-backups').glob('*/0-mcm-gold/SKILL.md'))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(), 'old committed instructions\n')
        self.assertEqual(self.git('status', '--porcelain'), '')

    def test_unknown_copy_content_rejects_all_targets_before_changes(self):
        other = self.root / 'other'
        shutil.copytree(self.target, other)
        (other / 'mcm-gold/SKILL.md').write_text('independent copy edits\n', encoding='utf-8')
        before = self.snapshot(self.target)
        other_before = self.snapshot(other)
        result = self.run_sync(targets=[self.target, other])
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn('UNKNOWN_COPY_CONTENT:', result.stderr)
        self.assertEqual(self.snapshot(self.target), before)
        self.assertEqual(self.snapshot(other), other_before)
        self.assertFalse((self.repo / '.git/sync-install-backups').exists())

    def test_copy_only_file_rejects_without_mutation(self):
        (self.target / 'mcm-gold/local-only.md').write_text('copy-only knowledge\n', encoding='utf-8')
        before = self.snapshot(self.target)
        result = self.run_sync()
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn('COPY_ONLY_CONTENT:', result.stderr)
        self.assertEqual(self.snapshot(self.target), before)

    def test_blob_from_another_path_is_not_accepted_as_history(self):
        unrelated = self.repo / 'skills/mcm-gold-t0-fixture/other.md'
        unrelated.write_text('only another path owns this blob\n', encoding='utf-8')
        self.git('add', 'skills/mcm-gold-t0-fixture/other.md')
        self.git('commit', '-m', 'feat: unrelated history fixture')
        (self.target / 'mcm-gold/SKILL.md').write_bytes(unrelated.read_bytes())
        before = self.snapshot(self.target)
        result = self.run_sync()
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn('UNKNOWN_COPY_CONTENT:', result.stderr)
        self.assertEqual(self.snapshot(self.target), before)

    def test_symlink_rejects_without_touching_referent(self):
        outside = self.root / 'outside.md'
        outside.write_text('independent referent\n', encoding='utf-8')
        path = self.target / 'mcm-gold/SKILL.md'
        path.unlink()
        path.symlink_to(outside)
        result = self.run_sync()
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn('SYMLINK:', result.stderr)
        self.assertTrue(path.is_symlink())
        self.assertEqual(outside.read_text(), 'independent referent\n')

    def test_dirty_or_non_main_source_is_rejected_even_for_check(self):
        path = self.repo / 'skills/mcm-gold/SKILL.md'
        path.write_text('uncommitted source\n', encoding='utf-8')
        result = self.run_sync('--check')
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn('SOURCE_DIRTY:', result.stderr)
        self.git('restore', 'skills/mcm-gold/SKILL.md')
        self.git('checkout', '-b', 'fixture-branch')
        result = self.run_sync('--check')
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn('SOURCE_NOT_MAIN:', result.stderr)

    def test_excluded_cache_is_preserved_and_new_install_works(self):
        (self.target / 'mcm-gold/__pycache__').mkdir()
        (self.target / 'mcm-gold/__pycache__/local.pyc').write_bytes(b'preserved cache')
        (self.target / 'mcm-gold/.DS_Store').write_bytes(b'preserved finder state')
        absent = self.root / 'absent'
        result = self.run_sync(targets=[self.target, absent])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.count('REVERSE_DIFF_EMPTY:'), 2)
        self.assertEqual((self.target / 'mcm-gold/__pycache__/local.pyc').read_bytes(), b'preserved cache')
        self.assertEqual(self.snapshot(absent), self.snapshot(self.repo / 'skills'))


if __name__ == '__main__':
    unittest.main()
