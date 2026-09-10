#!/usr/bin/env python3
"""结果一致性断言引擎：校验 --expect-results 清单 schema，并对新生成文件做结构化断言。

存在的理由：F03 指出「跑通」与「结果与论文一致」此前没有可靠区分——只查 stdout
里有没有论文数字，而 result.xlsx 的单位或单元格错了照样 PASS。本模块把预期写成
独立清单（运行前由 verify_clean_reproduction.py 一次性读取冻结，之后只读），
逐问断言本次**新生成**文件里的字段值/单位，stdout 字符串匹配不算结果一致。

清单 schema（JSON 对象，键固定，缺/多键均报 SCHEMA_ERROR）：
    {
      "expected_problems": 5,            # 可选；与 --expect-problems 交叉校验，防两份输入漂移
      "assertions": [                     # 必填，非空数组；空清单直接 EMPTY_MANIFEST
        {
          "problem": 1,                  # 必填整数 >=1
          "path": "out/results.json",    # 必填；相对被测包根（安全规则见下）
          "kind": "json" | "csv" | "xlsx",
          "selector": "q1.lambda" | "lambda_nm" | "Sheet1!B3",  # json=点路径；csv=列名；xlsx=Sheet!单元格
          "row": 0,                      # 仅 csv 可选：0 基数据行号；与 where 互斥
          "where": {"column": "id", "equals": "Q2"},            # 仅 csv 可选：按键选行，须唯一命中
          "unit": "nm",                  # 可选字面单位；与实际单位严格相等，不等即 UNIT_MISMATCH
          "unit_selector": "meta.unit",  # 可选；实际单位来源，缺省 json=顶层 "unit" 键、
                                         # csv="<selector>__unit" 列、xlsx 必填 "Sheet!Cell"
          "expected": 532.0,             # 数值断言；与 unit 至少其一
          "abs_tol": 1e-6,               # 可选，非负有限；与 rel_tol 全缺时要求精确相等
          "rel_tol": 1e-3
        }
      ]
    }
覆盖规则：**每问 1..N 至少一条带 expected 的数值断言**才计数值结果一致；unit-only
断言只作附加，不计入覆盖（缺则 MISSING_NUMERIC_ASSERTION）。多数据行 CSV 必须显式给
row 或 where，不得默认首行、也不得把一列里任意值当命中。

路径安全：path 先按词法拒绝绝对/..，再在求值时按解析后路径（含符号链接）做包含
关系校验——必须落在沙盒内，且不得指向 src/、.venv 或官方输入等受保护位置。
NaN/Infinity、负容差、空清单、单位错全部返回结构化 error，绝不抛 traceback。

用法：
    python3 result_assertions.py                          # 打印本帮助
    python3 result_assertions.py expect.json [--expect-problems 5]   # 校验清单并打印规范化结果
    from result_assertions import load_and_validate, evaluate, AssertionFailure
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
import re
import sys
from pathlib import Path

TOP_KEYS = {"expected_problems", "assertions"}
ASSERTION_KEYS = {"problem", "path", "kind", "selector", "row", "where",
                  "unit", "unit_selector", "expected", "abs_tol", "rel_tol"}
KINDS = ("json", "csv", "xlsx")
PROTECTED_SEGMENTS = {"src", ".venv", "__pycache__"}
CELL_RE = re.compile(r"^(.+)!([A-Za-z]{1,3}[0-9]{1,7})$")


class AssertionFailure(Exception):
    """单条断言求值失败（结构化）；message 即为 error 文本，不含 traceback。"""


def _finite_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _check_tolerance(name: str, value: object, where: str) -> float | None:
    if value is None:
        return None
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise AssertionFailure(f"SCHEMA_ERROR {where}: {name} 必须是数值，实际 {value!r}")
    if not math.isfinite(value):
        raise AssertionFailure(f"NON_FINITE_TOLERANCE {where}: {name} 不能是 NaN/Infinity")
    if value < 0:
        raise AssertionFailure(f"NEGATIVE_TOLERANCE {where}: {name}={value} 为负，容差必须非负")
    return float(value)


def check_safe_relative_path(raw: object, *, protected: frozenset[str] = frozenset()) -> str:
    """词法相对路径校验（快拒绝对/..）；解析后含符号链接的包含关系在求值时再做。"""
    where = f"path={raw!r}"
    if not isinstance(raw, str) or not raw.strip():
        raise AssertionFailure(f"SCHEMA_ERROR {where}: path 必须是非空字符串")
    normalized = raw.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:/", normalized):
        raise AssertionFailure(f"PATH_OUTSIDE_SANDBOX {where}: 不允许绝对路径")
    parts = [p for p in normalized.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise AssertionFailure(f"PATH_OUTSIDE_SANDBOX {where}: 不允许 .. 或空路径")
    first = parts[0]
    if first in PROTECTED_SEGMENTS or first in protected:
        raise AssertionFailure(
            f"PATH_PROTECTED {where}: 断言目标不得指向源码/输入段 {sorted(PROTECTED_SEGMENTS | set(protected))}"
        )
    return "/".join(parts)


def validate_manifest(data: object, *, expect_problems: int | None = None) -> dict:
    """校验清单整体 schema，返回规范化 dict；一切问题都抛 AssertionFailure（结构化）。"""
    if not isinstance(data, dict):
        raise AssertionFailure(f"SCHEMA_ERROR expect-results 清单必须是 JSON 对象，实际 {type(data).__name__}")
    unknown = set(data) - TOP_KEYS
    if unknown:
        raise AssertionFailure(f"SCHEMA_ERROR expect-results 含未知键 {sorted(unknown)}，只允许 {sorted(TOP_KEYS)}")
    declared = data.get("expected_problems")
    if declared is not None:
        if not isinstance(declared, int) or isinstance(declared, bool) or declared < 1:
            raise AssertionFailure(f"SCHEMA_ERROR expected_problems 必须是 >=1 的整数，实际 {declared!r}")
    n_problems = declared if declared is not None else expect_problems
    if n_problems is None:
        raise AssertionFailure(
            "SCHEMA_ERROR 既无 expected_problems 键也未传 --expect-problems，无法确定每问覆盖要求"
        )
    if declared is not None and expect_problems is not None and declared != expect_problems:
        raise AssertionFailure(
            f"SCHEMA_ERROR 清单 expected_problems={declared} 与 --expect-problems={expect_problems} 不一致，"
            "两份输入漂移会让「少一问」从缝隙里通过"
        )
    assertions = data.get("assertions")
    if not isinstance(assertions, list):
        raise AssertionFailure("SCHEMA_ERROR assertions 必须是数组")
    if not assertions:
        raise AssertionFailure("EMPTY_MANIFEST assertions 为空：没有任何必要断言，正式复现不得 PASS")

    normalized: list[dict] = []
    seen = set()
    for index, item in enumerate(assertions):
        where = f"assertions[{index}]"
        if not isinstance(item, dict):
            raise AssertionFailure(f"SCHEMA_ERROR {where}: 条目必须是 JSON 对象")
        unknown_keys = set(item) - ASSERTION_KEYS
        if unknown_keys:
            raise AssertionFailure(f"SCHEMA_ERROR {where}: 未知键 {sorted(unknown_keys)}")
        problem = item.get("problem")
        if not isinstance(problem, int) or isinstance(problem, bool) or problem < 1:
            raise AssertionFailure(f"SCHEMA_ERROR {where}: problem 必须是 >=1 的整数，实际 {problem!r}")
        if problem > n_problems:
            raise AssertionFailure(
                f"SCHEMA_ERROR {where}: problem={problem} 超出 expected_problems={n_problems}"
            )
        kind = item.get("kind")
        if kind not in KINDS:
            raise AssertionFailure(f"SCHEMA_ERROR {where}: kind 必须是 {KINDS} 之一，实际 {kind!r}")
        selector = item.get("selector")
        if not isinstance(selector, str) or not selector.strip():
            raise AssertionFailure(f"SCHEMA_ERROR {where}: selector 必须是非空字符串")
        if kind == "xlsx" and not CELL_RE.match(selector):
            raise AssertionFailure(
                f"SCHEMA_ERROR {where}: xlsx selector 必须是 Sheet!Cell 形式（如 Sheet1!B3），实际 {selector!r}"
            )
        row = item.get("row")
        row_selector = item.get("where")
        if row is not None:
            if kind != "csv":
                raise AssertionFailure(f"SCHEMA_ERROR {where}: row 仅对 kind=csv 有效")
            if not isinstance(row, int) or isinstance(row, bool) or row < 0:
                raise AssertionFailure(f"SCHEMA_ERROR {where}: row 必须是 >=0 的整数（0 基数据行号）")
        if row_selector is not None:
            if kind != "csv":
                raise AssertionFailure(f"SCHEMA_ERROR {where}: where 仅对 kind=csv 有效")
            if (not isinstance(row_selector, dict) or set(row_selector) != {"column", "equals"}
                    or not isinstance(row_selector["column"], str) or not row_selector["column"].strip()
                    or not isinstance(row_selector["equals"], str)):
                raise AssertionFailure(
                    f"SCHEMA_ERROR {where}: where 必须是 {{\"column\": <非空列名>, \"equals\": <字符串>}}"
                )
        if row is not None and row_selector is not None:
            raise AssertionFailure(f"SCHEMA_ERROR {where}: row 与 where 互斥，选行方式只能给一种")
        if "expected" not in item and "unit" not in item:
            raise AssertionFailure(
                f"SCHEMA_ERROR {where}: 必须至少有 expected（数值断言）或 unit（单位断言）之一，"
                "只给路径不比较内容等于没断言"
            )
        if "expected" in item and not _finite_number(item["expected"]):
            raise AssertionFailure(
                f"NON_FINITE_EXPECTED {where}: expected={item.get('expected')!r} 必须是有限数值"
                "（NaN/Infinity 不能进论文，也不能进预期）"
            )
        unit = item.get("unit")
        if unit is not None and (not isinstance(unit, str) or not unit.strip()):
            raise AssertionFailure(f"SCHEMA_ERROR {where}: unit 必须是非空字符串")
        unit_selector = item.get("unit_selector")
        if unit_selector is not None:
            if unit is None:
                raise AssertionFailure(
                    f"SCHEMA_ERROR {where}: 给了 unit_selector 却没给 unit，没有期望单位可比较"
                )
            if not isinstance(unit_selector, str) or not unit_selector.strip():
                raise AssertionFailure(f"SCHEMA_ERROR {where}: unit_selector 必须是非空字符串")
        elif unit is not None and kind == "xlsx":
            raise AssertionFailure(
                f"SCHEMA_ERROR {where}: xlsx 没有隐式单位位置，断言单位必须显式给 unit_selector（Sheet!Cell）"
            )
        abs_tol = _check_tolerance("abs_tol", item.get("abs_tol"), where)
        rel_tol = _check_tolerance("rel_tol", item.get("rel_tol"), where)
        safe_path = check_safe_relative_path(item.get("path"))
        signature = (problem, safe_path, kind, selector, row, json.dumps(row_selector, sort_keys=True))
        if signature in seen:
            raise AssertionFailure(f"SCHEMA_ERROR {where}: 与更早条目重复 {signature}")
        seen.add(signature)
        normalized.append({
            "problem": problem, "path": safe_path, "kind": kind, "selector": selector,
            "row": row, "where": row_selector,
            "unit": unit, "unit_selector": unit_selector, "expected": item.get("expected"),
            "abs_tol": abs_tol, "rel_tol": rel_tol,
        })

    # 数值结果一致覆盖：每问至少一条带 expected 的数值断言；unit-only 只作附加
    covered = {a["problem"] for a in normalized if a["expected"] is not None}
    missing = [n for n in range(1, n_problems + 1) if n not in covered]
    if missing:
        raise AssertionFailure(
            f"MISSING_NUMERIC_ASSERTION 第 {missing} 问没有 expected 数值断言："
            "只核单位不算数值结果一致，unit-only 断言仅作附加；每问至少断言一个数值"
        )
    return {"expected_problems": n_problems, "assertions": normalized}


def load_and_validate(path: Path, *, expect_problems: int | None = None) -> dict:
    """运行前一次性读取并冻结清单；读/解析/校验失败全部结构化报错。"""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise AssertionFailure(f"MANIFEST_UNREADABLE 预期清单 {path}: {exc}") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise AssertionFailure(f"MANIFEST_INVALID_JSON 预期清单 {path}: {exc}") from exc
    return validate_manifest(data, expect_problems=expect_problems)


# ---------- 求值：只读取新生成文件，绝不修改 ----------

def _read_json_value(path: Path, selector: str) -> tuple[object, str | None]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AssertionFailure(f"RESULT_UNREADABLE 结果 JSON {path}: {exc}") from exc
    node = data
    for part in selector.split("."):
        if isinstance(node, list) and part.isdigit():
            index = int(part)
            if index >= len(node):
                raise AssertionFailure(f"SELECTOR_MISSING {path}: 数组越界 [{index}]（{selector}）")
            node = node[index]
        elif isinstance(node, dict) and part in node:
            node = node[part]
        else:
            raise AssertionFailure(f"SELECTOR_MISSING {path}: 找不到字段路径 {selector!r}")
    actual_unit = data.get("unit") if isinstance(data, dict) else None
    return node, actual_unit if isinstance(actual_unit, str) else None


def _select_csv_row(rows: list[dict], header: list[str], row: int | None,
                    where: dict | None, path: Path) -> dict:
    """多数据行 CSV 必须显式 row/where：不得默认首行，也不把一列任意值当命中。"""
    if where is not None:
        column, equals = where["column"], where["equals"]
        if column not in header:
            raise AssertionFailure(
                f"SELECTOR_MISSING CSV {path}: where 列 {column!r} 不存在，实际列 {header}"
            )
        matches = [r for r in rows if (r.get(column) or "") == equals]
        if not matches:
            raise AssertionFailure(
                f"ROW_NOT_FOUND CSV {path}: 没有 {column}=={equals!r} 的数据行"
            )
        if len(matches) > 1:
            raise AssertionFailure(
                f"AMBIGUOUS_CSV_ROW CSV {path}: {column}=={equals!r} 命中 {len(matches)} 行，"
                "键不唯一会拿到不确定的值，请换唯一键或改用 row"
            )
        return matches[0]
    if row is not None:
        if row >= len(rows):
            raise AssertionFailure(
                f"ROW_OUT_OF_RANGE CSV {path}: row={row} 超出数据行数 {len(rows)}"
            )
        return rows[row]
    if len(rows) > 1:
        raise AssertionFailure(
            f"AMBIGUOUS_CSV_ROW CSV {path}: 有 {len(rows)} 个数据行，必须显式给 row 或 where，"
            "不得默认取第一行"
        )
    return rows[0]


def _read_csv_value(path: Path, selector: str, row: int | None = None,
                    where: dict | None = None) -> tuple[object, str | None]:
    try:
        rows = list(csv.DictReader(io.StringIO(path.read_text(encoding="utf-8"))))
    except OSError as exc:
        raise AssertionFailure(f"RESULT_UNREADABLE 结果 CSV {path}: {exc}") from exc
    if not rows:
        raise AssertionFailure(f"RESULT_EMPTY CSV {path} 没有任何数据行，无法断言列值")
    header = list(rows[0])
    if selector not in header:
        raise AssertionFailure(
            f"SELECTOR_MISSING CSV {path}: 列 {selector!r} 不存在，实际列 {header}"
        )
    data = _select_csv_row(rows, header, row, where, path)
    raw = data[selector]
    actual_unit = None
    unit_col = f"{selector}__unit"
    if unit_col in header:
        actual_unit = (data[unit_col] or "").strip() or None
    return raw, actual_unit


def _read_xlsx_cell(path: Path, selector: str) -> tuple[object, str | None]:
    match = CELL_RE.match(selector)
    if not match:
        raise AssertionFailure(
            f"SCHEMA_ERROR xlsx selector 必须是 Sheet!Cell 形式（如 Sheet1!B3），实际 {selector!r}"
        )
    sheet_name, cell = match.group(1), match.group(2).upper()
    try:
        from openpyxl import load_workbook  # type: ignore
    except ModuleNotFoundError as exc:
        raise AssertionFailure(
            "MISSING_OPTIONAL_TOOL xlsx 断言需要 openpyxl（python3 -m pip install openpyxl）；"
            "无法读取单元格就不能断言该条，不得静默跳过"
        ) from exc
    try:
        workbook = load_workbook(path, read_only=True, data_only=True)
    except Exception as exc:  # openpyxl 的异常类型随版本变，统一结构化
        raise AssertionFailure(f"RESULT_UNREADABLE 结果 XLSX {path}: {type(exc).__name__}: {exc}") from exc
    if sheet_name not in workbook.sheetnames:
        raise AssertionFailure(
            f"SELECTOR_MISSING XLSX {path}: 工作表 {sheet_name!r} 不存在，实际 {workbook.sheetnames}"
        )
    value = workbook[sheet_name][cell].value
    workbook.close()
    return value, None


def _read_unit_selector(path: Path, kind: str, unit_selector: str,
                        row: int | None = None, where: dict | None = None) -> str | None:
    """显式单位选择器：json=字段路径 / csv=列名（同行）/ xlsx=Sheet!Cell。"""
    if kind == "json":
        value, _ = _read_json_value(path, unit_selector)
    elif kind == "csv":
        value, _ = _read_csv_value(path, unit_selector, row, where)
    else:
        value, _ = _read_xlsx_cell(path, unit_selector)
    return value.strip() if isinstance(value, str) and value.strip() else None


def _parse_numeric(raw: object, where: str) -> float:
    if isinstance(raw, bool):
        raise AssertionFailure(f"VALUE_NOT_NUMERIC {where}: 实际值 {raw!r} 不是数值")
    if isinstance(raw, (int, float)):
        value = float(raw)
    elif isinstance(raw, str):
        try:
            value = float(raw.strip())
        except ValueError:
            raise AssertionFailure(f"VALUE_NOT_NUMERIC {where}: 实际值 {raw!r} 不能解析为数值") from None
    else:
        raise AssertionFailure(f"VALUE_NOT_NUMERIC {where}: 实际值 {raw!r} 不是数值")
    if not math.isfinite(value):
        raise AssertionFailure(
            f"NON_FINITE_VALUE {where}: 实际值 {raw!r} 是 NaN/Infinity，结果文件不允许"
        )
    return value


def _check_resolved_containment(target: Path, sandbox: Path,
                                protected: list[Path], where: str) -> None:
    """解析后路径（含符号链接）的包含关系校验：必须在沙盒内且不碰受保护位置。"""
    resolved_sandbox = sandbox.resolve()
    resolved_target = target.resolve()
    if not resolved_target.is_relative_to(resolved_sandbox):
        raise AssertionFailure(
            f"PATH_OUTSIDE_SANDBOX {where}: 解析后路径 {resolved_target} 逃出沙盒（符号链接？）"
        )
    for protected_path in protected:
        resolved_protected = protected_path.resolve()
        if resolved_target == resolved_protected or resolved_target.is_relative_to(resolved_protected):
            raise AssertionFailure(
                f"PATH_PROTECTED {where}: 断言目标解析后落在受保护位置 {resolved_protected}（源码/输入）"
            )


def evaluate_one(assertion: dict, sandbox: Path, protected: list[Path] | None = None) -> dict:
    """求值单条断言；返回明细 dict（PASS/FAIL），失败时含结构化 error。

    对未规范化的裸 dict 也安全（.get 兜底），但正式流程应先过 validate_manifest。
    """
    kind = assertion.get("kind")
    selector = assertion.get("selector")
    where = f"Q{assertion.get('problem')} {assertion.get('path')}::{selector}"
    detail = {**assertion, "status": "FAIL"}
    target = sandbox / assertion["path"]
    try:
        _check_resolved_containment(target, sandbox, list(protected or []), where)
    except AssertionFailure as exc:
        detail["error"] = str(exc)
        return detail
    if not target.is_file():
        detail["error"] = (
            f"RESULT_MISSING {where}: 文件未生成。断言只认本次运行新生成的输出，"
            "预置/残留文件已被隔离，缺失即失败"
        )
        return detail
    row, row_selector = assertion.get("row"), assertion.get("where")
    try:
        if kind == "json":
            raw, implicit_unit = _read_json_value(target, selector)
        elif kind == "csv":
            raw, implicit_unit = _read_csv_value(target, selector, row, row_selector)
        else:
            raw, implicit_unit = _read_xlsx_cell(target, selector)
    except AssertionFailure as exc:
        detail["error"] = str(exc)
        return detail
    detail["actual"] = raw

    expected_unit = assertion.get("unit")
    if expected_unit is not None:
        unit_selector = assertion.get("unit_selector")
        try:
            if unit_selector is not None:
                actual_unit = _read_unit_selector(target, kind, unit_selector, row, row_selector)
            else:
                actual_unit = implicit_unit  # json 顶层 "unit" / csv "<selector>__unit"（schema 已保证 xlsx 必给 unit_selector）
        except AssertionFailure as exc:
            detail["error"] = str(exc)
            return detail
        detail["actual_unit"] = actual_unit
        if actual_unit is None:
            detail["error"] = (
                f"UNIT_MISSING {where}: 期望单位 {expected_unit!r}，但结果文件没有可比的单位字段"
                "（json 默认取顶层 \"unit\" 键、csv 默认取 \"<列>__unit\" 列，均可用 unit_selector 显式指定）"
            )
            return detail
        if actual_unit != expected_unit:
            detail["error"] = (
                f"UNIT_MISMATCH {where}: 期望单位 {expected_unit!r}，实际 {actual_unit!r}。"
                "单位错与数值错同为「结果与论文不符」"
            )
            return detail

    if assertion.get("expected") is None:
        detail["status"] = "PASS"
        return detail

    try:
        actual = _parse_numeric(raw, where)
    except AssertionFailure as exc:
        detail["error"] = str(exc)
        return detail
    expected = float(assertion["expected"])
    abs_tol = assertion.get("abs_tol") or 0.0
    rel_tol = assertion.get("rel_tol") or 0.0
    diff = abs(actual - expected)
    tolerance = abs_tol + rel_tol * abs(expected)
    detail["diff"] = diff
    detail["tolerance"] = tolerance
    if diff > tolerance:
        detail["error"] = (
            f"VALUE_MISMATCH {where}: 期望 {expected} ±(abs {abs_tol}"
            f" + rel {rel_tol}·|expected|)={tolerance}，实际 {actual}，差 {diff}"
        )
        return detail
    detail["status"] = "PASS"
    return detail


def evaluate(manifest: dict, sandbox: Path, protected: list[Path] | None = None) -> list[dict]:
    """逐条求值，返回明细列表；不抛异常，失败落在明细 error 字段。"""
    return [evaluate_one(assertion, sandbox, protected) for assertion in manifest["assertions"]]


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("manifest", type=Path, nargs="?",
                        help="--expect-results 清单；校验 schema 并打印规范化结果与哈希")
    parser.add_argument("--expect-problems", type=int, default=None,
                        help="清单缺 expected_problems 键时用此值，并做交叉校验")
    args = parser.parse_args()
    if args.manifest is None:
        parser.print_help()
        return 0
    try:
        manifest = load_and_validate(args.manifest, expect_problems=args.expect_problems)
    except AssertionFailure as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps({
        "manifest": str(args.manifest),
        "sha256": hashlib.sha256(args.manifest.read_bytes()).hexdigest(),
        "expected_problems": manifest["expected_problems"],
        "assertions": manifest["assertions"],
        "status": "OK",
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
