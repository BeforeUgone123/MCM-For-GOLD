# 比赛迭代：风险探针、逐问基线与返工失效传播

三份轻量 JSON 把「比赛节奏」落成机检：T1 的探针证明计算可行性不是纸面评分，
T4 的逐问基线证明全问都有保底（不是只有 Q1 出数），依赖图证明上游返工后哪些
下游结论必须重算/复审。三份文件都由阶段执行者写入，由
[`verify_iteration.py`](../templates/verify_iteration.py) 只读核查——脚本不改图、
不代签、不替任何人确认。

## 一、三份文件与读写责任

| 文件 | 位置（相对工作区） | 谁写 | 谁读 |
|---|---|---|---|
| `T1_RISK_PROBE.jsonl` | `Review-Results/` | T1（每行一次探针） | T1 Gate、H-001、T8 |
| `PER_QUESTION_BASELINE.json` | `Intermediate-Outputs/` | T4 建立、T5 改进时复核 | T4/T5 Gate、T7、T8 |
| `ITERATION_GRAPH.json` | `Intermediate-Outputs/` | 各阶段追加节点 | T5 起各 Gate、T7、T8 |

## 二、依赖图 `ITERATION_GRAPH.json`

节点表达「输入版本 → R/C/F → 阶段 review → 签署」这条链。轻量优先：只记
id、种类、依赖和替代关系，不抄台账内容。

```json
{
  "version": 1,
  "questions": ["Q1", "Q2", "Q3"],
  "nodes": [
    {"id": "input-att1-v1", "kind": "input",
     "path": "Competition-Materials/attachment1.xlsx", "sha256": "<64hex>"},
    {"id": "input-att1-v2", "kind": "input",
     "path": "Competition-Materials/attachment1-errata.xlsx", "sha256": "<64hex>"},
    {"id": "R-101", "kind": "R", "question": "Q1", "role": "baseline",
     "status": "checked", "depends_on": ["input-att1-v1"]},
    {"id": "R-140", "kind": "R", "question": "Q2", "status": "checked",
     "depends_on": ["R-101"]},
    {"id": "R-217", "kind": "R", "question": "Q1", "status": "computed",
     "supersedes": "R-101", "depends_on": ["input-att1-v2"]},
    {"id": "C-02", "kind": "C", "depends_on": ["R-140"]},
    {"id": "T5-REVIEW", "kind": "review", "depends_on": ["C-02"]},
    {"id": "H-004", "kind": "signoff", "depends_on": ["T5-REVIEW"]}
  ]
}
```

- `kind`：`input`（带版本的真实输入：附件、冻结数据、官方勘误、外部权威事实）、
  `R`（一次运行）、`C`/`F`（主张/图）、`review`（阶段 review 三件套）、`signoff`（H-001~H-005）。
- `depends_on`：本节点直接依赖的节点 id。review/signoff 依赖它实际评判的那组
  R/C/F 或 review 节点，范围由签署内容决定，不允许为省事依赖整图。
  `depends_on` 不得成环——环上节点互为因果，失效传播没有起点。
- `supersedes`：本节点替代的旧节点 id。沿用 R-id 数字编号规范：替代者用新的
  数字 id（上例 `R-217`），不允许在旧 id 上加字母后缀造名。`supersedes` 不得
  自环、不得成环——A 替代 B 同时 B 替代 A 会把彼此都消隐成「历史节点」，
  让检查在一张没有活跃节点的空图上假性通过。
- `questions`：T1 拆解确定的全题小问清单，是「漏问」核查的唯一来源。
- 可选字段：`compares_to`（改进运行登记它对照的基线 R-id）、`role`（如
  `baseline`）、`question`、`status`（沿用证据契约状态机）。
- 文件完整性分工：图只对 `input` 节点核 `path`+`sha256`；R/C/F 的产物文件仍由
  `SOURCE_DATA_MAP.csv` 与逐问基线台账负责，不在图里重复登记哈希。

## 三、失效语义（返工传播规则）

1. 节点 X 被替代 = 存在另一节点声明 `"supersedes": "X"`。被替代节点成为历史，
   不再参与判定；旧文件保留、旧哈希仍然正确，**不改变**它被替代的事实——
   只核哈希的证据映射查不出这种失效，必须查替代关系。
2. 活跃节点 N 判定为 `STALE`：N 的 `depends_on` 传递闭包中含有任一被替代节点。
   报告写明 `because_of`：是哪几个被替代的上游使它失效。**只有活跃节点的
   STALE 阻断流程**；已被替代的历史节点即使曾经 STALE，也不再反复阻塞——
   它们的返工已经以新节点登记，继续翻旧账会让任何替代都永远还不清。
3. 无关旁支不受影响：闭包中没有替代关系的节点保持 `CURRENT`，其 review 与
   签署继续有效，不得借返工之名一概全部重算、全部重签。
4. 重新确认 = 新节点绑定新版本：受影响的下游由负责人复算/复审后，以新 R-id、
   新 review-id 建立节点，`depends_on` 指向替代后的上游，并用 `supersedes`
   指向自己的旧版本。旧版本随之成为历史。脚本只报告 STALE/CURRENT，**不创建
   节点、不把任何东西标为已确认、不代替人签署**。
5. signoff 按判断范围失效：H-* 节点与其他节点适用同一条 STALE 规则。它的
   闭包不含被替代节点时保持有效；含有时必须重做对应范围的裁决，而不是机械
   重签全部 H 门。
6. 赛中官方勘误 = 输入版本变更：登记新 `input` 节点并 `supersedes` 旧输入，
   传播规则与上游返工完全相同。

## 四、逐问基线 `PER_QUESTION_BASELINE.json`

首问突破之后、任何复杂改进之前，每一问都要有自己的保底记录。**Q1 的指标不是
Q3 的基线**——不同问的数学对象、数据口径和验证标准都不同。

```json
{
  "version": 1,
  "questions": {
    "Q1": {
      "baseline_result_id": "R-101",
      "naive_method": "解析几何 + 线性最小二乘",
      "output_interface": "Data-Figures/q1_baseline.csv（列：t,x,y）",
      "output_path": "Data-Figures/q1_baseline.csv",
      "output_sha256": "<64hex>",
      "minimal_validation": "守恒残差<1e-6；退化情形与手算一致",
      "validation_evidence": "Review-Results/REVIEW_PASS_ITEMS.csv",
      "run_budget_minutes": 10
    }
  }
}
```

规则：

- 每个小问一条，字段缺一不可；`output_path` 必须是真实文件且哈希一致。
- `validation_evidence` 指向最低验证的可定位证据文件/日志（通过项台账、守恒
  核对日志等），只写一句「已验证」不算证据。
- `run_budget_minutes` 是该问保底复算的时间预算，供 T6/T8 安排复现，不是软建议。
- `baseline_result_id` 不只是字符串：它必须在依赖图中存在、属于本问、未被
  替代，且状态达到 `checked` 及以上。`computed` 仅说明真实运行有输出、尚未
  独立核验；`candidate`/`SUSPECT`/`SUPERSEDED` 更不能充当基线——
  **SUSPECT 基线不算全问就绪**。
- 改进运行（图中带 `compares_to` 的 R 节点）只能对照**本问**登记的
  `baseline_result_id`；对照别问基线或对照一个未登记 id 都是契约错误。
- 某问还没有基线时，该问不得启动复杂改进——先补本问保底，再谈前沿方法。

## 五、风险探针 `T1_RISK_PROBE.jsonl`

定题前，对所选题（预选模式）或每个最终候选（待选模式）做一次有时间盒的
探针：实读关键附件（真的解析，不是看文件名）、跑核心运算的最小规模版、试
最难问的最小输出。一行一次探针：

```json
{"probe_id": "PRB-01", "problem": "A", "started_at": "2026-09-10T20:00:00+08:00",
 "finished_at": "2026-09-10T20:38:00+08:00", "time_box_minutes": 45,
 "elapsed_minutes": 38,
 "attachments_read": ["Competition-Materials/attachment1.xlsx"],
 "core_computation": "解析 5 万行并跑 100 点最速下降",
 "hardest_question_output": "Q3 单点可行解 0.87",
 "commands": ["python3 probe_a.py"],
 "log_path": "Intermediate-Outputs/logs/probe_a.log", "log_sha256": "<64hex>",
 "outcome": "PASS",
 "feasibility_verdict": "verified", "decided_effect": "supports_recommendation"}
```

规则：

- `probe_id` 用 `PRB-` 前缀，与验收通过项的 P-id 命名空间分开。
- `log_path`+`log_sha256` 指向探针的真实运行日志且哈希一致，
  `attachments_read` 逐项是实际存在的关键附件路径。只有 `commands`/`outcome`
  两行文字、没有可定位日志的探针，等于退回纸面矩阵，不能声称实测过。
- `outcome ∈ {PASS, FAIL, TIMEOUT}`。时间盒长度按 CONFIG 剩余预算自报并记录
  实际用时；本文件不规定统一小时数。
- `feasibility_verdict: verified` 只在 `outcome: PASS` 时成立。纸面评分表不能
  把「计算可行性」标成已验证——探针失败而评分表照写 verified 是契约错误。
- 探针 `FAIL/TIMEOUT` 必须有下文：`decided_effect ∈ {recommendation_changed,
  downgraded, overridden_human}`。选 `overridden_human` 时要附 `human_note`
  记录人的理由；AI 不得替人写这条。失败或超时不产生任何后果，等于探针白做。
- 预选模式只探所选题，不补探其他题，也不补造其他题的评分。

## 六、`verify_iteration.py` 用法

```bash
# 返工失效传播：上游被替代时，受影响下游报 STALE 且退出码非零
python3 verify_iteration.py stale   --workspace MCM-Result --out MCM-Result/Review-Results/T8_ITERATION_STALE.json

# 逐问基线：漏问、字段缺失、输出哈希漂移、跨问对照都失败
python3 verify_iteration.py baseline --workspace MCM-Result --questions Q1,Q2,Q3

# 风险探针：漏探针、verified 无支撑、失败无下文都失败
python3 verify_iteration.py probe   --workspace MCM-Result --require-problems A

# 终检一把全查（full_pipeline；stage_module 按需在 T1/T4/T5 入口用单个子命令）
python3 verify_iteration.py all     --workspace MCM-Result --questions Q1,Q2,Q3 --require-problems A
```

退出码：有契约错误（含任何活跃节点 STALE）为 1；仅警告为 0 且状态
`NEEDS_HUMAN`；全绿为 0 且状态 `PASS`。`--questions`/`--require-problems`
缺省时退回图内 `questions` 清单与「只查已有记录」模式。

## 七、最小集成方式

**T7（写作入口）**：凡要引用既有结论或旧 review 通过状态，先确认它不在 STALE
清单里——Q1 被替代后，Q2/Q3 的旧 PASS 不得继续供 T7 使用：

```bash
python3 skills/mcm-gold/templates/verify_iteration.py stale --workspace MCM-Result
# 退出码非零 → 先按 because_of 清单返工，再继续写作
```

**T8（终检入口）**：在打包前与其他检查器并列跑一次 `all`，把
`--out` 报告收进 `Review-Results/`；非零即 BLOCKED。

供其他检查器直接调用的函数（与子命令同一套判定，不重复实现）：

```python
import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "verify_iteration", "skills/mcm-gold/templates/verify_iteration.py")
vi = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vi)

report = vi.evaluate_iteration(Path("MCM-Result"),
                               questions=["Q1", "Q2", "Q3"],
                               require_problems=["A"])
if report["status"] != "PASS":
    stale_ids = [item["id"] for item in report["stale"]["stale"]]
    ...  # 并入本检查器自己的错误清单，不要静默吞掉
```

`evaluate_iteration()` 返回 `{"status", "stale", "baseline", "probe", "errors",
"warnings"}`；只读文件，不写工作区，也不改图。

## 八、边界

- 脚本不创建/修改任何节点，不自动把 STALE「修绿」；重新确认只能由阶段执行者
  或人以新节点完成。
- 脚本不验证科学内容，只验证结构与传播：一个科学上错误的替代照样会被传播，
  判优劣仍是 review 与人的事。
- 探针与基线记录是当时的判断证据，事后回填等同伪造；时间戳用
  `date -Iseconds` 之类命令取得。
