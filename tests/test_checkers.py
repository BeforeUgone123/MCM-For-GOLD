"""守护检查器本身。

起因是一次实测事故：给 `verify_output_layout.py` 加检查时忘了 `import re`，模块顶层的
`re.compile` 立刻 NameError。脚本对四个真实工作区全部崩溃，而崩溃输出里 grep 不到
`FOREIGN_TOPIC_CONTENT`，看上去恰好就是「零误报」——差一点被当成检查通过。
`validate_skill_group.py` 当时也照样 PASS，因为它只看文档链接与元数据，不碰脚本。

所以第一组测试只做一件事：**每个 templates/*.py 都必须能 import、`--help` 都必须 exit 0**。
这一条就能挡住那类错误。第二组把本轮四个新检查器的核心失效路径固化下来，
它们此前只用一次性的手工 fixture 验过，验完即弃。
"""

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "skills/mcm-gold/templates"

# run_all.py 是给工作区用的复现入口，import 它会带起状态目录副作用，另有专测
IMPORT_EXEMPT = {"run_all.py"}


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载 {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(script: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(TEMPLATES / script), *args],
        capture_output=True, text=True,
    )


class TemplateScriptsAreLoadable(unittest.TestCase):
    """模块顶层写坏了要当场失败，而不是变成一份空报告。"""

    @unittest.skipUnless(Path("/usr/bin/python3").exists(), "系统 /usr/bin/python3 不存在，跳过兼容性检查")
    def test_system_python_help(self) -> None:
        for path in sorted(TEMPLATES.glob("*.py")):
            with self.subTest(script=path.name):
                proc = subprocess.run(["/usr/bin/python3", str(path), "--help"],
                                      capture_output=True, text=True)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn("usage:", proc.stdout)

    def test_every_template_imports(self) -> None:
        for path in sorted(TEMPLATES.glob("*.py")):
            if path.name in IMPORT_EXEMPT:
                continue
            with self.subTest(script=path.name):
                _load(path, f"_probe_{path.stem}")

    def test_every_template_has_working_help(self) -> None:
        for path in sorted(TEMPLATES.glob("*.py")):
            if path.name in IMPORT_EXEMPT:
                continue
            with self.subTest(script=path.name):
                proc = _run(path.name, "--help")
                self.assertEqual(proc.returncode, 0,
                                 f"{path.name} --help 失败：{proc.stderr[-400:]}")
                self.assertTrue(proc.stdout.strip())


class DeliverableChecks(unittest.TestCase):
    def test_private_directories_are_excluded_and_reported(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            support = root / "_support_src"
            for name, content in {".git/config": "name = X\nemail = x@y", ".venv/lib/x.py": "pass"}.items():
                path = support / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content)
            (support / "README.md").write_text("Run instructions")
            paper = root / "paper.pdf"
            paper.write_bytes(b"%PDF-1.4")
            proc = _run("build_deliverables.py", "--workspace", str(root),
                        "--support-src", str(support), "--submission-pdf", str(paper))
            with zipfile.ZipFile(root / "Paper-Outputs/deliverables/submission/support.zip") as archive:
                self.assertFalse(any(n.startswith((".git/", ".venv/")) for n in archive.namelist()), archive.namelist())
            report = json.loads(proc.stdout)
            self.assertTrue(report["errors"], report)
            self.assertEqual(report["status"], "FAIL")

    def test_unknown_hidden_directory_is_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            support = root / "_support_src"
            (support / ".private").mkdir(parents=True)
            (support / ".private/identity.txt").write_text("private")
            (support / "README.md").write_text("Run instructions")
            paper = root / "paper.pdf"
            paper.write_bytes(b"%PDF-1.4")
            proc = _run("build_deliverables.py", "--workspace", str(root),
                        "--support-src", str(support), "--submission-pdf", str(paper))
            report = json.loads(proc.stdout)
            self.assertEqual(report["status"], "FAIL", report)
            self.assertTrue(any("HIDDEN_SUPPORT_DIRECTORY" in e for e in report["errors"]))


class EvidenceMapChecks(unittest.TestCase):
    HEADER = ("dataset_id,kind,claim_ids,result_ids,source_ids,actual_location,"
              "sha256,access_route,restriction,license_or_terms,generated_by,"
              "status,updated_at")

    def _workspace(self, tmp: Path, sha: str, location: str = "Data-Figures/f.csv"):
        for folder in ("Intermediate-Outputs", "Data-Figures", "Data-Scripts"):
            (tmp / folder).mkdir(parents=True, exist_ok=True)
        (tmp / "Data-Figures/f.csv").write_text("x,y\n1,2\n", encoding="utf-8")
        (tmp / "Data-Scripts/plot.py").write_text("print(1)\n", encoding="utf-8")
        (tmp / "Intermediate-Outputs/RESULTS.jsonl").write_text(
            '{"id": "R-001", "name": "n", "value": 1}\n', encoding="utf-8")
        row = (f"DS-001,figure_source,C-001,R-001,S-001,{location},{sha},"
               f"support_package,NONE,official,Data-Scripts/plot.py,VERIFIED,"
               f"2026-08-11T00:00:00+08:00")
        (tmp / "Intermediate-Outputs/SOURCE_DATA_MAP.csv").write_text(
            f"{self.HEADER}\n{row}\n", encoding="utf-8")

    def _real_sha(self, tmp: Path) -> str:
        import hashlib
        return hashlib.sha256((tmp / "Data-Figures/f.csv").read_bytes()).hexdigest()

    def test_matching_hash_passes(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            (tmp / "Data-Figures").mkdir(parents=True)
            (tmp / "Data-Figures/f.csv").write_text("x,y\n1,2\n", encoding="utf-8")
            self._workspace(tmp, self._real_sha(tmp))
            proc = _run("verify_evidence_map.py", "--workspace", str(tmp))
            self.assertEqual(proc.returncode, 0, proc.stdout)

    def test_stale_hash_is_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            self._workspace(tmp, "0" * 64)
            proc = _run("verify_evidence_map.py", "--workspace", str(tmp))
            self.assertEqual(proc.returncode, 1)
            self.assertIn("EVIDENCE_HASH_STALE", proc.stdout)

    def test_missing_map_is_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            (tmp / "Intermediate-Outputs").mkdir(parents=True)
            proc = _run("verify_evidence_map.py", "--workspace", str(tmp))
            self.assertEqual(proc.returncode, 1)
            self.assertIn("EVIDENCE_MAP_MISSING", proc.stdout)


class SearchDisciplineChecks(unittest.TestCase):
    def _workspace(self, tmp: Path) -> None:
        (tmp / "Reference-Papers").mkdir(parents=True, exist_ok=True)
        (tmp / "Paper-Outputs/paper").mkdir(parents=True, exist_ok=True)
        (tmp / "Reference-Papers/SEARCH_LOG.md").write_text(
            "# 检索日志\n", encoding="utf-8")

    def test_domain_list_parses_from_rules(self) -> None:
        module = _load(TEMPLATES / "verify_search_discipline.py", "_vsd")
        domains = module.parse_forbidden_domains(module.RULES)
        self.assertIn("csdn.net", domains)
        self.assertIn("github.com", domains)

    def test_domain_in_artifact_is_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            self._workspace(tmp)
            (tmp / "Paper-Outputs/paper/sec_refs.tex").write_text(
                "见 https://github.com/foo/bar\n", encoding="utf-8")
            proc = _run("verify_search_discipline.py", "--workspace", str(tmp))
            self.assertEqual(proc.returncode, 1)
            self.assertIn("FORBIDDEN_DOMAIN_IN_ARTIFACT", proc.stdout)

    def test_mixed_case_domains_in_supported_text_formats_are_rejected(self) -> None:
        for suffix in (".tex", ".ipynb", ".bib", ".md"):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as raw:
                tmp = Path(raw)
                self._workspace(tmp)
                content = "https://GitHub.com/foo/bar"
                if suffix == ".ipynb":
                    content = json.dumps({"cells": [{"cell_type": "markdown", "source": [content]}]})
                (tmp / f"Paper-Outputs/paper/reference{suffix}").write_text(content, encoding="utf-8")
                proc = _run("verify_search_discipline.py", "--workspace", str(tmp))
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn("FORBIDDEN_DOMAIN_IN_ARTIFACT", proc.stdout)

    def test_notebook_json_escapes_cannot_hide_domains(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            self._workspace(tmp)
            content = json.dumps({"cells": [{"cell_type": "markdown", "source": ["https://GitHub.com/x"]}]})
            content = content.replace("GitHub.com", "GitHub" + chr(92) + "u002ecom")
            (tmp / "Paper-Outputs/paper/escaped.ipynb").write_text(content)
            proc = _run("verify_search_discipline.py", "--workspace", str(tmp))
            self.assertEqual(proc.returncode, 1, proc.stdout)
            self.assertIn("FORBIDDEN_DOMAIN_IN_ARTIFACT", proc.stdout)

    def test_invalid_notebook_is_reported_unreadable(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            self._workspace(tmp)
            (tmp / "Paper-Outputs/paper/broken.ipynb").write_text("{broken")
            proc = _run("verify_search_discipline.py", "--workspace", str(tmp))
            self.assertEqual(proc.returncode, 1, proc.stdout)
            self.assertIn("ARTIFACT_READ_ERROR", proc.stdout)

    def test_docx_domain_split_across_runs_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            self._workspace(tmp)
            path = tmp / "Paper-Outputs/paper/reader.docx"
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("word/document.xml", (
                    '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                    '<w:body><w:p><w:r><w:t>https://Git</w:t></w:r>'
                    '<w:r><w:t>Hub.com/foo/bar</w:t></w:r></w:p></w:body></w:document>'))
            proc = _run("verify_search_discipline.py", "--workspace", str(tmp))
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("reader.docx:1", proc.stdout)
            self.assertIn("FORBIDDEN_DOMAIN_IN_ARTIFACT", proc.stdout)

    def test_rehearsal_mode_downgrades(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            self._workspace(tmp)
            (tmp / "Paper-Outputs/paper/sec_refs.tex").write_text(
                "见 https://github.com/foo/bar\n", encoding="utf-8")
            proc = _run("verify_search_discipline.py", "--workspace", str(tmp),
                        "--mode", "rehearsal")
            self.assertEqual(proc.returncode, 0)

    def test_logged_hit_needs_a_discard_marker(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            self._workspace(tmp)
            log = tmp / "Reference-Papers/SEARCH_LOG.md"
            log.write_text("# 检索日志\n- 命中 csdn.net/x\n", encoding="utf-8")
            self.assertIn("FORBIDDEN_DOMAIN_UNMARKED",
                          _run("verify_search_discipline.py",
                               "--workspace", str(tmp)).stdout)
            log.write_text("# 检索日志\n- 误命中 csdn.net/x，已关闭，弃用\n",
                           encoding="utf-8")
            proc = _run("verify_search_discipline.py", "--workspace", str(tmp))
            self.assertEqual(proc.returncode, 0, proc.stdout)

    def test_unparseable_rules_fail_loudly(self) -> None:
        """空清单会让每条比对都通过。必须显式失败，不能报一片绿。"""
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            self._workspace(tmp)
            empty = tmp / "empty-rules.md"
            empty.write_text("# 没有域名清单\n", encoding="utf-8")
            proc = _run("verify_search_discipline.py", "--workspace", str(tmp),
                        "--rules", str(empty))
            self.assertEqual(proc.returncode, 2)
            self.assertIn("FAIL_CONTRACT", proc.stdout)


class LedgerChecks(unittest.TestCase):
    HEADER = ("pass_id,stage,item,file_location,observed,expected_or_tolerance,"
              "evidence,checker,checked_at,status")

    def _write(self, tmp: Path, row: str) -> None:
        (tmp / "Review-Results").mkdir(parents=True, exist_ok=True)
        (tmp / "Data-Figures").mkdir(parents=True, exist_ok=True)
        (tmp / "Data-Figures/F-001.pdf").write_text("x", encoding="utf-8")
        (tmp / "Review-Results/REVIEW_PASS_ITEMS.csv").write_text(
            f"{self.HEADER}\n{row}\n", encoding="utf-8")

    def _errors(self, tmp: Path) -> list[str]:
        out = tmp / "report.json"
        _run("verify_ledgers.py", "--workspace", str(tmp), "--out", str(out))
        return json.loads(out.read_text(encoding="utf-8"))["errors"]

    def test_contracts_parse_from_templates_doc(self) -> None:
        module = _load(TEMPLATES / "verify_ledgers.py", "_vl")
        contracts = module.parse_contracts(module.TEMPLATES)
        self.assertIn("NATURE_QA.csv", contracts)
        self.assertIn("qa_id", contracts["NATURE_QA.csv"])

    def test_clean_row_has_no_errors(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            self._write(tmp, "P-001,T8,尺寸,Data-Figures/F-001.pdf,实测 170mm,"
                             "≤180mm,R-001,x,2026-08-11T00:00:00+08:00,PASS")
            self.assertEqual(self._errors(tmp), [])

    def test_missing_path_and_blank_observed(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            self._write(tmp, "P-001,T8,尺寸,Data-Figures/F-404.pdf,,"
                             "≤180mm,R-001,x,2026-08-11T00:00:00+08:00,PASS")
            joined = " ".join(self._errors(tmp))
            self.assertIn("LEDGER_PATH_MISSING", joined)
            self.assertIn("LEDGER_BLANK_OBSERVED", joined)

    def test_template_placeholder_row(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            self._write(tmp, "P-001,T8,尺寸,Data-Figures/F-001.pdf,<实际观察>,"
                             "<容差>,R-001,x,2026-08-11T00:00:00+08:00,PASS")
            self.assertIn("LEDGER_PLACEHOLDER_ROW", " ".join(self._errors(tmp)))

    def test_inequalities_are_not_placeholders(self) -> None:
        """`10674<15000、摘要 879>850` 是数学比较，不是模板占位符。

        实测误报：某工作区的通过项写「正文汉字 10674<15000、摘要 879>850」，
        `<15000、摘要 879>` 被整段当成占位符报了 error。
        """
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            self._write(tmp, "P-001,T8,篇幅,Data-Figures/F-001.pdf,"
                             "\"正文 10674<15000、摘要 879>850\",floor 是下限,"
                             "K-014,AI,2026-08-11T00:00:00+08:00,PASS")
            self.assertEqual(self._errors(tmp), [])


class EvidenceMapSeeding(unittest.TestCase):
    """种出来的骨架必须能直接通过核对，否则等于把手工负担换成了返工负担。"""

    def _workspace(self, tmp: Path) -> None:
        for folder in ("Competition-Materials", "Data-Figures", "Data-Scripts",
                       "Intermediate-Outputs", "Paper-Outputs/results"):
            (tmp / folder).mkdir(parents=True, exist_ok=True)
        (tmp / "Competition-Materials/附件.xlsx").write_bytes(b"raw")
        (tmp / "Data-Figures/F-001.csv").write_text("x,y\n1,2\n", encoding="utf-8")
        (tmp / "Data-Figures/F-001.pdf").write_bytes(b"%PDF")
        (tmp / "Paper-Outputs/results/result1.xlsx").write_bytes(b"out")
        (tmp / "Data-Scripts/make_figures.py").write_text(
            "# 生成 F-001.csv\n", encoding="utf-8")

    def test_seed_then_verify_passes(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            self._workspace(tmp)
            seeded = _run("seed_evidence_map.py", "--workspace", str(tmp), "--write")
            self.assertEqual(seeded.returncode, 0, seeded.stdout + seeded.stderr)
            verified = _run("verify_evidence_map.py", "--workspace", str(tmp))
            self.assertEqual(verified.returncode, 0, verified.stdout)
            self.assertIn("PASS", verified.stdout)

    def test_seed_records_real_hashes(self) -> None:
        import hashlib
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            self._workspace(tmp)
            _run("seed_evidence_map.py", "--workspace", str(tmp), "--write")
            target = tmp / "Intermediate-Outputs/SOURCE_DATA_MAP.csv"
            import csv as _csv
            with target.open(encoding="utf-8", newline="") as handle:
                rows = list(_csv.DictReader(handle))
            self.assertTrue(rows)
            for row in rows:
                actual = hashlib.sha256(
                    (tmp / row["actual_location"]).read_bytes()).hexdigest()
                self.assertEqual(row["sha256"], actual, row["actual_location"])
                self.assertEqual(row["status"], "PENDING")

    def test_second_write_without_merge_preserves_human_data_and_fails(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            self._workspace(tmp)
            initial = _run("seed_evidence_map.py", "--workspace", str(tmp), "--write")
            self.assertEqual(initial.returncode, 0, initial.stdout + initial.stderr)
            target = tmp / "Intermediate-Outputs/SOURCE_DATA_MAP.csv"
            filled = target.read_text(encoding="utf-8").replace(
                "DS-F-001,figure_source,,", "DS-F-001,figure_source,C-007,").replace(
                ",PENDING,", ",VERIFIED,")
            target.write_text(filled, encoding="utf-8")
            original_bytes = target.read_bytes()
            proc = _run("seed_evidence_map.py", "--workspace", str(tmp), "--write")
            self.assertEqual(target.read_bytes(), original_bytes, proc.stdout + proc.stderr)
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertIn("--merge", proc.stdout)

    def test_preview_of_existing_map_is_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            self._workspace(tmp)
            _run("seed_evidence_map.py", "--workspace", str(tmp), "--write")
            target = tmp / "Intermediate-Outputs/SOURCE_DATA_MAP.csv"
            original_bytes = target.read_bytes()
            proc = _run("seed_evidence_map.py", "--workspace", str(tmp))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(target.read_bytes(), original_bytes)

    def test_merge_keeps_human_filled_columns(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            self._workspace(tmp)
            _run("seed_evidence_map.py", "--workspace", str(tmp), "--write")
            target = tmp / "Intermediate-Outputs/SOURCE_DATA_MAP.csv"
            text = target.read_text(encoding="utf-8").replace(
                "DS-F-001,figure_source,,", "DS-F-001,figure_source,C-007,").replace(
                ",PENDING,", ",VERIFIED,")
            target.write_text(text, encoding="utf-8")
            (tmp / "Data-Figures/F-002.csv").write_text("a\n1\n", encoding="utf-8")
            _run("seed_evidence_map.py", "--workspace", str(tmp),
                 "--write", "--merge")
            self.assertIn("C-007", target.read_text(encoding="utf-8"))
            self.assertIn(",VERIFIED,", target.read_text(encoding="utf-8"))
            self.assertIn("F-002.csv", target.read_text(encoding="utf-8"))


class WorkspaceSeeding(unittest.TestCase):
    """检索日志必须在第一次检索之前就存在，所以由 init 负责落地。"""

    def test_init_seeds_search_log_and_is_idempotent(self) -> None:
        module = _load(TEMPLATES / "init_result_workspace.py", "_init")
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            first = module.initialize(tmp)
            self.assertIn("Reference-Papers/SEARCH_LOG.md", first["seeded"])
            log = tmp / "MCM-Result/Reference-Papers/SEARCH_LOG.md"
            self.assertTrue(log.is_file())

            log.write_text("真实记录\n", encoding="utf-8")
            second = module.initialize(tmp)
            self.assertEqual(second["seeded"], [])
            self.assertEqual(log.read_text(encoding="utf-8"), "真实记录\n")

    def test_fresh_workspace_passes_search_discipline(self) -> None:
        module = _load(TEMPLATES / "init_result_workspace.py", "_init2")
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            module.initialize(tmp)
            proc = _run("verify_search_discipline.py",
                        "--workspace", str(tmp / "MCM-Result"))
            self.assertEqual(proc.returncode, 0, proc.stdout)
            self.assertNotIn("SEARCH_LOG_MISSING", proc.stdout)


class ProseRevisionChecks(unittest.TestCase):
    ORIGINAL = ("由式~\\eqref{eq:b} 可知，禁行时刻只占全过程的 $6.9\\%$——"
                "\\textbf{巷道进水后很快就不能走了}，残差 $15$--$198$ \\si{m}。\n")

    def _pair(self, tmp: Path, after: str) -> tuple[Path, Path]:
        before_dir, after_dir = tmp / "before", tmp / "after"
        before_dir.mkdir(parents=True, exist_ok=True)
        after_dir.mkdir(parents=True, exist_ok=True)
        (before_dir / "sec.tex").write_text(self.ORIGINAL, encoding="utf-8")
        (after_dir / "sec.tex").write_text(after, encoding="utf-8")
        return before_dir, after_dir

    def _run_pair(self, tmp: Path, after: str) -> subprocess.CompletedProcess:
        before_dir, after_dir = self._pair(tmp, after)
        return _run("verify_prose_revision.py",
                    "--before", str(before_dir), "--after", str(after_dir))

    def test_identical_revision_passes(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            proc = self._run_pair(tmp, self.ORIGINAL)
            self.assertEqual(proc.returncode, 0, proc.stdout)

    def test_nested_number_drift_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            before, after = self._pair(tmp, self.ORIGINAL)
            for directory in (before, after):
                (directory / "sections").mkdir()
            (before / "sections/sec.tex").write_text(self.ORIGINAL, encoding="utf-8")
            (after / "sections/sec.tex").write_text(self.ORIGINAL.replace("6.9", "7.0"), encoding="utf-8")
            report = tmp / "review.json"
            proc = _run("verify_prose_revision.py", "--before", str(before), "--after", str(after), "--out", str(report))
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("NUMBER_DRIFT sections/sec.tex", proc.stdout)
            self.assertEqual(set(json.loads(report.read_text())["files"]), {"sec.tex", "sections/sec.tex"})

    def test_missing_nested_revision_file_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            before, after = self._pair(tmp, self.ORIGINAL)
            (before / "sections").mkdir()
            (before / "sections/body.tex").write_text(self.ORIGINAL, encoding="utf-8")
            proc = _run("verify_prose_revision.py", "--before", str(before), "--after", str(after))
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("REVISION_FILE_MISSING", proc.stdout)
            self.assertIn("sections/body.tex", proc.stdout)

    def test_nested_only_identical_revision_passes(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            before, after = self._pair(tmp, self.ORIGINAL)
            for directory in (before, after):
                (directory / "sections").mkdir()
                (directory / "sec.tex").rename(directory / "sections/body.tex")
            proc = _run("verify_prose_revision.py", "--before", str(before), "--after", str(after))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("比对 1 个文件：PASS", proc.stdout)

    def test_range_dash_turned_into_colon(self) -> None:
        """15--198 m（15 到 198 米）被改成 15:198（读作 15 比 198）。

        数字没变、LaTeX 没变，改的是占位符之间的纯文本标点——实测有 5 处这样逃过了
        段落级的四道闸。
        """
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            proc = self._run_pair(tmp, self.ORIGINAL.replace("$15$--$198$",
                                                             "$15$:$198$"))
            self.assertEqual(proc.returncode, 1)
            self.assertIn("RANGE_DASH_DRIFT", proc.stdout)

    def test_hedging_a_firm_claim(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            proc = self._run_pair(
                tmp, self.ORIGINAL.replace("很快就不能走了", "可能很快就不能走了"))
            self.assertEqual(proc.returncode, 1)
            self.assertIn("HEDGE_INFLATION", proc.stdout)

    def test_number_drift(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            proc = self._run_pair(tmp, self.ORIGINAL.replace("6.9", "7.0"))
            self.assertEqual(proc.returncode, 1)
            self.assertIn("NUMBER_DRIFT", proc.stdout)


class RulesConfigChecks(unittest.TestCase):
    """统一生效规则配置：单一来源、深合并覆写、可哈希、命令实际可用。"""

    def _module(self):
        return _load(TEMPLATES / "rules_config.py", "_rules_config")

    def test_default_rules_are_cumcm_compatible(self) -> None:
        module = self._module()
        rules = module.load_rules()
        self.assertEqual(rules["paper"]["max_body_pages"], 30)
        # F01：准确文件名，AI 后无空格（官网现行 HTML 第 4 条，2026-09-10 重核）
        self.assertEqual(rules["disclosure"]["ai_detail_file"], "AI工具使用详情.pdf")
        # 未声明的默认必须是 null，不是 false——「未知」不得静默当「未使用」
        self.assertIsNone(rules["disclosure"]["ai_used"])
        slots = {entry["slot"]: entry for entry in rules["attachment_slots"]}
        self.assertEqual(set(slots), {"paper", "support"})
        self.assertEqual(slots["paper"]["path"], "submission/paper.pdf")
        self.assertEqual(slots["support"]["path"], "submission/support.zip")
        # 大小上限的唯一权威是槽位 max_bytes（各 ≤20 MB）
        self.assertEqual(slots["paper"]["max_bytes"], 20 * 1024 * 1024)
        self.assertEqual(slots["support"]["max_bytes"], 20 * 1024 * 1024)

    def test_override_deep_merges_and_changes_sha(self) -> None:
        module = self._module()
        with tempfile.TemporaryDirectory() as raw:
            override = Path(raw) / "region.json"
            override.write_text(json.dumps({"paper": {"max_body_pages": 25}}),
                                encoding="utf-8")
            merged = module.load_rules(override)
            self.assertEqual(merged["paper"]["max_body_pages"], 25)
            # 深合并：未覆写的键保留默认值
            self.assertEqual(merged["disclosure"]["ai_detail_file"], "AI工具使用详情.pdf")
            self.assertNotEqual(module.rules_sha256(merged),
                                module.rules_sha256(module.load_rules()))

    def test_missing_override_file_fails_loudly(self) -> None:
        module = self._module()
        with self.assertRaises(ValueError):
            module.load_rules(Path("/nonexistent/rules.json"))

    def _load_with_override(self, override: dict) -> object:
        module = _load(TEMPLATES / "rules_config.py", "_rules_config_ov")
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "bad.json"
            path.write_text(json.dumps(override), encoding="utf-8")
            return module.load_rules(path)

    def test_invalid_configs_are_rejected_not_traced(self) -> None:
        bad_cases = {
            "重复槽位": {"attachment_slots": [
                {"slot": "paper", "path": "submission/paper.pdf", "max_bytes": 100},
                {"slot": "paper", "path": "submission/other.pdf", "max_bytes": 100},
            ]},
            "越界路径": {"attachment_slots": [
                {"slot": "paper", "path": "../escape.pdf", "max_bytes": 100},
                {"slot": "support", "path": "submission/support.zip", "max_bytes": 100},
            ]},
            "绝对路径": {"attachment_slots": [
                {"slot": "paper", "path": "/etc/passwd", "max_bytes": 100},
                {"slot": "support", "path": "submission/support.zip", "max_bytes": 100},
            ]},
            "非正大小": {"attachment_slots": [
                {"slot": "paper", "path": "submission/paper.pdf", "max_bytes": 0},
                {"slot": "support", "path": "submission/support.zip", "max_bytes": -5},
            ]},
            "布尔不是大小": {"attachment_slots": [
                {"slot": "paper", "path": "submission/paper.pdf", "max_bytes": True},
                {"slot": "support", "path": "submission/support.zip", "max_bytes": 100},
            ]},
            "详情名含空格": {"disclosure": {"ai_detail_file": "AI 工具使用详情.pdf"}},
            "详情名带路径": {"disclosure": {"ai_detail_file": "docs/AI工具使用详情.pdf"}},
            "ai_used 非布尔": {"disclosure": {"ai_used": "yes"}},
            "页数非正": {"paper": {"max_body_pages": 0}},
            "目标路径重复": {"attachment_slots": [
                {"slot": "paper", "path": "submission/same.pdf", "max_bytes": 100},
                {"slot": "support", "path": "submission/same.pdf", "max_bytes": 100},
            ]},
            "父子路径冲突": {"attachment_slots": [
                {"slot": "paper", "path": "submission/paper.pdf", "max_bytes": 100},
                {"slot": "support", "path": "submission/support.zip", "max_bytes": 100},
                {"slot": "extra", "path": "submission", "max_bytes": 100},
            ]},
            "缺必需槽位": {"attachment_slots": [
                {"slot": "paper", "path": "submission/paper.pdf", "max_bytes": 100},
            ]},
            "规则源越界": {"attachment_slots": [
                {"slot": "paper", "path": "submission/paper.pdf", "max_bytes": 100,
                 "source": "../outside.pdf"},
                {"slot": "support", "path": "submission/support.zip", "max_bytes": 100},
            ]},
        }
        for label, override in bad_cases.items():
            with self.subTest(case=label):
                with self.assertRaises(ValueError, msg=f"{label} 应被 load_rules 拒绝"):
                    self._load_with_override(override)

    def test_cli_prints_effective_config_and_field(self) -> None:
        proc = _run("rules_config.py")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report["contest"], "CUMCM 2026")
        self.assertTrue(report["rules_sha256"])
        field = _run("rules_config.py", "--field", "disclosure.ai_detail_file")
        self.assertEqual(field.returncode, 0, field.stderr)
        self.assertEqual(field.stdout.strip(), "AI工具使用详情.pdf")


class AiDetailPackagingChecks(unittest.TestCase):
    """F01：显式 ai_used 时核对准确文件名与 ZIP 内可读 PDF；错名/缺失明确报警。"""

    REAL_PDF = ROOT / "sources/official/2026/cumcm-ai-tool-policy-2026.pdf"

    def _workspace(self, root: Path, detail_name: str | None,
                   detail_bytes: bytes = b"") -> tuple[Path, Path]:
        support = root / "_support_src"
        support.mkdir(parents=True)
        (support / "README.md").write_text("复现说明\n", encoding="utf-8")
        if detail_name is not None:
            (support / detail_name).write_bytes(detail_bytes)
        paper = root / "paper.pdf"
        paper.write_bytes(b"%PDF-1.4\n")
        return support, paper

    def _build(self, root: Path, *extra: str) -> tuple[int, dict]:
        support, paper = self._workspace_files(root)
        proc = _run("build_deliverables.py", "--workspace", str(root),
                    "--support-src", str(support), "--submission-pdf", str(paper),
                    *extra)
        return proc.returncode, json.loads(proc.stdout)

    def _workspace_files(self, root: Path) -> tuple[Path, Path]:
        return root / "_support_src", root / "paper.pdf"

    def test_exact_name_and_readable_pdf_passes(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            self._workspace(root, "AI工具使用详情.pdf", self.REAL_PDF.read_bytes())
            code, report = self._build(root, "--ai-used")
            self.assertEqual(code, 0, report["errors"])
            self.assertEqual(report["ai_check"]["status"], "OK")
            self.assertTrue(report["rules_sha256"])
            with zipfile.ZipFile(root / "Paper-Outputs/deliverables/submission/support.zip") as archive:
                self.assertIn("AI工具使用详情.pdf", archive.namelist())
                self.assertNotIn("AI 工具使用详情.pdf", archive.namelist())

    def test_spaced_name_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            self._workspace(root, "AI 工具使用详情.pdf", self.REAL_PDF.read_bytes())
            code, report = self._build(root, "--ai-used")
            self.assertEqual(code, 1)
            self.assertIn("AI_DETAIL_NAME_WRONG", " ".join(report["errors"]))

    def test_missing_detail_when_declared_used_fails(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            self._workspace(root, None)
            code, report = self._build(root, "--ai-used")
            self.assertEqual(code, 1)
            self.assertIn("AI_DETAIL_MISSING", " ".join(report["errors"]))

    def test_unreadable_pdf_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            self._workspace(root, "AI工具使用详情.pdf", b"not a pdf at all")
            code, report = self._build(root, "--ai-used")
            self.assertEqual(code, 1)
            self.assertIn("AI_DETAIL_UNREADABLE", " ".join(report["errors"]))

    def test_detail_present_but_declared_unused_fails(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            self._workspace(root, "AI工具使用详情.pdf", self.REAL_PDF.read_bytes())
            code, report = self._build(root, "--no-ai-used")
            self.assertEqual(code, 1)
            self.assertIn("AI_DETAIL_PRESENT_BUT_DECLARED_UNUSED",
                          " ".join(report["errors"]))

    def test_undeclared_is_an_error_not_silent_unused(self) -> None:
        """缺省 ai_used=null：未声明一律失败，最终提交必须显式解决。"""
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            self._workspace(root, None)
            code, report = self._build(root)
            self.assertEqual(code, 1)
            self.assertIn("AI_USAGE_UNDECLARED", " ".join(report["errors"]))
            self.assertEqual(report["ai_check"]["status"], "UNDECLARED")

    def test_detail_present_but_undeclared_fails(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            self._workspace(root, "AI工具使用详情.pdf", self.REAL_PDF.read_bytes())
            code, report = self._build(root)
            self.assertEqual(code, 1)
            self.assertIn("AI_DETAIL_PRESENT_BUT_UNDECLARED", " ".join(report["errors"]))

    def test_cli_declaration_enters_effective_rules_hash(self) -> None:
        """CLI --ai-used/--no-ai-used 合入生效配置：同一份工作区两种声明哈希不同。"""
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            self._workspace(root, None)
            _, unused = self._build(root, "--no-ai-used")
            _, used = self._build(root, "--ai-used")  # 缺详情文件会 FAIL，但报告照常落哈希
            self.assertNotEqual(unused["rules_sha256"], used["rules_sha256"])
            self.assertEqual(unused["ai_check"]["declared_ai_used"], False)
            self.assertEqual(used["ai_check"]["declared_ai_used"], True)

    def test_slot_size_override_actually_takes_effect(self) -> None:
        """大小上限的唯一权威是槽位 max_bytes；自定义覆写必须实际生效。"""
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            self._workspace(root, None)
            override = root / "tiny.json"
            override.write_text(json.dumps({"attachment_slots": [
                {"slot": "paper", "path": "submission/paper.pdf", "max_bytes": 10, "kind": "pdf"},
                {"slot": "support", "path": "submission/support.zip", "max_bytes": 10, "kind": "zip"},
            ]}), encoding="utf-8")
            code, report = self._build(root, "--rules", str(override), "--no-ai-used")
            self.assertEqual(code, 1)
            self.assertIn("SIZE_LIMIT_EXCEEDED", " ".join(report["errors"]))

    def test_report_keys_slots_by_real_path(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            self._workspace(root, None)
            code, report = self._build(root, "--no-ai-used")
            self.assertEqual(code, 0, report["errors"])
            self.assertIn("submission/paper.pdf", report["attachment_slots"])
            self.assertIn("submission/support.zip", report["attachment_slots"])
            self.assertNotIn("paper.pdf", report["attachment_slots"])

    def test_rules_file_can_declare_ai_used(self) -> None:
        """生效规则配置驱动披露核验：覆写 ai_used=true 后缺详情文件即失败。"""
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            self._workspace(root, None)
            override = root / "region.json"
            override.write_text(json.dumps({"disclosure": {"ai_used": True}}),
                                encoding="utf-8")
            code, report = self._build(root, "--rules", str(override))
            self.assertEqual(code, 1)
            self.assertIn("AI_DETAIL_MISSING", " ".join(report["errors"]))

    def test_cli_declaration_overrides_rules_file(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            self._workspace(root, None)
            override = root / "region.json"
            override.write_text(json.dumps({"disclosure": {"ai_used": True}}),
                                encoding="utf-8")
            code, report = self._build(root, "--rules", str(override), "--no-ai-used")
            self.assertEqual(code, 0, report["errors"])
            self.assertEqual(report["ai_check"]["status"], "NOT_REQUIRED")


class SlotAssemblyChecks(unittest.TestCase):
    """独立附件槽位必须实际装配：source 入口、冲突与缺失 FAIL、symlink 不得逃逸交付根。"""

    def _workspace(self, root: Path) -> tuple[Path, Path]:
        support = root / "_support_src"
        support.mkdir(parents=True)
        (support / "README.md").write_text("复现说明\n", encoding="utf-8")
        paper = root / "paper.pdf"
        paper.write_bytes(b"%PDF-1.4\nassembly fixture\n")
        return support, paper

    def _build(self, root: Path, *extra: str) -> tuple[int, dict]:
        support, _ = self._workspace_files(root)
        proc = _run("build_deliverables.py", "--workspace", str(root),
                    "--support-src", str(support), "--no-ai-used", *extra)
        return proc.returncode, json.loads(proc.stdout)

    def _workspace_files(self, root: Path) -> tuple[Path, Path]:
        return root / "_support_src", root / "paper.pdf"

    def test_slot_cli_assembles_paper_from_source(self) -> None:
        """--slot paper=源 应实际复制进槽位目标，报告记真实来源与哈希。"""
        import hashlib
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            _, paper = self._workspace(root)
            code, report = self._build(root, "--slot", f"paper={paper}")
            self.assertEqual(code, 0, report["errors"])
            target = root / "Paper-Outputs/deliverables/submission/paper.pdf"
            self.assertEqual(target.read_bytes(), paper.read_bytes())
            info = report["attachment_slots"]["submission/paper.pdf"]
            self.assertEqual(info["assembled_from"], str(paper))
            self.assertEqual(info["sha256"], hashlib.sha256(paper.read_bytes()).hexdigest())

    def test_unknown_slot_role_fails(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            _, paper = self._workspace(root)
            code, report = self._build(root, "--slot", f"bogus={paper}")
            self.assertEqual(code, 1)
            self.assertIn("UNKNOWN_SLOT_ROLE", " ".join(report["errors"]))

    def test_slot_spec_without_role_path_fails(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            self._workspace(root)
            code, report = self._build(root, "--slot", "paper")
            self.assertEqual(code, 1)
            self.assertIn("SLOT_SPEC_INVALID", " ".join(report["errors"]))

    def test_slot_source_missing_fails(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            self._workspace(root)
            code, report = self._build(root, "--slot", f"paper={root / 'absent.pdf'}")
            self.assertEqual(code, 1)
            self.assertIn("SLOT_SOURCE_MISSING", " ".join(report["errors"]))

    def test_paper_without_any_source_fails(self) -> None:
        """缺传装配源不得静默通过：不能要求人预放交付目录。"""
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            self._workspace(root)
            code, report = self._build(root)
            self.assertEqual(code, 1)
            self.assertIn("SLOT_SOURCE_MISSING", " ".join(report["errors"]))

    def test_conflicting_paper_sources_fail(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            _, paper = self._workspace(root)
            code, report = self._build(root, "--submission-pdf", str(paper),
                                       "--slot", f"paper={paper}")
            self.assertEqual(code, 1)
            self.assertIn("SLOT_SOURCE_CONFLICT", " ".join(report["errors"]))

    def test_duplicate_slot_override_fails(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            _, paper = self._workspace(root)
            code, report = self._build(root, "--slot", f"paper={paper}",
                                       "--slot", f"paper={paper}")
            self.assertEqual(code, 1)
            self.assertIn("SLOT_SOURCE_CONFLICT", " ".join(report["errors"]))

    def test_support_rejects_external_source(self) -> None:
        """support 槽位由脚本从 staging 生成，外部成品会绕开一致性链。"""
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            _, paper = self._workspace(root)
            code, report = self._build(root, "--slot", f"paper={paper}",
                                       "--slot", f"support={root / 'x.zip'}")
            self.assertEqual(code, 1)
            self.assertIn("SLOT_SOURCE_CONFLICT", " ".join(report["errors"]))
            self.assertIn("support", " ".join(report["errors"]))

    def _rules_with_paper_source(self, root: Path, source: str) -> Path:
        override = root / "region.json"
        override.write_text(json.dumps({"attachment_slots": [
            {"slot": "paper", "path": "submission/paper.pdf", "max_bytes": 20971520,
             "kind": "pdf", "source": source},
            {"slot": "support", "path": "submission/support.zip", "max_bytes": 20971520,
             "kind": "zip"},
        ]}), encoding="utf-8")
        return override

    def test_rules_source_assembles_paper(self) -> None:
        """规则槽位 source（相对 --workspace）同样实际装配。"""
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            _, paper = self._workspace(root)
            rules = self._rules_with_paper_source(root, "paper.pdf")
            code, report = self._build(root, "--rules", str(rules))
            self.assertEqual(code, 0, report["errors"])
            target = root / "Paper-Outputs/deliverables/submission/paper.pdf"
            self.assertEqual(target.read_bytes(), paper.read_bytes())

    def test_rules_source_missing_fails(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            self._workspace(root)
            rules = self._rules_with_paper_source(root, "absent.pdf")
            code, report = self._build(root, "--rules", str(rules))
            self.assertEqual(code, 1)
            self.assertIn("SLOT_SOURCE_MISSING", " ".join(report["errors"]))

    def test_symlink_slot_target_cannot_escape_root(self) -> None:
        """submission 是指向交付根外的 symlink 时，写入前必须被 resolve 拦下。"""
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            _, paper = self._workspace(root)
            outside = root / "outside"
            outside.mkdir()
            deliverables = root / "Paper-Outputs/deliverables"
            deliverables.mkdir(parents=True)
            try:
                (deliverables / "submission").symlink_to(outside, target_is_directory=True)
            except OSError as exc:
                self.skipTest(f"无法创建符号链接：{exc}")
            code, report = self._build(root, "--slot", f"paper={paper}")
            self.assertEqual(code, 1)
            self.assertIn("SLOT_TARGET_ESCAPES_ROOT", " ".join(report["errors"]))
            self.assertEqual(list(outside.iterdir()), [], "不得向交付根外写入任何文件")


if __name__ == "__main__":
    unittest.main()
