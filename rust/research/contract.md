# 4a2558d 桌面程序外部契约

Windows 安装版的入口同时服务于工作台、后台服务、值守进程与运维 CLI。验收时要使用同一份配置、库存数据和只读资源；这里记录了可以在临时目录独立比较的部分。

| 边界 | 实际行为与迁移时需要保留的细节 | 实现出处 |
| --- | --- | --- |
| 入口和进程 | 双击等价于 `open`，单独传 `--background` 等价于 `open --background`。共 9 个子命令。服务与工作进程用不同的 Windows 本地命名互斥锁，以数据目录小写路径的 SHA-1 前 12 位区分实例。`open` 检测工作台，必要时启动后台服务，前台用独立 Edge 配置打开工作台。 | [桌面入口](../../AnswerAutopilot.pyw)、[CLI 与互斥锁](../../helpdesk/autopilot/__main__.py) |
| 目录与设置 | `ANSWER_AUTOPILOT_HOME` 优先，默认使用当前用户的 `%LOCALAPPDATA%/AnswerAutopilot`。75 个可编辑设置之外，还要读旧配置保存的 `initially_enabled`。设置、密钥文件、数据库、心跳和日志均以数据目录为根。读设置时，旧版留下的部分字符串数值、阅读模式和显示名有单独的兼容处理。 | [config.py](../../helpdesk/autopilot/config.py) |
| SQLite | 五张业务表为 `groups/messages/questions/kv/events`，自增序号另外保存在 `sqlite_sequence`。原版每连接设置 WAL、同步级别 NORMAL、忙等待 30 秒。写事务使用 `BEGIN IMMEDIATE`。开旧库按列补迁移。工单、消息、发送段数、已冻结的答复段落和 JSON 账本需在同一事务语义下恢复。群按 rowid，消息按 id 排序，历史时间既有 epoch 秒也有带偏移的 ISO 字符串。 | [store.py](../../helpdesk/autopilot/store.py)、[发送事务](../../helpdesk/autopilot/delivery.py)、[账本键](../../helpdesk/autopilot/delivery_queue.py) |
| 工作台 | 默认监听 `127.0.0.1:8770`。8 个常规 GET、33 个常规 POST，另有 `/api/image`、`/api/remote/frame`、两条余额扩展回传路由以及静态资源。保留字段、JSON 类型、错误状态码、HTTP 头和响应字节。原图读取优先读已存文件，允许退到缩略图，按真实文件头判断 PNG/JPEG。远程设备另有配对入口、令牌和排除的 10 条本机专用路由。 | [路由和 handler](../../helpdesk/autopilot/service.py)、[远程访问](../../helpdesk/autopilot/remote.py)、[余额回传](../../helpdesk/autopilot/balance.py) |
| 后台生命周期 | 服务启动 supervisor、keeper、通知和 LAN 监听；按工作进程真实退出状态和心跳处理重启、退避、活动记录。真实 worker 或完整 `service` 会产生宿主机和外部服务副作用。影子进程可以单独挂载 HTTP handler。 | [serve 与 Supervisor](../../helpdesk/autopilot/service.py) |
| 分发 | 安装入口为 `%LOCALAPPDATA%/Programs/AnswerAutopilot/AnswerAutopilot.exe`，程序目录和数据目录独立。只读包要包含原工作台、课程 fallback、答疑规范、四种题型 transcript、已验卷库、U2 扩展、时区数据、OCR 配置及三份模型。发送告警等组件读取可执行文件旁边的 `BUILD.txt` 追溯版本。 | [打包资产](../../AnswerAutopilot.spec)、[构建和版本文件](../../tools/build_autopilot.py) |

Rust 数据层可通过 rusqlite 的 Immediate 事务表示原版写锁行为。历史回放从只读连接调用 SQLite Online Backup，先冻结一个快照，再为每个实现复制独立数据库。运行中直接复制主库可能漏掉尚在 WAL 中的最近提交。[rusqlite 事务枚举](https://docs.rs/rusqlite/latest/rusqlite/enum.TransactionBehavior.html) · [SQLite WAL](https://sqlite.org/wal.html) · [SQLite Online Backup](https://sqlite.org/backup.html)

## 已录制的可重复对照

在当前工作树根运行。第一条与已签入的 4a2558d 空库基线比对。第二条取当前历史库的只读快照，运行两轮原版 CLI 和 HTTP handler。命令可另加 `--candidate-cli 路径` 对照候选可执行文件的 CLI 和 SQLite 结果。这个参数下的 HTTP 响应仍由原版提供。

```powershell
python rust/research/record_contract.py
python rust/research/record_contract.py --history-db (Join-Path $env:LOCALAPPDATA 'AnswerAutopilot/autopilot.db') --question 262 264 269 276 277 278
```

| 数据 | 2026-11-29 实测 | 总 SHA-256 |
| --- | --- | --- |
| 全新目录 | 两轮各 27 项一致 | `1954356121d8dbe12c4f600628b1716497649c083b782f0f9f64744a5a35aa50` |
| 实际历史快照，含上述 6 单的详情 | 两轮各 33 项一致 | `d3d321af852b93e5feddfdb9c23d5b2baf6e8b1ac19553e438a4a01e34d7ee31` |

9 个 CLI 场景覆盖状态读取、暂停和恢复、启停一个仅存在于临时库的群、参数错误。SQLite 比较列定义、索引及最终状态。HTTP 比较工作台 HTML、列表、状态过滤、事件、找不到工单或路由及错误请求；6 个详情另比较原版返回的工单、消息、缩略图标记、分段、状态及发送账本。比较保留数组次序、JSON 值类型和非 JSON 字节。HTTP 日期等易变传输头不入摘要，Content-Length 按每次真实字节数验证。历史总摘要只对应本次冻结时刻，新工单和过去 24 小时的对话窗口会改变新一轮历史结果。[录制脚本](record_contract.py) · [空库逐项摘要](contract-empty.json)

本次记录的是原版行为。Rust 服务本身的 HTTP、启动和掉线恢复、Win32 收发、OCR、送模材料以及整包切换仍需各自的候选版本对照。两轮均在临时数据目录运行，工作进程、通知、模型和真实发送的调用次数为零。

## 原生只读工作台对照

已将工作台历史列表、单题详情、事件、日志、设置、总览、远程接管状态与 8 个前端资源接到 Rust 的隔离 HTTP 入口。比较使用同一数据库快照、缩略图、设置、近期真实用量回执与本机网络状态。逐值比较 JSON 及数组次序，逐字节比较静态响应，同时校验状态码、媒体类型、响应体长度和缓存头。两个进程各自的 PID、可执行文件路径及打包标记按实际身份独立校验。总览的时钟和上游健康输入在回放中冻结为同一时刻和首次查询时的空回执。[HTTP 对照脚本](compare_history.py)

| 实测范围 | 三轮结果 |
| --- | --- |
| 280 单真实历史，含第 279、280 单 | 每端每轮 607 个 HTTP 请求，603 次 200、1 次 404、3 次 400，差异 0。该快照 SHA-256 为 `4caecec6c39f3167e4f630f57f5318b15d6fcce0068b8fd4e3fa06cfed40fa92`。 |
| 75 个可编辑设置、旧配置、损坏配置、设置校验失败后的磁盘状态 | 每轮 101 项返回值和落盘状态一致。SHA-256 为 `778d0dbc3e887f3c28572ea2ef032b7ad2227ae181911cbcfa3de19c0893a2ef`。[设置对照脚本](compare_settings.py) |
| 加入账户回执和原图读取后重跑至 #280 | 每端每轮 625 个请求，620 次 200、4 次 400、1 次 404，三轮差异 0。原图和缩略图按响应字节核对。SHA-256 为 `53c402d83b1501300cbdc96be5c4da018ba0f7c04b0da00ae3d88668ac819fc2`。[历史回放](compare_history.py) |
| 工作台写入和账本 | 两份独立副本，45 次操作逐次对照返回、设置文件、模拟凭据、队列、工单和事件，三轮差异 0。SHA-256 为 `cb3ea75bc02199e837ee66ed3a67dde7d2bc5037640d258d167c912a6b1d0251`。[命令回放](compare_commands.py) |
| 真实后台进程和手机工作台 | 截至 #283，两个临时目录、独立回环端口各跑三轮。确认重复启动返回同一进程、并发读取新设置、子进程崩溃恢复、关闭后释放子进程、5 个手机公开资源、配对、访问限制、移除后失效和关闭监听。SHA-256 为 `3d6d87a78121b831cedce0f56a2328b77b1aa0eb76567ed2001c330b14d2bdc8`。受监督的子进程只模拟心跳及进程退出。[服务对照](compare_service.py) |
| 提醒邮件 | 截至 #283，377 条真实警告和报错，21 类，16 个批次和 6 步队列状态。3 轮逐字对照脱敏后的主题/正文和状态，包括失败重试及恢复，差异 0。SHA-256 为 `c7a18046634ab45920563dd8d684b539735010dfbf892882f01f50622d39773e`。投递函数返回隔离回执，无邮件外发。[邮件回放](compare_mail.py) |
| 桌面识别和手机画面 | 六个群的 10 张真实整窗冻结截图。每张原图比较工作台 OCR 的群名、最后 8 条消息、320/720/1600 三档 JPEG 完整字节；抽取 3 张再核 4 种缩放、3 种高度和翻页重叠。三轮全相同，SHA-256 为 `d0e935872b71611f4ddcc44a9e8caf8540d9a51612323bfc7b9c044ecd94fd24`。未触碰实际窗口。[画面对照](compare_screen.py) |
| 外部服务看护 | 搜题和 Ollama 本机日志各 60 个真实健康回执，另注入 16 个失败/恢复时点，包括错误端口、连续三次无响应、启动宽限期和退避。三轮各 290 个决策、14 条事件完全一致，SHA-256 为 `afdd80e42f1238920d42ea966c4bff6f5f56e445b9760f1940c243cafbd2931f`。进程启停动作仅记回执。保留现用 DeepTutor 启动脚本，按用户约定禁用裸 Ollama 回退。[看护回放](compare_keeper.py) |
| 题目归档 | #283 工单副本和既有归档中选取 22 次提问、14 份题页，在临时本地 Git 库重建。三轮逐笔对照 31 个历史模型回执、41 份文件和提交状态，重复运行新增 0。启用匿名时，14 份新侧车的 `entry.student` 采用首次提问的同一代号；它是与旧版有意保留的唯一文件差异，旧侧车和远程库均未更改。SHA-256 为 `5d9417cc31c6bbed8cb395c82953a7afd87c493917acf55421ba7f136e323f75`。[归档回放](compare_archive.py) |
| 工作台的答案核对、照片补讲和送前补注 | #1–283 的工单副本，另重建 5 个有留痕的收发与补讲前状态。每轮 288 场景、379 个规划任务、576 次汇总核对。补讲前的 #133 会安排漏掉的 6 组，补讲后重查沿用 #142 的回执。原卷来源补注在待回读及已送达时保留原段落。九种规划/题号绑定的结果和上述操作的输出、改写、事件在三轮均与原版相符。SHA-256 为 `07a50325501b9b5186108ad97c44665d5ff49278b445c4d80b4e03a03fcf2411`。[工单回放](compare_question_review.py) |

回放找出了两处迁移偏差。Windows 在自动发现微信缓存目录时需要还原原版路径分隔符。SQLite 的 JSON 中一个写作自检时间戳经默认浮点解析相差一个浮点单位（约 0.24 微秒），启用精确还原后逐值一致。上线切换、完整 worker、主动服务探测和真实向外发送未纳入这组测试。
