# Answer Autopilot 维护指南（写给接手的 Agent）

这份文件写给以后维护本仓库的 Agent（Claude Code、Codex 等）。动手前先读完第 0 节；第 7 节是排查手册，出问题时直接查。

## 0. 先记住这几条

这些是用户明确定下的规矩，比代码里任何注释都优先：

1. **不加不必要的防御性措施。** 旧版（已删除）就是因为层层核验、任何一处不一致就停住，结果真实题目被丢掉。鲁棒性靠重试、退避、可恢复的状态和自动重启，不靠拒绝执行。只保留防止真实伤害的两类检查：
   - 发送前核对当前会话的群标题，不发错群；
   - 发送中断后，先在聊天记录里找是否已经发出，不重复发送。
2. **测试在企业微信「测试」群里真实进行，不写离线仿真。** 「测试」群就是专门用来测的，可以往里发消息。三个正式群（27S🌟English答疑1群、27S💡English【答疑2群】、28E🍊English答疑3群）只由用户在界面上开关，Agent 不要替用户打开。
3. **所有配置都要能在前端完成。** 新增一个设置项，要同时改 `config.py`（字段和类型转换）、`service.py`（如果需要专门接口）和 `ui/app.js`（设置页表单）。
4. **交付规则已与用户确认，改动前先问：**
   - 学生停止发消息满 `settle_seconds`（默认 120 秒）才算这一问发完，然后回“收到”；
   - “收到”之后等 `answer_delay_seconds`（默认 300 秒）再发讲解；
   - 讲解按自然段一条一条发，第一段以“＠学生名”开头；写作批改的每篇范文单列一条，保留内部换行。超过单条字数上限才拆开续发，保留全文；
   - 末尾的【汇总】（题号答案）不发，只作核对项；
   - 回答发出前学生补发的内容并进同一道题重新作答；
   - 同一个学生是一段连续对话，追问接着前文讲；
   - 缺题面先往前翻聊天记录补齐，翻不到就请学生补发；
   - 一次问很多题，先拆讲解任务再逐个讲；
   - 作文、写作、素材类问题走写作 Skill，不能送到阅读那边。
   - 请学生发清晰版本**只有一个判断标准：人眼能不能看清**这一处印刷字（看不清的原因如被挡住、被涂改盖住、拍糊、没拍进来），由 U2 看原图代人眼判定；人眼能看清、只是程序没识别出来的，要改进识别，不能推给学生。这时这几个空不讲、【汇总】写待定，回复最后一段请学生发清晰版本：默认由 DeepSeek 按看不清的位置和原因写一两句（`brain.resend_request`，语气参考 `unclear_text`，失败时用它），关掉 `unclear_by_deepseek` 就直接发 `unclear_text`。作答的模型只写“【看不清】空号”标记（`segments.split_unclear`、`pipeline._settle_unclear`、`pipeline._resend_request`）。
   - 值守时段只管收题：时段外不读新消息，已收下的题答完、发完再停。
5. **ANSWER 课程仓库只读。** 讲题方法以 `E:\作业帮\.tools\ANSWER-acceptance-1c388a0`（rockpunkgod/ANSWER）为准，不要改它。在群里怎么交付，写在本仓库的 `helpdesk/autopilot/answer_spec.md`，用户也可以在设置页改。
6. **只在本地提交，不推送。** 仓库配了远程 `origin`（rockpunkgod/answer-agent），但用户没让推送，GitHub 上的 v1.0.0 发布包也不要替换。
7. 用户说过“不一定按我的来，你看怎么最好”。可以自己判断最合适的做法，做完说清楚选了什么、为什么。

## 1. 它是什么

一个 Windows 桌面程序，在企业微信里无人值守地答疑，流程如下：

1. 依次查看开启的群，用后台截图和 OCR 读出新消息。
2. 把一个学生陆续发来的文字和照片合成一道题；照片到企业微信缓存里找原图，再 OCR 成文字。
3. 本地 Ollama 模型先做九类意图分流，纯致谢/转述/无关消息忽略；DeepSeek 判断具体题型、材料归属并拆出讲解任务。整批追问按同一学生的图片目录逐篇覆盖。
4. 按 ANSWER 对应题型的 Skill 作答。
5. 在原群里先回“收到”，再分段发出讲解。

程序全部在 `helpdesk/autopilot/` 下，约 3400 行，不依赖仓库里的其他代码。

## 2. 文件分工

| 文件 | 管什么 |
|---|---|
| `helpdesk/autopilot/__main__.py` | 入口和命令行：`open`（默认，启动后台并开窗口）、`--background`、`service`、`run`、`status`、`peek`、`enable/disable 群名`、`pause/resume`；单实例锁；Edge 应用窗口 |
| `helpdesk/autopilot/service.py` | 常驻后台：看护工作进程（退出或 10 分钟无心跳就重启）、本地网页界面和全部 `/api/*` 接口、开机自启和桌面快捷方式 |
| `helpdesk/autopilot/agent.py` | 组合根：创建存储、企业微信窗口、模型和线程池，把下面四部分组成一个 `Agent`；设置热加载 |
| `helpdesk/autopilot/scheduler.py` | 窗口调度内核（仿 FreeRTOS）：每群一个读取任务和一个发送任务、一个补语境任务，按优先级和轮转挑一个运行；未读角标作中断；老化防饿死；读取失败只退避该群的读取，发送失败只退避该题 |
| `helpdesk/autopilot/reader.py` | 读消息：打开群、核对标题、找“读到哪了”、记录新消息并归题、往前翻补语境、识别老师人工回复 |
| `helpdesk/autopilot/pipeline.py` | 模型流水线（线程池）：组装题目材料（含引用回复、对话历史、图片目录）→ 意图 → 题型和讲解计划 → 搜题/去手写 → 逐任务作答 → 汇总核对 |
| `helpdesk/autopilot/delivery.py` | 发送：一次发一条“收到”或一段讲解、输入框清空、发送后回读、中断恢复 |
| `helpdesk/autopilot/common.py` | 共用的小工具：错误类型、值守时段、消息比较（形近字符视为相同） |
| `helpdesk/autopilot/grading.py` | U2-Flash（云知声）看图判对错：照片转正后按颜色分出红笔，学生版和编号的红笔版各切两半交模型读，按篇和题号合并出每题学生答案、批改（对/错/未批改/未作答/看不清）和红笔订正；按图片内容缓存在 `u2-grade\` |
| `helpdesk/autopilot/archive.py` | 非值守整理归档：已答的题写成 Markdown（原题、答案、学生痛点）加痛点汇总表，提交并推送到用户的 git 仓库（框架，供用户完善） |
| `helpdesk/autopilot/align.py` | 作业帮原题按学生试卷（本地 OCR）对齐题号、题目顺序和选项字母 |
| `helpdesk/autopilot/vision.py` | 从像素读企业微信：布局识别、标题、侧栏、聊天区切分（消息、发送者、图片）、输入框状态 |
| `helpdesk/autopilot/wecom.py` | Win32：找主窗口、PrintWindow 截图、后台点击/输入/按键/滚轮（PostMessage，不抢前台） |
| `helpdesk/autopilot/images.py` | 缩略图 → 企业微信缓存原图匹配；照片四个方向试 OCR |
| `helpdesk/autopilot/brain.py` | DeepSeek：判题（题型、讲解任务、是否缺题面）、题型路由、Skill 装载、多轮对话作答 |
| `helpdesk/autopilot/local_intent.py` | 本地九类意图判断；只接收精简文字和图片数量，不讲题 |
| `helpdesk/autopilot/search.py`、`youdao.py` | 作业帮原题检索核对与有道去手写兜底，保留原图并缓存结果 |
| `helpdesk/autopilot/delivery_queue.py` | 持久的多群发送轮转；每群每次一条，题目状态仍是唯一待发事实 |
| `helpdesk/autopilot/segments.py` | 拆出【汇总】、核对汇总与正文、按自然段分条 |
| `helpdesk/autopilot/store.py` | SQLite（WAL）：群、消息、题目、键值、事件；启动时自动补列 |
| `helpdesk/autopilot/config.py` | 设置的默认值、读写 `config.json`、数据目录 |
| `helpdesk/autopilot/answer_spec.md` | 默认的 DeepSeek 回答规范（交付形式、追问、多题、汇总格式） |
| `helpdesk/autopilot/ui/` | 前端：`index.html`、`app.css`、`app.js`，原生 JS，无外部依赖 |
| `AnswerAutopilot.spec`、`AnswerAutopilot.pyw`、`tools/build_autopilot.py` | PyInstaller 打包与安装 |

## 3. 运行时结构

- **安装位置**：`%LOCALAPPDATA%\Programs\AnswerAutopilot\AnswerAutopilot.exe`
- **数据目录**：`%LOCALAPPDATA%\AnswerAutopilot\`，包括 `config.json`、`autopilot.db`、`deepseek.key`、`autopilot.log`、`heartbeat`、`thumbs\`、`window-profile\`。可用环境变量 `ANSWER_AUTOPILOT_HOME` 改到别处。
- **进程**：
  - `AnswerAutopilot.exe service`：后台服务，提供界面（http://127.0.0.1:8770/）并看护工作进程；
  - `AnswerAutopilot.exe run`：工作进程。

  两者各有一把按数据目录区分的单实例锁。关掉界面窗口不影响后台。
- **设置热加载**：工作进程每个窗口任务前检查 `config.json` 的修改时间，变了就重新加载，不用重启。

### 窗口调度（`scheduler.py`，仿 FreeRTOS 的协作式内核）

企业微信窗口像单核 CPU：一次只能做一件事。模型调用在线程池里并行，凡是要动窗口的事都是内核里的一个任务：

| 任务 | 类型 | 优先级 | 什么时候 READY |
|---|---|---|---|
| `read:群名`（每群一个） | 周期任务 | 1；被“中断”唤醒时 3 | 到了下一次释放时间；或被中断唤醒 |
| `send:群名`（每群一个） | 事件任务 | 3 | 发送队列里这个群有到期的一条“收到”或一段讲解 |
| `context`（全局一个） | 事件任务 | 2 | 有题目在 `NEEDS_CONTEXT` |

- **状态**：`READY`、`BLOCKED`（等时间或等事件）、`SUSPENDED`（群已关闭，或这个群只剩等人工确认的发送）。界面上运行中的那个显示为 `RUNNING`。
- **每一轮**（`kernel_turn`）：唤醒模型任务 → tick hook 扫一次中断源 → 刷新任务表 → 挑优先级最高的 READY 任务运行到底（窗口手势不能中途抢占）。同优先级轮流，最久没运行的先上。
- **周期读取用 delay-until**：下一次释放 = 上一次释放 + `poll_seconds`，读得慢不会把后面所有读取往后推；落后太多就从现在重新起算。
- **中断源（tick hook）**：每 `SCAN_SECONDS`（4 秒）截一帧，不点击：
  - 侧栏出现红色未读角标（`vision.unread_badges` / `badge_groups`）→ 立即唤醒那个群的读取，优先级 3；
  - 当前打开的群画面变了 → 唤醒这个群的读取。如果是我们发出后 `OWN_SEND_SECONDS`（10 秒）内的变化，多半是自己的消息落进群里，只按普通优先级读回，不抢先。
- **老化（aging）**：任何任务 READY 超过 `AGING_SECONDS`（30 秒）还没轮到，就提到优先级 3 加入轮转。上线时出现过：发一个 6 段的回答，每段都让当前群画面变化、触发高优先级读回，其他群的读取一次都没跑；老化之后它们会被穿插进来。
- **任务通知**：模型线程答完题会 `self.wake.set()`，内核从睡眠里醒来重新调度。没有 READY 任务时，睡到最早的唤醒时间或下一次扫描。
- **任务表公开**：每轮把任务表写进 `kv: scheduler`，总览页的“调度任务表”显示每个任务的状态、优先级、还要等几秒、运行次数和备注；`/api/overview` 的 `scheduler.tasks` 也能看到。

- **值守时段只管收题**。本机按东京时间周一至周五 20:00 开始，周六、周日 11:00 开始，每班次日 08:00 结束。设置页的 `weekend_duty_start` 留空时沿用 `duty_hours`。凌晨按前一天开始的班次计算。时段外不收新题，已经收下的题照常判题和交付。

周期读取仍是兜底：角标识别漏了，最迟一个 `poll_seconds` 也会读到。有了角标中断，`poll_seconds` 可以设得比以前长。

失败只影响出事的地方：
- 读取失败：只退避这个群的读取（10→20→…→300 秒），它的发送照常；
- 发送失败：只退避这道题（`kv: delivery_retry:{题目ID}`），群照常读取，其他题照常发；
- 发送结果一直无法确认超过 10 分钟：这道题被暂停（`kv: delivery_hold:{题目ID}`），总览和题目详情醒目提示，由人点“已发出”或“补发”解除。

### 题目状态机（`questions.status`）

```
COLLECTING ──学生停发 settle_seconds──▶ READY ──判题──▶ CLASSIFYING
   ▲                                                        │
   │                    ┌───────── needs_answer=false ──────┼──▶ IGNORED
   │                    │      缺题面且未翻过 ──▶ NEEDS_CONTEXT ──窗口线程往前翻──┐
   │                    ▼                                                          ▼
   │             CLASSIFIED ◀───────────────────────────────────────────────────────┘
   │                    │
   │                    ▼
   │             ANSWERING ──按讲解计划逐任务作答──▶ ANSWERED ──收到已发且等待满──▶ SENDING ──▶ SENT
   │                                                                                (逐段，可续发)
   └── 回答开始发出前，同一学生又发消息：重置回 COLLECTING，合并后整体重答
旁路：HUMAN（老师已人工回复）、SKIPPED（界面跳过）、FAILED（多次失败）
```

- 模型线程对状态的每次写入都带条件（`WHERE status=?`）：学生中途补发导致题目被重置时，过时的结果会被直接丢弃。
- 同一学生的题严格按顺序处理：前一题还没答出来，后一题不开始。
- `ack_state` 单独记录“收到”的状态：`PENDING` → `DUE` → `SENT` / `FAILED` / `SKIPPED`。讲解一定在“收到”之后发出；“收到”发送失败不会卡住讲解。

### 消息角色（`messages.role`）

| 角色 | 含义 |
|---|---|
| `student` | 学生消息 |
| `self` | 本账号发出、且能对上我们发过的内容 |
| `human` | 本账号发出、但不是程序发的，也就是老师人工回复 |
| `staff` | 名字含“老师”“助教”的人 |
| `system` | 居中的时间、撤回提示 |
| `old` | 首次读取时，最后一次回复之前的旧消息 |
| `context` | 往前翻找补进来的语境，不参与“读到哪了”的定位 |

## 4. 主要流程

### 4.1 读消息（`vision.parse_chat`、`reader.read_view`、`reader.ingest`）

- **布局每帧重新识别，不用固定坐标。**
  - 输入框 = 窗口下半部最大的纯白区域；
  - 聊天区 = 输入框左右各外扩 18 px、从标题栏横线到输入框上沿；
  - 聊天背景色 = 在标题栏色、聊天区众数色、输入框上方众数色中，选能分出最多空白行的那个。曾经把输入框上方的灰色气泡当成背景，整屏粘成一块，消息全部丢失。
- **切分**：按“有内容的行”切成横带，再分类（贴着聊天区上沿或下沿的标为 `cut`，不处理；往回翻页时下沿常有半张图，以前被当成一条新图片记下，缩略图不全，找不到原图，还和完整那张重复）：
  - 左侧灰字、高度不超过 30 px 的是名字行，去掉“@微信”后缀；
  - 有足够高度、颜色杂的是图片；
  - 蓝色气泡（b−r > 30）是本账号的消息；
  - 居中的是时间或系统消息；
  - 其余是文字。
- **已读位置**。每群保存上次成功读取的聊天画面摘要、最多 32 条画面记录及数据库末条编号。中断后如果数据库已前进，使用已提交的消息恢复。匹配时，紧贴气泡前的时间标签可佐证短消息：把“23:38”和次日显示的“昨天23:38”按各自采集日期换算到同一分钟，同时核对发送者及内容。缺少明确时间时继续用相邻消息顺序或唯一长文字定位。时间标签本身不充当消息边界。
- **先回到最新消息**：每次读取打开群后先把聊天区滚到底，再截图。企业微信可能停在上次的位置或第一条未读处，而找边界只往上翻，停在中间时边界在下面，永远找不到。
- **往上翻时等加载**：翻页后画面没变，先等 0.8 秒、1.5 秒再看两次，确实不变才算到顶。企业微信是滚动时才加载更早的记录，之前曾因此在第 1、4、13 页就误判到顶。找不到边界时，日志（`autopilot.log`）记下已存记录末尾和画面首尾的指纹，便于排查。
- **太久没读就不往回翻**（`reader._boundary_is_stale`，设置 `resync_after_hours`，默认 3 小时）：第一屏找不到已读位置、且最后一条记录早于这个时长（隔了非值守时段、群关过一阵）时，直接按首次读取规则在当前画面重新同步，不再往回翻最多 120 屏。11-18 晚 2群 的已读位置停在凌晨 01:38，开群后一屏屏往回翻到第 49 屏，整个窗口被占住，找到了也会把一整天的聊天当新题收进来。值守中短暂离线（不到 3 小时）仍照常往回找。
- **日期不可能就是错配**（`reader._impossible_date`）：往回翻找到的“已读位置”之后，如果居中的时间标签写着比最后一条记录早两天以上的日期，就是匹配到了历史里长得像的一段。11-18 晚 2群 往回翻 74 屏，边界落到了“11月10日”，8 天前的 15 条消息被当成新题（#31、#32，已跳过），之后每次读取都去找那段旧消息、往回翻 120 屏。现在遇到这种情况记 WARN，直接按当前画面重新同步。
- **长消息的 OCR 波动**：30 字以上的文字比对阈值从 0.88 放宽到 0.8（同一条长消息两次截图曾读成“13分 Dear Jim long sime”和“u Dear Jim long time”，0.877，边界因此丢失）。
- **失败重同步**。先回查 15 屏，再试 30 屏，第三次使用设置页的离线回查上限（默认 120 屏）。翻到整屏截断的长气泡时，按画面是否移动继续向前。消息比较仍容忍形近字和历史尾部重复记录。重试后仍找不到才按首次读取规则恢复，并避免把已收过的学生消息重新入队。查找结束后回到底部。
- **引用回复**：气泡顶部有浅灰竖线的灰色块是被引用的消息（`vision._quote`），拆成 `quote`（发送者、显示的文字）存进 `messages.quote`，竖线下面的黑字才是学生这次说的话。组装题目时（`pipeline._resolve_quotes`）把引用找回完整原文：是我们的讲解就找到那一段，并把那道题的问答接进对话（不受 24 小时限制）；是学生的消息就找到那条原消息。
- **首次读取与重新读取**。新群只把最后一条老师或本账号回复之后的学生消息归题。有历史的群点击“重新读取”时先找既有边界；重建位置时，按时间或相邻记录找回边界便从该处按顺序处理，仍找不到才从最后一次老师回复后继续。活动记录列出跳过条数。单条消息入库和归题在同一事务完成。
- **发送者名字**：被顶边截断的名字行 OCR 不可靠，会向本群已认识的名字做模糊归一。
- **画面变化**。调度器与读取器使用完整聊天区域的像素摘要。重启或显式重新读取时仍校验已保存的画面与数据库末条编号。

### 4.2 归题（`reader._attach`）

- 同一学生在同一群的消息，并入他最近一道还没开始发送的题，状态为 COLLECTING 到 ANSWERED 中的任一种。
- 如果那道题已过了 COLLECTING，就重置（清掉题型、计划、回答），重新收集。
- 每并入一条消息都刷新 `updated_at`；停发满 `settle_seconds` 后，题目变成 READY。

### 4.3 判题、计划、缺题面（`brain.classify`）

- 一次 `deepseek-chat` 调用（JSON 模式），返回 `needs_answer`、`type`、`targets`、`context_missing` 和 `tasks`。
- **题型**（`TYPE_HINTS`）：阅读理解、七选五、完形填空、语法填空、读后续写、应用文、作文其他、客观题方法、听力、其他英语问题。每种题型对应的 Skill 文件见 `SKILL_FILES`。
- **`route()` 兜底**：文字或图片里出现续写、应用文、作文、素材、语料、描写等字样时，强制走写作类题型；出现“语法填空”时，归到语法填空。
- **讲解任务 `tasks`**：同一篇、同一题型的题归为一个任务，记下材料名、题号、图片编号和学生的疑问，存在 `questions.plan`。不再按8个截断；`context_plan`保存范围、来源批次和稳定的图片目录。
- **缺题面**：模型判定缺题面，或者满足关键词规则（出现“第N题/这道题”，但本次消息和此前对话里都没有图片），就进入 NEEDS_CONTEXT。

### 4.3a 看图判对错（`grading.py`，判题型之前）

- 本地 OCR 分不清红笔和黑笔，学生发一页批改过的卷子问“这几道题的错因”时，以前只能讲他点名的那一空。现在判题型前，把该学生图片目录里的照片（本批优先，最多 12 张）交给 U2-Flash（`u2-flash`，OpenAI 兼容接口 `https://maas-api.unisound.com/v1`，Key 在 `u2.key`）。
- **先按颜色把红笔分出来，再让模型看**（`red_ink`、`separate`、`red_marks`）。直接让模型看原图时，它常把学生自己划掉重写的黑字当成红笔订正，或把红笔订正当成学生答案：
  1. 红笔像素：红度（R 减去 G、B 中较大者，再减去纸张本身的偏色）> 16，并且必须连着红度 > 30 的笔画（滞后阈值）。偏粉的照片上，淡红笔的红度只有 27–35，黑笔是 −8；纸背透过来的红字是没有“强核”的零散点，会被滤掉。
  2. 学生版：红笔区域用周围纸色修补掉（`cv2.inpaint`；直接涂一个整页颜色会留下能读出来的灰色字影）。
  3. 红笔版：其他内容淡化成浅灰，每一处红笔痕迹用蓝框框出并编号 R1、R2……
  4. 各切成重叠 8% 的上下两半，共四次调用并行：学生版问“每个题号学生的最终答案”，红笔版问“每个编号属于哪篇哪题、是勾/叉/字、写的什么”。
  5. 按题号合并：勾 = 对，叉或红字 = 错，附近没有红笔 = 未批改，红字和学生答案一样 = 看不清；同一半里题号唯一时不依赖两次给的篇名是否一致。5 个字母以上、和印刷字完全一样、又不在红笔 OCR 里的“订正”判为把印刷字读成了红笔，去掉。
- **效果（绍伊古 3 张批改卷、37 个空，人工逐空标注）**：直接看图 21/37 判对、把对的报成错 5 个；分色加编号后三次运行 32、27、32/37，错报 0–1 个（27 那次是红笔那一看整半张没回答，已加“覆盖不到六成就重问”）。剩下的多是“看不清”：模型有时把正确答案当成学生写的。评测脚本思路：人工逐空标出“对/错/未批改、学生答案、订正”，按篇和题号比对。
- **每个记号单独特写读**（`_read_marks`、`_apply_marks`）：偏淡的照片上，半张图那一看能把记号归到对的空，却会读错记号本身（把红笔 into 读成 Indonesian、小勾读成叉）。所以每个编号的记号都切一张特写，用低思考强度单独问“勾/叉/划线/字”，结果替换半张图那一看对记号内容的判断，半张图那一看只负责“这个记号批的是哪个空”。一个空上有勾而没有叉，就算对：旁边空的记号被误归过来，不能把它改判成错。
- **看不清的空做特写复核**（`_closeups`）：“看不清”是红字和学生答案读成一样，要么红笔那一看把浅灰的学生字抄成了红字（其实是勾），要么学生那一看把正确答案当成了学生写的（模型懂语法，会替学生“做对”）。对每个这样的空切两张小图：彩色原图上只框这个记号，问“勾/叉/划线/字”；学生版上以这个位置为中心、几乎不带句子，逐字母照抄学生手写。勾 → 对；叉、划线 → 错；字 → 错，订正用特写读出的字。
- **合并时的两条规则**：按题号匹配到的红笔记号，只补给本半张里没有这个题号的情况（以前会补到同一半的另一篇，产生重复的“?”）；上下两半重叠的空，判定取更明确的一次，学生答案取真正读出来的那一次。
- **其他颜色的批改笔**（`mark_ink`）：先找红，再找绿、紫，取墨迹明显最多的那种（非红色要多出一倍才取代红）。蓝色不算批改笔，很多学生用蓝笔答题。用把红笔换成绿、紫的照片验证过，记号数量基本一致。
- **没有彩色批改笔时**（铅笔、黑笔、蓝笔批改，或根本没批改）：在原图上额外问一次，只认明显的勾和叉，划掉重写、圈画都不算。手写订正和学生自己改的分不开，所以不认。在去掉红笔的三张卷子上验证：全部判为未批改，没有一个错报。
- 整页没有彩色批改笔时只做学生版和上面这次。`reasoning_effort` 用 high；max 会超时或返回空。调用走流式，单次最长 `u2_timeout_seconds`（300 秒）。
- 结果存在 `questions.grading`，按图片内容和 `VERSION` 缓存在数据目录 `u2-grade\`，追问和重新生成不再重复调用；缓存里还留着两次“看”的原始结果（`looks`），改合并规则时可以离线重算。
- 判题（`CLASSIFY_PROMPT` 第 8 条）：学生没点题号、只说看错因时，只把批改为错的题按篇拆成任务，focus 里写上学生原答案和订正。作答时 DeepSeek 拿到这几张图的作答与批改，先点出学生原来填的，再讲错在哪；订正只作参考，和题面推理冲突时以推理为准；回复里不提“批改记录/看图”。
- 失败（没 Key、请求失败、只有缩略图）只跳过这一步，照原来按 OCR 文字规划。每张图约 3–5 分钟（四次调用并行，个别要重问，看不清的再做特写）。
- **“收到”不等它**：本地意图判断是提问（类别 1–6）就立刻把 `ack_state` 设为 `DUE`，“收到”在题目还是 READY/CLASSIFYING 时就能发；看图、判题、作答都在“收到”后的 5 分钟里进行。本地意图关闭或回退时，仍是判题后才回“收到”。

### 4.3b 非值守整理归档（`archive.py`）

- 值守结束、手上的题都答完后（调度器的 `maybe_archive`，11 小时内只跑一次），或在设置页点“立即整理一次”，把上次之后已发出（SENT/HUMAN）的题写成 Markdown，提交到归档仓库，配置了 GitHub 地址就推送。`kv: archive:last_id` 记录整理到哪道题，`archive:last_run` 记录上次结果，同时只允许一个整理在跑（`archive.lock`）。
- 仓库结构：`README.md`（按天索引）、`pain-points.csv`（每题一行：痛点、知识点、错因类型、建议，便于筛选汇总）、`日期/README.md`（当天按群列表，每次从 csv 重新生成，不会重复）、`日期/群名/q题目ID-题型.md`（一道题一页）。
- 一道题一页：学生痛点（DeepSeek 按 `PAIN_PROMPT` 从学生原话、讲解计划的疑问、看图读出的错题和讲解里概括）、学生的提问、做错的空、原题（有作业帮原题用原题，否则用去手写后的识别，再否则用照片识别）、答案（【汇总】）、讲解。
- **去重**（`problem_key`、`find_duplicate`）：同一道题（按题图的本地 OCR 文字，前 800 个字母模糊比对 ≥ 0.8；没有题图的方法题按提问原话 ≥ 0.9）只出一页。追问没发新图时，题面取它讲解计划用的图（`context_plan.catalog_ids`），旧题没有这个记录就取同一学生上一道带图的题。仓库根的 `index.json` 记每道题的 key 和页面，页面旁的同名 `.json` 记它每一次提问（学生代号、日期、题号、原话、痛点），重复时追加。实测 20 次提问合成 14 道题，跨两次整理也能合上。
- **重复次数和合并痛点**：重复的题页首写“这道题一共被问了 N 次”并列出每次；痛点由 DeepSeek 把意思相同的合为一条并标次数（`MERGE_PROMPT`，每次提问必须且只能归入一条，否则逐条列出）；知识点、错因类型按出现次数标注。当日索引里重复的那次标“（重复第 k 次）”并链接到合并后的页面；`pain-points.csv` 末列是第几次。
- **痛点汇总**（`痛点汇总.md`，`SUMMARY_PROMPT`）：每次整理后把所有提问的痛点按相同卡点归类，标次数、从多到少，链接到对应题目；DeepSeek 的归类没覆盖全部提问时保留上一版不覆盖。
- **这是框架，用户会自己完善**：页面长什么样改 `render_question`，痛点怎么概括改 `PAIN_PROMPT`。默认学生名字换成固定代号（`archive_anonymize`），不附照片（`archive_include_images`）；仓库必须是私有的。推送用本机 git 已登录的账号，程序不保存 GitHub 凭证。
- 设置都在设置页“非值守整理归档”里，默认关闭。

### 4.3c 学生转发的聊天记录（`records.py`）

- 聊天里的“XX的聊天记录”卡片是白底框：一行标题加三行灰色预览（“张博栋: [图片]”）。以前左侧的这几行被当成发送者名字行，整张卡片丢失；现在 `vision._record_card` 按“标题以‘的聊天记录’结尾、下面几行都在纯白底上”合成一条 `kind='record'` 消息。
- 每次读群后（`reader.visit` → `open_records`），对还在 COLLECTING/READY 的学生卡片：在画面上找到它，双击打开「转发消息详情」窗口（类名 `ForwardMessageWnd`），逐屏截图、滚动到底，按“姓名@单位 日期 时间”发送行切出每一条（`parse_record`）：带浅色边框的是图片，否则是文字。图片是懒加载的，打开和每次滚动后都等到没有约 123 px 的占位图再读（最多约 6 秒）。读完关窗口、确认回到本群。
- 图片先到企业微信缓存里找原图（实测 7 张全部找到），找不到就保存窗口里的清晰图（`record-images\`）。每条存成 `role='record'` 的消息挂在这道题上，图片照常进图片目录、本地识别、看图判对错、搜题；卡片那条的文字换成整段记录的摘要。`role='record'` 和 `context` 一样不参与找“读到哪了”。讲题时这些消息标“（学生转发的聊天记录里的）”。
- 每张卡片最多试两次（`kv: record_tries:{消息ID}`，读完记 `record_done:{消息ID}`）。实测在「测试」群：7 条（7 张图片）约 54–60 秒，图片原图全部在缓存里找到。
- **先读完记录再规划**：发现卡片时把这道题的 `next_try_at` 推后 10 分钟，读完（或两次都失败）再放开。上线时出现过：学生停发满时间后题目直接进了判题，只拿到卡片的三行预览，答成了“请补发题目”。
- 只关本程序自己打开的「转发消息详情」窗口：双击后新出现的窗口句柄记在 `kv: record_windows:ours`（崩溃后下次先关掉），读完关掉这些；双击前就开着的（比如老师自己打开的）不动。窗口里一条都没读出来会记 WARN 并再试一次。
- 旧版本把卡片存成“标题一行 + 每行预览一行”，现在画面上是一条 record 消息；找“读到哪了”前用 `records.collapse_cards` 把旧的几行合回一条，否则这个群会一直重新定位。

### 4.4 往前翻补语境（`reader.fill_context`，调度器的单独任务）

- 在该群向上滚屏最多 15 屏，收集这个学生此前的照片和文字；排除这 24 小时内已经记录过的。找到照片后再多翻一屏，把同一组照片收全，然后滚回底部。
- 找到的消息以 `role='context'` 挂到这道题上，题目改回 READY，重新判断和规划补齐后的题面。
- 什么都没找到也照样作答：回答规范要求这种情况下请学生把题目拍全补发，汇总写“题号 待定”。

### 4.5 作答（`brain.conversation`、`pipeline._answer_by_plan`）

- **一个学生一段对话**：本群这个学生最近24小时、最多50轮用于建立材料目录；只有已发送或人工已答内容进入老师回复历史。每个任务使用稳定图片编号及完整题面，不因历史约4万字预算而丢掉任务实际材料。
- **系统提示**：`ANSWER_PREAMBLE`，内容是对应题型的 ANSWER Skill 原文，再加上回答规范（`answer_spec`）。
- **逐个任务作答**：每个任务单独调用一次 `deepseek-reasoner`。第一部分称呼一次“同学”，后面的部分开头点明接下来讲哪一篇、哪几题。
- **题面的三层文字**（按 11-18 的实测，DeepSeek 只看文字给 31 个空作答，各两次）：只给照片 OCR 76%，只给去手写后 OCR 64%（去手写会连空号、下划线一起擦掉，整串答案错位一格），两者都给 86–89%。所以有道去手写保留，作为原 OCR 的补充一起给。
- **空位表**（`grading.blank_map`）：U2 读学生答案时顺便读每个空前后 3–6 个印刷词和括号里的提示词，和本地 OCR（原图加去手写）比对，对不上的标“仅供参考”，作答时附在本任务题面后。剩下的错大多是空号错位、提示词被学生字盖住，这张表就是治这个的。还核对位置（`_anchored`）：OCR 里找得到这个空号时，U2 说的“空前的词”必须紧挨在空号前面（或“空后的词”紧跟其后），否则这一条直接不给（只加警告时 DeepSeek 仍会被它带偏）。学生圈出的印刷词曾被当成空。OCR 里找不到空号（被圈、被盖住）或空号挤在一串乱码里（“63. 62. 00”）时不判。实测 D 方案（两层文字 + 空位表 + 续页末尾）70/72 = 97%，剩下的错就是那个被圈的词。
- **上一页末尾**：只有这篇是从上一页接过来的（任务材料名或这张图看图读出的第一篇带“续”字），才附上一张图片末尾 600 字。曾经对一篇新文章也附上，DeepSeek 把上一页那篇的答案填进了这一篇。
- **实在看不清的空**（`pipeline._settle_unclear`）：DeepSeek 只能写“【看不清】空号”。程序先让 U2 看原图复核这几个空（`grading.recover_blanks`，照抄原句和提示词，并判断是不是物理上看不出），读得出就带着原句重答这一任务，并记一条 WARN“识别缺口”（文字识别这里该改进）；判断标准只有“人眼能不能看清”：U2 判定人眼也看不清（`readable: false`，附原因），才按 `unclear_text` 话术请学生发清晰版本。U2 说看得清却没抄出原句的，记为待定和识别缺口，不问学生。用户要求这条收得很窄：人眼能看出的，必须靠改进识别，不能推给学生。
- **汇总与核对**：每部分各自拆出【汇总】并只与本篇正文核对，然后按材料名拼接核对结果，避免同号异篇互相抵消。核对结果只供参考，不会拦住发送。

### 4.6 发送（`delivery.send_due`、`delivery.send_text`）

- **多群队列**：调度器每次发一条，从全局队首群取；发完这个群移到队尾，下一段要等 `segment_interval_seconds`，期间其他群的发送和读取照常进行。同题段落保持顺序，群关闭或等待未到时暂跳过。`delivery_queue_v1`保存群顺序和段间最早时间，`delivery_pending:{题目ID}`记录发送中断前的回读证据；原题目 ACK 和段落状态仍是唯一发送事实。

- **顺序**：先发“收到”，等 `answer_delay_seconds`，再逐段发讲解。段与段之间停 `segment_interval_seconds` 秒；第一段加上 `reply_prefix`（全角“＠学生名”）。
- **发一段的步骤**（`send_text`）：
  1. 打开群并核对标题；
  2. 如果输入框里有残留：光标移到真正的末尾（↓×400，再按 End），然后退格，次数比内容长度多；
  3. 点击输入框，输入文字（WM_CHAR，换行用 U+2028）；
  4. 等输入框显示出文字，再次核对标题；
  5. 点击“发送”，等输入框清空；没清空就补按一次 Enter。
- **续发不重复**：`sent_segments` 记录已发了几段。重启后状态为 SENDING 时，先检查下一段是否已在聊天里，在就跳过，从下一段接着发。

## 5. 修改流程

1. **改代码**：只改 `helpdesk/autopilot/`。多行替换用编辑工具，不要用 Bash heredoc 里的 Python 去替换带 `\n` 的字符串，转义经常对不上，会静默失败。
2. **语法自检**：`python -X utf8 -B -c "import helpdesk.autopilot.agent, helpdesk.autopilot.service, helpdesk.autopilot.brain"`。改了前端再跑一次 `node -e "new Function(require('fs').readFileSync('helpdesk/autopilot/ui/app.js','utf8'))"`。
3. **能离线确认的先确认**：用真实截图跑 `vision.parse_chat`；用真实题目内容调 `brain.classify` 或 `brain.answer` 预演（不发送）。写法见 7.3、7.4。
4. **先提交，再构建**：`git add -A && git commit`。**提交前不要跑 `git clean -fdx`**，它会删掉还没提交的新文件，`answer_spec.md` 就这样被删过一次。
5. **停后台**：`Invoke-RestMethod -Method Post http://127.0.0.1:8770/api/service/stop -Body '{}' -ContentType application/json`
6. **构建并安装**：`python tools/build_autopilot.py`，约 1 分钟，会覆盖 `%LOCALAPPDATA%\Programs\AnswerAutopilot`。构建失败时安装目录不会变，先看日志里的 `ERROR:` 行。
7. **启动**：`Start-Process "$env:LOCALAPPDATA\Programs\AnswerAutopilot\AnswerAutopilot.exe" -ArgumentList '--background'`
8. **清理**：只删构建产物 `build/`、`dist/`，然后用 `/api/overview` 确认工作进程活着、群读取没有报错。
9. **在「测试」群里实测**：需要学生侧的消息，就请用户用学生号发。本机登录的是老师号，自己发的消息会被识别为 `human`，不算学生提问。要重做某道题，可以在界面上点“重新生成”或“重新判断题型”，或者调 `/api/question/action`。

需要临时拦住即将发出的内容时，先调 `POST /api/pause {"paused":true}`。暂停期间不判题、不作答、不发送，状态都留着。

## 6. 环境里的坑

- **Claude 桌面版的沙箱重定向。** 从 Claude 的 Bash 工具启动的 Python，写 `%LOCALAPPDATA%` 时会被 Windows 悄悄重定向到 `%LOCALAPPDATA%\Packages\Claude_pzs8sxrjxfjjc\LocalCache\Local\`，之后从那里读到的就是旧副本。凡是要读写程序数据（数据库、`config.json`、`deepseek.key`），用 PowerShell 工具或 HTTP 接口，不要用 Bash 里的 Python。仓库所在的 E 盘不受影响。
- **自动权限检查**可能拦截停止外部进程、创建开机启动项和快捷方式等操作。被拦就停下，请用户在界面上自己操作，不要绕过。
- **换行符**：`.gitattributes` 是 `* -text`，不做转换。源文件一律保持 LF。PowerShell 的 `Set-Content`、Python 文本模式的 `write_text` 在 Windows 上会写成 CRLF；修补文件时用 `read_bytes` / `write_bytes`。
- **DPI**：多显示器缩放不一致时，PrintWindow 位图是物理尺寸，企业微信只在左上角按逻辑尺寸绘制。`wecom.capture` 会把截图裁到实际内容范围（`getbbox`），点击时按 `client_rect / content_size` 换算坐标；所有坐标都以裁剪后的内容图为准。
- **企业微信的习性**：
  - 半角 @ 会弹出成员选择框，吞掉后面输入的字，所以前缀用全角“＠”。目前不是原生 @，学生收不到提醒。
  - 输入框里换行用 U+2028；按 Enter 就会发送。
  - 群名里的 emoji 会把标题 OCR 拆成几段，`read_title` 会把同一行拼起来；侧栏里的群名会被截断，所以按前缀匹配候选，点进去再看标题确认。
  - 侧栏一行里，群名后面还有「外部/内部」标签和时间，OCR 是分开的几个框。匹配前先去掉这些（`vision.name_entries`），否则「测试」+「外部」拼成「测试外部」，永远对不上，`GROUP_NOT_FOUND:测试` 就是这么来的。
  - 侧栏是按最近消息排序的，好几个小时没动静的群会掉出第一屏，这时用搜索框：输入群名后点和群名前缀一致的那条结果（同样去掉标签），没有才按 Enter。群里一有新消息就会回到顶部，角标中断也就能看到。
  - 缓存目录 `<WXWork>\<账号>\Cache\Image\<YYYY-MM>\` 下，一张图会存成小预览、原图和 `(1)` 三份，文件名不一定相同。匹配时在同一张图的几份里取分辨率最大的。
  - 语音气泡（`)))`、`31"`）、语音转文字留下的“转换完成”、悬浮的“回到最新位置”按钮，都已在 `vision.NOISE` 里过滤。
  - 投递消息的队列上限是 1 万条，`type_text` 和 `key` 每批之后会停一下。
- **DeepSeek**：
  - API 只收文字，照片全靠本地 OCR。
  - `deepseek-reasoner` 每次调用 15–60 秒。
  - 同一道题多次生成，答案可能不同（出现过第 12 空一次 B、一次 D），核对项只能查出汇总和正文不一致。
  - 返回 401 或 402（Key 无效、余额不足）不算失败次数，每 120 秒重试一次。

## 7. 排查手册

### 7.1 看状态

```powershell
Invoke-RestMethod http://127.0.0.1:8770/api/overview          # 工作进程、心跳、各群最近读取和错误
(Invoke-RestMethod http://127.0.0.1:8770/api/questions).items  # 最近的题；?status=FAILED&group=测试&q=关键词
Invoke-RestMethod 'http://127.0.0.1:8770/api/question?id=8'    # 单题：原文、图片、计划、对话记录、分段、汇总与核对
(Invoke-RestMethod 'http://127.0.0.1:8770/api/events?limit=50').items   # 活动记录（中文）
(Invoke-RestMethod 'http://127.0.0.1:8770/api/log?lines=200').text      # 程序日志
```

写操作都用 POST，接口在 `service.py` 的 `POST_ROUTES`。题目操作是 `POST /api/question/action {"id":N,"action":"…"}`，可用的 action 有：`retry`、`regenerate`、`reclassify`、`set_kind`（带 `kind`）、`save_answer`（带 `answer`）、`answer_anyway`、`skip`、`mark_sent`，以及被暂停发送的题用的 `confirm_segment`（那段其实已发出）、`resend_segment`（没发出，重发）。

### 7.2 只读查数据库（用 PowerShell）

```powershell
Set-Location E:\作业帮\tmp\answer-agent-model-pipeline
@'
import sqlite3
from helpdesk.autopilot.config import load
s = load()
db = sqlite3.connect('file:' + str(s.db_path) + '?mode=ro', uri=True); db.row_factory = sqlite3.Row
for r in db.execute("select id, side, sender, kind, role, question_id, substr(text,1,60) t from messages where group_name='测试' order by id desc limit 20"):
    print(dict(r))
'@ | python -X utf8 -B -
```

### 7.3 用当前画面检查识别结果（只截图，不点击）

```powershell
@'
from helpdesk.autopilot import vision
from helpdesk.autopilot.wecom import WeComWindow
f = WeComWindow().capture(); L = vision.detect_layout(f.image)
print(vision.read_title(f.image, L), L)
for m in vision.parse_chat(f.image, L): print(m.side, m.kind, repr(m.sender), m.cut, m.text[:60])
f.image.save(r'E:\作业帮\tmp\answer-agent-model-pipeline\frame.png')   # 看完删掉，截图含学生隐私
'@ | python -X utf8 -B -
```

整屏被识别成一条 `cut` 消息，说明背景色识别错了（见 4.1）。有的消息没出现，先看它是不是贴着顶边，或者被 `NOISE` 过滤掉了。

### 7.4 预演判题和作答（真实调用 DeepSeek，不发送）

用 7.2 的方式，在 PowerShell 里跑：

```python
from helpdesk.autopilot.config import load
from helpdesk.autopilot.agent import Agent
from helpdesk.autopilot.brain import DeepSeek
from helpdesk.autopilot.store import Store
from helpdesk.autopilot.segments import split_summary, check_summary, segments
s = load(); store = Store(s.db_path)
a = Agent.__new__(Agent); a.store = store; a.settings = s          # 不启动主循环，只借用 question_payload
payload = a.question_payload(store.one('select * from questions where id=8'))
brain = DeepSeek(s)
verdict = brain.classify(payload); print(verdict)                   # 题型、讲解任务、是否缺题面
tasks = verdict['tasks']
for i, task in enumerate(tasks, 1):
    body, summary = split_summary(brain.answer(payload, task['type'], task['targets'], task=task, part=(i, len(tasks))))
    print(summary, check_summary(body, summary), [len(p) for p in segments(body)])
```

只读不写：这段代码不改数据库，也不发消息。

### 7.5 常见错误

| 错误 | 含义 | 怎么办 |
|---|---|---|
| `DEEPSEEK_API_KEY_MISSING` / `HTTP_401` / `HTTP_402` | 没有 Key、Key 无效、余额不足 | 请用户在设置页处理；题目会自动重试 |
| `GROUP_NOT_FOUND:群名` | 侧栏和搜索都没找到这个群，或者标题核对不过 | 用 7.3 看 `read_title` 读出了什么；核对设置里的群名是否和企业微信完全一致 |
| `COMPOSER_NOT_FOUND` | 没找到白色输入框，企业微信可能停在别的页面或弹窗 | 看截图；一般下一轮会恢复 |
| `TYPED_TEXT_NOT_VISIBLE` | 打完字后输入框里看不到文字 | 焦点没落到输入框；检查 `editor_point` |
| `MESSAGE_STILL_IN_COMPOSER` | 点“发送”、补按 Enter 之后文字还在 | 题目停在 SENDING，下次会先查是否已发出再续发 |
| `COMPOSER_NOT_CLEARED` | 清不空输入框里的残留 | 用 7.3 看残留了什么 |
| `WECOM_NOT_RUNNING` / `WECOM_NOT_RESPONDING` | 企业微信没开或卡住 | 群按 10→20→…→300 秒退避重试 |
| 群“首次读取，记录了 0 条消息” | 画面被一条长消息占满，或者识别失败 | 用 7.3 检查；记录为空时会一直沿用首次读取规则，不会误答旧消息 |

## 8. 已知缺口（还没做或还没在真实场景验证）

- **原生 @ 和引用**。11 月 18 日在「测试」群从成员菜单点选一位助教并实发，在该气泡的右键菜单点「引用」实发第二条，回读得到原消息和回复正文。收件端通知尚未核验。正式交付继续使用全角文字前缀，是否启用原生功能由用户另定。
- **调度与发送确认**。「测试」群用独立题目状态实发两段，分别在已发、未发位置中断，重复提交“已发出”和“补发”后每段只出现一次。工作台按同一次暂停原子处理这些操作。现有记录有角标触发读取，缺少从学生发出到老师读到的计时，也未见两群交错发送的样本。活动记录已增加检测到角标后的调度耗时、多个群同时待发时的选择。
- **滚出屏幕的原图**。待收集或待分析的照片先复查缓存，找不到时回查最近 8 屏，每张最多两轮。截图未变化时也会补查。测试群第 5 屏的真实照片找回了 1707×1280 原图，预览关闭后回到底部。更早且未下载到缓存的照片仍可能只有缩略图。
- **看图判对错**。上下半页归属冲突时，只接受该半页实际能看见的记号编号，再用已有的记号特写文字与同篇印刷提示词核对。一个记号无法唯一归属时记为“看不清”。三张旧卷复核中，有一处订正原先同时指向 56、57 两空，已按原图归到 56。整体准确率仍需更多逐空标注。蓝色手写订正与学生蓝笔仍难区分，无彩色批改笔时只认勾叉。
- **长时间不在线**。使用测试群原有的已读位置，在第 40 屏找回边界并读到后续 117 条消息。实测游标使用独立副本。历史超出配置上限或边界消息已撤回时，仍可能回到首次读取规则。
- **没有自动化测试**：用户要求在「测试」群实测，不写离线仿真。

## 9. 交接前检查清单

- [ ] `git status` 干净，改动已在本地提交，提交说明写清了为什么改。
- [ ] 已经构建、安装、启动；`/api/overview` 显示工作进程活着，开启的群没有报错。
- [ ] 改动涉及收发的，已在「测试」群实测，或者写明了哪里没测到。
- [ ] 新增的设置项能在界面上改，而且改了立即生效。
- [ ] 没有在仓库里留下截图、数据库或 Key。`.gitignore` 会挡掉 `data/`、`*.db`、`*.log`、`*.key`，但**不挡截图**（`*.png`）：调试截出来的图含学生聊天内容，用完马上删。
- [ ] 如果改了交付规则或回答规范，告诉用户改了什么。
