# Rust 后端入口说明（已转正）

原 Python 后端已于 `a8bb5c7` 移除，`rust/` 是当前唯一正式后端（且零 Python 运行时依赖）。迁移期对照记录保留在 [`research/`](research/) 仅作历史归档，**不作为现行实现规范**。

- AI 开发规范与模块职责总览：[`../AGENTS.md`](../AGENTS.md)
- 现行架构契约、状态机与安全不变量：[`../docs/ARCHITECTURE.md`](../docs/ARCHITECTURE.md)
- 变更影响范围分析：`python tools/impact.py`（仅作开发期静态分析工具，非运行依赖）
