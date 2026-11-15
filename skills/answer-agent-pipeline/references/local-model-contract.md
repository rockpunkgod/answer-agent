# 本地小模型调度约定

工作区从 AnswerAgent.workspace 读取。调度端只需能执行一个本机命令并读取 JSON；不要求特定模型、SDK、向量库或多 Agent。

```powershell
python -X utf8 -B -m tools.answer_agent_stage --request 本地请求.json
```

请求格式由 [stage-tool.schema.json](stage-tool.schema.json) 定义。例如 `{"action":"status","stage":"order-correction"}`。单任务查询时 task_id 必须来自原程序返回的实际 ID，不能把文档中的“原ID”占位文字当参数。不能传任意命令、提示词、目标群或文件上传路径。

| action | 实际作用 |
| --- | --- |
| status | 读取原工作台和原数据库；不创建、迁移或推进任务 |
| handoff | 以 stage 和原 task_id 导出不可变的精简交接产物；只返回当前 MD、产物路径和哈希，不推进业务 |
| collect | 请求原 Collector 一次增量采集，沿原游标/锁 |
| resume | 恢复轻量模式保存的既有后台开关；缺配置不推进 |
| start-configured | 用户要求本地模型跑闭环且私有配置明确允许时，核对运行配置哈希，再调用原运行开关；不改交付策略或绑定 |
| inspect-send | 请求原发送器只读核验已有未知 Outbox，不发送 |

以上是调度入口，不是另一套环节执行器。收题、ACK、媒体、题面/顺序校正、MATCH、固定 ANSWER、发送与统计由原程序根据持久状态调度；按总流程的“已完成的环节直接跳过”规则复用有效结果，只推进下一未完成环节，不能无证据省略必要步骤。人工已确认完成的 ACK 或交付沿原登记入口核验、记录人工来源，不重复发送或补造自动运行。已交付但未归档只补回读登记和绩效；UNKNOWN 先只读核验。若某段尚未接通，修复对应工具阻塞，调用 Skill 不会使它凭空可用。

status 返回 contract_version=1、state、stage_skills、missing_configuration、workers、saved 与 next_action。saved 只是原记录投影，不是新的交付证明；列表最多 20 条，无聊天全文、题图、凭据或 CSRF token。task_id 在 receive/media/source-review/order-correction 指采集任务，在 zyb-search/question-match/teach 指 run，在 ack/delivery 指 Outbox。

短上下文模式先调用 `python -X utf8 -B -m tools.answer_agent_ollama run handoff --stage 当前环节 --task-id 原ID`。每个小任务用新上下文，只读当前 MD 与上一交接 JSON；证据按 ID 交原工具按需读取。产物有版本、文件哈希和原数据库位置，不能替代真实回执或授权。详情见 [stage-handoff.md](stage-handoff.md)。

更换 Luna 时只改调用端使用的模型，将本目录的 Skill 和这个固定 JSON 工具交给它；继续使用原 DeepSeek 网页教学、固定 ANSWER、业务库和发送权限。不要把本地小模型接到答案生成、来源认定、回执或绩效计算位置。

本机按用户要求选择 Ollama `qwen3.5:9b`，配置在 `data/private/production/dispatcher.local.json`，是否已经安装及可用以实际状态和调用回执为准。`python -X utf8 -B -m tools.answer_agent_ollama start` 只复用/启动本机服务；`status` 只读模型状态；`python -X utf8 -B -m tools.answer_agent_ollama run status` 或 `python -X utf8 -B -m tools.answer_agent_ollama run --request 请求.json` 让本地模型输出受 JSON Schema 限定的同一个固定请求，再调用上述原执行器。更换模型保留原队列、输入、已完成结果和未知请求，不暗中回退其他型号。无额外 SDK、向量库、Agent 循环或聊天数据库；每次最多一次本地推理，失败不自动重试。上下文 4096、输出上限 256、空闲保留 60 秒。

**学生意图由本地 Qwen 单独分类。** 原入口读取 source-review/references/student-intent.md，只给当前学生短文本及必要旧题索引，输出九类 category 整数并保存在原 audit；相同输入重启复用，7–9沿原消息登记非提问。原网页只核对题面和具体原题关联，不重复分类。其他决策仍交网页 DeepSeek。本地模型不接收学生题图或整段聊天，不决定具体题目/学生/版本归属、不核对候选、不判断选项与答案、不选择异常处置策略。原 source-review、order-correction、question-match、teach 等阶段按已有会话/版本/请求记录询问网页 DeepSeek，未接通时如实返回缺配置或缺证据。固定执行请求由调用方/原后台确定，模型响应与请求任何字段不一致都拒绝执行。权限、来源、哈希、回执、未知发送和绩效依然由确定性代码校验，模型不能授权自己或改变硬门禁。

没有运行中的任务就结束调度；不让小模型持续读截图或原始聊天。返回 ACTION_NOT_COMPLETED、登录/验证码、UNKNOWN 或不一致时转具体恢复环节，不因超时更换请求 ID 或重复外发。当前仅测试群及已限定测试图片具有本次测试授权；正式群按原私有绑定和明确授权检查。

`python -X utf8 -B -m tools.answer_agent_ollama run --product 实际交接路径` 会核验私有产物和当前说明文件哈希，加载仅当前环节 MD/分支及该产物，发起一次全新本地上下文；实际记录 prompt_eval_count 和 context_chars。文件/说明变化时重新导出索引，不重跑业务。`python -X utf8 -B -m tools.answer_agent_ollama run restart-configured` 是空闲后的原工作台受限更新入口，遇发送/原生调用中就等待，不杀共享服务。
