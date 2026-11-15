---
name: answer-agent-pipeline
description: 运行或恢复 Answer Agent 从企业微信收题到答疑交付和绩效的总流程；也用于把调度模型从 Luna 更换为本地小模型。
---

# Answer Agent 总流程

本地 Qwen 调原工具，并按九类编号判断学生意图；题面、具体题目归属、版本、方法、答案和其他实质异常决策交网页 DeepSeek。固定 ANSWER 不改，原 Collector、数据库、Outbox、回执和绩效继续使用。

每个小任务用新上下文，只加载当前环节 SKILL.md 与上一份私有产物 JSON。按实际 ID 由原工具读取更大证据，不带整段聊天或所有旧稿。已完成且当前有效的跳过，只跑第一项未完成工作；输入更正只重做受影响部分。未知先读原请求，不重放。

顺序：收题 → 原图/题面 → 搜题及核验 → 固定 ANSWER 答疑/质量 → 原 Outbox 发送回读 → 绩效 → 回自动收题。“收到”独立优先，不等答疑。每段详细分支只在当前段读取。

启动：`./Start-AnswerAgent.ps1 -Silent`，然后 `python -X utf8 -B -m tools.answer_agent_ollama run start-configured`。运行正常就交原 workers，不逐题由主 Agent 接管。更新后按 operations 的 restart-configured 原入口恢复。

交接：`python -X utf8 -B -m tools.answer_agent_ollama run handoff --stage 当前段 --task-id 原真实ID`。返回当前 MD、不可变产物文件及哈希；按 links 取下一段原 ID，不能编造。产物只是索引，不替代真实来源、发送授权或交付证明。

质量只按用户三项：原文能对上、答案正确合理、方法不跨当前模块。排版提示保留但不反复修稿。发送新计划只按句号断开，完整句子不拆；已发及未知段不重发。人工“收到”只跳过 ACK，人工完整答案沿原登记后跳过生成/发送；不能把两者混同。

答疑相邻分段至少间隔 120 秒，由原队列按持久回执计时；等待时继续收题与独立“收到”。正常发送后只读一次新消息，旧上下文核对冻结像素，不重复识别整段聊天。一次确认失败保留分类异常，禁止自动反复回读或重发；真正阻塞时才进入对应恢复小任务。

按当前本机可信绑定和明确授权处理三个正式群及另行授权的测试群，不因同名跨群；测试交付不计正式绩效。验证码、缺少的上传/账号/发送授权才请用户介入；技术失败先按原工具的具体分支恢复，工具能力缺失才报告阻塞。

- 当前环节如何交接：[stage-handoff.md](references/stage-handoff.md)。
- 本地固定工具/模型约定：[local-model-contract.md](references/local-model-contract.md)。
- 只有查具体历史例外时读：[完整原流程](references/full-flow.md)。

拿到交接产物后可用 `python -X utf8 -B -m tools.answer_agent_ollama run --product 实际产物路径`，程序核对哈希，只给本地模型当前 MD/分支和该产物的新上下文，然后调用同一原状态工具；不携带历史、不产生教学决策。
