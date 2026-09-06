#!/usr/bin/env bash
# Sync only committed candidate skills. Both normal mode and --check require
# a clean main tree. --repo is for isolated fixtures and requires --target.
set -euo pipefail
export PYTHONDONTWRITEBYTECODE=1
exec python3 - "$0" "$@" <<'PY'
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys

EXCLUDED = {"__pycache__", ".DS_Store"}


def fail(message):
    raise RuntimeError(message)


def run(command, **kwargs):
    return subprocess.run(command, text=True, capture_output=True, **kwargs)


def git(*args):
    result = run(["git", "-C", str(repo), *args])
    if result.returncode:
        fail(result.stderr.strip() or "git command failed")
    return result.stdout.strip()


def clean_main():
    if git("branch", "--show-current") != "main":
        fail("SOURCE_NOT_MAIN: repository must be on main")
    if git("status", "--porcelain", "--untracked-files=all"):
        fail("SOURCE_DIRTY: commit all repository changes before --check or sync")
    return git("rev-parse", "HEAD")


def reject_symlink_parents(path):
    for parent in [path, *path.parents]:
        if parent.is_symlink():
            fail("SYMLINK: " + str(parent))


def inventory(root):
    if root.is_symlink():
        fail("SYMLINK: " + str(root))
    if not root.exists():
        return {}
    if not root.is_dir():
        fail("NOT_DIRECTORY: " + str(root))
    result = {}
    for current, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = sorted(name for name in dirs if name not in EXCLUDED)
        for name in dirs + sorted(name for name in files if name not in EXCLUDED):
            path = Path(current) / name
            relative = path.relative_to(root).as_posix()
            if path.is_symlink():
                fail("SYMLINK: " + str(path))
            if path.is_dir():
                result[relative] = ("directory", "")
            elif path.is_file():
                result[relative] = ("file", hashlib.sha256(path.read_bytes()).hexdigest())
            else:
                fail("SPECIAL_FILE: " + str(path))
    return result


def diff(left, right):
    result = run(["diff", "-rq", "--exclude=__pycache__", "--exclude=.DS_Store", str(left), str(right)])
    if result.returncode not in (0, 1):
        fail(result.stderr.strip() or "diff failed")
    if result.stdout:
        print(result.stdout, end="")
    return result.returncode


def historical_blobs(relative):
    if relative not in history:
        blobs = set()
        for revision in git("rev-list", "HEAD", "--", relative).splitlines():
            entry = git("ls-tree", revision, "--", relative)
            if entry:
                meta = entry.split("\t", 1)[0].split()
                if len(meta) == 3 and meta[1] == "blob" and meta[0] != "120000":
                    blobs.add(meta[2])
        history[relative] = blobs
    return history[relative]


def main():
    global repo, history
    parser = argparse.ArgumentParser(description="Sync 10 committed candidate skills after checking every installation against Git ancestry.")
    parser.add_argument("--check", action="store_true", help="read-only preflight; also requires clean main")
    parser.add_argument("--target", action="append", type=Path, help="explicit installation skills root; repeatable")
    parser.add_argument("--repo", type=Path, help="isolated fixture/source repository; requires explicit --target")
    args = parser.parse_args(sys.argv[2:])
    if args.repo is not None and not args.target:
        parser.error("--repo requires explicit --target (never defaults to personal installations)")
    repo = (args.repo or Path(sys.argv[1]).resolve().parent.parent).resolve()
    head = clean_main()
    skill_root = repo / "skills"
    names = sorted(path.name for path in skill_root.glob("mcm-gold*") if path.is_dir())
    if len(names) != 10 or "mcm-gold" not in names:
        fail("SOURCE_LAYOUT: expected ten sibling mcm-gold* skill directories")
    for executable in ("diff", "rsync"):
        if shutil.which(executable) is None:
            fail("MISSING_TOOL: " + executable)
    home = Path.home()
    targets = args.target or [home / name / "skills" for name in (
        ".codex", ".claude", ".kimi-code", ".workbuddy", ".codeium/windsurf", ".config/devin", ".trae-cn")]
    targets = [Path(os.path.abspath(path.expanduser())) for path in targets]
    for target in targets:
        reject_symlink_parents(target)
        if target == repo or repo in target.parents or target in repo.parents:
            fail("TARGET_OVERLAP: installation root overlaps source repository")
        if target.exists() and not target.is_dir():
            fail("NOT_DIRECTORY: " + str(target))
    for index, target in enumerate(targets):
        for other in targets[:index]:
            if target == other or target in other.parents or other in target.parents:
                fail("TARGET_OVERLAP: installation roots must be distinct and non-overlapping")
    sources = {name: inventory(skill_root / name) for name in names}
    tracked = set(git("ls-files", "skills").splitlines())
    for name, entries in sources.items():
        for relative, (kind, _) in entries.items():
            if kind == "file" and "skills/" + name + "/" + relative not in tracked:
                fail("UNTRACKED_SOURCE: " + name + "/" + relative)
    history = {}
    plans = []
    for target in targets:
        for name in names:
            destination = target / name
            entries = inventory(destination)
            if destination.exists():
                diff(skill_root / name, destination)
            for relative, value in entries.items():
                source_value = sources[name].get(relative)
                if source_value is None:
                    fail("COPY_ONLY_CONTENT: " + str(destination / relative))
                if source_value[0] != value[0]:
                    fail("TYPE_MISMATCH: " + str(destination / relative))
                if value == source_value or value[0] == "directory":
                    continue
                git_path = "skills/" + name + "/" + relative
                blob = git("hash-object", "--no-filters", str(destination / relative))
                if blob not in historical_blobs(git_path):
                    fail("UNKNOWN_COPY_CONTENT: " + str(destination / relative))
                print("HISTORICAL: " + str(destination / relative) + " blob=" + blob)
            if entries != sources[name] or not destination.exists():
                plans.append((target, name, entries))
        print("PREFLIGHT_OK: " + str(target))
    print("PREFLIGHT_COMPLETE: targets=" + str(len(targets)) + " changed_directories=" + str(len(plans)))
    if args.check:
        return
    if clean_main() != head:
        fail("SOURCE_CHANGED: HEAD changed during preflight")
    for target, name, entries in plans:
        reject_symlink_parents(target)
        if inventory(target / name) != entries:
            fail("TARGET_CHANGED: " + str(target / name))
    if plans:
        git_dir = Path(git("rev-parse", "--absolute-git-dir"))
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
        backup = git_dir / "sync-install-backups" / stamp
        backup.mkdir(parents=True)
        manifest = []
        for index, (target, name, _) in enumerate(plans):
            destination = target / name
            slot = backup / (str(index) + "-" + name)
            if destination.exists():
                shutil.copytree(destination, slot, symlinks=True)
            manifest.append(str(destination) + "\t" + (str(slot) if destination.exists() else "ABSENT"))
        (backup / "TARGETS.tsv").write_text("\n".join(manifest) + "\n", encoding="utf-8")
        print("BACKUP: " + str(backup))
        for target, name, _ in plans:
            target.mkdir(parents=True, exist_ok=True)
            result = run(["rsync", "-a", "--delete", "--exclude=__pycache__", "--exclude=.DS_Store",
                          str(skill_root / name) + "/", str(target / name) + "/"])
            if result.returncode:
                fail("RSYNC_FAILED: " + result.stderr.strip() + "; backup=" + str(backup))
    for target in targets:
        for name in names:
            if diff(target / name, skill_root / name):
                fail("POST_SYNC_DIFF: " + str(target / name))
        print("REVERSE_DIFF_EMPTY: " + str(target))
    print("SYNC_COMPLETE: HEAD=" + head)


try:
    main()
except (RuntimeError, OSError) as exc:
    print("ERROR: " + str(exc), file=sys.stderr)
    sys.exit(1)
PY
