# 文档总索引（单一事实来源导航）

> **核心原则**：`rust/` 源码是唯一实现事实来源。以下文档按「现行规范」与「历史归档」严格区分，避免旧 Python 迁移文档或早期试运行记录与现行 Rust 实现互相覆盖。

## 一、现行有效规范与运行文档

| 文档 | 角色（唯一事实来源） | 更新方式 |
| --- | --- | --- |
| [`../AGENTS.md`](../AGENTS.md) | AI Agent 维护规范、业务红线、测试与工作流 | 规则变更时同步修改 |
| [`ARCHITECTURE.md`](ARCHITECTURE.md) | Rust 后端架构契约、模块边界、状态机、SQLite 契约 | 架构或契约变更时修改 |
| [`OPERATIONS.md`](OPERATIONS.md) | 构建、版本身份、发布门禁、安全更新、回滚与排查手册 | 运维/部署流程变更时修改 |
| [`METRICS_SPEC.md`](METRICS_SPEC.md) | 四项核心量化业务指标定义与统计口径 | 指标口径变更时修改 |
| [`REPO_AUDIT.md`](REPO_AUDIT.md) | 仓库现状盘点与能力复用/收敛清单 | 重大治理阶段更新 |
| [`../TASKS.md`](../TASKS.md) | 统一需求、缺陷与治理任务生命周期看板 | 任务推进时更新 |
| [`../CHANGELOG.md`](../CHANGELOG.md) | 正式版本与未发布变更记录 | 每次交付/发布更新 |
| [`../TEST_REPORT.md`](../TEST_REPORT.md) | 自动化验证报告与证据边界 | `python tools/verify.py --write-report` 自动生成 |
| [`../tests/fault_samples/README.md`](../tests/fault_samples/README.md) | 故障样本回归规范与证据缺口清单 | 新增故障样本时更新 |
| [`../rust/MAP.md`](../rust/MAP.md) | Rust 后端模块快速入口 | 随 `ARCHITECTURE.md` 同步 |
| [`../helpdesk/autopilot/answer_spec.md`](../helpdesk/autopilot/answer_spec.md) | 群内答疑交付话术与汇总格式规范 | 业务规则确认后修改 |

## 二、专题实机与适配参考（按需查阅）

- [`smoke-test-wechat.md`](smoke-test-wechat.md)：「测试」群实机验收操作规程（L3 人工/受控实机参考）
- [`adaptability.md`](adaptability.md)：不同窗口尺寸与缩放比例的适配边界与验收项

## 三、历史迁移与线上回放归档（只读历史证据，不作现行规范）

以下文档记录了 Python 时期与 Rust 迁移期的真实工单复核与设计演进，保留用于追溯历史故障根因，**其中出现的 `.py` 文件名与旧命令已失效**：

- 迁移期影子对照记录：[`../rust/research/contract.md`](../rust/research/contract.md)、[`../rust/research/vision.md`](../rust/research/vision.md)、[`../rust/research/windows.md`](../rust/research/windows.md)
- 早期设计与演进记录：[`read-cursor.md`](read-cursor.md)、[`read-cursor-implementation.md`](read-cursor-implementation.md)、[`read-cursor-revisions.md`](read-cursor-revisions.md)、[`manual-reply-zyb-u2-scheduler.md`](manual-reply-zyb-u2-scheduler.md)、[`writing-multi-essay.md`](writing-multi-essay.md)
- 历史发布复核与试运行报告：[`deployments/`](deployments/)、[`review-1.0.18-paper-bank.md`](review-1.0.18-paper-bank.md)、[`public-catalog-trial-2026-11-25.md`](public-catalog-trial-2026-11-25.md)、[`public-source-trial-1.0.28.md`](public-source-trial-1.0.28.md)
