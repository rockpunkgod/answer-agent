# Answer Agent：英语答疑与每日绩效

总流程可直接调用 `$answer-agent-pipeline`。运行维护、收题、收到、题图、题面归属、ZYB 搜题、原题顺序校正、版本核验、DeepSeek 教学、发送回读、绩效和恢复均有对应 Skill，源文件在 `skills/answer-agent-*`。统一调度命令 `python -X utf8 -B -m tools.answer_agent_stage status`，也支持受限 JSON 请求；Luna 或后续本地小模型只承担调度，继续复用原后台、固定 ANSWER、DeepSeek、Outbox 与统计规则。接口见 [本地模型调用约定](skills/answer-agent-pipeline/references/local-model-contract.md)。

本地调用已增加 Ollama 入口：`./Invoke-AnswerAgentLocal.ps1` 读取原流程状态，也可指定原固定 Action/Stage/TaskId。配置使用 `config/dispatcher.example.json` 的格式，保存在私有 `data/private/production/dispatcher.local.json`；启动脚本复用已运行的本机服务，服务不在时才隐藏启动配置中的现有 Ollama。每次至多一次推理，4096 上下文、256 输出 token、空闲保留 60 秒，无第二套 Agent 或业务队列。本地模型只原样传递已确定的固定请求；**所有决策型工作统一交网页 DeepSeek**，包括消息/题目归属、候选版本核验、顺序校正、答案检查及异常策略。任何模型都不能代替程序的来源、权限、实际回执或绩效门禁。Ollama 不可用不阻断原后台独立 ACK/答疑调度。

### 最新运行状态（2026-11-14）

当前环境使用 Windows 企业微信和本机作业帮搜题服务。运行 `./Start-AnswerAgent.ps1` 启动必要服务及原工作台；`-Action Status` 检查状态，`-Action InstallStartup` 配置 Windows 登录后启动。已授权测试图片真实搜题成功，完整候选提取与原图哈希恢复已验证；当前上传范围仍限已确认测试图片。工作台运行中，实时企业微信采集、DeepSeek 自动答疑及最终自动交付还未贯通，未开启正式学生群发送。下文个人微信及历史输入实验是既有实现说明；最新真实能力与剩余缺口以 [STATUS](docs/STATUS.md) 顶部为准。

后台流程为：个人微信增量入库 → 原 Outbox 排队“收到”（不调用模型、不等待取图）→ 真实 ACK 核验 → 本地原图读取，缺失时等待桌面空闲、自动切群和受控另存 → 题面/归属理解 → 固定 ANSWER、现有 MATCH_THEN_TEACH → 原审核区。首次理解由程序调用，明确同题的普通追问原样复用原会话。发图后同一学生明确关联的题号/疑问保留原话和消息证据；出现新图或更正时拦截待发旧稿，不改变首次提问时间。

取图的业务状态是 `WAITING_MEDIA`：桌面忙时持久等待，重启不丢任务，不循环调用模型。优先读取原始缓存；需要 GUI 时只复用已有 CLI 和桌面锁，新图定位最多一次必要的 Luna low 调用、总取图尝试有上限。`fetch-image --image-key KEY` 沿用下文 `open-chat` 的 source/navigation/group 参数。仅校准过的群和同进程图片窗口可以操作。另存的客户端图片标明 `CLIENT_EXPORTED_IMAGE`，不冒充已核验原图；图片仍要经过清晰度核验。附件补入现有媒体表与业务任务，原始消息、时间、ACK 和绩效不被改写。

“收到”失败与结果不明现在显示在工作台和 `status --details`。仅有明确未提交证据的 FAILED ACK 可用原 `tools.wecom_cli ack-retry OUTBOX_ID --evidence "核验说明"` 排队重试（沿用原数据库/collector/delivery 配置及输入、发送开关）；最多三次，保留旧尝试。它只排队，不直接发送。`SEND_UNKNOWN` 禁止重试，并阻止同群继续外发，其他无冲突群可继续。

真实边界：二群本次 ACK 的发送后截图可见 20:43“收到”，但独立回读没有通过，仍为 `SEND_UNKNOWN`，不能重发，也不算十五分钟 SLA 合格。当前自动稿正式接通范围仍为**阅读选择单题**；语法填空等未接通题型明确转待处理，不伪造 A–D。最新题目的客户端自动另存和真实 DeepSeek 全链路尚待桌面验收，离线通过不表示无人值守已可投产。详细测试与恢复证据见 [STATUS](docs/STATUS.md)。

输入隔离实验：所有GUI操作只在**第2块显示器**。MouseMux V3 3.0.19已通过官方签名安装包安装成功，但本机SDK/MCP尚未启用，不能认为已经解决焦点冲突。`python -m tools.mousemux_cli status`仅只读探测本机41760端口，不Arm、不调用动作、不回退系统鼠标。Answer Agent本身无需管理员运行。

用户已将独立实现范围收敛为**本项目固定窗口**。新原型`tools.fixed_window_input`仅接受本项目匿名测试窗口，不接入生产发送器。第二屏真实WinForms文字输入、虚拟光标移动以及Qt独立文字输入均已通过，前台、系统鼠标与剪贴板未变。这些是匿名窗口结果；企业微信另已验证可显示而不激活并恢复隐藏，但UIA仅2节点、无可编辑模式，本次未发现标准Edit子窗口，实际会话/草稿输入尚未验证，修饰键也未虚拟化。实验不修改业务库、原Outbox、ACK SLA或UNKNOWN守卫，正式发送继续使用原CLI并保持暂停。目前仍不能保证用户使用电脑时后台ACK在十五分钟内完成。具体证据见[STATUS](docs/STATUS.md)。

开发验证使用 `python -X utf8 -B -m tools.fixed_window_input qt-run --pin data/private/固定窗口-新证据名.local.json`。一条命令自动完成第二屏匿名窗口启动、启动状态检查、一次输入、独立回读和关闭；不截图、不操作聊天。每次用新证据名，失败不自动重试。不将原分步命令串联成无条件执行流程。仅开发验证复用本机现有PyQt6，生产依赖和安装包不增加Qt。

### 当前桌面版：自动收到与轻量模式（2026-11-06）

桌面快捷方式 **Answer Agent** 继续可用。当前三个已授权答疑群的脚本自动“收到”、阅读单题自动稿执行器已配置，正式答案仍为 **MANUAL**。启动加载已保存的开关；轮询可在工作台开启，轻量模式恢复会还原此前的轮询状态。个人微信只采集，企业微信同名群回复；不批量补发历史记录。

真实验收：一群指定的15:47:58提问仅发送一次“收到”（17:29界面），17:34通过独立消息复制回读核验，原Outbox已确认；本次已超十五分钟，不算SLA合格。三个群的搜索/完整标题核验真实通过。旧测试群SEND_UNKNOWN保留，未重发。答疑目前支持清楚、完整的阅读选择单题；缺原图、多篇/未指定多题和其他题型进入原待处理记录。只取得本地普通版时不冒充原图。完整的新题自动答疑稿尚未完成新的真实端到端验收，不能据开关开启认定无人值守全链路已通过。

轻量模式：勾选“轻量模式：暂停全部后台”，等待PAUSING变为LIGHT后，本项目采集、答疑、发送和题库任务全部暂停，只保留工作台；在途动作不强杀，其他软件不被关闭。真实测试内存约59MB降至12MB，重启仍保持轻量模式，恢复后原开关不变。内存会随后续操作重新使用，不能保证固定占用。

常用脚本（在项目目录执行）：

```powershell
python -X utf8 -B -m tools.workbench_control status --details
python -X utf8 -B -m tools.workbench_control light-mode on
python -X utf8 -B -m tools.workbench_control light-mode off
```

自动化配置分别是忽略目录中的 `data/private/automatic-delivery.local.json`、`data/private/automatic-answer.local.json`，教学manifest沿用collector的stage配置。ACK由原生Win32/既有CLI、原Outbox、目标与来源守卫执行，不启动LLM；取图移到真实ACK后的答疑任务，不阻塞ACK入队。普通聊天和老师消息只记录忽略标记，避免占满批次导致新题无法进入。新稿的题面与归属判断使用DeepSeek，随后复用原共享语义、MATCH_THEN_TEACH、固定ANSWER和审核队列；不建立第二套业务库或完成台账。

日常Agent指导已写入 [answer-agent-operations](skills/answer-agent-operations/SKILL.md)，本机已安装同一版本；网页细节继续复用原DeepSeek Skill。运行状态以CLI/工作台及任务证据为准。

首次新提问的LLM调用由后台自动发起，无需在Codex里逐题下指令：开启“空闲轮询收题”“脚本自动收到”“自动生成答疑稿”，并关闭总暂停和轻量模式。原消息入库、真实ACK核验后，程序调用已登录ego里的DeepSeek做题面/归属判断，再进入原教学队列；空队列不调用。已绑定且版本未变的普通追问由脚本直接复用该题会话，省去额外归属调用和重复课程上传；多题歧义、补图或更正仍核验。失败或提交不明进原待处理记录，不自动重复提交。当前正式正文仍停在审核区，不自动发送。

个人微信切群只读CLI：`python -X utf8 -B -m tools.personal_wechat_cli open-chat --source-config data/private/replica-runtime/source.local.json --navigation-config data/private/personal-wechat-navigation.local.json --group-name "27S🌟English答疑1群"`。本机一群已校准；此动作需要前台焦点，不属于后台采集。控件或窗口尺寸变化停止。`inspect-chat`、有上限的`history-up --pages 1`、仅针对已审核题图的`open-image --image-key KEY`供异常处理；打开图片不代表取得原图，仍以采集媒体证据核验。

### 桌面工作台与远端题库（2026-11-06）

重新打包：关闭正在运行的桌面程序，在项目目录执行 `python -m tools.build_desktop`（本机使用PyInstaller 6.20.0）。打包只覆盖指定dist产物；检测到该目录包含业务data/private时拒绝覆盖。

桌面版已生成：双击桌面的 **Answer Agent** 快捷方式，或 `dist/AnswerAgent/AnswerAgent.exe`。程序包含原生界面、现有本地工作台后台及Python运行时，无控制台窗口；保留同目录的 `_internal` 和 `AnswerAgent.workspace`。工作目录指向现有项目，数据库、附件、密钥和登录状态不复制进安装包；企业微信、ego及既有采集/MCP环境继续沿用本机配置。源码启动仍可双击 `run_desktop.pyw`，或运行 `python -m helpdesk.desktop_workbench`。默认端口 8768；复用匹配的已有后台，否则在同一程序内启动原工作台，并在初始化前备份已有业务/采集数据库。默认读取存在的采集、题库和上述自动化配置；加载已保存的发送开关，正文仍人工审核，轮询由工作台控制。关闭自己启动的窗口会停止其后台；连接已有后台时只关闭窗口。

- 用户确认“主动调取”指企业微信置前。点击桌面/网页的“企业微信置前”，或运行 `python -m tools.workbench_control show-wecom`；无需后台服务的原生CLI为 `python -m tools.wecom_cli show-window`。仅置前当前唯一的企业微信主窗口，不切群、不输入、不发送、不解除暂停；窗口不唯一、锁屏或置前失败停止，不自动重试，不使用截图/MCP/LLM。后台轮询不会调用此动作。置前成功也不等于目标会话核验成功。
- “立即采集”是另一个独立入口，只请求一次增量；持续轮询已运行时复用同一循环。网页工作台也提供此按钮。脚本立即采集：`python -m tools.workbench_control collect-now`；状态：`python -m tools.workbench_control status`。
- 桌面开关：空闲轮询、脚本自动“收到”、自动生成答疑稿、远端题库上传、暂停发送与答疑。未配置的入口禁用；开关不跳过来源/版本/Outbox/发送未知守卫，也不会开放正式答案自动发送。自动“收到”与答疑开关分别持久化；恢复总暂停保留单独关闭的答疑开关。轮询不在重启后偷偷自启。
- 现有企业微信 `tools/wecom_cli.py` 完整保留。发送/答疑要沿用已有审核配置，以 `--automatic-delivery-config`、`--automatic-answer-config` 和 `--source-review-manifest` 明确传入，不能用模拟配置代替真实配置。
- 题库固定为 https://github.com/rockpunkgod/gaokao-english-question-repo 。直接使用 GitHub 接口提交，凭据仅取环境变量或系统 Git 凭据管理器；不克隆、不导出本地题库，不清理原始消息/附件及业务台账。
- 上传复用已归属、题面已确认且仍有效的 `SOURCE_MESSAGE` 任务；只投影题面、选项、题号、题型和批准目录中的原题图，不含学生/群/账号/消息标识、学生聊天原话或答疑草稿。普通聊天与未确认图片不会自动公开。上传结果关联原任务写入现有 audit，不另建账本，也不计绩效。
- 同一内容哈希重复上传无新提交；并发提交不强推；网络结果不明先核对远端。错误暂停上传，保留源记录。题库开关控制新上传，不取消已在执行的远端提交。
- 本机上传配置已在忽略目录内配置完成，批准目录为现有 `data/private/replica-runtime/attachments`。其他环境的配置仅需 `repository` 与 `approved_roots`，通过 `--question-bank-config` 指定；不得填入任何密钥。

已真实提交 B 篇阅读（含印刷24–27题）原图，独立回读哈希一致；再次上传返回 `ALREADY_PRESENT`，HEAD 不变：[真实提交](https://github.com/rockpunkgod/gaokao-english-question-repo/commit/f12cf563d673e039ba02c114248c1016554c56f6)。仅上传题目，旧未通过检查的答案未上传。2026-11-06已修复微信重启后旧进程绑定导致轮询无法开启的问题：核验同一授权账号后重连，原群范围、配置和消息游标不变。真实补采1352条，更新后的桌面程序已连续多轮轮询成功。当前收题轮询已开启；本轮自动收到已启用并完成上述一次真实发送核验；新自动答疑完整交付仍未验收。

个人自用的 Windows 本机项目：一个工作台、SQLite、本地附件和按需启动的浏览器工具。当前结论 **NOT_READY**：个人微信只读采集已接入工作台并完成真实持续轮询验证；缓存原图缺失时的自动获取、全题型答疑与实际交付尚未完成整链路验收；ACK的本轮真实结果见上。

2026-10-21测试：个人微信新提问已入库，企业微信同名“测试”群通过原CLI仅发送一次“收到”；双方界面和个人微信增量记录可见19:01:30老师回复，距18:53:35题图7分55秒。但原生回读未通过，原Outbox仍为SEND_UNKNOWN，禁止重发，不视为完整ACK自动化验收通过。当前只取得该图的本地普通版，未取得原图；正式绩效未增加。

## 当前使用流程

2026-11-05新增后台观察：复用原来的脚本轮询、消息去重、AckTask和答疑队列。空队列不打开浏览器或调用模型；固定“收到”由脚本执行，独立于答疑生成。未读角标只唤醒采集核验，不直接触发LLM，也不代替学生、群、原时间或新消息证据。本轮没有启用正式群发送。

可选接入 [Agent Desktop](https://github.com/vercel-labs/agent-desktop/tree/v1.2.0) 1.2.0（Apache-2.0）：只迁移窗口枚举、UIA快照和指定窗口后台捕获，不引入新MCP服务、模型、消息通道或数据库。一次性安装在本项目私有目录，日常由Python直接调用原生exe，不启动Node服务：

```powershell
npm.cmd install --prefix .tools/agent-desktop --cache .tools/agent-desktop-cache --ignore-scripts --no-audit --no-fund agent-desktop@1.2.0
python -m tools.wecom_cli --database data/native-demo.db background
```

对已有审核会话可加 `--session 私有会话文件 --background-read state`；仍须通过原窗口、群标题、头像和有效期核验。后台模式不允许输入或发送，也不自动激活、恢复窗口、改用坐标点击。最小化、窗口歧义或读取失败明确报告，不能显示成“没有新消息”。本机已验证最小化状态下前台不变；非最小化窗口的实际后台图像/聊天核验尚未通过真实验收。

已有GUI未读监测可在其**已审核**的 `[collector.unread_wakeup]` 中指定 `backend = "AGENT_DESKTOP"`，沿用原 `SIGNAL`、角标区域和去抖设置；只保留最新诊断缓存，不逐轮存图。个人微信本地采集继续原 `POLL/poll_seconds` 路径，不依赖这个角标监测，也不需要切换群聊窗口。发送仍走原企业微信CLI/Outbox；后台没有可靠控件时，发送需要原有焦点使用权，不能声称已无焦点发送。

当前个人微信入口：**已确认群 → 历史基线 → 增量采集 → 原消息库 → 工作台查看**。收发分工固定为：**个人微信只采集，所有发送均走企业微信同名群**。同名关系须记录来源账号、稳定群标识和学生绑定；群名用于确定路由，不代替发送前的实际目标核验。

后续目标：新问题 → 独立“收到” → 题目/版本核验 → 参考题 Top2 → DeepSeek 核验 → 固定 ANSWER 教学 → 原 Outbox/分段交付 → 实际回读 → 每日绩效。个人微信仍是只读原型，不能把采集成功当成后续流程已启用。

| 模块 | 当前处理 |
| --- | --- |
| 采集 | 个人微信使用数据库读取和持续增量轮询，不加载桌面传输或 UIA；现有文件导入继续保留 |
| 原始事实 | 保存来源、群、学生、原文、原始发送时间、采集时间和媒体关系；去重与消息/游标同事务 |
| 图片 | 只读本地已缓存原图，校验绑定、哈希和实际解码；缺原图不猜、不冒充已下载 |
| ACK 与答疑 | 原 AckTask/AnswerTask 分离；已显式准入的测试来源可建立原 ACK 意图，发送目标绑定企业微信同名群；未准入来源保持只读 |
| 教学 | 新直接网页任务按题型上传用户指定的本机 Skill 文件夹原文；旧冻结任务继续使用原教学版本，同学生同问题复用会话 |
| 交付 | 原目标绑定、版本、暂停、顺序分段和回读保护保留；部分发送或 UNKNOWN 不算完成 |
| 绩效 | 复用已确认归属与实际交付；日报输出确认数量、明细、待核对记录 |

旧验收任务的 ANSWER 冻结版本：`1c388a0596b13935ae7c6a1af00834915a8efa33`，不静默更新旧任务。用户新指定的直接上传来源为本机 `.claude/skills/` 下的 `gaokao-english`、`gaokao-grammar-fill`、`gaokao-writing`，不把这些本机文件冒称为该仓库提交。

## 启动、停止与恢复

Windows、Python 3.11+。核心工作台不要求额外数据库、消息中间件或独立 Worker 服务。个人微信采集使用已有私有隔离环境，不把上游完整包装入生产依赖。

在仓库目录执行：

```powershell
./run_current_demo.ps1 -Port 8768 -CollectorConfig data/private/replica-runtime/collector.local.toml -NoAutoCollect
```

打开 `http://127.0.0.1:8768/`，点击“启动采集”；“停止采集”保留游标，重新启动继续。去掉 `-NoAutoCollect` 可随工作台启动轮询。**不要同时另开独立 watch**，也不要运行两套服务处理同一库。

本机私有 TOML 已准备；其他环境须按[配置示例](config/collector.personal-wechat.example.toml)关联已审核的 JSON、隔离解释器与同一消息库。首次先完成历史基线：

```powershell
& data/private/replica-runtime/venv/Scripts/python.exe -X utf8 -B tools/personal_wechat_collect.py history --config data/private/replica-runtime/source.local.json
```

只做独立采集时，同一命令的 `poll` 读取一次增量，`watch` 持续轮询；不需要同时打开工作台。默认间隔5秒，实际延迟还包含读取耗时，不宣称5秒 SLA。失败、超时或游标不连续时停止核验，不清库、跳消息或重建游标。

旧服务不会自动升级。如果显式指定的采集配置与运行中服务不同，启动器会拒绝静默复用；换端口或先正常停止旧服务。没有配置时，可用 `./run_current_demo.ps1 -NoAutoCollect` 只打开原工作台。

详细采集命令、数据范围、恢复边界和真实验证见[本地采集说明](docs/PERSONAL_WECHAT_LOCAL_SOURCE.md)。

## 答疑、交付与日报

工作台继续复用现有待处理任务、原题/生成稿、暂停与恢复、未知发送核验、人工实际交付登记和日报导出入口。配置模板仍在 `config/`；未配置或未验证的浏览器与发送入口保持关闭，不因接入采集自动启用。

已确认语义关系的可信原来源，可在原 ego 两阶段配置中显式启用 `admit_confirmed_sources` 自动创建 AnswerTask；它不提供语义分类模型，也不解除个人微信只读门禁。ACK、生成稿和发送不确定均不能计为已完成答疑。

直接网页入口 `python -m tools.run_ego_deepseek` 增加 `--question-type 阅读理解`（或七选五、完形填空、语法填空、应用文、读后续写），按题型展开对应本机文件夹，将原文文件与原题附件交给既有 ego 上传器，不压缩、不改写、不额外上传教学JSON。该命令只捕获内部稿，不创建交付或绩效；原自动队列的冻结任务不由这个参数改写。

日报三栏：**白天综合、语法听力、夜间答题**。白天语法/听力按题，23:00之后适用题型按篇，依据独立问题的学生原始发送时间；普通追问、补图、OCR纠正、题号调整和选项换序不重复计量。跨午夜、结算及单价沿用已确认配置，未确认内容保留待核对。重复导出不重复入账，提交后的报表修订保留差异。

自动发送仍使用原 Outbox：目标来自原任务；版本或 ANSWER 变化则拦截；某段 UNKNOWN 时停止，不重发已核验段。企业微信当前真实测试仍停止在答疑正文发送之前。
企业微信回复继续保留现有 `tools/wecom_cli.py`：`prepare` 填写、`send` 发送、`receipt` 回读；`ack-status`/`ack-tick` 复用原ACK队列。沿用原配置、目标核验和发送授权，不启用个人微信发送。查看命令用 `python -m tools.wecom_cli --help`，不会操作桌面或发送消息。
用户已明确纠正：个人微信“测试”群的消息发往企业微信同名“测试”群，其他群同样按同名关系路由。个人微信交付适配器和测试发送排队入口已禁用，误建的个人 ACK 已取消并保留历史与备份。当前只记录了“测试”的跨应用路由，尚未核验企业微信实际目标或发送成功；三个答疑群尚未启用自动外发。旧B篇仍被稿件检查拦截，不得发送。

测试来源接线先通过 `CollectorDispatcher.bind_same_name_wecom` 记录同名企业微信路由，再调用 `admit_personal_test` 显式指定已审核账号、测试群和一条原始 LIVE 消息，复用原消息/任务/待发送ACK，再由原归属流程创建答疑任务。历史BACKFILL、其他群、本人/老师、身份或时间不明及来源冲突均不准入。路由登记不操作桌面或核验实际目标，也不自动运行发送；个人来源仍禁止正式绩效。独立采集CLI可用 `sync --room-id <已审核群ID>` 缩小读取范围，默认范围不变。

ACK 截止时间为学生原始发送时间加15分钟，工作台显示剩余时间和超时状态，待发送ACK优先按原始提问时间处理。未核验发送或UNKNOWN不算按时回复；当前真实测试尚未满足该SLA，不能将排队或路由配置完成算成已发送。

原归属流程已明确同一学生、同一问题的普通追问或补充时，可共用一次尚未尝试发送的ACK：保留每条原消息和各自时间，只取消重复的待发ACK，记录其关联的原ACK。生成门禁和时效视图读取原ACK的真实回执，不给每条消息伪造一次发送。未归属、不同问题、已尝试或结果不明的ACK不自动合并；这不替代尚待接通的连续图文语义归属。

已显式准入的个人微信测试消息，可以基于同一份已确认语义决定进入原自动答疑队列，仍等待原ACK核验；测试稿和追问不要求创建正式绩效单元，正式绩效排除规则保留。此接线不提供语义模型、不自动开放群范围，也不代表真实网页和发送已验收。

## 保留与停用

| 处理 | 内容 |
| --- | --- |
| 保留 | 原始事实、去重、持久游标、版本/选项映射、ANSWER 检查、有限重试、实际交付、绩效、密钥与路径保护 |
| 当前默认 | 现有工作台控制采集；独立 CLI 用于历史基线、维护或单独运行 |
| 移出采集入口 | 未成功取原图的 Qt/UIA 实验命令；代码、测试和原失败证据保留，不能作为可用取图流程 |
| 按需兼容 | 已有企业微信原生 CLI/MCP、文件导入、Worker 和旧任务恢复；不为精简重写稳定实现 |
| 不扩建 | 官方 CLI/SDK 新通道、多个调度 Agent、多节点、自动主备、完整题库和大型监控 |

采集入口不再读取前台窗口元数据；不需要 Windows-MCP、UIA、截图或抢占焦点。去手写保持按需单图能力，有道搜题继续停用。完整上游发送、联系人修改及朋友圈功能不导入。

## 测试与证据

最新命令、通过/失败/跳过及真实验证统一记录于 [STATUS](docs/STATUS.md)。Mock、匿名本地 HTTP 和单元通过不能替代真实账号验收；符号链接权限不足的测试保留 SKIPPED，不计通过。

[旧操作说明](docs/LEGACY_OPERATIONS.md)保留以往可选入口与历史细节，不要求照旧启动全部进程。最新真实采集、界面尝试、未核验发送与测试结果以STATUS顶部记录为准；历史个人微信发送试验不代表当前允许个人微信外发。

## 作业帮图片先检索（ZYB）

[frs0n/zyb-search-api](https://github.com/frs0n/zyb-search-api) 是独立的作业帮单题图片搜索服务，使用非公开的作业帮 14.53.0 移动端协议。此仓库不复制其逆向算法或第三方答案，只调用本机 127.0.0.1 HTTP 服务。该服务会将题图上传到作业帮上游，请先确认合法使用权限、学生图片处理授权及服务条款；上游协议可能随时失效。

此能力接入已有 **MATCH_THEN_TEACH** 两阶段路径：在第一次 DeepSeek 题面核验之前，用学生原图请求 POST /v1/search。解析实际返回的 `decoded.mainPageInfo[*][*].tidInfo.question.content`，保留完整材料、题干、印刷题号及选项顺序；CSS 空白下划线保留为空位，没有印刷题号时明确标缺，不能按位置伪造题号。最多保存两份题面候选，不取相邻的答案、解析、VIP 广告或 rawResponse。结构齐全仍不等于与学生同版，题号和选项差异必须通过原图核验。

[ZuoYeBangPure](https://github.com/zy916/ZuoYeBangPure) 是面向 Android 作业帮客户端的 LSPosed 净化模块。当前 Windows 链路直接使用本机搜题 API，不安装该模块或安卓环境；借鉴其明确限定拦截对象的思路，候选提取按结构排除广告、视频及更新分支，不按关键词删改题目正文。原始响应仍保存在私有证据目录。

Windows 单独启动本机服务（不要开放公网）：

~~~powershell
git clone https://github.com/frs0n/zyb-search-api.git
cd zyb-search-api
py -m pip install -e .
zyb-search-api --host 127.0.0.1 --port 8080
~~~

然后在 Answer Agent 项目根目录执行：

~~~powershell
New-Item -ItemType Directory -Force data\private | Out-Null
Copy-Item config\zyb-search.example.toml data\private\zyb-search.local.toml
notepad data\private\zyb-search.local.toml
~~~

只有确认有权上传学生图片后，才将私有配置中的 enabled 和 allow_image_upload **都设置为 true**。可用 ANSWER_AGENT_ZYB_CONFIG 环境变量显式指定私有 TOML 配置路径。endpoint 仅接受本机 http://127.0.0.1:<端口>/v1/search，不接受非本机服务、任意网址或重定向。

将原 Answer Agent 自动答疑配置切到 backend=ego_lite、ego_policy=MATCH_THEN_TEACH，沿用原冻结 ANSWER、空间、页面与消息源要求启动。原 Brave 文本搜索可保持关闭；启用 ZYB 后，只要学生题面完整，即使上游搜不到或不可用，仍可走 DeepSeek STUDENT_ONLY 的原图核验。普通追问复用原结果；题面实质更正重新检索。**DIRECT_ORIGINAL 单阶段路径不会触发本插件**，要保证“搜题优先”必须选择两阶段流程。

没有可支持图片记录 NO_SUPPORTED_IMAGE；上游失败标记 UNAVAILABLE，不能谎称无命中；图片发生哈希变化则阻断。可用 `authorized_image_sha256` 将上传范围限制为已授权测试图。请求前保存原图哈希对应的意图，完整响应仅存私有目录；跨任务及重启复用同一真实响应，超时或中断的未知请求不自动重传。搜索状态与必要证据哈希仍冻结到原 run 和 audit。本适配器不增加发送权限，也不改变 ANSWER 教学、Outbox 或正式绩效计算。

离线测试（不联网访问作业帮）：

~~~powershell
python -m unittest -q tests.test_zyb_search tests.test_question_matching
~~~
