# 短上下文交接

一个小任务只需当前环节说明与上一产物；更早的记录按真实 ID 交原程序读取。模型不承担持久记忆，不把上一任务的口述当证据。

| 当前任务 | 需要的上一产物 | 本段输出 |
| --- | --- | --- |
| 收题 receive | 原 Collector 状态/游标 | 原采集任务 ID；真实来源与去重仍在原库 |
| 独立收到 ack | 原消息关联的 Outbox ID | 原 ACK 状态与回执索引，不等后续生成 |
| 原图 media / 题面 source-review | 原采集任务 ID | 归档原图、哈希、当前题面与学生关联索引 |
| 搜题 zyb-search / 核验 question-match | 当前 run ID | 原候选、实际 DeepSeek 核验和选项版本索引 |
| 答疑 teach | 同一 run 的题面核验产物 | 固定 ANSWER 下的原稿和实际质量核验索引 |
| 发送 delivery | 原 Outbox ID | 各段实际回读索引；未知仍为未知 |
| 绩效 performance | 已实际交付的任务 | 原库计量状态；之后回到原自动收题 |

导出命令：

`python -X utf8 -B -m tools.answer_agent_ollama run handoff --stage 当前环节 --task-id 上一产物中的实际ID`

返回 `instruction_md`、`product_path`、`product_sha256`、`product_bytes`。产物保存在本机私有目录，按内容哈希命名，不覆盖旧产物；不包含聊天全文、题图内容、登录信息或 CSRF token。更大证据由原工具按需读取，不塞进小模型上下文。

下一小任务先核对文件哈希并读取当前 MD，再用原状态入口核对当前任务、学生、群、题面版本与完成证据。不要凭交接文件把任务标完成。原后台正常运行时，结束当前模型上下文，由已启用的原 worker 推进；交接命令本身不上传、不向 DeepSeek 提交、不发送。

第23题一类“质量已捕获、仅本地关联出错”只修本地证据衔接，不重新跑模型。`SUBMITTED`/`SEND_UNKNOWN` 只能沿原请求回读，不能新建同内容任务。三个正式群与测试目标仍分别按已有私有授权核验。

如果 run --product 返回 HANDOFF_CONTEXT_TOO_LARGE，读取原 links 中现存的单个 run/Outbox ID，按该题重新导出更小索引；这不是重跑收题/搜题/生成。说明文件变更导致 HANDOFF_INSTRUCTION_CHANGED_EXPORT_AGAIN 时只重导出产物，不重做业务。
