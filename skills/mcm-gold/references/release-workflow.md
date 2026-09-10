# 最终版本与检查绑定

T8 使用本契约；T7 的论文检查同时使用这里的规则与迭代参数。检查器的结构
PASS 不等于已经提交。最终文件名、输入哈希、规则、检查、回执必须属于同一 release。

## 规则与装配

T0 将已核实的赛事/赛区覆写写成 `Data-Scripts/CONTEST_RULES.json`，交给所有
`--rules` 参数。内置 CUMCM 默认来自 `templates/rules-cumcm-2026.json`；文件大小
与上传路径以 `attachment_slots` 为准。`disclosure.ai_used` 必须按实际填写布尔值，
不能在最终交付时仍为未知。正式流程把 CLI 覆写落回这份规则文件，再统一重跑，
防止同一 release 的工具实际用了不同规则哈希。

先按 T8 的源码/结果一致性要求装配支撑包，并完成
[`competition-iteration.md`](competition-iteration.md) 的探针、逐问基线与依赖检查。
需要官方附件的复现按 [`clean-reproduction.md`](clean-reproduction.md) 配置
`OFFICIAL_INPUTS.json` 和独立的 `EXPECTED_RESULTS.json`；它们不能由待测程序反写。

## 冻结、检查、提交顺序

1. 打包完成后，选择新的 release-id，例如 `r001`。运行下列命令；路径均须替换
   为当前真实路径，脚本路径相对同级安装的总控 skill。

   ```bash
   python3 templates/verify_release.py freeze --release-id r001 \
     --rules MCM-Result/Data-Scripts/CONTEST_RULES.json \
     --packager-report MCM-Result/Review-Results/T8_DELIVERABLES.json \
     --artifact paper=/absolute/path/to/final_submission.pdf \
     --artifact support=/absolute/path/to/support.zip \
     --output MCM-Result/Paper-Outputs/releases/r001/manifest.json
   ```

   额外独立上传文件用更多 `--artifact <唯一角色>=<路径>` 登记。`freeze` 实际复制
   工件到新 release 目录，回读哈希；不覆盖旧 manifest 或旧工件。只有该目录
   `manifest.json` 的 `artifacts` 是最终文件清单，`source_artifacts` 仅记录来源。
   冻结不是 H-005，也不是“可正式提交”的结论。
   装配报告同时绑定进 manifest；最终验收实际比对各槽位的哈希与 AI 详情核验状态，
   缺解析工具导致的 `UNVERIFIED` 不能被当作披露已验收。

2. 对 manifest 中 `paper` 对应的冻结副本重跑 `verify_paper_contract.py`。保留
   T7 已有的 `--coverage/--rubric/--reader/--source-root/--support-root/--results-ledger`
   等参数，另加：

   ```text
   --submission <manifest中paper.path>
   --rules MCM-Result/Data-Scripts/CONTEST_RULES.json
   --release-id r001
   --iteration-workspace MCM-Result --problem <所选题号>
   --output MCM-Result/Review-Results/r001-paper.json
   ```

   论文覆盖账本提供真实问数，迭代检查不能拿自报的“已有问”替代题面全问清单。
   单独使用 paper checker 时允许不提供迭代工作区，但报告会明确 `NOT_RUN`，
   这样的报告不能供最终 release 验收。

3. 对 manifest 中 `support` 对应的冻结副本跑清环境复现；使用同一 `--rules`、
   `--release-id r001`，带实际 `--expect-problems`、`--expect-results` 与必要的
   官方输入清单，将报告保存在 `Review-Results/r001-reproduction.json`。
   必须 `results_verified=true`，仅入口完整或 stdout 子串匹配不能替代它。

4. 在 H-005 前运行最终版本核验：

   ```bash
   python3 templates/verify_release.py verify \
     --manifest MCM-Result/Paper-Outputs/releases/r001/manifest.json \
     --paper-report MCM-Result/Review-Results/r001-paper.json \
     --reproduction-report MCM-Result/Review-Results/r001-reproduction.json \
     --mode pre_submit --run-mode live \
     --output MCM-Result/Review-Results/r001-release-pre.json
   ```

   无错误时为 `NEEDS_HUMAN`，表示证据准备好供 H-005 阅读，不表示签署完成。
   演练用 `--run-mode rehearsal`，最高 `PASS_WITH_LIMITATIONS`，不能冒充正式提交。
   输入、规则、依赖证据变化均使旧结论失效；修正后新建 release，重跑所需检查。

5. 获得用户对本次实际提交的授权后，按平台允许方式提交 manifest 中的文件，
   保存实际回执与下载件，写 `Paper-Outputs/releases/r001/receipt.json`。字段如下：

   ```json
   {
     "release_id": "r001",
     "manifest_sha256": "<manifest真实SHA256>",
     "platform": "<实际平台>",
     "receipt_id": "<实际回执标识>",
     "submitted_at": "<实际含时区ISO8601时间>",
     "receipt_file": {"path": "<真实回执文件>", "sha256": "<真实SHA256>"},
     "downloads": [
       {"role": "paper", "path": "<下载论文>", "sha256": "<真实SHA256>"},
       {"role": "support", "path": "<下载支撑包>", "sha256": "<真实SHA256>"}
     ]
   }
   ```

   额外上传槽位同样必须有 download 条目。receipt/manifest 中相对路径以各自 JSON
   的父目录为根；检查报告 input 路径使用绝对路径，避免随 shell cwd 漂移。
   不得把本地副本冒充平台下载件；哈希只能证明字节相同，实际下载行为还需回执证据。

6. 重跑第 4 步，改为 `--mode post_submit --receipt <receipt.json>`，输出新报告。
   只有当前 manifest、通过的检查、实际回执和逐个下载哈希均闭环才为 `PASS`。
   平台转换了文件时会报不一致，须先核实转换规则与内容等价证据，不能忽略错误。

## 阶段评审接入

T8 SUMMARY 的 `review_mode` 必须是 `pre_submit|post_submit`，`run_mode` 必须明确。
live FINAL 与所有 post_submit 评审必须包含 `release` 对象，三个检查路径由
`verify_stage_review.py` 实际重核；不是仅检查该对象是否非空：

```json
{
  "release": {
    "manifest": "<manifest路径>",
    "paper_report": "<paper.json路径>",
    "reproduction_report": "<reproduction.json路径>",
    "receipt": "<post_submit时必填的receipt.json路径>"
  }
}
```

这里相对路径以 SUMMARY 文件所在目录为根。评审检查器顶层 `status` 仍表示
三件套结构是否合规，新增 `stage_status` 明确其实际阶段结论，不能混读。
