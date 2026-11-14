---
name: answer-agent-operations
description: 启动和维护 Answer Agent Windows 企业微信工作台、搜题服务与原任务开关；供 Luna 或本地小模型调用，单环节使用对应 Skill。
---

# Answer Agent 日常运行

让已有程序持续工作，调度模型只执行已确定的启动、开关和排障命令；Luna 可替换为本地小模型，不在业务逻辑中固定调度模型型号。脚本完成确定性步骤，所有决策、教学和必要语义判断交网页 DeepSeek。正常运行后结束调度，不常驻轮询、不逐步截图、不重复载入聊天原文。

本机使用 Ollama 做固定调用。总流程约定所有决策型工作统一问网页 DeepSeek；本地模型不分类学生消息、不判断归属/版本/答案或异常策略。确定性检查及权限/来源/发送回执硬门禁由原程序维持。运行 `python -X utf8 -B -m tools.answer_agent_ollama run status` 可经本地模型查询原流程；启动入口复用已有 Ollama，既有服务忙或模型未就绪时保留具体错误，不杀其他项目服务。

2026-11-14 当前入口：总流程用 $answer-agent-pipeline；各环节按其 stage_skills 路由。环境为 Windows 企业微信，本机 ZYB 127.0.0.1:8080，不启用 Linux 或假设个人/企业微信群一致。先运行 `python -X utf8 -B -m tools.answer_agent_stage status`；需要启动执行 `./Start-AnswerAgent.ps1 -Silent`。安装包和原业务库 schema 为 7，实时源与自动交付尚未完整配置，不把开机或 Skills 安装当成真实闭环通过。下列旧采集/输入细节仅在当前实际配置使用该路径时适用，不按旧说明重新安装环境。

最新桌面边界：用户已确认所有GUI操作限制在**第2块显示器**，不是虚拟桌面。以既有批准的显示器物理范围和当前窗口核验，不把设备名DISPLAY2或枚举index=1直接当作屏幕2。MouseMux V3 3.0.19已安装，SDK/MCP未启用；`python -m tools.mousemux_cli status`仍仅只读探测，不Arm、不注入、不启用生产。用户已将独立输入隔离范围限定为本项目固定窗口；`tools.fixed_window_input`仅限本项目匿名测试窗口，不能用于企业微信发送、伪装后台兼容或替代原CLI。真实匿名输入通过也不等于企业微信、其他Qt程序或修饰键虚拟化通过。不删除原ACK/UNKNOWN/版本门禁，运行状态与实际兼容性查README/STATUS最新段，不把安装或端口可连当作隔离通过。

固定窗口开发测试仅用`tools.fixed_window_input qt-run --pin data/private/新的证据名.local.json`，由脚本一次完成启动、状态检查、输入、回读和关闭。不要分成多条无条件命令，也不要由Agent忽略失败后继续输入。当前WinForms/Qt匿名测试已真实通过，企业微信会话输入未验证，不能启用正式隔离发送；物理按键按住或启动前台变化时停止，不以此承诺后台ACK的十五分钟SLA。

首次独立提问由后台在原消息入库、来源与ACK核验后自动调用LLM，建立学生、题目、版本和DeepSeek会话绑定，不能每次等主Agent或Luna发起。后续有明确同题绑定的普通追问，由脚本原样送回该题DeepSeek会话，不再额外调用调度/归属LLM，不重复上传课程。新题、新材料、实质更正或关联不明时再自动进行必要判断；同一学生多题并行时不得仅按“最近一次聊天”猜归属。

## 启动与控制

以安装旁 `AnswerAgent.workspace` 确定目录，当前是 `E:/作业帮/tmp/answer-agent-personal-wechat-db-20261021`。桌面快捷方式 **Answer Agent** 对应 `dist/AnswerAgent/AnswerAgent.exe`；默认本机端口 8768。本机 Python 是 `C:/Users/ASUS/AppData/Local/Programs/Python/Python313/python.exe`。不要另克隆或新建业务库。

在项目目录执行一次 `python -X utf8 -B -m tools.workbench_control status --details`。端口不可用时启动已有 exe，等就绪后重读状态，不重发结果未知的操作命令。开发或排障才读 README、docs/STATUS.md 相关段。本文不是实时验收证据。

以下参数接在 `python -X utf8 -B -m tools.workbench_control` 后：

| 参数 | 作用 |
| --- | --- |
| `polling on/off` | 开关持续收题，保留游标 |
| `collect-now` | 一次增量采集，不发消息或调用模型 |
| `ack on/off` | 开关已授权群的脚本“收到” |
| `answer on/off` | 开关自动生成稿，正文仍人工审核发送 |
| `paused on/off` | 暂停/恢复发送和答疑，采集独立 |
| `light-mode on/off` | 停止全部项目后台并释放可回收内存；恢复原开关 |
| `show-wecom` | 用户需要时主动置前；不表示已核验目标会话 |

`on/off` 是二选一。轻量模式先到 PAUSING 等在途动作结束，再到 LIGHT；重启保留，恢复不覆盖独立关闭的开关。不杀微信、浏览器或其他软件来清内存。后台子进程隐藏运行，只显示正常工作台窗口。

## 收题到稿件

- 当前收发均使用企业微信，按私有配置的稳定群 ID 绑定；测试群授权不扩展到正式群，不从群名相似推断跨客户端目标。
- 原消息、学生、原始发送时间、采集时间、媒体和去重由原采集库保存。历史补录不 ACK；只处理授权启动边界内的 LIVE 新提问。用户指定历史未回复消息时单独登记，不回退全局边界批量补发。
- 个人微信需要前台加载图片时，先用现有 `tools.personal_wechat_cli open-chat` 自动打开目标群，不先让用户手动切群；配置沿用 `--source-config data/private/replica-runtime/source.local.json --navigation-config data/private/personal-wechat-navigation.local.json --group-name "完整群名"`，仅对已校准群有效。`inspect-chat`读当前消息区；`history-up --pages 1`有上限翻页；`open-image --image-key KEY`仅双击私有配置中已审核的题图。尺寸/身份变化停止，不缩放旧坐标猜点，不把打开预览当成已取得原图。此过程需要桌面焦点，后台数据库收题不需要。
- “收到”不用 LLM。十五分钟 SLA 从学生原始时间算；超时如实记录。锁屏、验证码、桌面冲突和未知发送会阻止外发，不能承诺任意状态都及时。
- ACK入队不等取图。核验ACK后，后台优先执行只读原始缓存获取；旧个人微信路径缺失时由程序等待空闲、自动切群和已有Save As完成取图，最多两次取图尝试。需要定位判断而既有脚本不能确定时保留证据，沿网页 DeepSeek 判断路径，不让本地模型猜点。`WAITING_MEDIA`/`WAITING_FOR_DESKTOP_IDLE`是持久等待，不能另建任务或让Agent轮询点击。CLI排障用 `fetch-image --image-key KEY`，沿用上述source/navigation/group参数。客户端另存只标为`CLIENT_EXPORTED_IMAGE`，原始档案验证须有独立原图证据；两者都做清晰度检查，媒体补全不改原消息、原时间和ACK。
- 单图之后同一学生明确关联的题号/疑问由程序绑定原消息ID、原话和时间。图片占位符只转为印刷题号，补充原话原样送给DeepSeek。多个图/多题不猜归属；更正或新材料拦住待发稿，已经核验的历史交付不被后来的新题撤销。
- 当前后台已增加同一原材料多小题的版本/队列支持：未指定小题按用户设置讲整篇，各小题独立版本、共用原消息与一次 ACK；整篇交付后再计量。真实闭环验收尚未完成。缺原图、多材料归属不明或未接通题型仍保留具体缺口，不造题、不改题型绕过。
- 仅使用批准目录中核验过的原图，不把普通版说成原图，不上传媒体 XML、密钥或数据库。新任务沿用 MATCH_THEN_TEACH，旧任务不改冻结策略；教学 Skills 不改写。网页操作或恢复才读 [DeepSeek 操作 Skill](../answer-agent-deepseek-web/SKILL.md)。
- 同一学生、同一材料批次的图片可以一次上传，DeepSeek按篇/按明确小题分别提问、分别捕获核对。例如B、C、D三篇依次单独处理，不合成一个大问题，不跨学生混图；已有会话隔离和版本检查保留。
- 答案明显不对或存在实质疑点时，先核对图片清晰度、完整性、题号和学生选项版本，不由Luna改写答案强行通过。仍无法可靠确认时转人工代处理：经原发送守卫将必要题图、学生原话、题号和具体疑点发给**企业微信“[测试账号A]”**，疑似错误稿不得发学生。该异常转交已获用户授权，不重复询问；工具/身份无法核验则保留待转交。转交不等于学生已收到答案，不计正式交付或绩效，也不放开ACK发送器或其他收件人权限。具体步骤见DeepSeek操作Skill。
- 稿件停在原 Outbox，在 `http://127.0.0.1:8768/` 审核。当前原生自动发送器只发 ACK；批准不等于正文已发。人工实际发送后，沿用交付登记关联原任务、题目版本、内容、时间和证据。草稿、部分交付、UNKNOWN 不算完成或绩效。

## 异常

`enabled=true` 只是开关。先看状态摘要的具体模块，再读该任务必要私有证据，不反复输出整份日志。

- SEND_UNKNOWN / 原生调用仍在运行：停止该链路，只读核验。禁止重发、删除尝试、改成 PENDING 或另建同内容任务。点击成功不是交付，须有独立新增消息与准确内容回读。
- `status --details` 的 `blocking_ack_tasks` 给出失败/未知任务和原始时间SLA。只有FAILED且原audit明确证明未提交时，用原`wecom_cli ack-retry OUTBOX_ID --evidence "具体未提交证据"`排队，沿用原配置及输入/发送开关；该命令不执行发送。每个ACK最多三次。确知草稿为原任务残留时才原地复用，不重新粘贴；UNKNOWN永不走重试。同群未知阻断，不扩大到无冲突群。
- 登录/验证码：暂停并交本人验证，不绕过。其他已有授权不重复询问。
- 采集失败：保留账号、群 ID、游标与数据库；只沿用既有同账号重连。歧义或连续性不明转人工，不重置历史。
- ego 空间丢失：先查实际空间和任务 `.state.json`。用户长期允许确认无提交后重建一个项目空间；使用原 Profile，记录真实新 ID，仅更新适用新任务配置。SUBMISSION_INTENT、SUBMITTED 或结果未知只读核验，不重提、不强换冻结任务空间、不循环新建。按 DeepSeek Skill 恢复，不固定使用本文编写时的空间编号。
- NEEDS_ATTENTION：处理具体缺项和原待处理记录；不删除失败证据、伪造回执或修改原始时间。

## 日报

复用共享归属、计量台账和实际交付，由程序算数；追问、补图、换序不自动加量。23:00 起所有题型按篇，分类看独立提问原时间；07:00 业务日归属及其他边界沿用已确认配置，不猜单价。

```powershell
python -X utf8 -B -m tools.performance_review --db data/native-demo.db pending
python -X utf8 -B -m tools.performance_report --db data/native-demo.db generate 2026-11-06
python -X utf8 -B -m tools.performance_report --db data/native-demo.db totals 2026-11-06
```

替换为用户要求的日期；三栏为白天综合、语法听力、夜间答题，夜间明细单位是篇。生成草稿不是提交机构；历史追溯、mark-submitted 需对应授权。测试数据和 ACK 不计正式绩效。题库只沿用已开启的已确认题面白名单流程。密钥、Profile、原始聊天、本机配置不进 Git。

汇报只给当前状态、实际结果、异常和必要证据路径，区分真实、模拟、未验证。不能把开关亮起、登录正常或一次 ACK 称为全链路通过。
