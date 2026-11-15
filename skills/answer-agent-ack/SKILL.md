---
name: answer-agent-ack
description: 处理 Answer Agent 原 Outbox 的独立收到回复与 ACK 回执；不等待搜题、取图或 DeepSeek 生成。
---

# Answer Agent 自动收到

短上下文执行时，只读本文件和上一环节的私有交接产物；按真实任务 ID 调原工具读取所需证据。原后台仍负责当前版本、已完成跳过和未知结果回读，不需要带入整段历史。

执行 `python -X utf8 -B -m tools.answer_agent_stage status --stage ack`，使用返回的原 Outbox ID 查询具体任务。正常 ACK 由原 AutomaticDeliveryRuntime 独立执行，无需模型写“收到”或等待答疑。

只发原任务固定正文“收到”，目的群和学生来自已验证绑定。历史消息默认不补 ACK；用户指定历史测试题也须原程序登记具体例外，不能回退全局启动边界。首次原始提问时间是 SLA 起点，不能重置。

收到必须在真实首次提问后 15 分钟内实际交付。原来源核验通过就优先排原 ACK，不等原图解析、搜题或教学；多图补文仍沿同一提问处理。超时如实保留失败和耗时，优先定位采集、窗口占用或回执阻塞，不能用重启或重新入库清零计时。

同一来源已有真实 ACK 回执就直接进入下一未完成环节。用户确认手动发过“收到”时先禁止重复 ACK，沿原入口核对消息、目标、原始时间并记录人工完成；尚缺回读时保留待核验，不冒充自动回执。只跳过 ACK，不把它当成答案已发送。

结果未知时用 `python -X utf8 -B -m tools.answer_agent_stage inspect-send --stage ack --task-id 原Outbox_ID` 请求原发送器只读核验。SEND_UNKNOWN 不重发、不删尝试、不改成 PENDING。FAILED 仅在原证据证明未提交时才沿既有受控重试入口。ACK 成功不代表答案交付或绩效。缺真实发送器时保留等待状态，不能借测试探针代发。

当前环节的输入、输出、成功条件和逐状态恢复动作见 [执行与异常分支](references/conditions.md)。出现对应状态才读本环节分支，不加载其他环节全文。
