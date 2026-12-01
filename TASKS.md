# 任务与缺陷生命周期看板（唯一任务状态来源）

> **统一状态流转**：`待处理` → `进行中` → `待验证` → `已完成`（另设 `阻塞`）。
> **铁律**：代码已修改但尚未完成对应等级验证的任务，**严禁标为 `已完成`**，必须停留在 `待验证` 并列出缺失证据。

---

## 活跃与已完成任务清单

### AA-008：引用已送达讲解的异议与追问

- **错因**：第 346 单另提选项时被归为新题，生成稿还把语境差异当成句法错误。第 347 单引用讲解继续提问时被归为无关消息。
- **修复**：用已送达讲解的引用保留学生的异议和提问。客观题异议对照原题和选项重新推导，已核原卷支持改写具体错误理由。恢复已规划工单时读取存储的意图。
- **验收标准**：两单回放路由分别为异议和追问。第 346 单第 55 空用原文复现解释 A，并承认 `think` 可不带宾语。致谢和引用学生原话的对照样本通过。
- **当前状态**：`已完成`，Rust 1.1.1 已上线。
- **验证证据**：`FS-TICKET-006`，第 346、347 单真实记录离线回放。独立审查后补测历史题面保留、学生原话识别、混合提问缓存重放。见 [L3 自动化报告](TEST_REPORT.md)，额外 DeepSeek 调用 0 次。
- **对应版本**：`1.1.1+b3c72bc20f35`。第 346 单已发出的旧讲解尚未补正。

### AA-009：普通讲解按自然段冻结并发送

- **错因**：有冻结发送稿的工单以整个任务作为单个气泡。第 327、329、332 单分别实际发了 1、1、6 条。
- **修复**：冻结普通讲解时逐段成条，首段加称呼，范文单列保留原换行，发送继续按既有间隔和账本逐条推进。
- **验收标准**：三单回放分别产生 2、6、41 条，内容完整。作文范文、发送中断回读和防重复发送回归通过。
- **当前状态**：`已完成`，Rust 1.1.1 已上线。
- **验证证据**：`FS-DELIVERY-007`，已存冻结稿的 149 单客观题全量回放，仅第 327、329、332 单的分段数变化，正文均完整。L3 的 8 项基准与旧版同口径对照均通过。
- **对应版本**：`1.1.1+b3c72bc20f35`。

### AA-010：升级等待期间保住仍有在途工单的旧服务

- **错因**：更新脚本在暂停后等不到空闲时，错误处理仍会请求停止旧服务。此时工单可能还在作答或发送。
- **修复与验收标准**：只有已经请求停机或切换目录的失败才进入停机回滚。切换前复查遇到新工单时，恢复原暂停状态。用升级 CLI 测试核对实际请求顺序。
- **当前状态**：`已完成`，运维回归和正式升级通过。
- **验证证据**：`test_update_resumes_live_service_without_stopping_when_work_arrives`，L3 升级与回滚演练。正式升级等第 351、352 单结清后开始，2026-12-02 02:14 JST 完成 L4 只读健康核验。数据库、发送账本和 7 群路由检查通过，启动复用既有识图回执。
- **对应版本及回滚**：`1.1.1+b3c72bc20f35`，保留 `AnswerAutopilot.rollback-20261202-021330`。测试群主动实机与付费模型测评仍由 AA-007 跟踪。

### AA-001：AI Native 工程维护体系升级 — 开发与隔离门禁部分（已冻结）
- **描述**：参考 FloWord 研发管理、自动化验证、量化性能与版本交付实践，为 Answer Autopilot 原生 Rust 仓库建立精简规范、统一任务与文档体系、六大故障域回归测试、四项核心业务指标引擎、L1–L4 分级测试与自动报告、性能基准对照、隐私与密钥门禁、GitHub Actions CI、统一版本身份及安全更新/回滚机制。**本任务维护体系功能范围已正式冻结，后续开发全面转向真实业务指标驱动。**
- **预期行为**：新 Agent 可低上下文成本定位入口；六大故障域可离线重复回归；四项核心业务指标可执行统计；普通改动走 L1、核心改动走 L2、发布前走 L3 门禁；隐私扫描纳入提交与打包门禁；更新失败具备可验证回滚路径且默认保留线上最新数据库；保持 Rust 唯一正式后端，不破坏现有正式业务逻辑。
- **影响范围**：`AGENTS.md`、`docs/`、`TASKS.md`、`CHANGELOG.md`、`TEST_REPORT.md`、`VERSION`、`.gitignore`、`.github/workflows/ci.yml`、`rust/build.rs`、`rust/src/main.rs`、`rust/tests/regression_*.rs`、`rust/examples/perf_bench.rs`、`tests/fault_samples/`、`tests/test_*.py`、`tools/*.py`、`benchmarks/README.md`。
- **验收标准**：L1/L2/L3 隔离自动化验证全部通过；隐私门禁、深度 DB 回滚护栏、脏状态独立检测及干净基线规范实测通过；核心业务行为零退化；未修改生产运行实例。（远程 CI、实机 L3、线上 Rust L4 与生产成本采集已拆分为独立待办 `AA-007`。）
- **当前状态**：`已完成`（开发部分与本地隔离门禁全部关闭；未执行的远程 CI / 实机 L3 / 线上 Rust L4 已拆分至 `AA-007`，历史 Git 隐私清理与远程推送待用户授权）
- **验证证据**：
  - `python tools/verify.py --tier L1`：8/8 自动化通过（`AUTOMATED_PASS`，含 8 个受管 Rust 文件 `rustfmt`、编译、clippy、2 个 Rust 单测、前端 JS 语法、2 个扩展 TAP 单测、6 个 Python 工具单测、全仓隐私与密钥门禁）；
  - `python tools/verify.py --tier L2 --features native-ocr`：10/10 自动化通过（`AUTOMATED_PASS`，含 3 个 lib 单测、34 个独立集成与六大故障域回归测试、30/30 可离线故障样本目录 100% 校验，3 项硬件缺口如实登记）；
  - `python tools/verify.py --tier L3 --write-report`：13/13 隔离自动化门禁通过（`ISOLATED_PASS_PENDING_LIVE_ACCEPTANCE`，`automated_passed=True`，`full_release_accepted=False`），2 项实机/付费模型验证明确标为 `not_executed`；报告见 [`TEST_REPORT.md`](TEST_REPORT.md)；
  - `python tools/verify.py --tier L4 --source-kind historical_snapshot --db <只读历史快照>`：历史快照只读工具演练通过（`HISTORICAL_SNAPSHOT_CHECK_ONLY`，`live_production_verified=False`）。
- **对应提交/版本**：`1.1.0`（待历史 Git 脱敏及用户授权后合入干净副本提交）

---

### AA-007：远程 CI 实跑、测试群实机 L3、线上 Rust L4 观测与生产成本采集（独立待办）
- **描述**：承接 `AA-001` 冻结后尚未执行的外部/线上验收项，不虚构任何结果。
- **预期行为**：
  1. 在历史 Git 隐私清理并获授权推送后，实跑并验证 `.github/workflows/ci.yml` 在 GitHub Actions `windows-latest` 上的真实通过记录，同时产出并归档干净提交的性能基线；
  2. 获授权后在企业微信「测试」群完成 L3 实机收发与受控付费模型抽检；
  3. 正式版本上线后，基于生产只读库与 `usage-*.jsonl` 执行真实 Rust 生产 L4 被动观测与单工单直接成本统计。
- **影响范围**：远程 GitHub Actions CI、测试群实机环境、生产只读数据目录。
- **验收标准**：远程 CI 实跑绿灯；测试群实机 L3 验收记录完整；线上 Rust 生产 `verify.py --tier L4 --source-kind live_production` 返回 `LIVE_L4_PASS` 且 `metrics.py` 产出真实云端成本基线。
- **当前状态**：`待处理`（等待历史清理与用户授权）
- **验证证据**：尚无（未执行项禁止伪造）。
- **对应提交/版本**：待授权执行

---

### AA-002：建立独立人工抽检样本集以激活真实答疑正确率指标
- **描述**：当前历史数据库与回放记录尚未沉淀标准化独立人工验收文件（`reviews.jsonl`），导致四项核心指标中的“真实答疑正确率”处于 `unknown` 基线状态。
- **预期行为**：按 `docs/METRICS_SPEC.md` 规范持续在本地私有目录记录抽检结果（含各题型、原题匹配、识别、最终答案与解析维度），驱动 `tools/metrics.py --reviews` 输出真实正确率趋势。
- **影响范围**：本地私有运营数据目录（不进公开仓库）。
- **验收标准**：至少覆盖 30 道近期真实已答工单的独立人工标答验收，`tools/metrics.py` 输出完整正确率与错因分布。
- **当前状态**：`待处理`
- **验证证据**：尚无（已提供 `tests/fault_samples/reviews.example.jsonl` 格式模板）。
- **对应提交/版本**：待排期

---

### AA-003：清理 `rust/` 非 `native-ocr` 与 `native-ocr` 编译期未使用代码警告
- **描述**：现状审计发现默认构建存在 5 条 `dead_code` 警告（`brain.rs`、`brain/marking.rs`、`brain/blanks.rs`、`shared/sequence.rs`），`--features native-ocr` 存在 7 条 `unused_imports`/`dead_code` 警告（`materials.rs`、`worker/search_native.rs`、`shared/sequence.rs`），且旧 `rust/examples/` 中 40 个迁移期对照示例尚待核查引用后归档或清理。
- **预期行为**：逐项核查引用关系后消除无用导入/死代码警告，确认哪些 `rust/examples/` 仍用于离线回放，其余安全退场。
- **影响范围**：`rust/src/`、`rust/examples/`、`rust/vision/examples/`。
- **验收标准**：`cargo clippy --locked --lib --bins --tests`（含及不含 `native-ocr`）零新增/零残留编译警告，L2 回归全绿。
- **当前状态**：`待处理`
- **验证证据**：基线审计记录见 `docs/REPO_AUDIT.md`。
- **对应提交/版本**：待排期

---

### AA-004：补齐无法离线复现的真实桌面/视觉硬件故障证据缺口
- **描述**：`tests/fault_samples/catalog.json` 中记录了需真实企业微信窗口或物理图像/在线服务的历史故障缺口（如动图导致视觉不稳定、跨多显示器混合 DPI `PrintWindow`、滚出屏幕 8 屏外历史原图找回、无角标跨超 1 小时时间标签的首次进群读取、蓝色手写订正与学生蓝笔区分）。
- **预期行为**：在受控「测试」群或本地私有样本集逐步补录脱敏截图帧或离线特征夹具，转化为可重复 L2/L3 回归测试。
- **影响范围**：`rust/vision/`、`rust/src/cursor/`、`tests/fault_samples/catalog.json`。
- **验收标准**：每转化一项缺口，更新 `catalog.json` 为 `reproducible_offline: true` 并通过 L2/L3 验证。
- **当前状态**：`待处理`
- **验证证据**：证据缺口清单见 `tests/fault_samples/catalog.json`。
- **对应提交/版本**：待排期

---

### AA-005：已核实原卷特例规则数据化（`verified_papers.json` 通用化）
- **描述**：`AGENTS.md` 原 §8.3 记录的历史缺口：`photo_only_plan` 与 `source_corrections` 仍含按卷特例逻辑，且“试卷与题目身份”跨工单追踪尚未落地。
- **预期行为**：将剩余按卷特例抽象为数据驱动规则，并在不破坏现有已核原卷回归的前提下完成验证。
- **影响范围**：`helpdesk/autopilot/verified_papers.json`、`rust/src/answer_flow/evidence/`、`rust/src/worker/search_native/bank.rs`。
- **验收标准**：所有既有原卷回归通过，新增通用规则单测通过 L2。
- **当前状态**：`待处理`
- **验证证据**：尚无。
- **对应提交/版本**：待排期

---

### AA-006：多实例/跨平台版本一致性巡检（Windows + 未来 macOS 预留）
- **描述**：当前 `tools/ops.py` 已通过 `release-manifest.json` 预留 `target_platform` 与版本身份字段，待多台机器或 macOS 适配需求明确后补充只读聚合巡检。
- **预期行为**：读取多实例导出的健康检查快照并核对版本、Schema 兼容与漂移告警。
- **影响范围**：`tools/ops.py`、`docs/OPERATIONS.md`。
- **验收标准**：支持多清单一致性校验单测通过。
- **当前状态**：`待处理`
- **验证证据**：当前单机生产形态，已预留清单契约。
- **对应提交/版本**：待排期
