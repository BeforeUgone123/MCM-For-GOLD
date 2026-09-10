import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
LITERATURE = ROOT / "skills/mcm-gold/references/literature-library.md"
DOI_RE = re.compile(r"^10\.\d{4,9}/[-._;()/:A-Z0-9]+$", re.IGNORECASE)


class LiteratureLibraryTests(unittest.TestCase):
    def test_bibliography_rows_are_not_truncated(self) -> None:
        text = LITERATURE.read_text(encoding="utf-8")
        bibliography = text.split("## 本地全文清单", 1)[0]
        self.assertNotIn("…", bibliography)

    def test_doi_cells_are_machine_resolvable(self) -> None:
        text = LITERATURE.read_text(encoding="utf-8")
        bibliography = text.split("## 本地全文清单", 1)[0]
        for line_number, line in enumerate(bibliography.splitlines(), start=1):
            if not line.startswith("|") or "`10." not in line:
                continue
            cells = [cell.strip() for cell in line.strip("|").split("|")]
            doi = cells[-2].strip("`")
            self.assertRegex(doi, DOI_RE, f"line {line_number}: {doi}")


class RepositoryIntegrityTests(unittest.TestCase):
    def test_stage_reading_lists_cover_required_docs(self) -> None:
        sys.path.insert(0, str(ROOT / "skills/mcm-gold/templates"))
        from verify_stage_review import REQUIRED_DOCS, DOC_GATE_UNIVERSAL
        for stage, required in REQUIRED_DOCS.items():
            with self.subTest(stage=stage):
                skill = next((ROOT / "skills").glob(f"mcm-gold-{stage.lower()}-*/SKILL.md"))
                linked = set(re.findall(r"\(\.\./mcm-gold/references/([^/)]+\.md)\)",
                                        skill.read_text(encoding="utf-8")))
                missing = set(required + DOC_GATE_UNIVERSAL) - linked
                self.assertFalse(missing, f"{stage} missing: {sorted(missing)}")

    def test_explicit_codex_install_matches_repository(self) -> None:
        codex_root = os.environ.get("CODEX_HOME")
        if not codex_root or not (Path(codex_root) / "skills/mcm-gold").is_dir():
            self.skipTest("未配置已安装 mcm-gold 的 CODEX_HOME；同步后显式设置再验证")
        for source in sorted((ROOT / "skills").glob("mcm-gold*")):
            result = subprocess.run(
                ["diff", "-rq", "--exclude=__pycache__", "--exclude=.DS_Store",
                 str(Path(codex_root) / "skills" / source.name), str(source)],
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_group_validator_passes(self) -> None:
        result = subprocess.run(
            [sys.executable, str(ROOT / "tooling/validate_skill_group.py")],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_manifest_matches_tracked_files(self) -> None:
        listed: set[str] = set()
        for line in (ROOT / "MANIFEST.sha256").read_text(encoding="utf-8").splitlines():
            expected, relative = line.split("  ", 1)
            listed.add(relative)
            actual = hashlib.sha256((ROOT / relative).read_bytes()).hexdigest()
            self.assertEqual(actual, expected, relative)
        # Linked worktrees store .git as a pointer file rather than a directory.
        if (ROOT / ".git").exists():
            # F10：发布边界只含 git tracked 源码。此前加 --others --exclude-standard
            # 会把按规范在当前目录生成的 MCM-Result/ 运行产物也算成发布成员，
            # 正常使用仓库后本测试必然失败。
            result = subprocess.run(
                ["git", "ls-files", "--cached"],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=True,
            )
            expected_files = {
                item for item in result.stdout.splitlines() if item != "MANIFEST.sha256"
            }
        else:
            expected_files = {
                path.relative_to(ROOT).as_posix()
                for path in ROOT.rglob("*")
                if path.is_file()
                and path.name not in {"MANIFEST.sha256", ".DS_Store"}
                and path.suffix != ".pyc"
                and "__pycache__" not in path.parts
                and "MCM-Result" not in path.relative_to(ROOT).parts
            }
        self.assertEqual(listed, expected_files)

    def test_untracked_result_workspace_is_not_release_content(self) -> None:
        """F10 验收：干净仓库 → 初始化 → 生成结果 → 源码校验仍只认 tracked 文件。"""
        with tempfile.TemporaryDirectory() as raw:
            repo = Path(raw)
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True,
                           capture_output=True)
            (repo / ".gitignore").write_text("MCM-Result/\n", encoding="utf-8")
            (repo / "SKILL.md").write_text("# demo\n", encoding="utf-8")
            subprocess.run(["git", "add", ".gitignore", "SKILL.md"], cwd=repo,
                           check=True, capture_output=True)
            # 按 skill 规范使用：在工作目录生成 MCM-Result/ 运行产物（未跟踪）
            artifact = repo / "MCM-Result" / "Review-Results"
            artifact.mkdir(parents=True)
            (artifact / "T8_FINAL_CHECK.md").write_text("run artifact\n", encoding="utf-8")
            result = subprocess.run(
                ["git", "ls-files", "--cached"],
                cwd=repo, check=True, capture_output=True, text=True,
            )
            tracked = set(result.stdout.splitlines())
            self.assertEqual(tracked, {".gitignore", "SKILL.md"})
            self.assertFalse(any(item.startswith("MCM-Result/") for item in tracked), tracked)
            ignored = subprocess.run(
                ["git", "check-ignore", "MCM-Result/Review-Results/T8_FINAL_CHECK.md"],
                cwd=repo, capture_output=True, text=True,
            )
            self.assertEqual(ignored.returncode, 0, ignored.stdout + ignored.stderr)

    def test_gitignore_excludes_result_workspace(self) -> None:
        lines = [
            line.strip()
            for line in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
        ]
        self.assertIn("MCM-Result/", lines)

    def test_third_party_snapshots_are_excluded_from_mit_notice(self) -> None:
        notice = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
        self.assertIn("sources/official/2026/", notice)
        self.assertIn("not covered", notice)

    def test_trigger_eval_matrix_covers_every_skill(self) -> None:
        cases = json.loads((ROOT / "tests/trigger_cases.json").read_text(encoding="utf-8"))
        expected = {path.parent.name for path in (ROOT / "skills").glob("*/SKILL.md")}
        self.assertEqual({case["target"] for case in cases}, expected)
        self.assertTrue(all(case["prompt"].strip() for case in cases))


if __name__ == "__main__":
    unittest.main()
