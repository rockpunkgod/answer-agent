---
name: answer-agent-recovery
description: 恢复 Answer Agent 重启、网络或模型失败、登录失效与发送未知，优先只读证据并继续原任务。
---

# Answer Agent 中断恢复

执行 `python -X utf8 -B -m tools.answer_agent_stage status --stage recovery`。根据原任务 ID 分别读取采集游标、来源附件、浏览器 state、Outbox 尝试和实际回执。用总流程 resume 恢复原启用开关，不重建业务库或任务。

作业帮请求已 FINISHED 就按哈希复用；超时/中断未知不自动重传。DeepSeek CAPTURED 先校验原文件；SUBMISSION_INTENT/SUBMITTED 只能原参数 capture-only。空间确实丢失且确定未提交时，按已有长期授权重建一个项目空间，仅用于适用新任务，不能更换已提交 run 的冻结空间。

SEND_UNKNOWN 仅原发送器 inspect，不再发送；单凭数据库状态或截图按钮不能认定交付。程序重启不回退游标、不重置首次时间、不取消其他群的有效绑定。微信未登录或验证码由本人完成，暂停受影响链路，其他已经授权的可独立任务不随意停掉。

内容疑点先查原图和题号/选项版本；不能可靠修复时走已有企业微信“[测试账号A]”异常代处理授权，只发送必要证据和具体疑点，不能把转交计作学生交付。真实客户端输入能力、来源字段等缺口如实返回，不用伪造成功状态解锁下一段。

