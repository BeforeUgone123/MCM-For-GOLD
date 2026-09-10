# 轻量证据链与冻结规则

## 一、状态

结论、结果、图表依次使用：`candidate -> computed -> checked -> confirmed -> frozen`。

- `candidate`：候选思路/措辞，不可写成论文事实。
- `computed`：真实运行有输出，但未独立核验。
- `checked`：通过对应验证，仍可能等待人的解释确认。
- `confirmed`：证据完整且通过相应 Gate；正式赛时还需对应 HUMAN signoff。
- `frozen`：已被论文/摘要引用，禁止原地改数。

演练无人签署时最高状态为 `rehearsal_confirmed`。

## 二、最小登记表

- `RESULTS.jsonl/RESULTS.md`：数值、命令、输入哈希、种子、日志和验证。
  **复现入口打印的值必须与台账同格式**（同精度、同字段、同顺序）。实测踩过：入口打印
  `航向 177.76538403852268 deg` 而台账记 `航向 177.765 deg`，另一条入口少打印了「重叠」项——
  两条数值其实完全相同，逐条比对却判成不一致，人只能退回去逐位核对，等于把机检退回人工。
  台账登记哪几个量、保留几位，入口就打印哪几个量、保留几位。
- `CLAIM_LEDGER.csv`：claim_id、位置、措辞、数值/单位、R/S/F-id、状态、人确认。
- `FIGURE_EVIDENCE.csv`：figure_id、claim_id、源表/脚本/run、图注、视觉检查和边界。
- `SOURCE_DATA_MAP.csv`：raw/processed/figure source/model output 到 C/R/S/F-id、实际文件和哈希的映射。由
  [`verify_evidence_map.py`](../templates/verify_evidence_map.py) 核对：登记的路径必须存在、哈希必须等于
  文件当前内容、`result_ids` 必须在 `RESULTS.jsonl`/`RESULTS.md` 里找得到。登记而不核对的哈希会随重跑
  静默过期，与把旧代码印进附录、把旧结果打进支撑包是同一类失效。
- `NATURE_QA.csv`：内置 Nature 证据、图表、写作/Office 和反馈检查的实际观察与状态。
- `REVIEW_PASS_ITEMS.csv`：具体通过项，必须有文件、位置、观测值、期望值和证据。
- `FREEZE_CHANGE_LOG.md`：已冻结结果的替代关系、原因、旧/新证据和人确认。

不是所有局部诊断都要建全套表；一旦内容将进入论文、摘要或提交包，就必须补齐相应链路。

**台账与检查器输出的分工**：`Review-Results/*.json` 是通用契约检查器的原始输出，由检查器自己写；
`REVIEW_PASS_ITEMS.csv` 装本题特有的验收项（约束残差、守恒、量纲、收敛、容差比对）。
两者不重叠，也不得互相手抄。前者能靠重跑重建，后者不能——它的 `expected_or_tolerance` 是判据，
按[对抗门禁](adversarial-gates.md)第 33 条必须在运行前落盘，事后回填等于看完结果再定阈值。
**这是它没有 `seed_*` 脚本的原因**：可以种的是事实，不能种的是当时的判断。

上面这些 CSV 的表头由 [`workspace-templates.md`](../templates/workspace-templates.md) 定义，
并由 [`verify_ledgers.py`](../templates/verify_ledgers.py) 直接解析那份文档来核对——检查器
里不再抄第二份表头，否则文档与检查迟早各说各话。它查的是缺表、只有表头、表头漂移、
数据行残留 `<实际观察>` 这类模板占位符、时间戳不是合法 ISO8601。实测某题走完 T0–T8 时
7 个契约台账里 5 个根本没建，这些表却被 T4/T6/T7/T8 反复引用。

## 三、冻结与替代

R-id 不可复用：主工作区再次计算必须生成新 R-id，旧记录标 `SUPERSEDED` 并在 change log 解释差异；干净复现必须使用空 `state_dir`。模板应拒绝复用已有 R-id，防止新 `PENDING` 记录遮蔽已确认结果；正文、图表、摘要和结果模板必须一起更新并通过一致性审查。

同时按[比赛迭代契约](competition-iteration.md)运行依赖失效检查，受影响下游的旧通过状态不得沿用。失败计算仍登记 R-id、残差与 SUSPECT 状态；禁止的是作为已确认论文结果使用，不是保留失败证据。最终提交工件按[版本绑定](release-workflow.md)复制冻结，检查报告必须绑定实际输入哈希。

“已检查”不能作为 pass evidence。有效通过项至少写：检查对象、文件/位置、实际观测、期望/容差、命令或 R-id、检查者（AI/人）和时间。XLSX/PDF/ZIP 等复合工件分开验收业务值/结构、显示或渲染、包成员与关系、最终字节哈希；只有前三层等价且时间戳等非确定来源已定位时，才允许字节哈希不同。

## 四、论文就绪门

paper-ready claim 至少可追到：

```text
claim -> R-id/S-id -> 输入哈希/权威来源 -> 模型与运行 -> 验证/诊断
      -> source data/图表/表格 -> 内置 Nature QA -> 一致性检查 -> H-004
```

缺任一关键边时降级为 `candidate`、`diagnostic-only` 或 `SUSPECT`，不得靠流畅表述补证。
