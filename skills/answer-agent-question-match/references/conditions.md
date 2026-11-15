# 原题核验小任务的分支

输入：当前 run、原图、候选；输出：原核验回执和学生版本的题面/选项映射。

| 原结果 | 下一步 |
| --- | --- |
| 已有 VERIFIED_STUDENT_ONLY / VERIFIED 当前有效回执 | 直接 teach，不重新核验 |
| 候选不符、无候选 | 使用真实学生原图核验；不得按参考答案猜题面 |
| 仅题号/选项顺序不同，原图完整 | 同一会话走 order-correction 的一次校正 |
| MATCH_REQUIRES_REVIEW / 未解决字段 | 停进入教学，保存实际差异，必要时按原授权异常转交 |
| 原图/当前版本变化 | 回原版本流程，只使受影响结果失效 |
| CAPTURED | 校验原文件并接原回执，不再提交 |
| SUBMISSION_INTENT / SUBMITTED / UNKNOWN | recovery 原参数 capture-only |
| PREPARING | 只用 recovery 的有证据准备恢复入口；缺日志不证明未提交 |

命令：`python -X utf8 -B -m tools.answer_agent_stage status --stage question-match --task-id 实际runID`。核验通过不等于已生成、已发送或已计绩效。
