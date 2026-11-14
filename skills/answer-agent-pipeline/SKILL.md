---
name: answer-agent-pipeline
description: 运行或恢复 Answer Agent 从企业微信收题到答疑交付和绩效的总流程；也用于把调度模型从 Luna 更换为本地小模型。
---

# Answer Agent 总流程

总流程由原后台执行，调度模型只负责固定命令和异常解释，不推理题目、不重新规划状态机。

先到安装旁 AnswerAgent.workspace 指定的工作区；本机为 E:/作业帮/tmp/answer-agent-personal-wechat-db-20261021。执行：

```powershell
python -X utf8 -B -m tools.answer_agent_stage status
```

工作台没启动时运行 `./Start-AnswerAgent.ps1 -Silent`。仅需恢复已配置、原先已启用的后台时，执行 `python -X utf8 -B -m tools.answer_agent_stage resume`。该命令恢复原开关，不新建队列、不自动把关闭的发送或答疑开关打开。配置缺失时处理返回的 missing_configuration；不得伪造就绪。

按 JSON 的 stage_skills 只读取需要的环节 Skill。原任务、冻结版本、原图哈希、同学生会话和实际回执由程序维持；模型不得手写数据库状态或绕过 SEND_UNKNOWN。三个正式群与测试群的授权分别按私有绑定核对，不能从名称相似推导。测试图可上传作业帮，后续全部图片尚属条件授权。

正常工作交给原后台，结束本轮调度；有具体异常才进入恢复环节。命令响应丢失先 status 或只读核验，不能重复外部操作。读 [local-model-contract.md](references/local-model-contract.md) 获取本地小模型调用约定；只有排障时读仓库 docs/STATUS.md。Skills 可复用不表示每段已完成真实验收。

