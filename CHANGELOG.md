# Changelog

本文件是 Answer Autopilot 的版本变更唯一事实来源。

## 仓库维护工具 · 2026-12-02

- 验证、指标、基准、影响分析及运维命令统一由 Rust 工具 `cargo aa` 执行。更新及回滚时按实际进程核实健康状态，恢复发送前核对停机备份中的送达回执。当前安装版为 1.1.4。

## [1.1.4] - 2026-12-02

- AA-017 修复纯 Unicode 字母昵称收题时丢失、群置顶条导致同一提问被重复拼入的问题。遇到被遮住的昵称，会从相邻屏核对同一气泡的完整发送者。窄试卷照片由本地原图缓存确认，避免把照片页脚当成另一位学生的文字提问。
- 本地 OCR 每次读取独立选择是否识别文字方向。旧版读位升级时可核对窄图先前的文字记录。

## [1.1.3] - 2026-12-02

### Fixed

- AA-012 语法错题按原图所在页与篇目绑定。第 356 单恢复两页六处订正并区分下一篇重号题。
- AA-013 阅读题按原文核对对象、情态和笔迹，单题追问可用独立判读补上正文漏写的选项。
- AA-014 两篇七选五的重复题号、排除项和已核原卷选项按各自篇目复核。
- AA-015 纠正把语法条件写成绝对规则及混淆完成时助动词与被动结构的讲解。
- AA-016 去手写缓存按原图持锁原子写入，失败后继续本地复读并保留失败记录。

## [1.1.2] - 2026-12-02

### Fixed

- AA-011 修复第 327 单第 61 空将下一句谓语错认成空后原文的问题。语法稿用已定位的原句复核直接引文，保留全文上下文。

## [1.1.1] - 2026-12-02

### Fixed

- AA-008 修正第 346、347 单引用已送达讲解时的异议和追问分流。客观题异议从原题重新推导，第 346 单第 55 空更正对 `think` 的句法解释。
- AA-009 修正第 327、329、332 单将多个自然段合并到同一个发送气泡的问题。普通讲解逐段发送，作文范文单列并保留内部换行。
- AA-010 更新流程暂停后发现新工单时恢复旧服务的收发，等空闲再切换。

## [1.1.0] - 2026-12-01（AI Native 工程维护体系升级）

### Added
- **文档与治理体系**：重构精简 `AGENTS.md`（从 114 KB 历史文档收敛为高密度 Rust 现行维护规范），建立单一事实来源索引 `docs/README.md`、架构契约 `docs/ARCHITECTURE.md`、运维与回滚手册 `docs/OPERATIONS.md`、量化指标口径 `docs/METRICS_SPEC.md`、现状审计 `docs/REPO_AUDIT.md` 及统一任务生命周期看板 `TASKS.md`。
- **六大故障域回归与样本体系**：建立零隐私、零付费调用的故障样本目录 `tests/fault_samples/catalog.json` 与 6 套 Rust 集成回归测试（`regression_reading`、`regression_tickets`、`regression_vision_text`、`regression_verification`、`regression_delivery`、`regression_infra`），并如实记录硬件/实机相关证据缺口。
- **量化业务评估引擎**：新增 `tools/metrics.py` 与单元测试 `tests/test_metrics.py`，严格只读计算真实答疑正确率、无人干预完成率、单工单平均直接成本、有效值守连续无故障时长四项核心指标，支持 JSON/Markdown 输出与同口径基线对照。
- **分级自动化测试与报告**：新增 `tools/verify.py`，支持 L1（快速验证）/ L2（业务回归）/ L3（发布验收）/ L4（生产被动观察）分级执行，自动生成结构化 JSON 报告与 `TEST_REPORT.md`。
- **性能基准与回归对比**：新增离线性能基准 `rust/examples/perf_bench.rs`、`tools/bench.py` 与干净基线归档规范 `benchmarks/README.md`（`benchmarks/*.json` 忽略不进 Git，防版本身份与基线更新循环矛盾），支持输出校验和与 P50/P95 前后对照。
- **版本身份、CI 门禁与安全更新回滚**：新增根目录 `VERSION`、`rust/build.rs`、`AnswerAutopilot version` 子命令、GitHub Actions 工作流 `.github/workflows/ci.yml`，以及标准打包/预检/备份/安全更新/自动回滚/不可逆迁移保护/隔离演练工具 `tools/ops.py`（配套 `tests/test_ops.py`）。
- **静态变更影响分析**：新增 `tools/impact.py`，分析改动模块依赖半径、推荐测试等级与高风险独立审查提示。

### Changed
- 更新 `rust/MAP.md` 与 `README.md` 中过时的 Python 并存说明。
- 补齐 `.gitignore` 对 `target/`、`rust/target/`、`rust/vision/target/`、`test-results/` 的忽略规则。

---

## [1.0.x / Native Rust Cutover] - 2026-12-01 (`d14784c` / `22077ab`)

- 正式切换至原生 Rust（Edition 2024）后端与 `answer-vision` 视觉引擎（`22077ab`）。
- 移除旧版 Python 后端（`d14784c`），保留前端静态资源、原卷资料与课程规范于 `helpdesk/autopilot/`。
- 补充项目 README 与 MIT 开源协议（`af10912`）。

## [1.0.0] - Tag `v1.0.0`

- 首个发布基线（Python 桌面原型版；保留 GitHub Release 历史包不替换）。
