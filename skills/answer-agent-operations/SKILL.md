---
name: answer-agent-operations
description: 启动和维护 Answer Agent Windows 企业微信工作台、搜题服务与原任务开关；供 Luna 或本地小模型调用，单环节使用对应 Skill。
---

# Answer Agent 启动与运行

只维护原 Windows 企业微信工作台、原本机 8080 搜题服务与共享 Ollama，不加第二机器人、微服务、数据库、Linux 或多 Agent 投票。

首次启动 `./Start-AnswerAgent.ps1 -Silent`；由本地模型接手连续运行用 `python -X utf8 -B -m tools.answer_agent_ollama run start-configured`。原业务授权、来源与发送范围来自本机可信配置，模型不能更改。

按 [执行与异常分支](references/conditions.md) 处理工作台、组件、更新或绑定状态。`python -X utf8 -B -m tools.answer_agent_ollama run restart-configured` 只在原 worker 空闲、无发送/原生调用进行时更新原工作台；保留所有任务与未知记录，之后 `python -X utf8 -B -m tools.answer_agent_ollama run start-configured`。共享服务与客户端不杀、不重复安装模型。

按本机当前授权范围连续运行；三个正式群与另行授权的测试群共用原 Collector 和 Outbox，测试交付不计正式绩效。正常运行后交原后台，不逐题由主 Agent 接管；缺账户/上传/发送授权或验证码时才请用户介入。真实技术阻塞按当前工具恢复，缺能力就报告具体缺口，不伪造成功。

观察当前小模型、流程和阻塞：[运行监视窗口](references/monitor.md)。只查特殊本机旧约定时读 [完整运行细节](references/operations-details.md)。
