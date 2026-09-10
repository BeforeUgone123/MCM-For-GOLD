#!/usr/bin/env python3
"""按 adversarial-gates.md 五、建立交付物分层目录，并做提交前的物理校验。

存在的理由：那一节只用文本描述了 submission/staging/print/archive 四层结构，
既没有脚本也没有机检。2025A 演练的实测结果是——四个目录一个都没建，产物平铺在
deliverables/ 下，终检清单里的路径全部落空，而没有任何检查发现这一点。
文档描述的结构如果既不能执行也不被校验，它就不会存在。

同时修掉一个实测缺陷：用系统 zip 打包含中文名的文件时，未设 UTF-8 标志位，
评委解压会看到「AI 工�?�使�?�详�??.pdf」这样的乱码。Python zipfile 对非 ASCII
文件名会自动置 bit 11，故本脚本重新打包而不是沿用既有 zip。

幂等：重复运行只覆盖生成物，不触碰源文件。冻结件一律复制，不移动。

AI 披露必须显式解决：--ai-used/--no-ai-used 或规则配置 disclosure.ai_used；
缺省配置为 null（未声明），未声明即 FAIL，不把「未知」静默当「未使用」。
CLI 声明会合入生效配置并参与 rules_sha256，报告可据此区分。

用法：
    python3 build_deliverables.py \\
        --workspace MCM-Result \\
        --submission-pdf MCM-Result/Paper-Outputs/paper/main_submission.pdf \\
        --support-src MCM-Result/Paper-Outputs/deliverables/_support_src \\
        --print-pdf MCM-Result/Paper-Outputs/paper/main.pdf \\
        --extra MCM-Result/Paper-Outputs/deliverables/result1.xlsx \\
        --ai-used
    # 赛区/赛事覆写规则（与内置 rules-cumcm-2026.json 深合并）：
    python3 build_deliverables.py ... --rules region.json
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

try:
    from rules_config import load_rules, rules_sha256
except ModuleNotFoundError:  # 被 importlib 不带脚本目录加载时（测试探针）补一次路径
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from rules_config import load_rules, rules_sha256

# 不进 support.zip 的系统产物、版本库、环境与凭据。危险项同时报错。
PRIVATE_NAMES = {".git", ".venv", "venv", ".svn", ".hg", ".env", "node_modules"}
EXCLUDE_NAMES = {".DS_Store", "__pycache__", ".ipynb_checkpoints"} | PRIVATE_NAMES
EXCLUDE_SUFFIXES = {".aux", ".log", ".out", ".toc", ".synctex.gz", ".pyc"}
# 台账类文件归 archive/，不随提交包上传。
ARCHIVE_PATTERNS = (
    "STATE.md", "DECISIONS.md", "RESULTS.md", "RISKS.md", "SOURCES.md",
    "HUMAN_SIGNOFFS.md", "AI_USAGE.md", "SKILL_USAGE.md", "FREEZE_CHANGE_LOG.md",
)


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def is_noise(path: Path) -> bool:
    if path.name in EXCLUDE_NAMES or path.name.startswith("._"):
        return True
    if path.suffix.lower() in EXCLUDE_SUFFIXES:
        return True
    return any(part in EXCLUDE_NAMES for part in path.parts)


def visible_files(root: Path) -> list[Path]:
    return sorted(
        path for path in root.rglob("*")
        if path.is_file() and not is_noise(path.relative_to(root))
    )


def verify_pdf_readable(path: Path) -> dict[str, object]:
    """PDF 可读性的实证核验：文件头只是门槛，必须再经一个真实解析器回读。

    pdftotext → pdfinfo → pypdf/PyPDF2 依次兜底；全部不可用时 verified=False，
    调用方只能报 UNVERIFIED，不得只凭 %PDF- 文件头声称「可读」。
    """
    result: dict[str, object] = {"verified": False, "method": None, "error": None}
    try:
        with path.open("rb") as handle:
            head = handle.read(1024)
    except OSError as exc:
        result["error"] = str(exc)
        return result
    if b"%PDF-" not in head:
        result["error"] = "文件头缺少 %PDF- 标记，不是 PDF"
        return result
    if shutil.which("pdftotext"):
        proc = subprocess.run(
            ["pdftotext", str(path), "-"], capture_output=True, check=False
        )
        if proc.returncode != 0:
            result["error"] = "pdftotext 回读失败，PDF 不可读"
        else:
            result.update(verified=True, method="pdftotext")
        return result
    if shutil.which("pdfinfo"):
        proc = subprocess.run(
            ["pdfinfo", str(path)], capture_output=True, check=False
        )
        if proc.returncode != 0 or b"Pages:" not in proc.stdout:
            result["error"] = "pdfinfo 回读失败，PDF 不可读"
        else:
            result.update(verified=True, method="pdfinfo")
        return result
    for module_name in ("pypdf", "PyPDF2"):
        try:
            module = importlib.import_module(module_name)
        except ImportError:
            continue
        try:
            reader = module.PdfReader(str(path))
            len(reader.pages)
        except Exception as exc:  # 解析器存在但文件坏：这是可读性 verdict，不是环境问题
            result["error"] = f"{module_name} 解析失败：{exc}"
            return result
        result.update(verified=True, method=module_name)
        return result
    return result


def check_ai_detail(
    rules: dict,
    ai_used: bool | None,
    staging: Path,
    zip_target: Path,
    errors: list[str],
    warnings: list[str],
) -> dict[str, object]:
    """AI 使用声明与详情文件的物理核验（F01）。

    名称以规则配置 disclosure.ai_detail_file 为唯一来源（官网现行 HTML 第 4 条：
    「AI工具使用详情.pdf」，AI 后无空格）。「文档里写过这个名字」不等于包里有
    正确文件——这里核对的是 staging 实物与最终 ZIP 条目，且拒绝仅差空格的错名。
    ai_used=None 是未声明：最终提交前必须显式解决，一律 FAIL。
    """
    detail_name = rules.get("disclosure", {}).get("ai_detail_file", "")
    check: dict[str, object] = {
        "declared_ai_used": ai_used,
        "expected_name": detail_name,
        "status": "SKIPPED",
    }
    errors_before = len(errors)
    if not detail_name:
        errors.append("RULES_CONFIG_INVALID 规则配置缺 disclosure.ai_detail_file")
        return check

    staged = staging / detail_name
    # 仅差空白字符的错名（如实测的「AI 工具使用详情.pdf」）：逐字符相同才合规。
    wrong_variants = [
        path.relative_to(staging).as_posix()
        for path in staging.rglob("*")
        if path.is_file() and path.name != detail_name
        and "".join(path.name.split()) == detail_name
    ]
    if wrong_variants:
        errors.append(
            "AI_DETAIL_NAME_WRONG 支撑材料中文件名不准确："
            + ", ".join(wrong_variants)
            + f"。官方第 4 条指定「{detail_name}」（AI 后无空格），逐字符一致才合规"
        )

    if ai_used is None:
        if staged.is_file() or wrong_variants:
            errors.append(
                "AI_DETAIL_PRESENT_BUT_UNDECLARED 支撑材料含 AI 详情文件，"
                "但本题未显式声明是否使用 AI；先解决披露口径再打包"
            )
        else:
            errors.append(
                "AI_USAGE_UNDECLARED 未声明是否使用 AI（--ai-used/--no-ai-used，或"
                "规则配置 disclosure.ai_used）；最终提交必须显式解决，"
                "不得把「未知」静默当「未使用」"
            )
        check["status"] = "UNDECLARED"
        return check

    if ai_used is False:
        if staged.is_file() or wrong_variants:
            errors.append(
                "AI_DETAIL_PRESENT_BUT_DECLARED_UNUSED 声明未使用 AI，"
                f"支撑材料却含 {detail_name}；披露口径必须一致，二选一修正"
            )
            check["status"] = "FAIL"
        else:
            check["status"] = "NOT_REQUIRED"
        return check

    # ai_used is True
    if not staged.is_file():
        errors.append(
            f"AI_DETAIL_MISSING 声明使用了 AI，支撑材料缺 {detail_name}（AI 规定第 4 条）"
        )
        check["status"] = "FAIL"
        return check

    readability = verify_pdf_readable(staged)
    check["readability_method"] = readability["method"]
    if readability["error"]:
        errors.append(f"AI_DETAIL_UNREADABLE {detail_name} 不可读：{readability['error']}")
    elif not readability["verified"]:
        warnings.append(
            f"AI_DETAIL_READABILITY_UNVERIFIED 本机无 pdftotext/pdfinfo/PDF 解析库，"
            f"{detail_name} 只通过文件头检查，可读性未实证；不得据此声称「可读 PDF 已核验」"
        )

    if not zip_target.is_file():
        errors.append(f"AI_DETAIL_ZIP_MISSING 支撑包不存在，无法核对 ZIP 条目：{zip_target}")
    else:
        with zipfile.ZipFile(zip_target) as archive_zip:
            names = archive_zip.namelist()
            if detail_name not in names:
                errors.append(
                    f"AI_DETAIL_ZIP_MISSING 支撑包 ZIP 内无准确路径 {detail_name}；"
                    "「文档包含名称」不等于「包里有正确文件」"
                )
            else:
                payload = archive_zip.read(detail_name)
                if hashlib.sha256(payload).hexdigest() != sha256_of(staged):
                    errors.append(
                        f"AI_DETAIL_ZIP_DRIFT ZIP 内的 {detail_name} 与 staging 实物哈希不一致"
                    )
                elif b"%PDF-" not in payload[:1024]:
                    errors.append(f"AI_DETAIL_ZIP_UNREADABLE ZIP 内的 {detail_name} 不是可读 PDF")
    check["staged"] = detail_name
    if len(errors) > errors_before:
        check["status"] = "FAIL"
    elif not readability["verified"]:
        check["status"] = "UNVERIFIED"
    else:
        check["status"] = "OK"
    return check


def slot_target(root: Path, entry: dict, errors: list[str]) -> Path | None:
    """槽位写入目标：先建父目录再 resolve，确认真实路径仍在交付根之内。

    词法检查挡不住 symlink：root/submission 若是指向别处的链接，复制会写到
    交付根外。只在实际写入前解析这几个路径，不做泛化扫描。
    """
    relative = entry["path"]
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    resolved_root = root.resolve()
    resolved_target = target.resolve()
    try:
        resolved_target.relative_to(resolved_root)
    except ValueError:
        errors.append(
            f"SLOT_TARGET_ESCAPES_ROOT {relative} 经符号链接解析到交付根之外："
            f"{resolved_target}；拒绝写入"
        )
        return None
    return resolved_target


def resolve_slot_sources(
    rules: dict,
    args: argparse.Namespace,
    errors: list[str],
) -> dict[str, Path | None]:
    """为每个附件槽位解析唯一装配源。

    support 槽位一律由脚本从 staging 生成（外部成品会绕开 staging 一致性链）；
    其余槽位接受三种来源且必须恰好一种：--submission-pdf（仅 paper）、
    --slot role=路径、规则槽位 source（相对 --workspace）。缺传、未知 role、
    多来源冲突、源文件不存在都是 FAIL——不能要求人预放交付目录才能通过。
    """
    sources: dict[str, Path | None] = {}
    overrides: dict[str, Path] = {}
    for item in args.slot:
        role, separator, raw = item.partition("=")
        if not separator or not role.strip() or not raw.strip():
            errors.append(f"SLOT_SPEC_INVALID --slot 须为 role=路径：{item!r}")
            continue
        role = role.strip()
        known = {entry.get("slot") for entry in rules["attachment_slots"]}
        if role not in known:
            errors.append(f"UNKNOWN_SLOT_ROLE --slot 引用了规则配置外的槽位：{role}")
            continue
        if role in overrides:
            errors.append(f"SLOT_SOURCE_CONFLICT --slot {role} 重复指定")
            continue
        overrides[role] = Path(raw.strip())

    for entry in rules["attachment_slots"]:
        role = entry["slot"]
        candidates: list[tuple[str, Path]] = []
        if role == "paper" and args.submission_pdf is not None:
            candidates.append(("--submission-pdf", args.submission_pdf))
        if role in overrides:
            candidates.append(("--slot", overrides[role]))
        if entry.get("source"):
            candidates.append(("rules source", args.workspace / entry["source"]))
        if role == "support":
            if candidates:
                errors.append(
                    f"SLOT_SOURCE_CONFLICT support 槽位由脚本从 staging 生成，"
                    f"不接受外部成品：{[origin for origin, _ in candidates]}"
                )
            sources[role] = None
            continue
        if not candidates:
            errors.append(
                f"SLOT_SOURCE_MISSING 槽位 {role} 未指定装配源"
                + ("（--submission-pdf、--slot paper=路径或规则 source 三选一）"
                   if role == "paper" else "（--slot 或规则 source 二选一）")
            )
            continue
        if len(candidates) > 1:
            errors.append(
                f"SLOT_SOURCE_CONFLICT 槽位 {role} 有多个装配来源："
                f"{[origin for origin, _ in candidates]}；同一槽位只能有一种来源"
            )
            continue
        origin, source = candidates[0]
        if not source.is_file():
            errors.append(f"SLOT_SOURCE_MISSING 槽位 {role} 的装配源不存在（{origin}）：{source}")
            continue
        sources[role] = source
    return sources


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--workspace", type=Path, default=Path("MCM-Result"))
    parser.add_argument("--submission-pdf", type=Path, default=None,
                        help="提交版论文（paper 槽位的装配源之一），首页须为摘要页")
    parser.add_argument("--slot", action="append", default=[], metavar="role=路径",
                        help="附件槽位装配源（可多次）：role 必须在规则配置的 attachment_slots 中；"
                             "support 槽位由脚本从 staging 生成，不接受外部成品")
    parser.add_argument("--support-src", type=Path, required=True,
                        help="支撑材料源目录：README、requirements、run_all.py、src/、data/、figures/、intermediate/ 等")
    parser.add_argument("--print-pdf", type=Path, default=None,
                        help="纸质版（含承诺书与编号页）；缺省时 print/ 留空并记 warning")
    parser.add_argument("--artifact-src", type=Path, action="append", default=[],
                        help="权威结果产物目录（可多次），如 Paper-Outputs/results；按文件名比对支撑包中的同名文件")
    parser.add_argument("--code-src", type=Path, default=None,
                        help="代码权威源目录（如 Data-Scripts/）。给出时逐文件比对 staging 里的同名"
                             "代码，不一致即 error——支撑包与工作区各存一份代码、靠手工同步，"
                             "正是格式规范第十一条「支撑材料与论文不相符」的温床")
    parser.add_argument("--extra", type=Path, nargs="*", default=[],
                        help="额外随支撑包提交的文件，如 result1.xlsx")
    parser.add_argument("--archive-src", type=Path, nargs="*", default=[],
                        help="台账目录；其中的过程文件复制进 archive/，不进提交包")
    parser.add_argument("--rules", type=Path, default=None,
                        help="生效规则配置 JSON（与内置 rules-cumcm-2026.json 深合并）。"
                             "优先级：命令行显式参数 > --rules 文件 > 内置默认")
    parser.add_argument("--ai-used", action=argparse.BooleanOptionalAction, default=None,
                        help="显式声明本题是否使用 AI；缺省读规则配置 disclosure.ai_used。"
                             "声明使用时核验支撑包内 AI 详情的准确文件名与可读 PDF")
    parser.add_argument("--output", type=Path, default=None, help="清单 JSON 落盘路径")
    args = parser.parse_args()

    errors: list[str] = []
    warnings: list[str] = []
    root = args.workspace / "Paper-Outputs" / "deliverables"

    try:
        rules = load_rules(args.rules)
    except ValueError as exc:
        emit({"status": "FAIL", "errors": [f"RULES_CONFIG_INVALID {exc}"],
              "warnings": warnings}, args.output)
        return 1
    # 是否使用 AI 只能来自显式声明：CLI 参数优先，其次规则配置；缺省配置为
    # null（未声明），未声明在 check_ai_detail 一律 FAIL——不得把未知静默当未使用。
    # CLI 声明合入生效配置并参与 rules_sha256，报告可据此区分不同声明。
    ai_used = args.ai_used if args.ai_used is not None else rules.get("disclosure", {}).get("ai_used")
    if args.ai_used is not None:
        rules.setdefault("disclosure", {})["ai_used"] = args.ai_used

    if not args.support_src.is_dir():
        errors.append(f"SUPPORT_SRC_MISSING 支撑材料源目录不存在：{args.support_src}")

    # 槽位装配源解析：缺传、未知 role、多来源冲突、源缺失都直接 FAIL
    slot_sources = resolve_slot_sources(rules, args, errors)
    if errors:
        emit({"status": "FAIL", "errors": errors, "warnings": warnings}, args.output)
        return 1

    for path in sorted(args.support_src.rglob("*")):
        relative = path.relative_to(args.support_src)
        if any(part in EXCLUDE_NAMES for part in relative.parts[:-1]):
            continue
        if path.name in PRIVATE_NAMES:
            errors.append(f"PRIVATE_SUPPORT_ENTRY 已排除版本库/环境/凭据：{relative}")
        elif path.is_dir() and path.name.startswith(".") and path.name not in EXCLUDE_NAMES:
            errors.append(f"HIDDEN_SUPPORT_DIRECTORY 未知隐藏目录：{relative}；须人工检查并移出支撑材料")

    submission = root / "submission"
    staging = root / "staging" / "support"
    print_dir = root / "print"
    archive = root / "archive"
    for directory in (submission, staging, print_dir, archive):
        directory.mkdir(parents=True, exist_ok=True)

    # --- staging/support：重建为源目录的干净副本 ---
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)
    copied = 0
    for path in visible_files(args.support_src):
        if any(part.startswith(".") for part in path.relative_to(args.support_src).parts[:-1]):
            continue
        target = staging / path.relative_to(args.support_src)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        copied += 1
    for extra in args.extra:
        if not extra.is_file():
            warnings.append(f"EXTRA_MISSING 跳过不存在的附加文件：{extra}")
            continue
        shutil.copy2(extra, staging / extra.name)
        copied += 1

    # --- 代码同源核验 ---
    code_check: dict[str, object] | None = None
    if args.code_src is not None:
        if not args.code_src.is_dir():
            errors.append(f"CODE_SRC_MISSING 代码源目录不存在：{args.code_src}")
        else:
            drifted, checked = [], 0
            for staged in staging.rglob("*"):
                if not staged.is_file() or staged.suffix.lower() not in {".py", ".r", ".m"}:
                    continue
                origin = args.code_src / staged.relative_to(staging)
                if not origin.is_file():
                    warnings.append(
                        f"CODE_NOT_IN_SOURCE 支撑包有而代码源没有：{staged.relative_to(staging)}"
                    )
                    continue
                checked += 1
                if sha256_of(origin) != sha256_of(staged):
                    drifted.append(staged.relative_to(staging).as_posix())
            if drifted:
                errors.append(
                    "CODE_DRIFT 支撑包中的代码与代码源不一致："
                    + ", ".join(drifted)
                    + "。论文附录嵌入的是代码源，支撑包发出去的是另一份，评委对不上即"
                    "触发格式规范第十一条"
                )
            code_check = {"checked": checked, "drifted": drifted}

    # --- 数据产物同源核验 ---
    # code_check 只比 .py/.r/.m，且只在 --code-src 里找对应文件。但对「把结果填进官方
    # 模板」这类题（2025D 要交 8 个 result*.xlsx），**结果文件才是核心交付物**：
    # 模型改了、结果重新导出了，若忘记重新打包，支撑包里就是旧数据——评委拿到的数字
    # 与论文对不上，正是格式规范第十一条。这类文件不在代码目录下，故单开一个参数。
    artifact_check: dict[str, object] | None = None
    if args.artifact_src:
        drifted_art, checked_art, missing_art = [], 0, []
        for source_dir in args.artifact_src:
            if not source_dir.is_dir():
                errors.append(f"ARTIFACT_SRC_MISSING 产物源目录不存在：{source_dir}")
                continue
            for origin in visible_files(source_dir):
                relative = origin.relative_to(source_dir).as_posix()
                staged_matches = [q for q in visible_files(staging)
                                  if q.name == origin.name]
                if not staged_matches:
                    missing_art.append(relative)
                    continue
                checked_art += 1
                if sha256_of(origin) != sha256_of(staged_matches[0]):
                    drifted_art.append(relative)
        if drifted_art:
            errors.append(
                "ARTIFACT_DRIFT 支撑包中的结果文件与权威产物不一致："
                + ", ".join(drifted_art)
                + "。评委按支撑包核对论文数值，两者不同即触发格式规范第十一条；"
                  "重新导出后必须重新打包"
            )
        if missing_art:
            errors.append(
                "ARTIFACT_NOT_PACKED 权威产物未进支撑包：" + ", ".join(missing_art)
                + "。它们是交付内容的一部分，缺失等同于支撑材料不完整"
            )
        artifact_check = {"checked": checked_art, "drifted": drifted_art,
                          "not_packed": missing_art}

    # --- submission/：按附件槽位装配（路径上限取自规则配置，写入前 resolve 防逃逸） ---
    # 逃逸类错误必须在任何写入前叫停；但只拦槽位目标本身的错误——支撑材料隐私条目等
    # 既有错误不在这里熔断，staging/zip 仍按原流程产出，最终统一报 FAIL。
    slot_targets: dict[str, Path] = {}
    slot_errors: list[str] = []
    for entry in rules["attachment_slots"]:
        target = slot_target(root, entry, slot_errors)
        if target is not None:
            slot_targets[entry["slot"]] = target
    if slot_errors:
        errors.extend(slot_errors)
        emit({"status": "FAIL", "errors": errors, "warnings": warnings}, args.output)
        return 1

    assembled_from: dict[str, str] = {}
    for entry in rules["attachment_slots"]:
        role = entry["slot"]
        if role == "support":
            continue
        shutil.copy2(slot_sources[role], slot_targets[role])
        assembled_from[role] = str(slot_sources[role])

    zip_target = slot_targets["support"]
    if zip_target.exists():
        zip_target.unlink()
    files = visible_files(staging)
    with zipfile.ZipFile(zip_target, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive_zip:
        for path in files:
            # arcname 传 str 而非 bytes，zipfile 遇非 ASCII 会置 UTF-8 flag，
            # 评委在 Windows 解压不再乱码。
            archive_zip.write(path, path.relative_to(staging).as_posix())

    # --- print/ ---
    if args.print_pdf is not None and args.print_pdf.is_file():
        shutil.copy2(args.print_pdf, print_dir / "paper_print.pdf")
    else:
        warnings.append(
            "PRINT_PDF_ABSENT print/paper_print.pdf 未生成；纸质版须含承诺书与编号页，"
            "提交前必须补齐"
        )

    # --- archive/：台账，不提交 ---
    archived = 0
    for source in args.archive_src:
        if not source.is_dir():
            warnings.append(f"ARCHIVE_SRC_MISSING 跳过：{source}")
            continue
        for pattern in ARCHIVE_PATTERNS:
            for path in source.rglob(pattern):
                if path.is_file():
                    shutil.copy2(path, archive / path.name)
                    archived += 1

    # --- 附件槽位装配核验：槽位不是配置摆设，逐一核对实物、大小上限与类型 ---
    # 大小上限的唯一权威是各槽位 max_bytes（rules_config 校验过正整数）；路径已经
    # load_rules 拒绝绝对路径与 ..，装配不会写出 root。
    slot_reports: dict[str, object] = {}
    for entry in rules["attachment_slots"]:
        relative = entry["path"]
        target = slot_targets.get(entry["slot"], root / relative)
        if not target.is_file():
            errors.append(f"SLOT_MISSING 附件槽位未装配：{relative}")
            continue
        size = target.stat().st_size
        info: dict[str, object] = {
            "bytes": size,
            "sha256": sha256_of(target),
            "assembled_from": assembled_from.get(entry["slot"], "generated(staging)"),
        }
        if size > entry["max_bytes"]:
            errors.append(
                f"SIZE_LIMIT_EXCEEDED {relative} {size} bytes > {entry['max_bytes']}；"
                "须压缩或移出非必要内容"
            )
        kind = entry.get("kind")
        if kind == "pdf":
            with target.open("rb") as handle:
                if b"%PDF-" not in handle.read(1024):
                    errors.append(f"SLOT_KIND_MISMATCH {relative} 声明 kind=pdf 但无 PDF 文件头")
        elif kind == "zip":
            if not zipfile.is_zipfile(target):
                errors.append(f"SLOT_KIND_MISMATCH {relative} 声明 kind=zip 但不是 ZIP")
            else:
                with zipfile.ZipFile(target) as probe:
                    info["entries"] = len(probe.namelist())
        slot_reports[relative] = info
    if not files:
        errors.append("SUPPORT_EMPTY staging/support 为空，支撑包不能只有壳")

    # --- AI 披露物理核验：准确文件名与 ZIP 内可读 PDF（F01） ---
    ai_check = check_ai_detail(rules, ai_used, staging, zip_target, errors, warnings)

    report = {
        "schema_version": 1,
        "status": "FAIL" if errors else ("PASS_WITH_WARNINGS" if warnings else "PASS"),
        "root": str(root),
        "rules_source": str(args.rules) if args.rules else "default",
        "rules_sha256": rules_sha256(rules),
        "attachment_slots": slot_reports,
        "code_check": code_check,
        "artifact_check": artifact_check,
        "ai_check": ai_check,
        "staging_files": copied,
        "archive_files": archived,
        "print_ready": (print_dir / "paper_print.pdf").is_file(),
        "errors": errors,
        "warnings": warnings,
    }
    emit(report, args.output)
    return 1 if errors else 0


def emit(report: dict, output: Path | None) -> None:
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if output:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(text + "\n", encoding="utf-8")
    print(text)


if __name__ == "__main__":
    sys.exit(main())
