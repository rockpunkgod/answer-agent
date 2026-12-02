# 仓库现状审计清单（2026-12-01）

本次审计基于 `main` 提交 `d14784c`（已移除旧 Python 后端）、当前 Rust 源码、测试入口、工具链与当日只读历史库快照完成。

> **演进补充（2026-12-02 / `AA-018`）**：下表中 2026-12-01 首版落地的 Python 工程维护脚本（`tools/*.py` 及 `tests/test_*.py`）已于 `11bba60` 统一迁移为独立 Rust CLI [`tools/maintain/`](../tools/maintain/)（`cargo aa verify|metrics|bench|ops|impact`），原 8 个 Python 维护文件已移除。

## 1. 生效生产主链

- **后端可执行文件**：`rust/`（Rust Edition 2024，`answer-autopilot` + 可选特性 `native-ocr` 引入 `rust/vision` / `answer-vision`）。
- **静态与领域资产**：`helpdesk/autopilot/`（`ui/` 零依赖工作台前端、`answer_spec.md`、`verified_papers.json`、四类 `*_transcripts.json`），编译期通过 `include_str!` / `include_bytes!` 嵌入，打包时同步放入 `_internal/helpdesk/autopilot/`。
- **可选浏览器扩展**：`tools/u2-quota-sync/`（配套 `tests/balance_worker.test.cjs`）。
- **已移除旧代码**：`helpdesk/autopilot/*.py`、`AnswerAutopilot.pyw`、`AnswerAutopilot.spec`、`tools/build_autopilot.py`、`tests/test_*.py`、`rust/tests/*.py` 已于 `d14784c` 移除（后续工程维护脚本亦于 `11bba60` 迁移至 `tools/maintain/`）。
- **孤立迁移夹具（待后续按引用核查处理，本次不盲删）**：`rust/examples/`（40 个）与 `rust/vision/examples/`（14 个）原为 Python 影子对照驱动程序调用的 CLI 入口；其 Python 驱动已删，但部分示例仍具离线回放参考价值，本次保留不盲删，仅登记于 `TASKS.md`。

## 2. 能力分类盘点

| 能力领域 | 现状标记 | 现状事实 | 本次改造策略 |
| --- | --- | --- | --- |
| Rust 核心业务主链与可模拟 Trait 边界 | **已存在且可用** | `WindowDelivery`、`Pages`、`Actions`、`Host`、`Models`、WAL `Store`、`Usage`、`Keeper`、`Mail` 均已解耦 | 直接复用，不改核心业务行为 |
| Web 工作台前端与余额扩展单测 | **已存在且可用** | `helpdesk/autopilot/ui/app.js` 零依赖；`tests/balance_worker.test.cjs` 2 项通过 | 直接纳入 L1 验证 |
| `AGENTS.md` 开发指南 | **已存在但不完善 / 冗余矛盾** | 膨胀至 114 KB（679 行），充斥已删除的 `.py` 路径、旧打包命令和历史排障流水账 | 重构精简为高密度 Rust 现行规范，历史留归档 |
| 项目架构与运维文档 | **重复建设** | 25+ 篇文档分散在 `AGENTS.md`、`rust/MAP.md`、`rust/research/*`、`docs/*`，存在新旧矛盾 | 建立 `docs/README.md` 索引、`ARCHITECTURE.md`、`OPERATIONS.md`；明确标注历史只读归档 |
| 自动化测试覆盖 | **已存在但不完善** | 仅有 8 项默认 Rust 测试（+1 项 `native-ocr` 条件编译）+ 2 项 JS 测试，远未覆盖六大故障域 | 保留原测试，新增 6 个 Rust 故障回归套件 + 工具链单测 |
| 故障样本与回归体系 | **尚不存在** | 历史故障散落在文档与临时目录，缺乏统一目录与防退化约束 | 建立 `tests/fault_samples/catalog.json` 与可重复离线回归用例，记录无法离线复现的证据缺口 |
| 需求与缺陷生命周期 | **尚不存在** | 未启用 Dashi 或本地统一看板，任务状态与验证证据缺失 | 建立 `TASKS.md` 作为单一任务状态来源 |
| 量化业务评估体系 | **尚不存在** | 仅有 `usage.rs` 24 小时展示和 SQLite 原表，无四项核心业务指标统一口径与对照工具 | 新增 `docs/METRICS_SPEC.md` + `tools/metrics.py` + 单测 |
| 分级测试入口与自动报告 | **尚不存在** | 无统一 L1–L4 验证入口，无 `TEST_REPORT.md` 自动生成 | 新增 `tools/verify.py` 自动生成 JSON 报告与 `TEST_REPORT.md` |
| 性能基准与回归对比 | **尚不存在** | 无固定样本基准脚本、无基线与前后对比 | 新增 `rust/examples/perf_bench.rs` + `tools/bench.py` + `benchmarks/README.md`（运行期基线 JSON 忽略不进 Git，CI 随产物归档） |
| GitHub Actions CI 质量门禁 | **尚不存在** | 仓库无 `.github/workflows/` | 新增 `.github/workflows/ci.yml`（可移植隔离门禁，零生产凭证） |
| 统一版本身份、安全更新与回滚 | **已存在但不完善** | 仅 `mail.rs` 读取 `BUILD.txt`；原生部署脚本流落仓库外临时目录，缺不可逆迁移回滚保护 | 新增 `VERSION`、`rust/build.rs`、`version` 子命令与 `tools/ops.py`（含隔离演练） |
| 变更影响分析 | **尚不存在（本机有 ArchMap 桌面端）** | 本机检测到 ArchMap 桌面应用，无 PATH CLI | 新增零依赖静态依赖影响分析器 `tools/impact.py`（P2），通过标准 PATH / 可选环境变量检测 ArchMap 并输出推荐验证等级 |
| `.gitignore` 规则 | **已存在但不完善** | 未忽略 `rust/target/`、`target/`、`test-results/` | 补齐忽略项 |
| 编译器警告债务 | **已存在但不完善** | 默认编译存在 5 条 `dead_code` 警告，`native-ocr` 存在 7 条未使用导入/死代码警告，历史文件未全量 `rustfmt` | 记录在 `TASKS.md` 与 `TEST_REPORT.md`，新代码零警告、全格式校验，不对旧业务代码做高噪音大面积重排 |
