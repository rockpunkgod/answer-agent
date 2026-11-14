---
name: answer-agent-pipeline
description: 运行或恢复 Answer Agent 从企业微信收题到答疑交付和绩效的总流程；也用于把调度模型从 Luna 更换为本地小模型。
---

# Answer Agent 总流程

总流程由原后台执行，调度模型只执行已确定的固定命令并转述程序状态，不推理题目、不自行解释异常原因、不重新规划状态机。

本机调度使用 Ollama；**所有决策型工作都问网页 DeepSeek**，不让 Ollama、Luna 或其他本地小模型自行判断。包括新题/追问/补图/更正/致谢及老师回复分类、同题与学生归属、材料拆分、题型识别、原图和候选版本匹配、题号/选项顺序校正、教学答案检查，以及需要语义或策略判断的异常分支。继续走原流程中对应阶段的 DeepSeek 网页会话和持久记录；证据足够的普通同题追问沿原会话，不额外增加模型投票或重复核验。缺该阶段配置或证据时保留缺项，不由小模型代判或创建第二条网页工作流。

程序可确定的文件读取、哈希、格式检查、游标去重、固定命令、状态恢复及绩效算术由原脚本完成，不再问模型。账号/群绑定、图片上传与发送授权、真实来源时间、发送回读和 SEND_UNKNOWN 是程序硬门禁，DeepSeek 也不能补造证据或放行。授权缺失、登录或验证码仍交用户本人。

已安装本地模型时，用 `python -X utf8 -B -m tools.answer_agent_ollama run status` 调用。`run` 也接受原 `--request` JSON；本地模型只能原样调用已经确定的固定请求，改动动作/阶段/任务 ID 就停止，不从原始聊天或题图推导决策。`Start-AnswerAgent.ps1` 复用本机 Ollama，不新增常驻 Agent。

先到安装旁 AnswerAgent.workspace 指定的工作区；本机为 E:/作业帮/tmp/answer-agent-personal-wechat-db-20261021。执行：

```powershell
python -X utf8 -B -m tools.answer_agent_stage status
```

工作台没启动时运行 `./Start-AnswerAgent.ps1 -Silent`。仅需恢复已配置、原先已启用的后台时，执行 `python -X utf8 -B -m tools.answer_agent_stage resume`。该命令恢复原开关，不新建队列、不自动把关闭的发送或答疑开关打开。配置缺失时处理返回的 missing_configuration；不得伪造就绪。

按 JSON 的 stage_skills 只读取需要的环节 Skill。原任务、冻结版本、原图哈希、同学生会话和实际回执由程序维持；模型不得手写数据库状态或绕过 SEND_UNKNOWN。三个正式群与测试群的授权分别按私有绑定核对，不能从名称相似推导。测试图可上传作业帮，后续全部图片尚属条件授权。

正常工作交给原后台，结束本轮调度；有具体异常才进入恢复环节。命令响应丢失先 status 或只读核验，不能重复外部操作。读 [local-model-contract.md](references/local-model-contract.md) 获取本地小模型调用约定；只有排障时读仓库 docs/STATUS.md。Skills 可复用不表示每段已完成真实验收。

