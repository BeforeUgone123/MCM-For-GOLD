#!/usr/bin/env python3
"""Freeze and verify a release against the exact files checked and downloaded.

Paths in a manifest/receipt are relative to that JSON file unless absolute.
Reports must record absolute input paths. This verifies provenance and freshness,
not the truth of a human signature or scientific conclusions.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
from pathlib import Path
import re
import shutil
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from rules_config import load_rules, rules_sha256


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def binding(role: str, path: Path) -> dict:
    return {'role': role, 'path': str(path.resolve()), 'sha256': digest(path)}


def read_object(path: Path) -> dict:
    value = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(value, dict):
        raise ValueError(f'JSON_OBJECT_REQUIRED {path}')
    return value


def resolve(base: Path, raw: str) -> Path:
    path = Path(raw)
    return (path if path.is_absolute() else base / path).resolve()


def check_bindings(entries: object, base: Path, errors: list[str], label: str) -> dict:
    found = {}
    if not isinstance(entries, list) or not entries:
        errors.append(f'{label}_INPUTS_MISSING')
        return found
    for entry in entries:
        if not isinstance(entry, dict) or not all(isinstance(entry.get(k), str) and entry[k] for k in ('role', 'path', 'sha256')):
            errors.append(f'{label}_INPUT_INVALID {entry!r}')
            continue
        role = entry['role']
        if role in found:
            errors.append(f'{label}_DUPLICATE_ROLE {role}')
        path = resolve(base, entry['path'])
        found[role] = {**entry, 'path': str(path)}
        try:
            if digest(path) != entry['sha256']:
                errors.append(f'STALE {label}:{role} {path}')
        except OSError as exc:
            errors.append(f'{label}_INPUT_UNREADABLE {role}: {exc}')
    return found


def verify_release(manifest_path: Path, paper_report: Path, reproduction_report: Path,
                   *, mode: str = 'pre_submit', receipt_path: Path | None = None,
                   run_mode: str = 'live') -> dict:
    errors: list[str] = []
    result = {'status': 'BLOCKED', 'mode': mode, 'errors': errors}
    try:
        if mode not in {'pre_submit', 'post_submit'} or run_mode not in {'live', 'rehearsal'}:
            raise ValueError('RELEASE_MODE_INVALID')
        manifest = read_object(manifest_path)
        rid = manifest.get('release_id')
        if not isinstance(rid, str) or not rid.strip():
            raise ValueError('RELEASE_ID_MISSING')
        created = dt.datetime.fromisoformat(manifest.get('created_at', '').replace('Z', '+00:00'))
        if created.tzinfo is None or created > dt.datetime.now(dt.timezone.utc):
            raise ValueError('RELEASE_TIMESTAMP_INVALID')
        result.update(release_id=rid, manifest=binding('release_manifest', manifest_path))
        rules = manifest.get('effective_rules')
        if not isinstance(rules, dict) or rules_sha256(rules) != manifest.get('rules_sha256'):
            raise ValueError('RELEASE_RULES_INVALID')
        if rules.get('disclosure', {}).get('ai_used') not in (True, False) or type(rules.get('disclosure', {}).get('ai_used')) is not bool:
            errors.append('RELEASE_AI_USAGE_UNDECLARED')
        # A modified override file or a changed installed default invalidates the release.
        source = manifest.get('rules_path')
        current_rules = load_rules(resolve(manifest_path.parent, source) if source else None)
        if rules_sha256(current_rules) != manifest['rules_sha256']:
            errors.append('STALE RELEASE_RULES')
        artifacts = check_bindings(manifest.get('artifacts'), manifest_path.parent, errors, 'RELEASE')
        slots = {slot['slot']: slot for slot in current_rules['attachment_slots']}
        for role in slots:
            if role not in artifacts:
                errors.append(f'RELEASE_ARTIFACT_MISSING {role}')
            elif Path(artifacts[role]['path']).is_file() and Path(artifacts[role]['path']).stat().st_size > slots[role]['max_bytes']:
                errors.append(f'RELEASE_ARTIFACT_OVERSIZE {role}')
        if set(artifacts) - set(slots):
            errors.append('RELEASE_UNDECLARED_ATTACHMENT_SLOT')
        package_binding = manifest.get('packager_report')
        package_entries = check_bindings([package_binding], manifest_path.parent, errors, 'PACKAGER')
        if 'packager_report' in package_entries:
            package = read_object(Path(package_entries['packager_report']['path']))
            if package.get('rules_sha256') != manifest['rules_sha256'] or package.get('errors') or package.get('status') not in {'PASS', 'PASS_WITH_WARNINGS'}:
                errors.append('PACKAGER_NOT_VERIFIED')
            ai_status = 'OK' if rules['disclosure']['ai_used'] else 'NOT_REQUIRED'
            if package.get('ai_check', {}).get('status') != ai_status:
                errors.append('PACKAGER_AI_DISCLOSURE_NOT_VERIFIED')
            for role, slot in slots.items():
                packed = package.get('attachment_slots', {}).get(slot['path'], {})
                if role not in artifacts or packed.get('sha256') != artifacts[role]['sha256']:
                    errors.append(f'STALE PACKAGER_ARTIFACT {role}')
        else:
            errors.append('PACKAGER_REPORT_MISSING')
        reports = {}
        for kind, path, input_role, artifact_role in (
            ('paper', paper_report, 'submission', 'paper'),
            ('reproduction', reproduction_report, 'support_zip', 'support'),
        ):
            report = read_object(path)
            reports[kind] = binding(kind + '_report', path)
            if report.get('release_id') != rid or report.get('rules_sha256') != manifest['rules_sha256']:
                errors.append(f'STALE {kind.upper()}_RELEASE_BINDING')
            accepted = {'PASS', 'PASS_WITH_WARNINGS'}
            if kind == 'paper' and run_mode == 'rehearsal':
                accepted.add('PROXY_REHEARSAL')
            if report.get('status') not in accepted or report.get('errors'):
                errors.append(f'{kind.upper()}_REPORT_NOT_PASSED')
            inputs = check_bindings(report.get('inputs'), path.parent, errors, kind.upper())
            item, artifact = inputs.get(input_role), artifacts.get(artifact_role)
            if not item or not artifact or any(item[k] != artifact[k] for k in ('path', 'sha256')):
                errors.append(f'STALE {kind.upper()}_ARTIFACT_BINDING')
            if kind == 'paper':
                if report.get('thresholds', {}).get('allow_text_input'):
                    errors.append('PAPER_REPORT_TEXT_FIXTURE')
                if report.get('iteration_check', {}).get('status') != 'PASS':
                    errors.append('PAPER_ITERATION_NOT_VERIFIED')
                else:
                    from verify_iteration import evaluate_iteration
                    workspace = report['iteration_check'].get('workspace')
                    if not isinstance(workspace, str) or not workspace:
                        errors.append('PAPER_ITERATION_WORKSPACE_MISSING')
                    elif evaluate_iteration(Path(workspace),
                                            questions=report['iteration_check'].get('required_questions'),
                                            require_problems=report['iteration_check'].get('required_problems'))['status'] != 'PASS':
                        errors.append('STALE PAPER_ITERATION_EVIDENCE')
            if kind == 'reproduction' and (report.get('structure_only') or report.get('results_verified') is not True):
                errors.append('REPRODUCTION_RESULTS_NOT_VERIFIED')
        result['reports'] = reports
        if mode == 'post_submit':
            if run_mode != 'live':
                errors.append('REHEARSAL_CANNOT_CONFIRM_SUBMISSION')
            if receipt_path is None:
                errors.append('SUBMISSION_RECEIPT_MISSING')
            else:
                receipt = read_object(receipt_path)
                if receipt.get('release_id') != rid or receipt.get('manifest_sha256') != digest(manifest_path):
                    errors.append('STALE RECEIPT_RELEASE_BINDING')
                for key in ('platform', 'receipt_id', 'submitted_at'):
                    if not isinstance(receipt.get(key), str) or not receipt[key].strip():
                        errors.append(f'RECEIPT_FIELD_MISSING {key}')
                stamp = dt.datetime.fromisoformat(receipt.get('submitted_at', '').replace('Z', '+00:00'))
                if stamp.tzinfo is None or stamp > dt.datetime.now(dt.timezone.utc) or stamp < created:
                    errors.append('RECEIPT_TIMESTAMP_INVALID')
                proof = receipt.get('receipt_file')
                if not isinstance(proof, dict):
                    errors.append('RECEIPT_FILE_MISSING')
                else:
                    check_bindings([{**proof, 'role': 'receipt'}], receipt_path.parent, errors, 'RECEIPT')
                downloads = check_bindings(receipt.get('downloads'), receipt_path.parent, errors, 'DOWNLOAD')
                for role, artifact in artifacts.items():
                    if role not in downloads or downloads[role]['sha256'] != artifact['sha256']:
                        errors.append(f'STALE DOWNLOADED_ARTIFACT {role}')
                result['receipt'] = binding('receipt', receipt_path)
        result['status'] = ('BLOCKED' if errors else 'PASS' if mode == 'post_submit' else
                            'PASS_WITH_LIMITATIONS' if run_mode == 'rehearsal' else 'NEEDS_HUMAN')
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        errors.append(f'RELEASE_INVALID {exc}')
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest='command', required=True)
    freeze = subs.add_parser('freeze', help='Freeze existing files, without approving submission')
    freeze.add_argument('--release-id', required=True)
    freeze.add_argument('--rules', type=Path)
    freeze.add_argument('--packager-report', type=Path, required=True,
                        help='实际 build_deliverables JSON，绑定装配/AI/大小检查')
    freeze.add_argument('--artifact', action='append', required=True, help='role=/path/to/file; require paper and support')
    freeze.add_argument('--output', type=Path, required=True)
    verify = subs.add_parser('verify')
    verify.add_argument('--manifest', type=Path, required=True)
    verify.add_argument('--paper-report', type=Path, required=True)
    verify.add_argument('--reproduction-report', type=Path, required=True)
    verify.add_argument('--mode', choices=['pre_submit', 'post_submit'], default='pre_submit')
    verify.add_argument('--run-mode', choices=['live', 'rehearsal'], default='live')
    verify.add_argument('--receipt', type=Path)
    verify.add_argument('--output', type=Path)
    args = parser.parse_args()
    try:
        if args.command == 'freeze':
            if args.output.exists():
                raise ValueError('FREEZE_EXISTS: choose a new release path')
            rules = load_rules(args.rules)
            package_binding = binding('packager_report', args.packager_report)
            entries = []
            for item in args.artifact:
                role, raw = item.split('=', 1)
                if not re.fullmatch(r'[a-zA-Z0-9_-]+', role) or not raw:
                    raise ValueError('RELEASE_ARTIFACT_INVALID')
                entries.append(binding(role, Path(raw)))
            roles = [entry['role'] for entry in entries]
            if set(roles) != {slot['slot'] for slot in rules['attachment_slots']} or len(roles) != len(set(roles)):
                raise ValueError('RELEASE_ARTIFACT_ROLES_INVALID')
            sources = entries
            entries = []
            for entry in sources:
                source = Path(entry['path'])
                target = args.output.parent / 'files' / entry['role'] / source.name
                target.parent.mkdir(parents=True, exist_ok=True)
                with source.open('rb') as src, target.open('xb') as dest:
                    shutil.copyfileobj(src, dest)
                frozen = binding(entry['role'], target)
                if frozen['sha256'] != entry['sha256']:
                    raise ValueError(f'FREEZE_SOURCE_CHANGED {source}')
                entries.append(frozen)
            report = {'schema_version': 1, 'release_id': args.release_id,
                      'created_at': dt.datetime.now().astimezone().isoformat(),
                      'rules_path': str(args.rules.resolve()) if args.rules else None,
                      'rules_sha256': rules_sha256(rules), 'effective_rules': rules,
                      'artifacts': entries, 'source_artifacts': sources,
                      'packager_report': package_binding}
        else:
            report = verify_release(args.manifest, args.paper_report, args.reproduction_report,
                                    mode=args.mode, receipt_path=args.receipt, run_mode=args.run_mode)
        rendered = json.dumps(report, ensure_ascii=False, indent=2) + '\n'
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            # Never overwrite a frozen manifest, including under concurrent freezes.
            with args.output.open('x' if args.command == 'freeze' else 'w', encoding='utf-8') as handle:
                handle.write(rendered)
        print(rendered, end='')
        return 1 if report.get('errors') else 0
    except (OSError, ValueError, IndexError) as exc:
        print(json.dumps({'status': 'BLOCKED', 'errors': [str(exc)]}, ensure_ascii=False))
        return 1


if __name__ == '__main__':
    sys.exit(main())
