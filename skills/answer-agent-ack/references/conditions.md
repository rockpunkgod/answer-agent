# 独立收到小任务的分支

输入：原消息对应的 links.ack_outbox_id。输出：原 ACK 状态与真实回执索引。收到调度不等待题图、作业帮或 DeepSeek。

| 状态 / 原因 | 下一步 |
| --- | --- |
| PENDING | 原发送 worker 优先调度；不再新建一个“收到” |
| SENT_UI_CONFIRMED，来源与版本有效 | 直接交下一未完成环节 |
| 用户手动“收到”已有真实证据 | 走原人工登记；只跳过 ACK，不能跳过答案 |
| 只有用户口述，或登记能力缺失 | 保留人工来源和待核验；修登记入口，不重发代替登记 |
| FAILED 且原日志 submission_attempted=false | 按 delivery/recovery 的原生草稿恢复条件处理；不能仅看 FAILED 就重发 |
| SENDING | 等原发送结束；停止/重启前确认没有正在发送 |
| SEND_UNKNOWN | `python -X utf8 -B -m tools.answer_agent_ollama run inspect-send --stage ack --task-id 实际OutboxID`；只读原发送 |
| ACTUAL_ACK_SOURCE_REQUIRED / ACK_SOURCE_REQUIRES_REVIEW | 回 receive 核对真实来源，不改 simulated 或置信度字段放行 |

状态命令：`python -X utf8 -B -m tools.answer_agent_stage status --stage ack --task-id 实际OutboxID`。未知、超时及确认前均不声称学生已收到。
