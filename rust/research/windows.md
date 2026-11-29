# Windows 窗口、截屏与发送恢复

调研基线为测试版 `4a2558d`。结论是 Windows 有对应的原生 Rust 绑定。直接调用操作系统可以保留现有行为，但企业微信实际绘制的像素和发送后的账本状态仍需分别验证。

## 原版行为及迁移要点

| 接口 | 测试版调用位置 | Rust 必须复现的行为 |
| --- | --- | --- |
| 窗口识别 | `helpdesk/autopilot/wecom.py` 的 `find_main_window`、`preview_windows`、`WeComWindow._handle` | 对无 owner、标题为「企业微信」、进程为 WXWork.exe 的顶层窗口取面积最大者。同面积时原版取较大的句柄。预览单独匹配可见的 `ImagePreview` 窗口。主窗口句柄失效时重找。 |
| 截图与坐标 | 同文件的 `physical_dpi`、`capture`、`_lparam`、`scroll` | 每显示器 DPI v2。后台恢复后取窗口 DC，调用 DwmFlush、PrintWindow（原版 flags=2），解除位图选择后 GetDIBits。按负高度、32 位 BGRX 读取，从左上裁到最右、最下非黑像素，根据客户区尺寸分别计算横纵缩放。点击坐标用 Python 的最近偶数舍入并限制 0–32767。滚轮坐标截断后转成屏幕坐标，每格同步等待至多 1000ms。 |
| 后台输入 | 同文件的 `click`、`type_text`、`key` | 匹配单击、双击、抬键的消息顺序和节奏。正文逐 UTF-16 码元投递 WM_CHAR，保留代理对，CRLF 和 LF 转成 U+2028，单独 CR 原样投递。投递成功只说明消息入队。 |
| 发送与恢复 | `scheduler.py` 的 `send_due` 调用；`delivery.py` 的 `send_due`、`send_text`、`_recover_delivery`、`_settle_unknown` | 持久化当前问、段序号、正文、聊天边界、阶段。检查群标题、输入框和发送按钮。输入后记 composer_posted，点击前在事务中记 submitting。点击一次，随后读目标群气泡。回读给出找到、确证不存在或未知三种结果，保留原有 20 秒两次查无和 600 秒仍未知时按类型恢复的分支。 |
| 旧数据与原子提交 | `store.py` 的 `Store.tx`、`cursor.py` 的 `SendLedger`、`delivery.py` 的 `send_due` | 在同一 BEGIN IMMEDIATE 事务中提交段计数、写作分项、确认游标、账本并清除待发项；旧稿在气泡确认前被替换时走原有分支。账本每群保留 300 项，滚出的讲解按群和题单归档，保留当时版本和本地带偏移时间。新进程必须读出 Python 进程留下的待发项。 |

微软 Rust 绑定将 PrintWindow 放在 Storage::Xps、GetDIBits 放在 Graphics::Gdi、PostMessageW 放在 UI::WindowsAndMessaging。Win32 调用适合封在小范围的 unsafe 代码内，由拥有句柄的对象负责恢复原位图、删除内存 DC、释放窗口 DC 和关闭进程句柄。PrintWindow 是同步调用，官方文档列出的标志只有 PW_CLIENTONLY 及默认情形；代码中使用值 2 的实际画面需要现场证据。[Rust PrintWindow](https://microsoft.github.io/windows-docs-rs/doc/windows/Win32/Storage/Xps/fn.PrintWindow.html) · [Win32 PrintWindow](https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-printwindow) · [GetDIBits 的位图选择约束](https://learn.microsoft.com/en-us/windows/win32/api/wingdi/nf-wingdi-getdibits) · [PostMessageW 的消息队列语义](https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-postmessagew)

## 隔离复验

1. 对已归档的同一真实聊天帧，逐帧比较截图裁切、坐标、识别出的群名和气泡边界。另起自有测试窗口验证 Win32 截图、混合 DPI 和消息投递；该窗口只记录收到的消息，补充静态帧无法证明的系统行为。
2. 通过 SQLite 在线备份取得一致快照，两版各自使用快照的独立副本。将真实工单的取帧接入本地文件，把输入操作接到记录器，比较发往哪个群、第几段、何种 UTF-16 输入，以及事务后相关行和 JSON 字段。生产数据库、群和外部模型均无写入。SQLite 支持在线快照，rusqlite 提供 Immediate 事务。[SQLite 在线备份](https://www.sqlite.org/backup.html) · [rusqlite 事务类型](https://docs.rs/rusqlite/latest/rusqlite/enum.TransactionBehavior.html)
3. 以 #51 人工先回「收到」、#56 账本与气泡边界、#142 旧回执、#168 收件游标为对照。用相同快照与相同屏幕记录在准备、输入完成、提交、气泡回读四个位置中断并重启，核对下一次动作及账本增量。已有用例位于 `tests/test_delivery_composer.py`、`tests/test_cursor_receipt.py`。真实轨迹缺少某一画面的用例，应单独注明剩余验证范围。

## 原生实现与本机回放

| 核验入口 | 样本 | 对照结果 |
| --- | --- | --- |
| `rust/tests/segments_replay.py` | 221 份已发送答疑稿、214 份附汇总稿、2104 条冻结正文、1645 条确认回执正文、189 组边缘输入 | 4373 份输入的 10 项发送格式结果逐项相同。 |
| `rust/tests/cursor_replay.py` | 218 份归档场景、2667 条气泡、#168 追问边界、#51/#56/#142/#168 的独立数据库副本 | 223 次游标决定、106 次账本写入/重试/回滚、4 次重启及时间、指纹等比对全部相同。#56 保存了 36 段稿件，缺少当年逐段回执，用原稿在副本中恢复中断。 |
| `rust/tests/window_replay.py` | 去重后的 785 张真实聊天截图；不可激活的屏幕外私有 Win32 窗口 | 所有可见像素哈希、裁切、DPI 比例及测试坐标相同。两版在私有窗口实际截图并发送中文、表情、软换行、按键、双击和滚轮，17 条消息的类型、参数逐条相同。 |
| `rust/tests/journal_replay.py` | #51/#56/#142/#168 的实际正文和工作台状态副本 | 111 次发送阶段及恢复比较、120 次调度和队列状态对照相同。 |
| `rust/tests/delivery_replay.py` | 用四单真实稿件，在副本里重现人工先回、输入框已有草稿、提交中断、错群、旧回执、插入新材料和发完末段等 18 种情形 | 正常入口 `cursor::delivery::send_due` 与 Python 的动作顺序、错误、题单状态、事件及账本相同。图像观察由回放适配器提供。 |
| `rust/tests/receipt_replay.py` | 98 个完整归档、162 条账本输入及 43 个完整截图中的正文 | 303 次落账边界与回读对照，111 次送达、165 次未送达、27 次待查，结果相同。 |
| `rust/tests/controls_replay.py` | 六个已核对群各有自然显示的整窗，共 10 帧 | Rust 直接加载本机 ONNX 模型读标题，群匹配、布局、发送按钮、编辑框及点击坐标与 Python 相同。此批 10 帧的输入框均为空。 |
| `rust/tests/chat_replay.py` | 普通、旧游标各 31 帧次，另取 40 帧核对历史引用 | 第一批含 272 个气泡、56 个截断。第二批含 147 个气泡、47 个截断、6 个引用。两批的本机原生 OCR 与固定 OCR 两种模式逐气泡比对，消息正文、发送者、裁剪、指纹、缩略图哈希以及引用字段相同。照片判定来自同一原图缓存的实际查询。 |
| `rust/tests/navigation_replay.py` | 10 个真实整窗、140 对聊天截屏，一个由真实整窗像素绘制的专用 Win32 窗口 | 六群侧栏搜索、三种匹配模式、未读徽标与空聊天页识别相同。回底、气泡下边距及所有 140 对页间位移相同。私有窗口收到 60 个滚轮消息。 |

`cursor::chat::parse_chat` 读取完整窗口，`NativeNavigation` 在打开会话、翻页或恢复读位时重新核对标题。`DesktopDelivery` 将该窗口驱动和照片缓存接入 `send_due` 的账本和发送回读。上述验收使用只读真实资料、隔离数据库或私有窗口。正式群的实地输入、整应用值守及部署由整体验收覆盖。此处付费模型调用为 0。

| 后续验收 | 业务材料 | 结果 |
|---|---|---|
| 合并记录 | 第 30 单聊天记录卡片 | 7 张实际原图在中断恢复后各导入 1 次。真实卡片与已保存内容覆盖 3 个折叠视图、15 次解析、18 对翻页位移。旧弹窗画面已用原内容重建。 |
| 照片升级 | 第 62、262、269、276 单 | 对照 20 份档案状态，覆盖原件路径失效、只有压缩版、恢复成功、错图以及重试。第 276 单的实际文件扩展名是 JPG，内容是 PNG，现按文件头识别。另有 20 次全图预览的正反例比较一致。 |
| 读位和收件 | 219 份历史读位档案、14 批学生消息和 8 条老师回复 | 438 次选锚、81 次完整读位、28 次建单与补材料、32 次不同工单状态下的老师回复识别，在两种实现间一致。附件包括两份实际 Word 文档。 |
| 首页残片 | 第 262 单末屏与找回的手写首页 | 6 个变体逐字段一致，包含错纸、错人、已入库和重试。此前缺失的上一屏以实物原稿重建。 |