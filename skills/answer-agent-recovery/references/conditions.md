# 恢复小任务的分支

先读取当前 MD 与原产物；原来源/版本/哈希未变才能复用。以下恢复都保留旧日志，工具拒绝时停止该分支。

| 原证据 | 动作 |
| --- | --- |
| ZYB FINISHED / DeepSeek CAPTURED / 已确认分段 | 校验原产物后继续下一未完成项 |
| 网页 SUBMISSION_INTENT / SUBMITTED / UNKNOWN | 原请求 capture-only；不能把未知改为未提交 |
| PREPARING 且真实终止记录证明登录前未上传/未提交 | 用原准备恢复入口；仅缺日志不适用 |
| 原质量窗口丢失且原请求明确未提交 | `--repair-unsubmitted-quality`；实际证明旧窗口消失及新窗口已登录空白，仅一次 |
| 仅旧稿排版提示、修订从未外部调用 | `--review-captured-draft` 冻结旧稿，仅补真实质量检查 |
| 实际质量已捕获，本地 SOURCE 编号继承错误 | `--resume-local-check`，只补原本地检查和 Outbox 衔接 |
| 发送 FAILED 且证明未提交 | delivery 的 repair-draft；当前段之前已发的直接跳过 |
| 发送未知 / 原生已写提交意图 | 只能 inspect-send；不重发、不清空日志 |
| 确实未提交但旧异常被误记未知 | 原 resolve-unsubmitted 严格取证；失败继续未知，成功也不代表已交付 |
| 用户手动“收到” | 只核验/登记 ACK，继续未完成答案；不能做整题完成标记 |
| 已人工完整答复 | 原登记核验正文/目标/真实时间，保留人工来源，跳过搜题/生成/发送 |
| 工具缺相应登记或恢复能力 | 输出 BLOCKED、实际错误码/证据和缺少的工具能力；请求维护，不能靠模型口述完成 |

run 恢复固定命令：`python -X utf8 -B -m tools.run_ego_answer --database data/native-demo.db --run 实际runID --space 实际可用空间ID` 后只选上表一种准备标志。空间 ID 来自本机配置及实际浏览器观察，不从示例抄数，不换 Profile。准备模式不加 --evidence-dir、不提交、不发送。已提交的原捕获模式必须用原冻结 evidence-dir 和原会话参数。

每次成功保存工具返回的真实状态与证据路径，再导出 handoff。单纯退出码0、当前截图看见发送按钮、本地模型说已完成，都不是完成证明。
