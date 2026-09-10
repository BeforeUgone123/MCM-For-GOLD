#!/usr/bin/env python3
"""比赛迭代核查：返工失效传播、逐问基线、定题风险探针。

三份轻量 JSON 的语义见 references/competition-iteration.md。本脚本只读不写：
不创建节点、不替人签署、不把 STALE 自动修绿。实测踩过的坑是：上游返工后新旧
文件都在、各自哈希都对，只核哈希的检查器全绿，下游却还在引用旧结论——所以
这里核的是「替代关系沿依赖边的传播」，哈希只是辅助。探针与基线同理：只有
commands/outcome 两行文字、没有可定位日志的「实测」，一律退回纸面评分。

子命令：
    stale     依赖图失效传播（ITERATION_GRAPH.json）
    baseline  逐问最小可交基线（PER_QUESTION_BASELINE.json）
    probe     定题风险探针（T1_RISK_PROBE.jsonl）
    all       三者全查，供 T8 终检

供其他检查器调用：
    report = evaluate_iteration(Path(workspace), questions=[...],
                                require_problems=[...])
    report["status"] -> "PASS" | "NEEDS_HUMAN" | "FAIL_CONTRACT"
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
from datetime import datetime
from pathlib import Path

GRAPH_PATH = ("Intermediate-Outputs", "ITERATION_GRAPH.json")
BASELINE_PATH = ("Intermediate-Outputs", "PER_QUESTION_BASELINE.json")
PROBE_PATH = ("Review-Results", "T1_RISK_PROBE.jsonl")

VALID_KINDS = {"input", "R", "C", "F", "review", "signoff"}
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
PASS_ITEM_ID_RE = re.compile(r"^P-\d+$")  # 验收通过项的命名空间，probe_id 不得占用

# 证据契约状态机里达到「通过对应验证」及以上的状态；computed 只是真实运行有
# 输出、尚未独立核验，连同 candidate/SUSPECT/SUPERSEDED/PENDING 都不能充当基线
USABLE_RESULT_STATUS = {"checked", "confirmed", "frozen", "rehearsal_confirmed"}

BASELINE_REQUIRED_FIELDS = [
    "baseline_result_id", "naive_method", "output_interface",
    "output_path", "output_sha256", "minimal_validation", "validation_evidence",
    "run_budget_minutes",
]

PROBE_REQUIRED_FIELDS = [
    "probe_id", "problem", "started_at", "finished_at", "time_box_minutes",
    "elapsed_minutes", "core_computation",
    "hardest_question_output", "commands", "log_path", "log_sha256",
    "outcome", "feasibility_verdict", "decided_effect",
]
PROBE_OUTCOMES = {"PASS", "FAIL", "TIMEOUT"}
PROBE_FAILURE_EFFECTS = {"recommendation_changed", "downgraded", "overridden_human"}


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _resolve(workspace: Path, raw: object) -> Path | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    target = Path(raw.strip())
    return target if target.is_absolute() else workspace / target


def _is_real_number(value: object) -> bool:
    """拒绝 bool（它是 int 的子类）、NaN、inf 和非数值类型。"""
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def _parse_dt(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _load_json(path: Path) -> tuple[dict | None, str | None]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return None, f"GRAPH_MALFORMED {path.name} 不是合法 JSON：{exc}"
    if not isinstance(data, dict):
        return None, f"GRAPH_MALFORMED {path.name} 顶层必须是对象"
    return data, None


def load_graph(workspace: Path) -> tuple[dict | None, str | None]:
    path = workspace.joinpath(*GRAPH_PATH)
    if not path.exists():
        return None, (f"GRAPH_MISSING 依赖图不存在：{path.relative_to(workspace)}"
                      "（ITERATION_GRAPH.json 记录 输入版本→R/C/F→review→signoff）")
    return _load_json(path)


def compute_stale(graph: dict) -> dict:
    """纯函数：只根据替代关系与 depends_on 闭包判定 STALE，不碰磁盘。

    返回 {"errors", "stale": [{"id", "because_of", "replaced_by"}], "current",
    "superseded"}。被替代节点自身是历史，不参与活跃判定，也不再反复阻塞；
    但 depends_on 环与 supersedes 自环/循环是契约错误——互相替代会把全部节点
    消隐成历史，让检查在空图上假性通过。
    """
    errors: list[str] = []
    nodes = graph.get("nodes")
    if not isinstance(nodes, list) or not nodes:
        return {"errors": ["GRAPH_EMPTY 依赖图没有 nodes"], "stale": [],
                "current": [], "superseded": []}

    by_id: dict[str, dict] = {}
    for index, node in enumerate(nodes):
        if not isinstance(node, dict):
            errors.append(f"GRAPH_NODE_MALFORMED 第{index + 1}个节点不是对象")
            continue
        nid = node.get("id")
        if not nid or not isinstance(nid, str):
            errors.append(f"GRAPH_NODE_NO_ID 第{index + 1}个节点缺 id")
            continue
        if nid in by_id:
            errors.append(f"GRAPH_DUPLICATE_ID {nid} 重复定义")
        else:
            by_id[nid] = node
        kind = node.get("kind")
        if kind not in VALID_KINDS:
            errors.append(f"GRAPH_KIND_UNKNOWN {nid} 的 kind={kind!r} 不在 {sorted(VALID_KINDS)}")

    replaced_by: dict[str, str] = {}
    for nid, node in by_id.items():
        old = node.get("supersedes")
        if not old:
            continue
        if old == nid:
            errors.append(f"GRAPH_SUPERSEDE_SELF {nid} supersedes 它自己")
            continue
        if old not in by_id:
            errors.append(f"GRAPH_DANGLING_SUPERSEDES {nid} supersedes 不存在的 {old}")
        elif old in replaced_by:
            errors.append(f"GRAPH_DOUBLE_SUPERSEDE {old} 同时被 {replaced_by[old]} 和 {nid} 替代")
        else:
            replaced_by[old] = nid

    # supersedes 链成环（A 替代 B、B 替代 A …）会把环上节点全部消隐为历史
    for start in sorted(replaced_by):
        seen: list[str] = []
        cursor = start
        while cursor in replaced_by and cursor not in seen:
            seen.append(cursor)
            cursor = replaced_by[cursor]
        if cursor in seen:
            cycle = seen[seen.index(cursor):] + [cursor]
            errors.append(f"GRAPH_SUPERSEDE_CYCLE supersedes 成环：{' -> '.join(cycle)}")
            break  # 报一个环即可，同一环上的起点会重复刷屏

    deps: dict[str, list[str]] = {}
    for nid, node in by_id.items():
        raw = node.get("depends_on", [])
        if not isinstance(raw, list):
            errors.append(f"GRAPH_DEPS_MALFORMED {nid} 的 depends_on 不是数组")
            raw = []
        for dep in raw:
            if not isinstance(dep, str) or dep not in by_id:
                errors.append(f"GRAPH_DANGLING_DEP {nid} depends_on 不存在的 {dep}")
        deps[nid] = [dep for dep in raw if isinstance(dep, str) and dep in by_id]

    # depends_on 成环：环上节点互为因果，闭包没有起点，判定失去意义
    WHITE, GRAY, BLACK = 0, 1, 2
    color = dict.fromkeys(deps, WHITE)
    cycle_reported = False

    def visit(nid: str, trail: list[str]) -> None:
        nonlocal cycle_reported
        color[nid] = GRAY
        for dep in deps.get(nid, []):
            if color.get(dep) == GRAY:
                if not cycle_reported:
                    cycle = trail[trail.index(dep):] + [dep] if dep in trail else [nid, dep]
                    errors.append(f"GRAPH_DEP_CYCLE depends_on 成环：{' -> '.join(cycle)}")
                    cycle_reported = True
                continue
            if color.get(dep) == WHITE:
                visit(dep, trail + [dep])
        color[nid] = BLACK

    if color:
        sys.setrecursionlimit(max(1000, len(deps) * 4))
        for nid in sorted(deps):
            if color[nid] == WHITE:
                visit(nid, [nid])

    def closure(nid: str) -> set[str]:
        seen: set[str] = set()
        stack = list(deps.get(nid, []))
        while stack:
            current = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            stack.extend(deps.get(current, []))
        return seen

    stale: list[dict] = []
    current: list[str] = []
    for nid in by_id:
        if nid in replaced_by:
            continue  # 旧版本是历史，不再参与判定，也不反复阻塞
        dead = sorted(dep for dep in closure(nid) if dep in replaced_by)
        if dead:
            stale.append({"id": nid, "because_of": dead,
                          "replaced_by": {d: replaced_by[d] for d in dead}})
        else:
            current.append(nid)

    return {"errors": errors, "stale": stale, "current": sorted(current),
            "superseded": sorted(replaced_by)}


def check_graph_files(graph: dict, workspace: Path) -> list[str]:
    """只对 input 节点核 path+sha256；R/C/F 的产物文件归证据映射和基线台账管。"""
    errors: list[str] = []
    for node in graph.get("nodes", []):
        if not isinstance(node, dict) or node.get("kind") != "input":
            continue
        nid = node.get("id", "<无id>")
        target = _resolve(workspace, node.get("path"))
        if target is None:
            errors.append(f"GRAPH_INPUT_NO_PATH {nid} 是 input 节点却没有 path")
            continue
        if not target.exists():
            errors.append(f"GRAPH_INPUT_MISSING {nid} 指向不存在的文件：{node.get('path')}")
            continue
        recorded = (node.get("sha256") or "").strip().lower()
        if not SHA256_RE.match(recorded):
            errors.append(f"GRAPH_INPUT_HASH_MALFORMED {nid} 的 sha256 不是 64 位十六进制")
            continue
        actual = sha256_of(target)
        if actual != recorded:
            errors.append(
                f"GRAPH_INPUT_DRIFT {nid} 的输入被原地改动：{node.get('path')} 实际 "
                f"{actual[:16]}… 登记 {recorded[:16]}…（输入只准新增版本节点，不准原地改）")
    return errors


def stale_errors(stale_result: dict) -> list[str]:
    lines = []
    for item in stale_result["stale"]:
        causes = "、".join(
            f"{old}（已由 {new} 替代）" for old, new in item["replaced_by"].items())
        lines.append(
            f"ITERATION_STALE {item['id']} 依赖的上游已被替代：{causes}；"
            "需复算/复审后以新节点绑定新版本重新确认，旧通过状态不得继续使用")
    return lines


def _graph_index(graph: dict | None) -> tuple[dict[str, dict], set[str]]:
    """节点索引与被替代集合，供基线交叉核对使用。"""
    if not graph:
        return {}, set()
    by_id = {n["id"]: n for n in graph.get("nodes", [])
             if isinstance(n, dict) and isinstance(n.get("id"), str)}
    replaced = {n["supersedes"] for n in by_id.values()
                if isinstance(n.get("supersedes"), str)}
    return by_id, replaced


def check_baselines(workspace: Path, questions: list[str] | None,
                    graph: dict | None) -> dict:
    errors: list[str] = []
    warnings: list[str] = []
    path = workspace.joinpath(*BASELINE_PATH)
    if not path.exists():
        return {"errors": [f"BASELINE_LEDGER_MISSING 逐问基线不存在：{path.relative_to(workspace)}"
                           "（仅 Q1 出数不算全问保底，每问都要有自己的基线记录）"],
                "warnings": [], "entries": 0}
    data, err = _load_json(path)
    if err:
        return {"errors": [err.replace("GRAPH_MALFORMED", "BASELINE_MALFORMED")],
                "warnings": [], "entries": 0}

    entries = data.get("questions")
    if not isinstance(entries, dict) or not entries:
        return {"errors": ["BASELINE_EMPTY 逐问基线没有 questions 条目"],
                "warnings": [], "entries": 0}

    graph_nodes, graph_replaced = _graph_index(graph)
    if graph is None:
        warnings.append("BASELINE_GRAPH_ABSENT 未提供依赖图，baseline_result_id 只能做"
                        "字符串核对，存在性/本问归属/替代状态无法验证")

    expected = set(questions or [])
    if graph:
        declared = graph.get("questions")
        if isinstance(declared, list):
            expected.update(q for q in declared if isinstance(q, str))
    if not expected:
        warnings.append("BASELINE_INVENTORY_UNKNOWN 未提供 --questions 且图中无 questions "
                        "清单，无法核查漏问")

    baseline_ids: dict[str, str] = {}
    for question in sorted(expected - set(entries)):
        errors.append(f"BASELINE_QUESTION_MISSING {question} 没有本问基线登记"
                      "（Q1 的指标不是其他问的对照）")

    for question, entry in entries.items():
        if not isinstance(entry, dict):
            errors.append(f"BASELINE_ENTRY_MALFORMED {question} 的条目不是对象")
            continue
        for field in BASELINE_REQUIRED_FIELDS:
            value = entry.get(field)
            if value is None or (isinstance(value, str) and not value.strip()):
                errors.append(f"BASELINE_FIELD_MISSING {question} 缺字段 {field}")
        rid = entry.get("baseline_result_id")
        if isinstance(rid, str) and rid.strip():
            baseline_ids[question] = rid.strip()
        budget = entry.get("run_budget_minutes")
        if budget is not None and (not _is_real_number(budget) or budget <= 0):
            errors.append(f"BASELINE_BUDGET_INVALID {question} 的 run_budget_minutes="
                          f"{budget!r} 不是正数（NaN/布尔/字符串同样不允许）")
        raw_out = (entry.get("output_path") or "").strip()
        recorded = (entry.get("output_sha256") or "").strip().lower()
        if raw_out:
            target = Path(raw_out)
            if not target.is_absolute():
                target = workspace / raw_out
            if not target.exists():
                errors.append(f"BASELINE_OUTPUT_MISSING {question} 的基线输出不存在：{raw_out}")
            elif not SHA256_RE.match(recorded):
                errors.append(f"BASELINE_OUTPUT_HASH_MALFORMED {question} 的 output_sha256 不是 64 位十六进制")
            else:
                actual = sha256_of(target)
                if actual != recorded:
                    errors.append(
                        f"BASELINE_OUTPUT_STALE {question} 的基线输出与登记哈希不符：{raw_out} "
                        f"实际 {actual[:16]}… 登记 {recorded[:16]}…（重跑后须更新登记）")
        evidence = _resolve(workspace, entry.get("validation_evidence"))
        raw_evidence = entry.get("validation_evidence")
        if raw_evidence is not None and not (isinstance(raw_evidence, str) and not raw_evidence.strip()):
            if evidence is None or not evidence.exists():
                errors.append(f"BASELINE_EVIDENCE_MISSING {question} 的最低验证证据不可定位："
                              f"{raw_evidence!r}（只写一句「已验证」不算证据）")

    # baseline_result_id 交叉核对：必须真实存在于图中、属于本问、未被替代、状态可用
    for question, rid in baseline_ids.items():
        if not graph_nodes:
            continue
        node = graph_nodes.get(rid)
        if node is None:
            errors.append(f"BASELINE_RESULT_ID_UNKNOWN {question} 登记的基线 {rid} 在依赖图中不存在")
            continue
        if node.get("kind") != "R":
            errors.append(f"BASELINE_RESULT_NOT_RUN {question} 的基线 {rid} 不是 R 类节点")
        owner = (node.get("question") or "").strip()
        if owner != question:
            errors.append(f"BASELINE_RESULT_WRONG_QUESTION {question} 的基线 {rid} "
                          f"在图中属于 {owner or '未标注小问'}；各问必须用自己的基线")
        if rid in graph_replaced:
            errors.append(f"BASELINE_RESULT_SUPERSEDED {question} 的基线 {rid} 已被替代；"
                          "全问就绪判定须绑定当前版本")
        status = (node.get("status") or "").strip().lower()
        if not status:
            errors.append(f"BASELINE_RESULT_STATUS_UNKNOWN {rid} 没有 status，无法判定验证状态可用")
        elif status not in USABLE_RESULT_STATUS:
            errors.append(f"BASELINE_RESULT_STATUS_UNFIT {question} 的基线 {rid} 状态为 "
                          f"{status}；computed 尚未独立核验，candidate/SUSPECT/SUPERSEDED "
                          "更不能充当基线，SUSPECT 基线不算全问就绪")

    if graph_nodes and baseline_ids:
        for node in graph_nodes.values():
            compares_to = node.get("compares_to")
            if not compares_to:
                continue
            question = (node.get("question") or "").strip()
            own = baseline_ids.get(question)
            if own is None:
                warnings.append(f"BASELINE_COMPARISON_UNCHECKABLE {node.get('id')} 声称对照 "
                                f"{compares_to}，但 {question or '该问'} 没有登记基线")
                continue
            if compares_to != own:
                foreign = next((q for q, r in baseline_ids.items() if r == compares_to), None)
                hint = f"（那是 {foreign} 的基线）" if foreign else "（不是任何问登记的基线）"
                errors.append(
                    f"BASELINE_COMPARISON_FOREIGN {node.get('id')} 是 {question} 的改进，"
                    f"却对照 {compares_to}{hint}；改进只能对照本问基线 {own}")

    return {"errors": errors, "warnings": warnings, "entries": len(entries)}


def check_probes(workspace: Path, require_problems: list[str] | None) -> dict:
    errors: list[str] = []
    warnings: list[str] = []
    path = workspace.joinpath(*PROBE_PATH)
    if not path.exists():
        return {"errors": [f"PROBE_LOG_MISSING 探针日志不存在：{path.relative_to(workspace)}"
                           "（纸面评分表不能把计算可行性标成已验证）"],
                "warnings": [], "records": 0}

    records: list[tuple[int, dict]] = []
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            errors.append(f"PROBE_RECORD_MALFORMED 第{lineno}行不是合法 JSON：{exc}")
            continue
        if not isinstance(record, dict):
            errors.append(f"PROBE_RECORD_MALFORMED 第{lineno}行不是对象")
            continue
        records.append((lineno, record))

    probed: set[str] = set()
    for lineno, record in records:
        tag = record.get("probe_id") or f"第{lineno}行"
        for field in PROBE_REQUIRED_FIELDS:
            value = record.get(field)
            if value is None or (isinstance(value, str) and not value.strip()) or value == []:
                errors.append(f"PROBE_FIELD_MISSING {tag} 缺字段 {field}")
        probe_id = record.get("probe_id")
        if isinstance(probe_id, str) and PASS_ITEM_ID_RE.match(probe_id.strip()):
            warnings.append(f"PROBE_ID_NAMESPACE {tag} 占用了验收通过项的 P-id 命名空间，"
                            "探针请用 PRB- 前缀")

        started = _parse_dt(record.get("started_at"))
        finished = _parse_dt(record.get("finished_at"))
        if "started_at" in record and started is None:
            errors.append(f"PROBE_TIMESTAMP_INVALID {tag} 的 started_at 不是合法 ISO8601")
        if "finished_at" in record and finished is None:
            errors.append(f"PROBE_TIMESTAMP_INVALID {tag} 的 finished_at 不是合法 ISO8601")
        if started is not None and finished is not None:
            try:
                if finished < started:
                    errors.append(f"PROBE_TIME_REVERSED {tag} 的 finished_at 早于 started_at")
            except TypeError:
                errors.append(f"PROBE_TIMESTAMP_INVALID {tag} 的起止时间时区混用，无法比较")

        box = record.get("time_box_minutes")
        elapsed = record.get("elapsed_minutes")
        if box is not None and (not _is_real_number(box) or box <= 0):
            errors.append(f"PROBE_TIMEBOX_INVALID {tag} 的 time_box_minutes={box!r} 不是正数")
        if elapsed is not None and (not _is_real_number(elapsed) or elapsed < 0):
            errors.append(f"PROBE_ELAPSED_INVALID {tag} 的 elapsed_minutes={elapsed!r} 不是非负数值")
        if (_is_real_number(box) and _is_real_number(elapsed)
                and box > 0 and elapsed > box
                and (record.get("outcome") or "").strip().upper() == "PASS"):
            warnings.append(f"PROBE_TIMEBOX_EXCEEDED {tag} 用时 {elapsed} 超出时间盒 {box} "
                            "分钟仍标 PASS；如是降级通过请在 decided_effect 说明")

        outcome = (record.get("outcome") or "").strip().upper()
        if outcome and outcome not in PROBE_OUTCOMES:
            errors.append(f"PROBE_OUTCOME_UNKNOWN {tag} 的 outcome={outcome!r} 不在 {sorted(PROBE_OUTCOMES)}")
        verdict = (record.get("feasibility_verdict") or "").strip().lower()
        if verdict == "verified" and outcome != "PASS":
            errors.append(f"PROBE_VERDICT_UNEARNED {tag} outcome={outcome} 却把计算可行性标为 "
                          "verified；只有探针 PASS 才能这样写")
        if outcome in {"FAIL", "TIMEOUT"}:
            effect = (record.get("decided_effect") or "").strip()
            if effect not in PROBE_FAILURE_EFFECTS:
                errors.append(f"PROBE_FAILURE_IGNORED {tag} 探针 {outcome} 但 decided_effect="
                              f"{effect!r}；失败必须改变推荐、触发降级，或由人记录覆盖理由")
            elif effect == "overridden_human" and not (record.get("human_note") or "").strip():
                errors.append(f"PROBE_OVERRIDE_UNSIGNED {tag} 声称由人覆盖探针结论，却没有 "
                              "human_note；AI 不得替人写这条")

        # 实测绑定：真实日志文件 + 哈希 + 实际存在的附件路径；
        # 只有 commands/outcome 文字等于退回纸面矩阵
        log_target = _resolve(workspace, record.get("log_path"))
        raw_log = record.get("log_path")
        if raw_log is not None and not (isinstance(raw_log, str) and not raw_log.strip()):
            if log_target is None or not log_target.exists():
                errors.append(f"PROBE_LOG_FILE_MISSING {tag} 的运行日志不可定位：{raw_log!r}")
            else:
                recorded = (record.get("log_sha256") or "").strip().lower()
                if not SHA256_RE.match(recorded):
                    errors.append(f"PROBE_LOG_HASH_MALFORMED {tag} 的 log_sha256 不是 64 位十六进制")
                else:
                    actual = sha256_of(log_target)
                    if actual != recorded:
                        errors.append(f"PROBE_LOG_HASH_STALE {tag} 的日志哈希与实际不符："
                                      f"实际 {actual[:16]}… 登记 {recorded[:16]}…")
        # 附件口径：列出的附件必须真实存在；无附件纯理论题允许为空，但必须显式
        # no_attachment_reason，且上面的核心计算日志仍然必须——不得为凑检查虚构附件
        attachments = record.get("attachments_read")
        reason = record.get("no_attachment_reason")
        has_reason = isinstance(reason, str) and bool(reason.strip())
        if isinstance(attachments, list) and attachments:
            for item in attachments:
                target = _resolve(workspace, item)
                if target is None or not target.exists():
                    errors.append(f"PROBE_ATTACHMENT_MISSING {tag} 声称实读的附件不可定位：{item!r}")
        elif attachments is None or (isinstance(attachments, list) and not attachments):
            if not has_reason:
                errors.append(f"PROBE_ATTACHMENT_UNJUSTIFIED {tag} 没有实读附件记录，也未写 "
                              "no_attachment_reason；无附件理论题须显式说明")
        else:
            errors.append(f"PROBE_ATTACHMENTS_MALFORMED {tag} 的 attachments_read 不是数组")

        problem = (record.get("problem") or "").strip()
        if problem and outcome in PROBE_OUTCOMES:
            probed.add(problem)

    for problem in sorted(set(require_problems or []) - probed):
        errors.append(f"PROBE_MISSING_PROBLEM {problem} 没有任何有效探针记录"
                      "（最终候选在定题前必须各做一次时间盒探针）")

    return {"errors": errors, "warnings": warnings, "records": len(records)}


def evaluate_iteration(workspace: Path | str,
                       questions: list[str] | None = None,
                       require_problems: list[str] | None = None) -> dict:
    """供其他检查器（T7/T8 入口等）调用的一体化判定。只读，不写工作区。"""
    workspace = Path(workspace)
    report: dict = {"workspace": str(workspace), "stale": None, "baseline": None,
                    "probe": None, "errors": [], "warnings": []}

    graph, graph_err = load_graph(workspace)
    if graph_err:
        report["errors"].append(graph_err)
    else:
        stale_result = compute_stale(graph)
        stale_result = {**stale_result, "stale_errors": stale_errors(stale_result)}
        report["stale"] = stale_result
        report["errors"].extend(stale_result["errors"])
        report["errors"].extend(stale_result["stale_errors"])
        report["errors"].extend(check_graph_files(graph, workspace))

    baseline = check_baselines(workspace, questions, graph)
    report["baseline"] = baseline
    report["errors"].extend(baseline["errors"])
    report["warnings"].extend(baseline["warnings"])

    probe = check_probes(workspace, require_problems)
    report["probe"] = probe
    report["errors"].extend(probe["errors"])
    report["warnings"].extend(probe["warnings"])

    report["status"] = ("FAIL_CONTRACT" if report["errors"]
                        else "NEEDS_HUMAN" if report["warnings"] else "PASS")
    return report


def _split_csv(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    return [item.strip() for item in raw.split(",") if item.strip()]


def _emit(report: dict, out: Path | None) -> None:
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"比赛迭代核查：{report['status']}")
    for line in report["errors"]:
        print(f"  [error]   {line}")
    for line in report["warnings"]:
        print(f"  [warning] {line}")
    if not report["errors"] and not report["warnings"]:
        print("  依赖图无失效传播，逐问基线与探针记录齐全。")
    if out:
        print(f"报告：{out}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--workspace", type=Path, required=True)
        p.add_argument("--out", type=Path)

    p_stale = sub.add_parser("stale", help="依赖图失效传播：上游被替代时受影响下游报 STALE")
    add_common(p_stale)
    p_base = sub.add_parser("baseline", help="逐问最小可交基线核查")
    add_common(p_base)
    p_base.add_argument("--questions", help="逗号分隔的小问清单，如 Q1,Q2,Q3")
    p_probe = sub.add_parser("probe", help="定题风险探针核查")
    add_common(p_probe)
    p_probe.add_argument("--require-problems", help="逗号分隔的必须有探针的题号，如 A")
    p_all = sub.add_parser("all", help="stale+baseline+probe 全查（T8 终检用）")
    add_common(p_all)
    p_all.add_argument("--questions", help="逗号分隔的小问清单，如 Q1,Q2,Q3")
    p_all.add_argument("--require-problems", help="逗号分隔的必须有探针的题号，如 A")

    args = parser.parse_args(argv)
    workspace: Path = args.workspace.resolve()

    if args.command == "stale":
        report: dict = {"workspace": str(workspace), "stale": None,
                        "errors": [], "warnings": []}
        graph, graph_err = load_graph(workspace)
        if graph_err:
            report["errors"].append(graph_err)
        else:
            stale_result = compute_stale(graph)
            report["stale"] = stale_result
            report["errors"].extend(stale_result["errors"])
            report["errors"].extend(stale_errors(stale_result))
            report["errors"].extend(check_graph_files(graph, workspace))
        report["status"] = "FAIL_CONTRACT" if report["errors"] else "PASS"
        _emit(report, args.out)
        return 1 if report["errors"] else 0

    if args.command == "baseline":
        graph, _ = load_graph(workspace)  # 有图就交叉核对，没有退化为字符串核对
        result = check_baselines(workspace, _split_csv(args.questions), graph)
        report = {"workspace": str(workspace), "baseline": result,
                  "errors": result["errors"], "warnings": result["warnings"]}
        report["status"] = ("FAIL_CONTRACT" if report["errors"]
                            else "NEEDS_HUMAN" if report["warnings"] else "PASS")
        _emit(report, args.out)
        return 1 if report["errors"] else 0

    if args.command == "probe":
        result = check_probes(workspace, _split_csv(args.require_problems))
        report = {"workspace": str(workspace), "probe": result,
                  "errors": result["errors"], "warnings": result["warnings"]}
        report["status"] = ("FAIL_CONTRACT" if report["errors"]
                            else "NEEDS_HUMAN" if report["warnings"] else "PASS")
        _emit(report, args.out)
        return 1 if report["errors"] else 0

    report = evaluate_iteration(workspace, _split_csv(args.questions),
                                _split_csv(args.require_problems))
    _emit(report, args.out)
    return 1 if report["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
