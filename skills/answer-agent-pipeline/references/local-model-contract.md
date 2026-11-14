# 本地小模型调度约定

工作区从 AnswerAgent.workspace 读取。调度端只需能执行一个本机命令并读取 JSON；不要求特定模型、SDK、向量库或多 Agent。

```powershell
python -X utf8 -B -m tools.answer_agent_stage --request 本地请求.json
```

请求格式由 [stage-tool.schema.json](stage-tool.schema.json) 定义。例如 `{"action":"status","stage":"order-correction"}`。单任务查询时 task_id 必须来自原程序返回的实际 ID，不能把文档中的“原ID”占位文字当参数。不能传任意命令、提示词、目标群或文件上传路径。

| action | 实际作用 |
| --- | --- |
| status | 读取原工作台和原数据库；不创建、迁移或推进任务 |
| collect | 请求原 Collector 一次增量采集，沿原游标/锁 |
| resume | 恢复轻量模式保存的既有后台开关；缺配置不推进 |
| inspect-send | 请求原发送器只读核验已有未知 Outbox，不发送 |

以上是调度入口，不是另一套环节执行器。收题、ACK、媒体、题面/顺序校正、MATCH、固定 ANSWER、发送与统计由原程序根据持久状态调度；调度模型不能自行跳过中间步骤。若某段尚未接通，调用 Skill 不会使它凭空可用。

status 返回 contract_version=1、state、stage_skills、missing_configuration、workers、saved 与 next_action。saved 只是原记录投影，不是新的交付证明；列表最多 20 条，无聊天全文、题图、凭据或 CSRF token。task_id 在 receive/media/source-review/order-correction 指采集任务，在 zyb-search/question-match/teach 指 run，在 ack/delivery 指 Outbox。

更换 Luna 时只改调用端使用的模型，将本目录的 Skill 和这个固定 JSON 工具交给它；继续使用原 DeepSeek 网页教学、固定 ANSWER、业务库和发送权限。不要把本地小模型接到答案生成、来源认定、回执或绩效计算位置。

没有运行中的任务就结束调度；不让小模型持续读截图或原始聊天。返回 ACTION_NOT_COMPLETED、登录/验证码、UNKNOWN 或不一致时转具体恢复环节，不因超时更换请求 ID 或重复外发。当前仅测试群及已限定测试图片具有本次测试授权；正式群按原私有绑定和明确授权检查。
