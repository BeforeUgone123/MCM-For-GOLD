#!/usr/bin/env python3
"""统一生效规则配置：打包器与各类检查共用的单一规则来源。

存在的理由：正文页数、附件大小、提交文件名、独立附件槽位、AI 详情准确文件名
此前散落在脚本常量与各处文档里——AI 详情名就因此与官网现行文本漂移了一个空格
（官网 HTML 作「AI工具使用详情.pdf」，仓库 PDF 快照同条印有空格）。规则查对了、
工具仍按旧默认值产物的失效模式，只能靠一处配置、多方读取来根治。

生效优先级（高 → 低）：
    1. 命令行显式参数（如 build_deliverables.py --ai-used；CLI 覆写会合入
       生效配置并参与 rules_sha256，报告可据此区分）；
    2. --rules 指定的赛事/赛区覆写文件（与内置默认深合并，只需写出变更键）；
    3. 内置默认 rules-cumcm-2026.json（CUMCM 2026 兼容）。

大小上限的唯一权威是 attachment_slots 各槽位的 max_bytes；不在别处另存副本。

load_rules 做结构校验：类型、正数大小、合法相对路径（拒绝绝对路径与 ..，防
越界写入）、重复槽位、AI 详情裸文件名。非法配置抛 ValueError，不放行、不 traceback。

用法：
    python3 rules_config.py                      # 打印生效配置与 rules_sha256
    python3 rules_config.py --rules region.json  # 深合并覆写后再打印
    python3 rules_config.py --field disclosure.ai_detail_file
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path, PureWindowsPath

DEFAULT_RULES_PATH = Path(__file__).resolve().with_name("rules-cumcm-2026.json")


def _deep_merge(base: dict, override: dict) -> dict:
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _check_relative_path(value: object, field: str, problems: list[str]) -> None:
    """槽位路径必须是相对、不越界的路径：绝对路径与 .. 会把装配写出根目录。"""
    if not isinstance(value, str) or not value.strip():
        problems.append(f"{field} 必须是非空相对路径字符串: {value!r}")
        return
    if (
        Path(value).is_absolute()
        or PureWindowsPath(value).is_absolute()
        or ".." in Path(value).parts
        or ".." in PureWindowsPath(value).parts
    ):
        problems.append(f"{field} 越界（绝对路径或 ..）: {value!r}")


def _check_positive_int(mapping: object, key: str, field: str, problems: list[str]) -> None:
    value = mapping.get(key) if isinstance(mapping, dict) else None
    # bool 是 int 的子类，显式排除，true 不该被当成 1
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        problems.append(f"{field}.{key} 必须是正整数: {value!r}")


def validate_rules(rules: object) -> list[str]:
    problems: list[str] = []
    if not isinstance(rules, dict):
        return [f"规则配置必须是 JSON 对象: {type(rules).__name__}"]

    paper = rules.get("paper")
    if not isinstance(paper, dict):
        problems.append("paper 必须是对象")
    else:
        _check_positive_int(paper, "max_body_pages", "paper", problems)
        for key in ("reader_file", "submission_pattern"):
            if key in paper and not isinstance(paper[key], str):
                problems.append(f"paper.{key} 必须是字符串: {paper[key]!r}")
        forbidden = paper.get("forbidden_submission_names", [])
        if not isinstance(forbidden, list) or not all(
            isinstance(item, str) for item in forbidden
        ):
            problems.append("paper.forbidden_submission_names 必须是字符串数组")

    disclosure = rules.get("disclosure")
    if not isinstance(disclosure, dict):
        problems.append("disclosure 必须是对象")
    else:
        ai_used = disclosure.get("ai_used")
        if ai_used is not None and not isinstance(ai_used, bool):
            problems.append(
                f"disclosure.ai_used 必须是 true/false/null（null=未声明，须显式解决）: {ai_used!r}"
            )
        name = disclosure.get("ai_detail_file")
        if not isinstance(name, str) or not name:
            problems.append(f"disclosure.ai_detail_file 必须是非空字符串: {name!r}")
        elif name != "".join(name.split()):
            problems.append(
                f"disclosure.ai_detail_file 含空白字符，与官网第 4 条不符: {name!r}"
            )
        elif "/" in name or "\\" in name or name in {".", ".."}:
            problems.append(f"disclosure.ai_detail_file 必须是裸文件名，不得含路径: {name!r}")

    slots = rules.get("attachment_slots")
    if not isinstance(slots, list) or not slots:
        problems.append("attachment_slots 必须是非空数组")
    else:
        seen: set[str] = set()
        target_paths: dict[str, str] = {}
        for index, slot in enumerate(slots):
            field = f"attachment_slots[{index}]"
            if not isinstance(slot, dict):
                problems.append(f"{field} 必须是对象: {slot!r}")
                continue
            name = slot.get("slot")
            if not isinstance(name, str) or not name.strip():
                problems.append(f"{field}.slot 必须是非空字符串: {name!r}")
            elif name in seen:
                problems.append(f"{field}.slot 重复: {name!r}（重复槽位会让装配与核验对不上）")
            else:
                seen.add(name)
            _check_relative_path(slot.get("path"), f"{field}.path", problems)
            path_value = slot.get("path")
            if isinstance(path_value, str):
                if path_value in target_paths:
                    problems.append(
                        f"{field}.path 与 {target_paths[path_value]} 目标路径重复: {path_value!r}"
                    )
                else:
                    target_paths[path_value] = field
                # 父子冲突：一个槽位是文件，另一个却要求它当目录，装配必然互踩
                parts = Path(path_value).parts
                for other_path, other_field in target_paths.items():
                    if other_path == path_value:
                        continue
                    other_parts = Path(other_path).parts
                    if parts[: len(other_parts)] == other_parts or other_parts[: len(parts)] == parts:
                        problems.append(
                            f"{field}.path 与 {other_field}.path 存在父子路径冲突: "
                            f"{path_value!r} vs {other_path!r}"
                        )
            _check_positive_int(slot, "max_bytes", field, problems)
            if "kind" in slot and not isinstance(slot["kind"], str):
                problems.append(f"{field}.kind 必须是字符串: {slot['kind']!r}")
            if "source" in slot:
                # 规则侧装配源：相对路径，根是工作区（--workspace），由打包器解析
                _check_relative_path(slot["source"], f"{field}.source", problems)
        missing_required = {"paper", "support"} - seen
        if missing_required:
            problems.append(f"attachment_slots 缺必需槽位: {sorted(missing_required)}")
    return problems


def load_rules(path: Path | None = None) -> dict:
    """读取内置默认并深合并可选覆写文件，再做结构校验。

    文件缺失、JSON 非法或校验不过时抛 ValueError；调用方必须显式失败，
    不允许静默回退到「看起来能用」的配置。
    """
    try:
        defaults = json.loads(DEFAULT_RULES_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"内置默认规则不可读：{DEFAULT_RULES_PATH}: {exc}") from exc
    if path is None:
        rules = defaults
    else:
        try:
            override = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"规则覆写文件不可读：{path}: {exc}") from exc
        if not isinstance(override, dict):
            raise ValueError(f"规则覆写文件必须是 JSON 对象：{path}")
        rules = _deep_merge(defaults, override)
    problems = validate_rules(rules)
    if problems:
        raise ValueError("规则配置非法：" + "；".join(problems))
    return rules


def rules_sha256(rules: dict) -> str:
    """对生效配置做规范化哈希；报告记录它，规则文件改动后旧报告可被识别。"""
    canonical = json.dumps(rules, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def attachment_slot(rules: dict, name: str) -> dict:
    for entry in rules.get("attachment_slots", []):
        if entry.get("slot") == name:
            return entry
    raise KeyError(f"规则配置缺少附件槽位: {name}")


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--rules", type=Path, default=None,
                        help="赛事/赛区覆写 JSON；与内置默认深合并，只需写出变更键")
    parser.add_argument("--field", default=None,
                        help="只打印某个点路径字段的值，如 disclosure.ai_detail_file")
    args = parser.parse_args()

    try:
        rules = load_rules(args.rules)
    except ValueError as exc:
        print(f"RULES_CONFIG_INVALID {exc}", file=sys.stderr)
        return 1

    if args.field:
        value: object = rules
        for part in args.field.split("."):
            if not isinstance(value, dict) or part not in value:
                print(f"FIELD_MISSING {args.field}", file=sys.stderr)
                return 1
            value = value[part]
        print(json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else value)
        return 0

    print(json.dumps({
        "contest": rules.get("contest"),
        "rules_source": str(args.rules) if args.rules else "default",
        "rules_sha256": rules_sha256(rules),
        "rules": rules,
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
