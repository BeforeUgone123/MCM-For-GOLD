"""verify_iteration.py 的行为测试（F05 探针 / F06 逐问基线 / F07 返工失效传播）。

核心负例都来自实测失效模式：上游替代后旧文件还在、哈希仍对，只核哈希的检查
全绿；互相替代把全部节点消隐成历史后空图假性通过；只有 commands/outcome 文字
的「探针」退回纸面矩阵；拿 Q1 指标当 Q3 对照；SUSPECT 运行充当全问保底。
"""

import hashlib
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "skills" / "mcm-gold" / "templates" / "verify_iteration.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("verify_iteration", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


VI = _load_module()


def _write(path: Path, content: str) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


class Fixture:
    """最小健康工作区：三问基线 + 无关旁支 + 探针日志，全部真实文件。"""

    def __init__(self, root: Path):
        self.ws = root
        self.att1 = _write(root / "Competition-Materials/attachment1.xlsx", "attachment v1\n")
        self.att1v2 = _write(root / "Competition-Materials/attachment1-errata.xlsx",
                             "attachment v2 errata\n")
        self.att_b = _write(root / "Competition-Materials/attachmentB.xlsx", "branch data\n")
        self.outputs = {
            q: _write(root / f"Data-Figures/{q.lower()}_baseline.csv", f"{q} baseline output\n")
            for q in ("Q1", "Q2", "Q3")
        }
        self.evidence = _write(root / "Review-Results/REVIEW_PASS_ITEMS.csv",
                               "item,file,observed,expected\n")
        self.probe_log = _write(root / "Intermediate-Outputs/logs/probe_a.log",
                                "probe run output\n")

    def graph(self, replacement: bool = False, rework: bool = False) -> dict:
        nodes = [
            {"id": "input-att1-v1", "kind": "input",
             "path": "Competition-Materials/attachment1.xlsx", "sha256": self.att1},
            {"id": "input-extra", "kind": "input",
             "path": "Competition-Materials/attachmentB.xlsx", "sha256": self.att_b},
            {"id": "R-101", "kind": "R", "question": "Q1", "role": "baseline",
             "status": "checked", "depends_on": ["input-att1-v1"]},
            {"id": "R-140", "kind": "R", "question": "Q2", "role": "baseline",
             "status": "checked", "depends_on": ["R-101"]},
            {"id": "R-160", "kind": "R", "question": "Q3", "role": "baseline",
             "status": "checked", "depends_on": ["R-140"]},
            {"id": "R-200", "kind": "R", "question": "Q2", "status": "checked",
             "depends_on": ["input-extra"]},
            {"id": "C-02", "kind": "C", "depends_on": ["R-140"]},
            {"id": "C-20", "kind": "C", "depends_on": ["R-200"]},
            {"id": "T5-REVIEW", "kind": "review", "depends_on": ["C-02"]},
            {"id": "BRANCH-REVIEW", "kind": "review", "depends_on": ["C-20"]},
            {"id": "H-004", "kind": "signoff", "depends_on": ["T5-REVIEW"]},
            {"id": "H-002", "kind": "signoff", "depends_on": ["BRANCH-REVIEW"]},
        ]
        if replacement:
            nodes += [
                {"id": "input-att1-v2", "kind": "input",
                 "path": "Competition-Materials/attachment1-errata.xlsx",
                 "sha256": self.att1v2},
                {"id": "R-217", "kind": "R", "question": "Q1", "status": "computed",
                 "supersedes": "R-101", "depends_on": ["input-att1-v2"]},
            ]
        if rework:
            nodes += [
                {"id": "R-240", "kind": "R", "question": "Q2", "status": "checked",
                 "supersedes": "R-140", "depends_on": ["R-217"]},
                {"id": "R-260", "kind": "R", "question": "Q3", "status": "checked",
                 "supersedes": "R-160", "depends_on": ["R-240"]},
                {"id": "C-12", "kind": "C", "supersedes": "C-02",
                 "depends_on": ["R-260"]},
                {"id": "T5-REVIEW-2", "kind": "review", "supersedes": "T5-REVIEW",
                 "depends_on": ["C-12"]},
            ]
        return {"version": 1, "questions": ["Q1", "Q2", "Q3"], "nodes": nodes}

    def baseline(self, **question_overrides) -> dict:
        entries = {}
        for q, rid in (("Q1", "R-101"), ("Q2", "R-140"), ("Q3", "R-160")):
            entries[q] = {
                "baseline_result_id": rid,
                "naive_method": f"{q} 朴素方法",
                "output_interface": f"Data-Figures/{q.lower()}_baseline.csv（列：t,x）",
                "output_path": f"Data-Figures/{q.lower()}_baseline.csv",
                "output_sha256": self.outputs[q],
                "minimal_validation": "守恒残差<1e-6",
                "validation_evidence": "Review-Results/REVIEW_PASS_ITEMS.csv",
                "run_budget_minutes": 10,
            }
        for q, patch in question_overrides.items():
            if patch is None:
                entries.pop(q, None)
            else:
                entries[q].update(patch)
        return {"version": 1, "questions": entries}

    def probe_record(self, **overrides) -> dict:
        record = {
            "probe_id": "PRB-01", "problem": "A",
            "started_at": "2026-09-10T20:00:00+08:00",
            "finished_at": "2026-09-10T20:38:00+08:00",
            "time_box_minutes": 45, "elapsed_minutes": 38,
            "attachments_read": ["Competition-Materials/attachment1.xlsx"],
            "core_computation": "解析附件并跑最小核心运算",
            "hardest_question_output": "Q3 单点可行解 0.87",
            "commands": ["python3 probe_a.py"],
            "log_path": "Intermediate-Outputs/logs/probe_a.log",
            "log_sha256": self.probe_log,
            "outcome": "PASS",
            "feasibility_verdict": "verified",
            "decided_effect": "supports_recommendation",
        }
        record.update(overrides)
        return record

    def materialize(self, graph=None, baseline=None, probes=()) -> None:
        if graph is not None:
            _write(self.ws / "Intermediate-Outputs/ITERATION_GRAPH.json",
                   json.dumps(graph, ensure_ascii=False, indent=2))
        if baseline is not None:
            _write(self.ws / "Intermediate-Outputs/PER_QUESTION_BASELINE.json",
                   json.dumps(baseline, ensure_ascii=False, indent=2))
        if probes:
            _write(self.ws / "Review-Results/T1_RISK_PROBE.jsonl",
                   "".join(json.dumps(p, ensure_ascii=False) + "\n" for p in probes))

    def cli(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(SCRIPT), *args],
                              capture_output=True, text=True)


def stale_ids(result: dict) -> set[str]:
    return {item["id"] for item in result["stale"]}


class StalePropagation(unittest.TestCase):
    """F07：替代沿 Q1→Q2→Q3 链传播；旧文件保留、哈希仍对也必须检出。"""

    def test_q1_replacement_propagates_to_q2_q3_and_review(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            fix = Fixture(Path(raw))
            result = VI.compute_stale(fix.graph(replacement=True))
            self.assertEqual(result["errors"], [])
            self.assertEqual(stale_ids(result),
                             {"R-140", "R-160", "C-02", "T5-REVIEW", "H-004"})
            self.assertIn("R-101", result["superseded"])

    def test_stale_detected_even_when_old_files_hash_ok(self) -> None:
        """旧附件保留且所有 input 哈希仍正确：证据映射式检查全绿，这里必须非零。"""
        with tempfile.TemporaryDirectory() as raw:
            fix = Fixture(Path(raw))
            fix.materialize(graph=fix.graph(replacement=True))
            out = Path(raw) / "Review-Results/stale.json"
            proc = fix.cli("stale", "--workspace", raw, "--out", str(out))
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("ITERATION_STALE", proc.stdout)
            self.assertNotIn("GRAPH_INPUT", proc.stdout)  # 检出靠替代关系，不靠哈希
            self.assertEqual(proc.stderr, "")
            report = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(report["status"], "FAIL_CONTRACT")

    def test_unrelated_branch_and_scoped_signoff_survive(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            fix = Fixture(Path(raw))
            result = VI.compute_stale(fix.graph(replacement=True))
            for nid in ("R-200", "C-20", "BRANCH-REVIEW", "H-002", "R-217"):
                self.assertIn(nid, result["current"])
            self.assertNotIn("H-002", stale_ids(result))  # 签署按范围，不一概重签

    def test_rework_binds_new_version_and_history_stays_quiet(self) -> None:
        """返工后旧节点成为历史、不再反复阻塞；只剩覆盖范围确实受影响的签署。"""
        with tempfile.TemporaryDirectory() as raw:
            fix = Fixture(Path(raw))
            result = VI.compute_stale(fix.graph(replacement=True, rework=True))
            self.assertEqual(result["errors"], [])
            self.assertEqual(stale_ids(result), {"H-004"})
            for nid in ("R-240", "R-260", "C-12", "T5-REVIEW-2"):
                self.assertIn(nid, result["current"])

    def test_supersede_self_loop_rejected(self) -> None:
        graph = {"nodes": [{"id": "R-1", "kind": "R", "supersedes": "R-1"}]}
        self.assertTrue(any("GRAPH_SUPERSEDE_SELF" in e
                            for e in VI.compute_stale(graph)["errors"]))

    def test_mutual_supersession_cannot_vacuously_pass(self) -> None:
        """A 替代 B、B 替代 A：朴素实现会把两者都消隐成历史，空图假性 PASS。"""
        graph = {"nodes": [{"id": "R-1", "kind": "R", "supersedes": "R-2"},
                           {"id": "R-2", "kind": "R", "supersedes": "R-1"}]}
        errors = VI.compute_stale(graph)["errors"]
        self.assertTrue(any("GRAPH_SUPERSEDE_CYCLE" in e for e in errors), errors)

    def test_depends_on_cycle_rejected(self) -> None:
        graph = {"nodes": [{"id": "R-1", "kind": "R", "depends_on": ["R-2"]},
                           {"id": "R-2", "kind": "R", "depends_on": ["R-1"]}]}
        errors = VI.compute_stale(graph)["errors"]
        self.assertTrue(any("GRAPH_DEP_CYCLE" in e for e in errors), errors)


class BaselineChecks(unittest.TestCase):
    """F06：每问自己的基线；漏问、跨问对照、SUSPECT 保底都必须失败。"""

    def _run(self, fix: Fixture, baseline: dict, graph=None,
             questions=("Q1", "Q2", "Q3")) -> dict:
        fix.materialize(baseline=baseline)  # check_baselines 从磁盘读台账，先落盘
        return VI.check_baselines(fix.ws, list(questions),
                                  graph if graph is not None else fix.graph())

    def test_missing_question_fails(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            fix = Fixture(Path(raw))
            result = self._run(fix, fix.baseline(Q3=None))
            self.assertTrue(any("BASELINE_QUESTION_MISSING Q3" in e
                                for e in result["errors"]), result["errors"])

    def test_cross_question_comparison_fails(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            fix = Fixture(Path(raw))
            graph = fix.graph()
            graph["nodes"].append({"id": "R-300", "kind": "R", "question": "Q3",
                                   "status": "computed", "compares_to": "R-101"})
            result = self._run(fix, fix.baseline(), graph)
            self.assertTrue(any("BASELINE_COMPARISON_FOREIGN R-300" in e
                                for e in result["errors"]), result["errors"])
            graph["nodes"][-1]["compares_to"] = "R-160"  # 本问基线则通过
            self.assertEqual(self._run(fix, fix.baseline(), graph)["errors"], [])

    def test_result_id_must_exist_belong_and_be_usable(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            fix = Fixture(Path(raw))
            cases = {
                "unknown": (fix.baseline(Q1={"baseline_result_id": "R-999"}),
                            fix.graph(), "BASELINE_RESULT_ID_UNKNOWN"),
                "wrong_question": (fix.baseline(Q2={"baseline_result_id": "R-101"}),
                                   fix.graph(), "BASELINE_RESULT_WRONG_QUESTION"),
                "superseded": (fix.baseline(),
                               fix.graph(replacement=True),
                               "BASELINE_RESULT_SUPERSEDED"),
            }
            suspect_graph = fix.graph()
            suspect_graph["nodes"][3]["status"] = "SUSPECT"  # R-140
            cases["suspect"] = (fix.baseline(), suspect_graph,
                                "BASELINE_RESULT_STATUS_UNFIT")
            computed_graph = fix.graph()
            computed_graph["nodes"][3]["status"] = "computed"  # 未独立核验，同样不可用
            cases["computed_unverified"] = (fix.baseline(), computed_graph,
                                            "BASELINE_RESULT_STATUS_UNFIT")
            for name, (baseline, graph, tag) in cases.items():
                with self.subTest(case=name):
                    result = self._run(fix, baseline, graph)
                    self.assertTrue(any(tag in e for e in result["errors"]),
                                    f"{name}: {result['errors']}")

    def test_suspect_baseline_blocks_readiness_via_cli(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            fix = Fixture(Path(raw))
            graph = fix.graph()
            graph["nodes"][3]["status"] = "SUSPECT"
            fix.materialize(graph=graph, baseline=fix.baseline())
            proc = fix.cli("baseline", "--workspace", raw, "--questions", "Q1,Q2,Q3")
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("SUSPECT", proc.stdout)

    def test_invalid_budget_values_fail_without_traceback(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            fix = Fixture(Path(raw))
            for bad in (float("nan"), "fast", -5, True):
                with self.subTest(budget=repr(bad)):
                    result = self._run(fix, fix.baseline(
                        Q2={"run_budget_minutes": bad}))
                    self.assertTrue(any("BASELINE_BUDGET_INVALID" in e
                                        for e in result["errors"]), result["errors"])

    def test_validation_evidence_must_exist(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            fix = Fixture(Path(raw))
            result = self._run(fix, fix.baseline(
                Q1={"validation_evidence": "Review-Results/NOPE.csv"}))
            self.assertTrue(any("BASELINE_EVIDENCE_MISSING" in e
                                for e in result["errors"]), result["errors"])


class ProbeChecks(unittest.TestCase):
    """F05：探针必须有真实日志与附件；漏探针、verified 无支撑、失败无下文都失败。"""

    def _run(self, fix: Fixture, records, require=("A",)) -> dict:
        fix.materialize(probes=records)
        return VI.check_probes(fix.ws, list(require))

    def test_missing_probe_problem_fails(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            fix = Fixture(Path(raw))
            result = self._run(fix, [fix.probe_record()], require=("A", "B"))
            self.assertTrue(any("PROBE_MISSING_PROBLEM B" in e
                                for e in result["errors"]), result["errors"])

    def test_text_only_probe_rejected(self) -> None:
        """只有 commands/outcome 文字、没有日志文件与哈希的记录退回纸面矩阵。"""
        with tempfile.TemporaryDirectory() as raw:
            fix = Fixture(Path(raw))
            record = fix.probe_record()
            del record["log_path"], record["log_sha256"]
            result = self._run(fix, [record])
            missing = [e for e in result["errors"] if "PROBE_FIELD_MISSING" in e]
            self.assertTrue(any("log_path" in e for e in missing), result["errors"])
            self.assertTrue(any("log_sha256" in e for e in missing), result["errors"])

    def test_log_hash_mismatch_fails(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            fix = Fixture(Path(raw))
            result = self._run(fix, [fix.probe_record(log_sha256="0" * 64)])
            self.assertTrue(any("PROBE_LOG_HASH_STALE" in e
                                for e in result["errors"]), result["errors"])

    def test_attachment_path_must_exist(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            fix = Fixture(Path(raw))
            result = self._run(fix, [fix.probe_record(
                attachments_read=["Competition-Materials/NOPE.xlsx"])])
            self.assertTrue(any("PROBE_ATTACHMENT_MISSING" in e
                                for e in result["errors"]), result["errors"])

    def test_no_attachment_theory_problem(self) -> None:
        """无附件纯理论题：显式 no_attachment_reason 放行（日志仍必须），
        既无附件也无理由则拦。"""
        with tempfile.TemporaryDirectory() as raw:
            fix = Fixture(Path(raw))
            justified = fix.probe_record(attachments_read=[],
                                         no_attachment_reason="纯理论题，无官方附件")
            self.assertEqual(self._run(fix, [justified])["errors"], [])

            no_key = fix.probe_record(no_attachment_reason="纯理论题，无官方附件")
            del no_key["attachments_read"]
            self.assertEqual(self._run(fix, [no_key])["errors"], [])

            unjustified = fix.probe_record(attachments_read=[])
            result = self._run(fix, [unjustified])
            self.assertTrue(any("PROBE_ATTACHMENT_UNJUSTIFIED" in e
                                for e in result["errors"]), result["errors"])

    def test_verdict_unearned_and_failure_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            fix = Fixture(Path(raw))
            bad_verdict = fix.probe_record(outcome="FAIL",
                                           decided_effect="downgraded")
            result = self._run(fix, [bad_verdict])
            self.assertTrue(any("PROBE_VERDICT_UNEARNED" in e
                                for e in result["errors"]), result["errors"])

            ignored = fix.probe_record(feasibility_verdict="unverified",
                                       outcome="TIMEOUT",
                                       decided_effect="supports_recommendation")
            result = self._run(fix, [ignored])
            self.assertTrue(any("PROBE_FAILURE_IGNORED" in e
                                for e in result["errors"]), result["errors"])

            unsigned = fix.probe_record(feasibility_verdict="unverified",
                                        outcome="FAIL",
                                        decided_effect="overridden_human")
            result = self._run(fix, [unsigned])
            self.assertTrue(any("PROBE_OVERRIDE_UNSIGNED" in e
                                for e in result["errors"]), result["errors"])

            downgraded = fix.probe_record(feasibility_verdict="unverified",
                                          outcome="FAIL", decided_effect="downgraded")
            self.assertEqual(self._run(fix, [downgraded])["errors"], [])

    def test_invalid_numbers_and_reversed_time_fail(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            fix = Fixture(Path(raw))
            cases = {
                "negative_elapsed": ({"elapsed_minutes": -1}, "PROBE_ELAPSED_INVALID"),
                "nan_box": ({"time_box_minutes": float("nan")}, "PROBE_TIMEBOX_INVALID"),
                "string_box": ({"time_box_minutes": "fast"}, "PROBE_TIMEBOX_INVALID"),
                "reversed": ({"finished_at": "2026-09-10T19:00:00+08:00"},
                             "PROBE_TIME_REVERSED"),
            }
            for name, (patch, tag) in cases.items():
                with self.subTest(case=name):
                    result = self._run(fix, [fix.probe_record(**patch)])
                    self.assertTrue(any(tag in e for e in result["errors"]),
                                    f"{name}: {result['errors']}")


class HealthyWorkspace(unittest.TestCase):
    """全问健康：函数与 CLI 两条路径都必须 PASS。"""

    def test_evaluate_iteration_function_passes(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            fix = Fixture(Path(raw))
            fix.materialize(graph=fix.graph(), baseline=fix.baseline(),
                            probes=[fix.probe_record()])
            report = VI.evaluate_iteration(Path(raw), questions=["Q1", "Q2", "Q3"],
                                           require_problems=["A"])
            self.assertEqual(report["status"], "PASS",
                             report["errors"] + report["warnings"])
            self.assertEqual(report["errors"], [])

    def test_all_subcommand_passes(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            fix = Fixture(Path(raw))
            fix.materialize(graph=fix.graph(), baseline=fix.baseline(),
                            probes=[fix.probe_record()])
            proc = fix.cli("all", "--workspace", raw,
                           "--questions", "Q1,Q2,Q3", "--require-problems", "A")
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("PASS", proc.stdout)
            self.assertNotIn("Traceback", proc.stderr)


if __name__ == "__main__":
    unittest.main()
