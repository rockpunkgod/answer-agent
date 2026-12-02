# 故障样本与回归体系说明

## 原则
1. **防退化铁律**：每修复一个可复现的历史故障或线上 Bug，必须同步在 `rust/tests/regression_*.rs`（或对应测试套件）补充自动化回归测试，并在 [`catalog.json`](catalog.json) 登记。
2. **隐私与零付费红线**：**严禁将真实学生姓名、聊天记录、原图截图、生产数据库或真实 API 密钥放进本仓库**。仓库内仅存放脱敏/合成夹具；私有真实样本留在本地 `%LOCALAPPDATA%\AnswerAutopilot\` 或私有临时目录。
3. **如实记录证据缺口**：依赖真实企业微信窗口、多显示器 DPI 或真实手写试卷原图的故障，在 `catalog.json` 标注 `"reproducible_offline": false` 与具体 `evidence_gap`，禁止虚构假测试。

## 六大故障域映射

| 故障域 | Rust / JS 测试套件 | 核心覆盖 |
| --- | --- | --- |
| `reading`（消息读取） | `rust/tests/regression_reading.rs` | 跨午夜/周末值守、跨天时间锚、撤回、超长截断防漂移、OCR 抖动与历史排重、题号解析 |
| `ticket`（工单管理） | `rust/tests/regression_tickets.rs` | 连续归并、跨生/跨群隔离、补发重置、纯致谢排噪、本地意图 review 队列、发送中补发中断、确认批改重开 |
| `vision_text`（视觉与题面理解） | `rust/tests/regression_vision_text.rs` | 原卷/转录资产、看不清标记与范文保护、题干与原文逐字引文校验、答案键/语法多解、FTS5 原卷库（`native-ocr`） |
| `verification`（答案核验） | `rust/tests/regression_verification.rs` | 正文与汇总一致性、红笔冲突两票收敛重写、三票分歧与重写失败保底、七选五重复选项守卫 |
| `delivery`（消息发送） | `rust/tests/regression_delivery.rs` + `rust/tests/segments.rs` | 错群中止、草稿保护、提交后崩溃无重复续发、多群轮转公平性、账本幂等、范文换行与切段 |
| `infrastructure`（基础设施） | `rust/tests/regression_infra.rs` + `tests/balance_worker.test.cjs` | Keeper 三次假死拉起、告警脱敏与小时去重、旧库自动迁移与损坏配置恢复、LAN 敏感路由拦截、余额扩展 |

## 人工抽检样本格式模板

独立验收样本（用于激活 `cargo aa metrics` 的真实答疑正确率）请存放在本地私有目录，格式参考 [`reviews.example.jsonl`](reviews.example.jsonl)（每行一条脱敏 JSON 记录）。
