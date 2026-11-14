---
name: answer-agent-delivery
description: 通过 Answer Agent 原 Outbox 对已授权企业微信群发送答疑，核验目标、分段、内容和实际回读，并处理未知结果。
---

# Answer Agent 发送与回读

执行 `python -X utf8 -B -m tools.answer_agent_stage status --stage delivery --task-id 原Outbox_ID`。正常交付由原 AutomaticDeliveryRuntime、DeliveryTaskEngine 和 Workflow 处理；Skill 不直接调用窗口输入、发送按钮或测试探针。

正式学生群首次发送前检查当前账号、稳定目标绑定、明确发送授权和题目版本。已授权测试群不能扩展到同名正式群。内容检查、独立 ACK、固定 ANSWER、分段计划和段序全部保留；原 run 更正后旧稿停发。

发送前先检查同任务、学生、目标及当前版本是否已实际交付；已确认的段不重发，完整交付后直接处理尚缺的归档。用户确认手动回答时先阻止对应重复外发，沿原人工交付入口关联真实消息正文、时间和回读；不为登记人工答案补造 DeepSeek 运行或重发 AI 稿。人工记录保留人工来源，证据未齐只待核验；SEND_UNKNOWN 仍只能核验，不能按完成或未发送推测处理。

发送后必须新增自身消息与准确正文回读、原会话核验；点击成功不等于发送成功。用 `python -X utf8 -B -m tools.answer_agent_stage inspect-send --stage delivery --task-id 原Outbox_ID` 只读核验未知任务。禁止盲重发、删日志或重新建同内容任务。

仅所有段实际确认才算本题完成；整篇所有小题确认后再归档绩效。不能可靠后台输入时明确保留阻塞，不能转用主机剪贴板/前台并仍声称无干扰。

原生多行输入沿原发送器验证同客户端的真实测试回执，不能手填“支持多行”开关。两行测试通过只证明该输入能力，长答案仍逐段核对实际草稿、正文和新增气泡；回读失败保留原状态，不为通过而弱化内容比较或重发。

