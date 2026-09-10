"""verify_clean_reproduction.py 的端到端与清单负例测试。

夹具全部临时生成：标准库小模型（src/p1.py 写 JSON、p2.py 写 CSV）+ 空 requirements，
经真实 python 子进程跑 CLI（含建 venv、pip install 空 requirements、run_all --all）。
MCM-Result/Intermediate-Outputs/independent-fixtures/ 为 Codex 独立核验夹具，本测试只读仓库内
模板文件，不触碰该目录。
"""

import hashlib
import importlib.util
import json
import subprocess
import sys
import tempfile
import textwrap
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "skills/mcm-gold/templates"
SCRIPT = TEMPLATES / "verify_clean_reproduction.py"
RUN_ALL = TEMPLATES / "run_all.py"
CLI_TIMEOUT = 240


def load_helper(name: str):
    spec = importlib.util.spec_from_file_location(name, TEMPLATES / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


result_assertions = load_helper("result_assertions")


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


P1_TEMPLATE = textwrap.dedent(
    """
    import json
    import pathlib

    def main(seed, log_result):
        out = pathlib.Path("out")
        out.mkdir(exist_ok=True)
        (out / "results.json").write_text({json_body!r}, encoding="utf-8")
        print("p1 wrote results.json")
    """
)

P2_TEMPLATE = textwrap.dedent(
    """
    import pathlib

    def main(seed, log_result):
        out = pathlib.Path("out")
        out.mkdir(exist_ok=True)
        (out / "results.csv").write_text({csv_body!r}, encoding="utf-8")
        print("p2 value is", {stdout_value!r})
    """
)

P1_NOOP = textwrap.dedent(
    """
    def main(seed, log_result):
        print("p1 intentionally writes nothing")
    """
)


def build_support_zip(zip_path: Path, *, json_body: str, csv_body: str,
                      stdout_value: str, p1_writes: bool = True,
                      preexisting_json: str | None = None) -> None:
    """最小支撑包：run_all.py 模板原件 + src/p1.py（JSON）+ src/p2.py（CSV）+ 空 requirements。"""
    src_dir = zip_path.parent / "pkg-src"
    if src_dir.exists():
        import shutil
        shutil.rmtree(src_dir)
    (src_dir / "src").mkdir(parents=True)
    (src_dir / "run_all.py").write_text(RUN_ALL.read_text(encoding="utf-8"), encoding="utf-8")
    (src_dir / "requirements.txt").write_text("", encoding="utf-8")
    (src_dir / "src" / "__init__.py").write_text("", encoding="utf-8")
    (src_dir / "src" / "p1.py").write_text(
        P1_TEMPLATE.format(json_body=json_body) if p1_writes else P1_NOOP, encoding="utf-8"
    )
    (src_dir / "src" / "p2.py").write_text(
        P2_TEMPLATE.format(csv_body=csv_body, stdout_value=stdout_value), encoding="utf-8"
    )
    if preexisting_json is not None:
        (src_dir / "out").mkdir(exist_ok=True)
        (src_dir / "out" / "results.json").write_text(preexisting_json, encoding="utf-8")
    with zipfile.ZipFile(zip_path, "w") as archive:
        for file in sorted(src_dir.rglob("*")):
            if file.is_file():
                archive.write(file, file.relative_to(src_dir).as_posix())


GOOD_JSON = json.dumps({"q1": {"x": 1.391646}, "unit": "nm"})
GOOD_CSV = "y,y__unit\n17188,kg\n"


def write_json(path: Path, data) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        path.write_text(data, encoding="utf-8")
    else:
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def expect_manifest(*assertions: dict, expected_problems: int = 2) -> dict:
    return {"expected_problems": expected_problems, "assertions": list(assertions)}


GOOD_ASSERTIONS = [
    {"problem": 1, "path": "out/results.json", "kind": "json", "selector": "q1.x",
     "expected": 1.391646, "abs_tol": 1e-6, "unit": "nm"},
    {"problem": 2, "path": "out/results.csv", "kind": "csv", "selector": "y",
     "expected": 17188, "rel_tol": 1e-3, "unit": "kg"},
]


class CliCase(unittest.TestCase):
    """真实子进程 CLI；每个用例独立临时目录。"""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="test-clean-repro-"))
        self.addCleanup(self._cleanup)
        self.workspace = self.tmp / "workspace"
        self.workspace.mkdir()
        self.zip_path = self.tmp / "support.zip"
        build_support_zip(self.zip_path, json_body=GOOD_JSON, csv_body=GOOD_CSV,
                          stdout_value="17188")
        self.expect_path = write_json(self.tmp / "expect.json", expect_manifest(*GOOD_ASSERTIONS))

    def _cleanup(self) -> None:
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_cli(self, *extra: str, expect_problems: int = 2) -> tuple[subprocess.CompletedProcess, dict]:
        command = [
            sys.executable, str(SCRIPT),
            "--support-zip", str(self.zip_path),
            "--workspace", str(self.workspace),
            "--expect-problems", str(expect_problems),
            *extra,
        ]
        proc = subprocess.run(command, capture_output=True, text=True, timeout=CLI_TIMEOUT)
        try:
            report = json.loads(proc.stdout)
        except json.JSONDecodeError:
            self.fail(f"CLI stdout 不是 JSON（应有结构化报告，不得有 traceback）：\n"
                      f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertNotIn("Traceback", proc.stderr, proc.stderr)
        return proc, report

    def write_official(self, content: str = "official-raw-bytes") -> tuple[Path, Path]:
        root = self.tmp / "official-root"
        data = write_json(root / "A" / "attach.dat", content)
        manifest = write_json(self.tmp / "official.json", {"official_inputs": [{
            "source": "A/attach.dat",
            "destination": "data/official/attach.dat",
            "sha256": sha256(data),
        }]})
        return root, manifest


class HappyPathTests(CliCase):
    def test_full_reproduction_passes_with_logs_release_and_inputs(self) -> None:
        official_root, official_manifest = self.write_official()
        proc, report = self.run_cli(
            "--official-input-root", str(official_root),
            "--official-inputs", str(official_manifest),
            "--expect-results", str(self.expect_path),
            "--expect-value", "17188",
            "--release-id", "release-test-001",
        )
        self.assertEqual(proc.returncode, 0, json.dumps(report, ensure_ascii=False, indent=2))
        self.assertEqual(report["status"], "PASS")
        self.assertEqual(report["release_id"], "release-test-001")
        self.assertIsInstance(report["rules_sha256"], str)
        self.assertEqual(len(report["rules_sha256"]), 64)

        roles = {item["role"] for item in report["inputs"]}
        self.assertEqual(
            roles,
            {"support_zip", "official_inputs_manifest", "expect_results_manifest",
             "official_input:A/attach.dat"},
        )
        for item in report["inputs"]:
            self.assertRegex(item["sha256"], r"^[0-9a-f]{64}$")
            self.assertTrue(Path(item["path"]).is_absolute(), item)
            self.assertTrue(Path(item["path"]).is_file(), item)
        # 原始官方文件以独立 role、绝对路径、已核验哈希入 inputs（不是沙盒临时副本）
        official_entry = next(
            i for i in report["inputs"] if i["role"].startswith("official_input:"))
        self.assertEqual(official_entry["path"],
                         str((official_root / "A" / "attach.dat").resolve()))
        self.assertTrue(report["results_verified"])

        staged = report["steps"]["official_inputs"]
        self.assertEqual(staged[0]["status"], "OK")
        self.assertEqual(staged[0]["destination"], "data/official/attach.dat")

        consistency = report["result_consistency"]
        self.assertTrue(consistency["consistent"])
        self.assertEqual(consistency["assertions_total"], 2)
        self.assertEqual(consistency["assertions_failed"], 0)
        by_kind = {d["kind"]: d for d in consistency["details"]}
        self.assertEqual(by_kind["json"]["status"], "PASS")
        self.assertEqual(by_kind["json"]["actual_unit"], "nm")
        self.assertEqual(by_kind["csv"]["actual"], "17188")

        # 完整日志落 workspace/Intermediate-Outputs 且保留（环境清理不删证据）
        logs_dir = Path(report["logs_dir"])
        self.assertIn("Intermediate-Outputs", str(logs_dir))
        self.assertRegex(logs_dir.name,
                         r"^clean-reproduction-\d{8}T\d{6}-[0-9a-f]{8}$",
                         "日志目录须带唯一后缀，并发/同秒不碰撞")
        self.assertTrue(logs_dir.is_dir())
        self.assertTrue((self.workspace / "Intermediate-Outputs" / "tmp").is_dir(),
                        "临时沙盒必须落 workspace/Intermediate-Outputs/tmp，不用系统 tmp")
        stdout_log = (logs_dir / "logs" / "run_all.stdout.log").read_text(encoding="utf-8")
        self.assertIn("[DONE] 运行 2 问", stdout_log)
        self.assertIn("p1 wrote results.json", stdout_log)  # 不是只留尾部 1500 字
        self.assertTrue((logs_dir / "logs" / "run_all.stderr.log").exists())
        self.assertTrue((logs_dir / "logs" / "pip_install.stdout.log").exists())
        self.assertEqual(report["steps"]["run_all"]["command"][-4:],
                         ["--state-dir", "intermediate", "--expect-problems", "2"])
        details_file = json.loads(
            (logs_dir / "assertion-details.json").read_text(encoding="utf-8"))
        self.assertEqual(len(details_file), 2)
        self.assertEqual(Path(report["report_path"]).name, "report.json")

    def test_structure_only_needs_no_assertion_manifest(self) -> None:
        proc, report = self.run_cli("--structure-only")
        self.assertEqual(proc.returncode, 0, json.dumps(report, ensure_ascii=False))
        self.assertEqual(report["result_consistency"]["mode"], "none")
        self.assertIn("structure_check", report["steps"])


class StructuredAssertionTests(CliCase):
    def test_stdout_correct_but_csv_wrong_fails(self) -> None:
        # F03 核心负例：stdout 打出论文数字，结果文件故意写错；字符串检查必须救不了它
        build_support_zip(self.zip_path, json_body=GOOD_JSON,
                          csv_body="y,y__unit\n99999,kg\n", stdout_value="17188")
        proc, report = self.run_cli(
            "--expect-results", str(self.expect_path), "--expect-value", "17188")
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(report["steps"]["expect_value_stdout"]["missing"], [],
                         "旧诊断确实找到了 stdout 数字——证明失败来自结构化断言")
        self.assertFalse(report["result_consistency"]["consistent"])
        self.assertFalse(report["results_verified"])
        self.assertTrue(any(e.startswith("VALUE_MISMATCH") for e in report["errors"]),
                        report["errors"])

    def test_unit_mismatch_fails(self) -> None:
        manifest = expect_manifest(
            {**GOOD_ASSERTIONS[0], "unit": "eV"}, GOOD_ASSERTIONS[1])
        write_json(self.expect_path, manifest)
        proc, report = self.run_cli("--expect-results", str(self.expect_path))
        self.assertEqual(proc.returncode, 1)
        self.assertTrue(any(e.startswith("UNIT_MISMATCH") for e in report["errors"]),
                        report["errors"])

    def test_nan_actual_value_fails_structured(self) -> None:
        build_support_zip(self.zip_path,
                          json_body='{"q1": {"x": Infinity}, "unit": "nm"}',
                          csv_body=GOOD_CSV, stdout_value="17188")
        proc, report = self.run_cli("--expect-results", str(self.expect_path))
        self.assertEqual(proc.returncode, 1)
        self.assertTrue(any(e.startswith("NON_FINITE_VALUE") for e in report["errors"]),
                        report["errors"])

    def test_full_run_without_expect_results_is_rejected(self) -> None:
        proc, report = self.run_cli("--expect-value", "17188")
        self.assertEqual(proc.returncode, 1)
        self.assertTrue(any(e.startswith("NO_STRUCTURED_ASSERTIONS") for e in report["errors"]))
        self.assertNotIn("venv", report["steps"], "无结构断言时不得进入实际复现")

    def test_missing_problem_assertion_rejected_before_run(self) -> None:
        write_json(self.expect_path, expect_manifest(GOOD_ASSERTIONS[0]))  # 只覆盖 Q1
        proc, report = self.run_cli("--expect-results", str(self.expect_path))
        self.assertEqual(proc.returncode, 1)
        self.assertTrue(any(e.startswith("MISSING_NUMERIC_ASSERTION") for e in report["errors"]))
        self.assertNotIn("venv", report["steps"])

    def test_unit_only_assertion_does_not_count_as_coverage(self) -> None:
        # 复核意见：只核单位不核数值不能算结果一致；unit-only 仅作附加
        unit_only_q2 = {"problem": 2, "path": "out/results.csv", "kind": "csv",
                        "selector": "y", "unit": "kg"}
        write_json(self.expect_path, expect_manifest(GOOD_ASSERTIONS[0], unit_only_q2))
        proc, report = self.run_cli("--expect-results", str(self.expect_path))
        self.assertEqual(proc.returncode, 1)
        self.assertTrue(any(e.startswith("MISSING_NUMERIC_ASSERTION") for e in report["errors"]),
                        report["errors"])
        self.assertNotIn("venv", report["steps"], "缺数值覆盖必须在运行前拒绝")

    def test_empty_manifest_rejected(self) -> None:
        write_json(self.expect_path, {"expected_problems": 2, "assertions": []})
        proc, report = self.run_cli("--expect-results", str(self.expect_path))
        self.assertEqual(proc.returncode, 1)
        self.assertTrue(any(e.startswith("EMPTY_MANIFEST") for e in report["errors"]))

    def test_nan_expected_and_negative_tolerance_rejected(self) -> None:
        bad_tol = expect_manifest(
            {**GOOD_ASSERTIONS[0], "abs_tol": -0.1}, GOOD_ASSERTIONS[1])
        write_json(self.expect_path, bad_tol)
        proc, report = self.run_cli("--expect-results", str(self.expect_path))
        self.assertEqual(proc.returncode, 1)
        self.assertTrue(any(e.startswith("NEGATIVE_TOLERANCE") for e in report["errors"]))

        nan_expected = expect_manifest(
            {**GOOD_ASSERTIONS[0], "expected": float("nan")}, GOOD_ASSERTIONS[1])
        write_json(self.expect_path, json.dumps(nan_expected))  # json.dumps 产出 NaN 字面量
        proc, report = self.run_cli("--expect-results", str(self.expect_path))
        self.assertEqual(proc.returncode, 1)
        self.assertTrue(any(e.startswith("NON_FINITE_EXPECTED") for e in report["errors"]))

    def test_manifest_problems_mismatch_with_cli_rejected(self) -> None:
        write_json(self.expect_path, expect_manifest(*GOOD_ASSERTIONS, expected_problems=3))
        proc, report = self.run_cli("--expect-results", str(self.expect_path))
        self.assertEqual(proc.returncode, 1)
        self.assertTrue(any("expected_problems=3" in e for e in report["errors"]))

    def test_assertion_path_outside_sandbox_rejected(self) -> None:
        write_json(self.expect_path, expect_manifest(
            {**GOOD_ASSERTIONS[0], "path": "../results.json"}, GOOD_ASSERTIONS[1]))
        proc, report = self.run_cli("--expect-results", str(self.expect_path))
        self.assertEqual(proc.returncode, 1)
        self.assertTrue(any(e.startswith("PATH_OUTSIDE_SANDBOX") for e in report["errors"]))

        write_json(self.expect_path, expect_manifest(
            {**GOOD_ASSERTIONS[0], "path": "src/p1.py"}, GOOD_ASSERTIONS[1]))
        proc, report = self.run_cli("--expect-results", str(self.expect_path))
        self.assertEqual(proc.returncode, 1)
        self.assertTrue(any(e.startswith("PATH_PROTECTED") for e in report["errors"]))


class PreexistingOutputTests(CliCase):
    def test_stale_preexisting_result_quarantined_and_regenerated(self) -> None:
        # 赛题结果表/中间结果可合规随包交付：隔离保留作交付参考（info），重生成并核对
        build_support_zip(self.zip_path, json_body=GOOD_JSON, csv_body=GOOD_CSV,
                          stdout_value="17188",
                          preexisting_json=json.dumps({"q1": {"x": 0.0}, "unit": "nm"}))
        proc, report = self.run_cli("--expect-results", str(self.expect_path))
        self.assertEqual(proc.returncode, 0, json.dumps(report, ensure_ascii=False))
        quarantine = report["steps"]["preexisting_outputs_quarantined"]
        self.assertEqual(quarantine["paths"], ["out/results.json"])
        self.assertIn("交付参考", quarantine["note"])
        self.assertNotIn("冒充", " ".join(report["warnings"]),
                         "合规预置材料只记 info，不得当缺陷进 warnings")
        self.assertTrue(report["results_verified"])

    def test_preexisting_result_cannot_substitute_regeneration(self) -> None:
        # p1 不写文件：预置旧结果被隔离后没有新生成，必须 RESULT_MISSING 而不是拿旧的 PASS
        build_support_zip(self.zip_path, json_body=GOOD_JSON, csv_body=GOOD_CSV,
                          stdout_value="17188", p1_writes=False,
                          preexisting_json=GOOD_JSON)
        proc, report = self.run_cli("--expect-results", str(self.expect_path))
        self.assertEqual(proc.returncode, 1)
        self.assertTrue(any(e.startswith("RESULT_MISSING") for e in report["errors"]),
                        report["errors"])
        self.assertFalse(report["result_consistency"]["consistent"])


class OfficialInputTests(CliCase):
    def test_missing_official_file_reported_separately(self) -> None:
        root = self.tmp / "official-root"
        root.mkdir()
        manifest = write_json(self.tmp / "official.json", {"official_inputs": [{
            "source": "A/absent.dat", "destination": "data/a.dat", "sha256": "0" * 64}]})
        proc, report = self.run_cli(
            "--official-input-root", str(root), "--official-inputs", str(manifest),
            "--expect-results", str(self.expect_path))
        self.assertEqual(proc.returncode, 1)
        self.assertTrue(any(e.startswith("OFFICIAL_INPUT_MISSING") for e in report["errors"]))
        self.assertNotIn("run_all", report["steps"], "缺官方附件必须先于求解失败")

    def test_wrong_hash_rejected_before_solving(self) -> None:
        root, manifest = self.write_official()
        data = json.loads(manifest.read_text(encoding="utf-8"))
        data["official_inputs"][0]["sha256"] = "1" * 64
        manifest.write_text(json.dumps(data), encoding="utf-8")
        proc, report = self.run_cli(
            "--official-input-root", str(root), "--official-inputs", str(manifest),
            "--expect-results", str(self.expect_path))
        self.assertEqual(proc.returncode, 1)
        self.assertTrue(any(e.startswith("OFFICIAL_INPUT_HASH_MISMATCH") for e in report["errors"]))
        self.assertNotIn("run_all", report["steps"])

    def test_destination_escape_and_overwrite_and_duplicates_rejected(self) -> None:
        root, manifest = self.write_official()
        base = json.loads(manifest.read_text(encoding="utf-8"))["official_inputs"][0]

        cases = [
            ({**base, "destination": "../escape.dat"}, "PATH_OUTSIDE_ROOT"),
            ({**base, "destination": "/abs/escape.dat"}, "PATH_OUTSIDE_ROOT"),
            ({**base, "destination": "run_all.py"}, "OFFICIAL_INPUT_OVERWRITES_PACKAGE"),
            ({**base, "source": "../outside.dat"}, "PATH_OUTSIDE_ROOT"),
        ]
        for entry, prefix in cases:
            write_json(manifest, {"official_inputs": [entry]})
            proc, report = self.run_cli(
                "--official-input-root", str(root), "--official-inputs", str(manifest),
                "--expect-results", str(self.expect_path))
            self.assertEqual(proc.returncode, 1, entry)
            self.assertTrue(any(e.startswith(prefix) for e in report["errors"]),
                            f"{prefix}: {report['errors']}")

        write_json(manifest, {"official_inputs": [base, {**base, "source": "A/other.dat"}]})
        proc, report = self.run_cli(
            "--official-input-root", str(root), "--official-inputs", str(manifest),
            "--expect-results", str(self.expect_path))
        self.assertEqual(proc.returncode, 1)
        self.assertTrue(any(e.startswith("OFFICIAL_INPUT_DUPLICATE") for e in report["errors"]))

    def test_official_args_must_come_in_pairs(self) -> None:
        root, _ = self.write_official()
        proc, report = self.run_cli("--official-input-root", str(root),
                                    "--expect-results", str(self.expect_path))
        self.assertEqual(proc.returncode, 1)
        self.assertTrue(any(e.startswith("OFFICIAL_ARGS_INCOMPLETE") for e in report["errors"]))


class ManifestUnitTests(unittest.TestCase):
    """清单/求值辅助函数的确定性负例（不替代上面的真实 CLI 端到端）。"""

    def test_tolerance_behavior(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = Path(tmp)
            (sandbox / "out").mkdir()
            (sandbox / "out" / "r.json").write_text(
                json.dumps({"v": 1.05, "unit": "nm"}), encoding="utf-8")
            base = {"problem": 1, "path": "out/r.json", "kind": "json", "selector": "v",
                    "expected": 1.0, "unit": "nm"}
            tight = result_assertions.evaluate_one({**base, "abs_tol": 0.01}, sandbox)
            self.assertEqual(tight["status"], "FAIL")
            self.assertTrue(tight["error"].startswith("VALUE_MISMATCH"))
            loose = result_assertions.evaluate_one({**base, "rel_tol": 0.1}, sandbox)
            self.assertEqual(loose["status"], "PASS", loose)
            exact = result_assertions.evaluate_one(
                {**base, "expected": 1.05}, sandbox)
            self.assertEqual(exact["status"], "PASS", exact)

    def test_xlsx_selector_schema(self) -> None:
        with self.assertRaises(result_assertions.AssertionFailure) as ctx:
            result_assertions.validate_manifest({"expected_problems": 1, "assertions": [{
                "problem": 1, "path": "out/r.xlsx", "kind": "xlsx", "selector": "B3",
                "expected": 1.0}]})
        self.assertIn("Sheet!Cell", str(ctx.exception))
        with self.assertRaises(result_assertions.AssertionFailure):
            result_assertions.validate_manifest({"expected_problems": 1, "assertions": [{
                "problem": 1, "path": "out/r.xlsx", "kind": "xlsx", "selector": "S!B3",
                "expected": 1.0, "unit": "nm"}]})  # xlsx 断单位必须显式 unit_selector

    def test_unknown_keys_and_unit_selector_without_unit(self) -> None:
        with self.assertRaises(result_assertions.AssertionFailure):
            result_assertions.validate_manifest({"expected_problems": 1, "assertions": [{
                "problem": 1, "path": "o.json", "kind": "json", "selector": "v",
                "expected": 1.0, "bogus": 1}]})
        with self.assertRaises(result_assertions.AssertionFailure):
            result_assertions.validate_manifest({"expected_problems": 1, "assertions": [{
                "problem": 1, "path": "o.json", "kind": "json", "selector": "v",
                "expected": 1.0, "unit_selector": "meta.unit"}]})

    def test_xlsx_missing_optional_tool_is_structured(self) -> None:
        if importlib.util.find_spec("openpyxl") is not None:
            self.skipTest("本机装有 openpyxl，无法模拟缺工具")
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "out.xlsx"
            target.write_bytes(b"not-a-real-xlsx")
            detail = result_assertions.evaluate_one(
                {"problem": 1, "path": "out.xlsx", "kind": "xlsx", "selector": "S!A1",
                 "expected": 1.0, "unit": None, "unit_selector": None,
                 "abs_tol": None, "rel_tol": None}, Path(tmp))
            self.assertTrue(detail["error"].startswith("MISSING_OPTIONAL_TOOL"), detail)

    def test_csv_multirow_requires_explicit_row_or_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = Path(tmp)
            (sandbox / "out").mkdir()
            (sandbox / "out" / "r.csv").write_text(
                "id,v,v__unit\nQ1,1.0,nm\nQ2,2.0,nm\n", encoding="utf-8")
            base = {"problem": 1, "path": "out/r.csv", "kind": "csv", "selector": "v",
                    "expected": 2.0, "unit": "nm"}
            ambiguous = result_assertions.evaluate_one(dict(base), sandbox)
            self.assertTrue(ambiguous["error"].startswith("AMBIGUOUS_CSV_ROW"), ambiguous)
            by_row = result_assertions.evaluate_one({**base, "row": 1}, sandbox)
            self.assertEqual(by_row["status"], "PASS", by_row)
            by_key = result_assertions.evaluate_one(
                {**base, "where": {"column": "id", "equals": "Q2"}}, sandbox)
            self.assertEqual(by_key["status"], "PASS", by_key)
            self.assertEqual(by_key["actual"], "2.0")
            missing = result_assertions.evaluate_one(
                {**base, "where": {"column": "id", "equals": "Q3"}}, sandbox)
            self.assertTrue(missing["error"].startswith("ROW_NOT_FOUND"), missing)
            out_of_range = result_assertions.evaluate_one({**base, "row": 5}, sandbox)
            self.assertTrue(out_of_range["error"].startswith("ROW_OUT_OF_RANGE"), out_of_range)

    def test_csv_row_and_where_schema(self) -> None:
        with self.assertRaises(result_assertions.AssertionFailure):
            result_assertions.validate_manifest({"expected_problems": 1, "assertions": [{
                "problem": 1, "path": "o.json", "kind": "json", "selector": "v",
                "expected": 1.0, "row": 0}]})  # row 仅 csv
        with self.assertRaises(result_assertions.AssertionFailure):
            result_assertions.validate_manifest({"expected_problems": 1, "assertions": [{
                "problem": 1, "path": "o.csv", "kind": "csv", "selector": "v",
                "expected": 1.0, "row": 0, "where": {"column": "id", "equals": "x"}}]})  # 互斥

    def test_symlink_escape_rejected_by_resolved_containment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            outside = base / "outside"
            outside.mkdir()
            (outside / "r.json").write_text('{"v": 1.0}', encoding="utf-8")
            sandbox = base / "sandbox"
            sandbox.mkdir()
            (sandbox / "out").symlink_to(outside)  # 沙盒内名字解析到沙盒外
            detail = result_assertions.evaluate_one(
                {"problem": 1, "path": "out/r.json", "kind": "json", "selector": "v",
                 "expected": 1.0}, sandbox)
            self.assertEqual(detail["status"], "FAIL")
            self.assertTrue(detail["error"].startswith("PATH_OUTSIDE_SANDBOX"), detail)

    def test_official_staging_rejects_symlink_escape(self) -> None:
        verify = load_helper("verify_clean_reproduction")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            secret = write_json(base / "secret.dat", "not-official")
            root = base / "official-root"
            root.mkdir()
            (root / "link.dat").symlink_to(secret)
            sandbox = base / "sandbox"
            sandbox.mkdir()
            entries = [{"source": "link.dat", "destination": "data/x.dat",
                        "sha256": sha256(secret)}]
            with self.assertRaises(verify.InputError) as ctx:
                verify.stage_official_inputs(entries, root, sandbox)
            self.assertTrue(str(ctx.exception).startswith("OFFICIAL_INPUT_OUTSIDE_ROOT"))


class AssertionEngineCliTests(unittest.TestCase):
    """result_assertions.py 独立 CLI：--help 必须有输出，校验通过/失败退出码正确。"""

    def test_help_and_validate(self) -> None:
        engine = TEMPLATES / "result_assertions.py"
        help_proc = subprocess.run([sys.executable, str(engine), "--help"],
                                   capture_output=True, text=True, timeout=30)
        self.assertEqual(help_proc.returncode, 0)
        self.assertIn("expected_problems", help_proc.stdout)

        with tempfile.TemporaryDirectory() as tmp:
            good = write_json(Path(tmp) / "expect.json", expect_manifest(
                {"problem": 1, "path": "out/r.json", "kind": "json", "selector": "v",
                 "expected": 1.0}, expected_problems=1))
            ok_proc = subprocess.run([sys.executable, str(engine), str(good)],
                                     capture_output=True, text=True, timeout=30)
            self.assertEqual(ok_proc.returncode, 0, ok_proc.stderr)
            self.assertEqual(json.loads(ok_proc.stdout)["status"], "OK")

            bad = write_json(Path(tmp) / "bad.json", {"expected_problems": 1, "assertions": []})
            bad_proc = subprocess.run([sys.executable, str(engine), str(bad)],
                                      capture_output=True, text=True, timeout=30)
            self.assertEqual(bad_proc.returncode, 1)
            self.assertIn("EMPTY_MANIFEST", bad_proc.stderr)
            self.assertNotIn("Traceback", bad_proc.stderr)


if __name__ == "__main__":
    unittest.main()
