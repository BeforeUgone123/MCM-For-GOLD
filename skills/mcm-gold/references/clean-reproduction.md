# 清环境复现（clean reproduction）：官方输入注入与结构化结果断言

> 配套脚本：`skills/mcm-gold/templates/verify_clean_reproduction.py`（主编排）、
> `result_assertions.py`（断言引擎，可独立校验清单）。
> 修复背景：F02（官方数据打包边界与复现入口脱节）、F03（跑通与结果一致未区分）。

## 为什么

- 支撑 ZIP 按 T8 不含官方原始附件，但**复现需要它**：「不进包」不等于「不需要」，
  也不等于「补入即违纪」。缺附件与程序逻辑错误必须分开报告，错版本附件先于求解被拒。
- 日志里打印论文数字 ≠ 本次生成的 `result.xlsx`/CSV 正确。结果一致性只对
  **本次新生成文件**的结构化字段/列/单元格断言成立；stdout 字符串匹配只是旧诊断。
- 证据要可复核：完整 stdout/stderr、实际命令、输入哈希、逐项断言明细全部落盘，
  清理临时环境不删日志。

## 调用方式

```bash
python3 skills/mcm-gold/templates/verify_clean_reproduction.py \
    --support-zip MCM-Result/Paper-Outputs/deliverables/submission/support.zip \
    --workspace MCM-Result \
    --expect-problems 5 \
    --official-input-root path/to/official/ \
    --official-inputs official-inputs.json \
    --expect-results expect-results.json \
    --expect-value "1.391646" \
    --release-id release-20260910 \
    [--rules region-override.json] [--keep] [--timeout 3600]

# 只验结构/官方输入/写入边界，不跑求解与断言（快速排错用）：
... --structure-only
```

所有清单相对路径**以清单文件自身位置解析**（先 `resolve()`），与 cwd 无关。
日志与报告落 `<workspace>/Intermediate-Outputs/clean-reproduction-<时间戳>-<8位id>/`
（唯一后缀，并发/同秒不碰撞）；临时沙盒在 `<workspace>/Intermediate-Outputs/tmp/` 下，
`--keep` 时保留，否则运行完删除——日志、断言明细、报告始终保留。

## 官方输入清单（--official-inputs）

```json
{
  "official_inputs": [
    {
      "source": "A题/附件1.xlsx",
      "destination": "data/official/附件1.xlsx",
      "sha256": "<64 hex，小写>"
    }
  ]
}
```

- `source` 相对 `--official-input-root`；`destination` 相对沙盒根。两者均禁止绝对路径
  与 `..`，并按**解析后路径**（含符号链接）校验包含关系：source 必须落在 root 内，
  destination 必须落在沙盒内。
- destination 不得覆盖包内任何已有文件、不得写入 `src/`；source/destination 不得重复。
- 哈希不符 → `OFFICIAL_INPUT_HASH_MISMATCH`，文件缺失 → `OFFICIAL_INPUT_MISSING`，
  均在任何求解之前失败。脚本**不从网络下载**原始数据。
- 每个官方文件以 `official_input:<source>` 独立 role 进报告 `inputs`（原始绝对路径 +
  已核验哈希），沙盒副本是临时物，不作为 input 登记。

## 预期结果清单（--expect-results）

```json
{
  "expected_problems": 5,
  "assertions": [
    {"problem": 1, "path": "out/results.json", "kind": "json",
     "selector": "q1.lambda", "expected": 532.0, "abs_tol": 1e-6, "unit": "nm"},
    {"problem": 2, "path": "out/summary.csv", "kind": "csv",
     "selector": "score", "where": {"column": "id", "equals": "Q2"},
     "expected": 17188, "rel_tol": 1e-3, "unit": "kg"},
    {"problem": 3, "path": "out/result.xlsx", "kind": "xlsx",
     "selector": "Sheet1!B3", "expected": 0.93, "abs_tol": 1e-4,
     "unit": "kg", "unit_selector": "Sheet1!C3"}
  ]
}
```

- 每问 1..N **至少一条带 `expected` 的数值断言**；unit-only 断言只作附加，不计入
  覆盖（缺则 `MISSING_NUMERIC_ASSERTION`，运行前拒绝）。`expected_problems` 与
  `--expect-problems` 交叉校验，防两份输入漂移。
- 选择器：json = 点分字段路径（数组用数字段）；csv = 列名；xlsx = `Sheet!Cell`。
- 多数据行 CSV **必须**显式给 `row`（0 基行号）或 `where`（唯一键选行），
  否则 `AMBIGUOUS_CSV_ROW`——不得默认首行、不得把一列任意值当命中。
- 单位比较：json 默认取顶层 `"unit"` 键、csv 默认取 `"<列>__unit"` 列，均可用
  `unit_selector` 显式指定（xlsx 断单位必须显式给）。不符 → `UNIT_MISMATCH`。
- 容差：`abs_tol`/`rel_tol` 非负有限，有效容差 = `abs_tol + rel_tol·|expected|`；
  全缺要求精确相等。负容差/NaN/Infinity → 结构化报错（`NEGATIVE_TOLERANCE` 等）。
- xlsx 断言需要 openpyxl；缺依赖报 `MISSING_OPTIONAL_TOOL`，不静默跳过。
- 清单在**运行前一次性读取冻结**；运行期间清单或断言目标文件被改动 →
  `EXPECT_RESULTS_STALE` / `OFFICIAL_MANIFEST_STALE` / `OUTPUT_STALE_DURING_CHECK`，
  报 STALE 而非采纳新内容。程序在任何情况下都不改期望。

## 预置结果与隔离语义

断言目标若在支撑包内已存在（赛题结果表、大篇幅中间结果可合规随包交付）：运行前移入
quarantine **保留作交付参考**，本次复现重生成并核对，旧文件不得冒充新结果——这是
info 记录（`steps.preexisting_outputs_quarantined`），不是缺陷告警。若隔离目标指向
源码/输入/越界（含符号链接）或非常规文件 → `OUTPUT_QUARANTINE_REFUSED` 并**停止运行**，
人工核实后再复现。断言只认隔离后新生成的文件；没重生成就 `RESULT_MISSING`。

## 报告契约（供 verify_release.py / release 绑定）

顶层字段：`schema_version`、`release_id`（未指定为 `null`，不得用于正式 release 验收）、
`rules_sha256`（经 `rules_config.load_rules(--rules)` + `rules_sha256()`）、
`generated_at`、`support_zip`（绝对路径）、`expect_problems`、`structure_only`、
`results_verified`（**仅全部结构化断言实际通过且全程无 error 时为 true**）、
`inputs`（`role`/`path` 绝对路径/`sha256`；role ∈ `support_zip`、
`official_inputs_manifest`、`official_input:<source>`、`expect_results_manifest`）、
`steps`（每步 `command`/`exit`/日志相对路径）、`result_consistency.details`
（逐条 `actual`/`actual_unit`/`diff`/`tolerance`/`status`/`error`）、`logs_dir`、
`status`（PASS / PASS_WITH_WARNINGS / FAIL）、`errors`/`warnings`。
报告默认写 `<logs_dir>/report.json`，同时原样打印到 stdout。

## 退出码与红线映射

- exit 1 结构化 `errors`：缺入口（缺少必要源程序）、`RUN_ALL_FAILED`（程序不能运行）、
  `VALUE_MISMATCH`/`UNIT_MISMATCH`/`RESULT_MISSING`（结果与论文不符）、官方输入与
  路径安全、STALE、越界写入。
- 无 `--expect-results` 的完整复现直接拒绝（`NO_STRUCTURED_ASSERTIONS`）：跑通不得
  冒充结果一致。快速排错用 `--structure-only`（该模式不做结果断言，
  `results_verified=false`）。
- 依赖安装允许空 `requirements.txt` 正常通过；任何一步未成功执行都不得声称复现。
