#!/usr/bin/env python3
"""清环境复现红线的可执行版：解压支撑包 → 注入官方输入 → 建全新 venv → 跑 run_all → 结构化结果断言。

存在的理由：格式规范第五条把「缺少必要源程序」「程序不能运行」「运行结果与论文不符」
列为取消资格红线。本版在 F02/F03 审查后补齐三块：

1. F02 官方数据边界：支撑 ZIP 按 T8 不含官方原始附件，但复现需要它。用
   `--official-input-root` + `--official-inputs manifest.json` 显式注入，逐条核 SHA-256
   与解析后路径（含符号链接）的包含关系；缺附件/错哈希与程序逻辑错误分别报告，
   先于求解被拒绝。本脚本不从网络下载任何原始数据。
2. F03 跑通 ≠ 结果一致：`--expect-results manifest.json` 对**本次新生成**的
   JSON 字段 / CSV 列（row/where 选行）/ XLSX 单元格做 value+unit 断言。
   每问至少一条 expected 数值断言；unit-only 只作附加。断言目标若在包内已存在，
   先隔离（quarantine 保留作交付参考）再运行，重生成并核对——旧文件不得冒充新结果；
   隔离目标指向源码/输入/越界时立即停止运行。stdout 的 --expect-value 字符串匹配
   降级为旧诊断，不构成结果一致；无结构化断言的完整复现一律 FAIL。
   清单运行前读取冻结，运行期间被改动报 STALE。
3. 证据保全：每步完整 stdout/stderr、实际命令、逐项断言明细全部落
   `<workspace>/Intermediate-Outputs/clean-reproduction-<ts>-<uuid>/`，报告 JSON 默认同目录；
   临时沙盒也在 `<workspace>/Intermediate-Outputs/tmp/` 下，可清理，日志与明细保留。

release 绑定（verify_release.py 消费）：
    顶层 release_id（可 CLI --release-id 指定，未给为 null，不得用于正式 release 验收）、
    rules_sha256（rules_config.load_rules/rules_sha256，--rules 透传）、
    inputs 数组（role/path 绝对路径/sha256；原始官方文件以 official_input:<source> 独立
    成项，绝不列随后删除的沙盒副本）、status、errors/warnings、
    results_verified（仅全部结构化断言实际通过且无 STALE/其他 error 时为 true）、
    structure_only、result_consistency.details、logs_dir。

用法：
    python3 verify_clean_reproduction.py \\
        --support-zip support.zip --workspace MCM-Result \\
        --expect-problems 5 \\
        --official-input-root official/ --official-inputs official-inputs.json \\
        --expect-results expect-results.json \\
        --expect-value "1.391646" --release-id release-20260910

    # 只验结构/写入边界/官方输入，不跑求解与结果断言：
    python3 verify_clean_reproduction.py --support-zip ... --workspace ... --expect-problems 5 --structure-only

官方输入清单 schema：
    {"official_inputs": [{"source": "A题/附件1.xlsx",
                          "destination": "data/official/附件1.xlsx",
                          "sha256": "<64 hex>"}]}
    source 相对 --official-input-root；destination 相对沙盒根。两者都禁止绝对路径/..；
    destination 不得覆盖包内已有文件、不得写入 src/；条目不得重复。

预期结果清单 schema：见 result_assertions.py 模块 docstring。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
import zipfile
from pathlib import Path

sys.dont_write_bytecode = True  # 模板目录即源码树，import 产物不得落进去

TEMPLATES = Path(__file__).resolve().parent
LOG_FORMAT = "%Y%m%dT%H%M%S"
HEX64 = re.compile(r"^[0-9a-fA-F]{64}$")
OFFICIAL_TOP_KEYS = {"official_inputs"}


def _load_helper(name: str):
    """按文件路径加载同目录模块：脚本被复制进支撑包/独立调用时也能找到兄弟文件。"""
    import importlib.util

    spec = importlib.util.spec_from_file_location(name, TEMPLATES / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


result_assertions = _load_helper("result_assertions")
rules_config = _load_helper("rules_config")


class InputError(Exception):
    """输入/清单/边界问题，message 即结构化 error 文本，不带 traceback。"""


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def safe_relative(raw: object, *, what: str) -> str:
    """相对路径词法校验：禁止绝对/Windows 盘符/../空段；返回 posix 相对路径。"""
    if not isinstance(raw, str) or not raw.strip():
        raise InputError(f"PATH_INVALID {what}: 必须是非空字符串，实际 {raw!r}")
    normalized = raw.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:/", normalized):
        raise InputError(f"PATH_OUTSIDE_ROOT {what}: 不允许绝对路径 {raw!r}")
    parts = [p for p in normalized.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise InputError(f"PATH_OUTSIDE_ROOT {what}: 不允许 .. 或空路径 {raw!r}")
    return "/".join(parts)


def load_official_manifest(path: Path) -> list[dict]:
    """读取官方输入清单（运行前冻结）；加载/格式错误结构化报错。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise InputError(f"OFFICIAL_MANIFEST_UNREADABLE {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise InputError(f"OFFICIAL_MANIFEST_INVALID_JSON {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise InputError(f"OFFICIAL_MANIFEST_SCHEMA {path}: 必须是 JSON 对象")
    unknown = set(data) - OFFICIAL_TOP_KEYS
    if unknown:
        raise InputError(
            f"OFFICIAL_MANIFEST_SCHEMA {path}: 未知键 {sorted(unknown)}，只允许 {sorted(OFFICIAL_TOP_KEYS)}"
        )
    entries = data.get("official_inputs")
    if not isinstance(entries, list):
        raise InputError(f"OFFICIAL_MANIFEST_SCHEMA {path}: official_inputs 必须是数组")
    normalized = []
    seen_sources: set[str] = set()
    seen_destinations: set[str] = set()
    for index, item in enumerate(entries):
        where = f"official_inputs[{index}]"
        if not isinstance(item, dict):
            raise InputError(f"OFFICIAL_MANIFEST_SCHEMA {where}: 条目必须是对象")
        extra = set(item) - {"source", "destination", "sha256"}
        if extra:
            raise InputError(f"OFFICIAL_MANIFEST_SCHEMA {where}: 未知键 {sorted(extra)}")
        source = safe_relative(item.get("source"), what=f"{where}.source")
        destination = safe_relative(item.get("destination"), what=f"{where}.destination")
        digest = item.get("sha256")
        if not isinstance(digest, str) or not HEX64.match(digest):
            raise InputError(
                f"OFFICIAL_MANIFEST_SCHEMA {where}.sha256: 必须是 64 位十六进制，实际 {digest!r}"
            )
        if source in seen_sources:
            raise InputError(f"OFFICIAL_INPUT_DUPLICATE {where}: source 重复 {source!r}")
        if destination in seen_destinations:
            raise InputError(f"OFFICIAL_INPUT_DUPLICATE {where}: destination 重复 {destination!r}")
        seen_sources.add(source)
        seen_destinations.add(destination)
        normalized.append({"source": source, "destination": destination, "sha256": digest.lower()})
    return normalized


def stage_official_inputs(entries: list[dict], root: Path, sandbox: Path) -> list[dict]:
    """逐条核哈希并复制进沙盒；source/destination 均按解析后路径（含符号链接）做包含关系校验。"""
    staged = []
    root_resolved = root.resolve()
    sandbox_resolved = sandbox.resolve()
    src_resolved = (sandbox / "src").resolve()
    for entry in entries:
        where = f"{entry['source']} -> {entry['destination']}"
        source_resolved = (root / entry["source"]).resolve()
        if not source_resolved.is_relative_to(root_resolved):
            raise InputError(
                f"OFFICIAL_INPUT_OUTSIDE_ROOT {where}: 解析后路径逃出 --official-input-root（符号链接？）"
            )
        if not source_resolved.is_file():
            raise InputError(
                f"OFFICIAL_INPUT_MISSING {where}: 官方附件不存在于 --official-input-root 下。"
                "官方数据不进支撑包不等于复现不需要它；缺附件与程序错误分开报告"
            )
        actual = sha256_file(source_resolved)
        if actual != entry["sha256"]:
            raise InputError(
                f"OFFICIAL_INPUT_HASH_MISMATCH {where}: 期望 {entry['sha256']}，实际 {actual}。"
                "错误版本附件必须先于求解被拒绝，不得拿错数据跑出「差不多」的结果"
            )
        destination_resolved = (sandbox / entry["destination"]).resolve()
        if not destination_resolved.is_relative_to(sandbox_resolved):
            raise InputError(
                f"PATH_OUTSIDE_ROOT {where}: destination 解析后逃出沙盒（符号链接？）"
            )
        if destination_resolved.is_relative_to(src_resolved):
            raise InputError(
                f"OFFICIAL_INPUT_OVERWRITES_PACKAGE {where}: 不得写入 src/ 源码树"
            )
        if destination_resolved.exists():
            raise InputError(
                f"OFFICIAL_INPUT_OVERWRITES_PACKAGE {where}: 目标已存在于支撑包，"
                "覆盖源码/输入会让复现失去意义；换 destination 或修正支撑包"
            )
        destination_resolved.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_resolved, destination_resolved)
        staged.append({**entry, "path": str(source_resolved),
                       "bytes": destination_resolved.stat().st_size, "status": "OK"})
    return staged


def snapshot(directory: Path) -> set[str]:
    if not directory.is_dir():
        return set()
    return {p.name for p in directory.iterdir()}


def run(command: list[str], cwd: Path, timeout: int) -> tuple[int, str, str]:
    """返回 (exit, stdout, stderr)；完整流由调用方落盘，绝不截断后丢弃。"""
    try:
        proc = subprocess.run(
            command, cwd=cwd, capture_output=True, text=True, timeout=timeout
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout.decode() if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        stderr = exc.stderr.decode() if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return 124, stdout, stderr + f"\nTIMEOUT after {timeout}s"


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--support-zip", type=Path, required=True)
    parser.add_argument("--workspace", type=Path, required=True,
                        help="工作区根；日志/明细落 <workspace>/Intermediate-Outputs/clean-reproduction-<ts>-<id>/")
    parser.add_argument("--expect-problems", type=int, required=True,
                        help="论文实际问数；不传 run_all 只校验入口编号连续，防不住整体少一问")
    parser.add_argument("--official-input-root", type=Path, default=None,
                        help="官方原始附件根目录（与 --official-inputs 必须同时给）")
    parser.add_argument("--official-inputs", type=Path, default=None,
                        help="官方输入清单 JSON；相对路径以清单自身解析为准（与 cwd 无关）")
    parser.add_argument("--expect-results", type=Path, default=None,
                        help="预期结果清单 JSON：每问至少一条 expected 数值断言，路径以清单自身解析为准")
    parser.add_argument("--expect-value", action="append", default=[],
                        help="旧诊断：必须出现在 stdout 的关键字符串；不构成结果一致，结果一致只看 --expect-results")
    parser.add_argument("--rules", type=Path, default=None,
                        help="赛事/赛区规则覆写 JSON，透传 rules_config.load_rules 并记录 rules_sha256")
    parser.add_argument("--release-id", default=None,
                        help="release 绑定标识，原样写入报告；缺省为 null，不得用于正式 release 验收")
    parser.add_argument("--requirements", default="requirements.txt", help="依赖文件（默认：%(default)s）")
    parser.add_argument("--seed", type=int, default=20260910, help="随机种子（默认：%(default)s）")
    parser.add_argument("--state-dir", default="intermediate")
    parser.add_argument("--timeout", type=int, default=3600, help="复现步骤超时秒数")
    parser.add_argument("--structure-only", action="store_true",
                        help="只解压、装依赖、验证入口完整/官方输入/写入边界，不跑求解与结果断言")
    parser.add_argument("--keep", action="store_true", help="保留沙盒供排错（日志始终保留）")
    parser.add_argument("--output", type=Path, default=None,
                        help="报告 JSON 路径；默认 <logs_dir>/report.json")
    args = parser.parse_args()

    errors: list[str] = []
    warnings: list[str] = []
    steps: dict[str, object] = {}
    inputs: list[dict] = []
    logs_dir: Path | None = None
    result_consistency: dict[str, object] = {
        "mode": "none",
        "consistent": False,
        "note": "未执行结构化结果断言",
    }
    report: dict[str, object] = {
        "schema_version": 2,
        "release_id": args.release_id,
        "rules_sha256": None,
        "generated_at": time.strftime(LOG_FORMAT),
        "support_zip": str(args.support_zip.expanduser().resolve()),
        "expect_problems": args.expect_problems,
        "structure_only": args.structure_only,
        "results_verified": False,
        "inputs": inputs,
        "steps": steps,
        "result_consistency": result_consistency,
        "logs_dir": None,
        "errors": errors,
        "warnings": warnings,
    }
    workspace_resolved = args.workspace.expanduser().resolve()

    # 早失败只发报告、不写日志目录；进入复现阶段后统一走 finalize 保留证据。
    support_zip = args.support_zip.expanduser().resolve()
    if args.expect_problems < 1:
        errors.append(f"EXPECT_PROBLEMS_INVALID 论文问数必须 >=1，实际 {args.expect_problems}")
    if not support_zip.is_file():
        errors.append(f"SUPPORT_ZIP_MISSING {support_zip}")
    if (args.official_input_root is None) != (args.official_inputs is None):
        errors.append(
            "OFFICIAL_ARGS_INCOMPLETE --official-input-root 与 --official-inputs 必须同时提供"
            "（清单给哈希与目的路径，根目录给实际文件，缺一不可）"
        )

    if not errors:
        try:
            rules = rules_config.load_rules(args.rules)
            report["rules_sha256"] = rules_config.rules_sha256(rules)
        except ValueError as exc:
            errors.append(f"RULES_CONFIG_INVALID {exc}")
        except Exception as exc:  # rules_config 由他人维护，任何意外都结构化
            errors.append(f"RULES_CONFIG_ERROR {type(exc).__name__}: {exc}")

    official_manifest_sha = expect_manifest_sha = None
    official_manifest_path = expect_manifest_path = None
    official_entries: list[dict] = []
    frozen_manifest: dict | None = None
    official_root: Path | None = None

    if not errors:
        inputs.append({"role": "support_zip", "path": str(support_zip),
                       "sha256": sha256_file(support_zip)})

    if not errors and args.official_inputs is not None:
        official_manifest_path = args.official_inputs.expanduser().resolve()  # 以清单自身解析为准，与 cwd 无关
        try:
            official_entries = load_official_manifest(official_manifest_path)
        except InputError as exc:
            errors.append(str(exc))
        else:
            official_manifest_sha = sha256_file(official_manifest_path)
            inputs.append({
                "role": "official_inputs_manifest",
                "path": str(official_manifest_path),
                "sha256": official_manifest_sha,
            })
            official_root = args.official_input_root.expanduser().resolve()
            if not official_root.is_dir():
                errors.append(f"OFFICIAL_ROOT_MISSING --official-input-root 不是目录：{official_root}")

    if not errors and args.expect_results is not None:
        expect_manifest_path = args.expect_results.expanduser().resolve()  # 以清单自身解析为准，与 cwd 无关
        try:
            # 运行前一次性读取并冻结；此后 frozen_manifest 只读，程序不改期望
            frozen_manifest = result_assertions.load_and_validate(
                expect_manifest_path, expect_problems=args.expect_problems
            )
        except result_assertions.AssertionFailure as exc:
            errors.append(str(exc))
        else:
            expect_manifest_sha = sha256_file(expect_manifest_path)
            inputs.append({
                "role": "expect_results_manifest",
                "path": str(expect_manifest_path),
                "sha256": expect_manifest_sha,
            })

    if not args.structure_only and frozen_manifest is None and not errors:
        errors.append(
            "NO_STRUCTURED_ASSERTIONS 完整复现必须传 --expect-results 且每问至少一条 expected 数值断言："
            "跑通不等于结果一致，stdout 字符串匹配只是旧诊断。"
            "只想排错结构请加 --structure-only"
        )

    if errors:
        report["status"] = "FAIL"
        return finalize(report, args.output, workspace_resolved, logs_dir, 1)

    try:
        logs_dir = workspace_resolved / "Intermediate-Outputs" / (
            "clean-reproduction-" + time.strftime(LOG_FORMAT) + "-" + uuid.uuid4().hex[:8]
        )
        logs_dir.mkdir(parents=True, exist_ok=False)
        tmp_root = workspace_resolved / "Intermediate-Outputs" / "tmp"
        tmp_root.mkdir(parents=True, exist_ok=True)
        workdir = Path(tempfile.mkdtemp(prefix="clean-repro-", dir=tmp_root))
    except OSError as exc:
        errors.append(f"WORKSPACE_UNUSABLE 无法在工作区建日志/临时目录：{exc}")
        report["status"] = "FAIL"
        return finalize(report, args.output, workspace_resolved, None, 1)
    report["logs_dir"] = str(logs_dir)

    # sandbox 的父目录用来检测越界写入：支撑包脚本只应写进 sandbox 自身。
    sandbox = workdir / "support"
    sandbox.mkdir()
    staged: list[dict] = []
    try:
        with zipfile.ZipFile(support_zip) as archive:
            bad = archive.testzip()
            if bad:
                errors.append(f"ZIP_CORRUPT 首个损坏条目：{bad}")
                return finalize(report, args.output, workspace_resolved, logs_dir, 1)
            archive.extractall(sandbox)
        files = [p for p in sandbox.rglob("*") if p.is_file()]
        steps["extract"] = {"status": "OK", "files": len(files)}

        # 官方输入注入（先于入口校验与求解：错版本附件不得进入任何计算）
        if official_entries:
            try:
                staged = stage_official_inputs(official_entries, official_root, sandbox)
            except InputError as exc:
                errors.append(str(exc))
                return finalize(report, args.output, workspace_resolved, logs_dir, 1)
            steps["official_inputs"] = staged
            # 原始官方文件以独立 role 进 inputs（绝对路径+已核验哈希），不列沙盒临时副本
            for item in staged:
                inputs.append({
                    "role": f"official_input:{item['source']}",
                    "path": item["path"],
                    "sha256": item["sha256"],
                })

        # 入口完整性：论文有几问，src/ 就该有几个入口
        entries = sorted(p.stem for p in (sandbox / "src").glob("p*.py")) if (sandbox / "src").is_dir() else []
        steps["entrypoints"] = {"found": entries, "expected": args.expect_problems}
        if len(entries) != args.expect_problems:
            errors.append(
                f"ENTRYPOINT_SHORTFALL src/ 下有 {len(entries)} 个问题入口 {entries}，"
                f"论文有 {args.expect_problems} 问。缺少必要源程序是格式规范第五条的取消资格红线"
            )

        requirements = sandbox / args.requirements
        if not requirements.is_file():
            errors.append(f"REQUIREMENTS_MISSING 支撑包缺 {args.requirements}")
            return finalize(report, args.output, workspace_resolved, logs_dir, 1)

        venv = sandbox / ".venv"
        venv_cmd = [sys.executable, "-m", "venv", str(venv)]
        code, out, err = run(venv_cmd, sandbox, 300)
        write_step_log(logs_dir, "venv", venv_cmd, code, out, err, steps)
        if code != 0:
            errors.append(f"VENV_FAILED {(out + err)[-500:]}")
            return finalize(report, args.output, workspace_resolved, logs_dir, 1)
        python = venv / "bin" / "python"
        if not python.exists():
            python = venv / "Scripts" / "python.exe"
        install_cmd = [str(python), "-m", "pip", "install", "-q", "-r", str(requirements)]
        code, out, err = run(install_cmd, sandbox, 900)
        write_step_log(logs_dir, "pip_install", install_cmd, code, out, err, steps)
        if code != 0:
            errors.append(f"INSTALL_FAILED 评委装不上依赖即等同程序不能运行：{(out + err)[-800:]}")
            return finalize(report, args.output, workspace_resolved, logs_dir, 1)

        # 断言求值时的受保护位置（解析后包含关系，含符号链接）：源码、venv、官方输入
        protected = [(sandbox / "src").resolve(), venv.resolve()]
        protected += [(sandbox / item["destination"]).resolve() for item in staged]

        # 写入边界快照（sandbox 父目录）：只应写进 sandbox 自身
        before = snapshot(workdir)

        if args.structure_only:
            # 只加载入口做完整性校验，不执行求解
            check_cmd = [
                str(python), "-c",
                "import sys; sys.argv=['run_all.py','--all','--expect-problems',"
                f"'{args.expect_problems}']; "
                "import importlib.util,pathlib; "
                "spec=importlib.util.spec_from_file_location('ra','run_all.py'); "
                "m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m); "
                f"print('[ENTRYPOINTS]', m._problem_numbers(True, None, {args.expect_problems}))",
            ]
            code, out, err = run(check_cmd, sandbox, 120)
            write_step_log(logs_dir, "structure_check", check_cmd, code, out, err, steps)
            log = out + err
            if code != 0:
                errors.append(f"STRUCTURE_CHECK_FAILED exit={code}；入口加载失败按「程序不能运行」处理")
        else:
            # 预置结果处理：隔离保留作交付参考，本次复现必须重生成并核对，旧文件不得冒充。
            # 隔离目标指向源码/输入/越界（含符号链接）时**停止运行**，不是记 error 后继续。
            quarantine = workdir / "quarantine"
            quarantine.mkdir()
            quarantined: list[str] = []
            sandbox_resolved = sandbox.resolve()
            for assertion in frozen_manifest["assertions"]:
                target = sandbox / assertion["path"]
                if not (target.exists() or target.is_symlink()):
                    continue
                resolved_target = target.resolve()
                hits_protected = any(
                    resolved_target == p or resolved_target.is_relative_to(p) for p in protected
                )
                if (not resolved_target.is_relative_to(sandbox_resolved)
                        or hits_protected or not target.is_file() or target.is_symlink()):
                    errors.append(
                        f"OUTPUT_QUARANTINE_REFUSED 断言目标 {assertion['path']} 指向源码/输入/越界"
                        "（或非常规文件），已停止运行：请人工核实该文件性质后再复现"
                    )
                    return finalize(report, args.output, workspace_resolved, logs_dir, 1)
                parked = quarantine / f"{len(quarantined):03d}_{assertion['path'].replace('/', '__')}"
                shutil.move(str(target), parked)
                quarantined.append(assertion["path"])
            if quarantined:
                steps["preexisting_outputs_quarantined"] = {
                    "paths": quarantined,
                    "quarantine": str(quarantine),
                    "note": "预置结果已保留作交付参考；本次复现隔离后重生成并核对，"
                            "旧文件不得冒充新结果（info，非缺陷）",
                }

            command = [str(python), "run_all.py", "--all", "--seed", str(args.seed),
                       "--state-dir", args.state_dir, "--expect-problems", str(args.expect_problems)]
            started = time.time()
            code, out, err = run(command, sandbox, args.timeout)
            write_step_log(logs_dir, "run_all", command, code, out, err, steps,
                           extra={"wall_s": round(time.time() - started, 1)})
            log = out + err
            if code != 0:
                errors.append(f"RUN_ALL_FAILED exit={code}；这是「程序不能运行」红线")

            # [DONE] 行必须报出实际运行的问数，且与论文一致
            if "[DONE]" in log:
                done_line = [ln for ln in log.splitlines() if "[DONE]" in ln][-1]
                steps["done_line"] = done_line
                if f"运行 {args.expect_problems} 问" not in done_line:
                    errors.append(
                        f"PROBLEM_COUNT_MISMATCH [DONE] 行未报出 {args.expect_problems} 问：{done_line}"
                    )
            else:
                errors.append("NO_DONE_MARKER 复现未跑到 [DONE]，不能视为跑通")

            # 旧诊断：stdout 字符串匹配（不构成结果一致）
            missing_values = [v for v in args.expect_value if v not in log]
            steps["expect_value_stdout"] = {"checked": args.expect_value, "missing": missing_values}
            if missing_values:
                warnings.append(
                    f"STDOUT_VALUE_MISSING 旧诊断：stdout 中找不到 {missing_values}；"
                    "结果一致性以结构化断言为准"
                )

            # 结构化结果断言：只认隔离后新生成的文件；求值期间文件被改报 STALE
            assertion_targets = sorted({a["path"] for a in frozen_manifest["assertions"]})
            pre_hashes = {
                p: sha256_file(sandbox / p) for p in assertion_targets if (sandbox / p).is_file()
            }
            details = result_assertions.evaluate(frozen_manifest, sandbox, protected=protected)
            for p, digest in pre_hashes.items():
                current = sandbox / p
                if not current.is_file() or sha256_file(current) != digest:
                    errors.append(
                        f"OUTPUT_STALE_DURING_CHECK {p}: 断言求值期间文件被改动/删除，"
                        "报 STALE 而非采纳新内容"
                    )
            assertion_errors = [d["error"] for d in details if d["status"] != "PASS"]
            for message in assertion_errors:
                errors.append(message)
            report["results_verified"] = code == 0 and not assertion_errors
            result_consistency.update({
                "mode": "structured",
                "consistent": report["results_verified"],
                "assertions_total": len(details),
                "assertions_failed": len(assertion_errors),
                "details": details,
                "note": (
                    "结构化断言全部通过：本次新生成结果与论文一致"
                    if report["results_verified"]
                    else "不一致：见 errors 与 details；stdout 字符串匹配不构成结果一致"
                ),
            })
            (logs_dir / "assertion-details.json").write_text(
                json.dumps(details, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )

            # 运行期间清单被改：报 STALE（冻结以运行前读取的哈希为准），不是只换新哈希
            for label, manifest_file, recorded in (
                ("EXPECT_RESULTS_STALE", expect_manifest_path, expect_manifest_sha),
                ("OFFICIAL_MANIFEST_STALE", official_manifest_path, official_manifest_sha),
            ):
                if manifest_file is not None and recorded is not None:
                    if not manifest_file.is_file() or sha256_file(manifest_file) != recorded:
                        errors.append(
                            f"{label} 清单在运行期间被改动/删除；复现结论按运行前冻结的"
                            f"哈希 {recorded} 解释，新旧内容差异须人工核对"
                        )

        # 越界写入检查
        after = snapshot(workdir)
        escaped = sorted(after - before - {"support", "quarantine"})
        steps["write_boundary"] = {"escaped": escaped}
        if escaped:
            errors.append(
                f"WRITE_ESCAPED_SANDBOX 复现过程在解压目录**之外**创建了 {escaped}。"
                "支撑包脚本常用 Path(__file__).parents[1] 定位输出目录——在工作区指向"
                "MCM-Result/，在支撑包里却指向评委的下载/桌面目录。绝对路径检查查不到"
                "这种相对路径逃逸；输出目录必须自锚到脚本所在目录或走显式参数"
            )
    finally:
        if args.keep:
            report["workdir"] = str(workdir)
        else:
            shutil.rmtree(workdir, ignore_errors=True)

    # results_verified 收紧：仅全部结构化断言实际通过且全程无 error（含 STALE/越界）时为 true
    if errors:
        report["results_verified"] = False
        result_consistency["consistent"] = False
        if result_consistency.get("mode") == "structured":
            result_consistency["note"] = "存在 error，results_verified 收紧为 false；见 errors 与 details"
    return finalize(report, args.output, workspace_resolved, logs_dir, 1 if errors else 0)


def write_step_log(logs_dir: Path, name: str, command: list[str], code: int,
                   stdout: str, stderr: str, steps: dict, extra: dict | None = None) -> None:
    """每步完整 stdout/stderr 与实际命令落盘；日志保留，清理环境不影响证据。"""
    step = {"command": command, "exit": code, "stdout_log": f"logs/{name}.stdout.log",
            "stderr_log": f"logs/{name}.stderr.log", **(extra or {})}
    (logs_dir / "logs").mkdir(exist_ok=True)
    (logs_dir / "logs" / f"{name}.stdout.log").write_text(stdout, encoding="utf-8")
    (logs_dir / "logs" / f"{name}.stderr.log").write_text(stderr, encoding="utf-8")
    steps[name] = step


def finalize(report: dict, output: Path | None, workspace: Path, logs_dir: Path | None, code: int) -> int:
    report["status"] = "FAIL" if report["errors"] else (
        "PASS_WITH_WARNINGS" if report["warnings"] else "PASS"
    )
    if output is None and logs_dir is not None:
        output = logs_dir / "report.json"
    if output is None:
        try:
            fallback = workspace / "Intermediate-Outputs" / (
                "clean-reproduction-" + time.strftime(LOG_FORMAT) + "-" + uuid.uuid4().hex[:8]
            )
            fallback.mkdir(parents=True, exist_ok=True)
            output = fallback / "report.json"
            report["logs_dir"] = str(fallback)
        except OSError:
            output = None
    if output is not None:
        report["report_path"] = str(output)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if output is not None:
        try:
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(text + "\n", encoding="utf-8")
        except OSError as exc:
            print(f"REPORT_WRITE_FAILED {output}: {exc}", file=sys.stderr)
            code = 1
    print(text)
    return code


if __name__ == "__main__":
    sys.exit(main())
