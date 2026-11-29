# Answer Autopilot 后端 Rust 迁移

参照测试版 4a2558d。目标是 Windows 独立后端，工作台通过原有 API 访问。用户选定所有后端功能迁完并通过真实影子核验后一次切换。

| 业务入口 | Rust 源码 | 已验证的边界 |
| --- | --- | --- |
| 收题与原图 | `intake`、`originals`、`cursor` | 真实消息入库、原图字节、气泡与游标回读，群轮询仍在集成 |
| 图片与上下文 | `vision`、`photo_catalog`、`question_context`、`question_payload` | 原图 OCR、红黑笔、跨页选项、恢复历史裁边、按工单时间重组引用和历史图号 |
| 本地提问判断 | `local_intent` | 同一批本地模型回执比较意图、明确题号和已懂范围。首次发卷的复用分支对应 Python 测试版 `042fefb` |
| 判型与作答 | `planning`、`materials`、`model_prompts`、`completion`、`usage` | 判型基础材料、作答系统提示、请求编码与既有用量回执，完整规划和作答核对仍在迁移 |
| 工单与发送 | `segments`、`cursor/delivery`、`cursor/ledger` | 分段、群标题核对、发送账本、读回及异常恢复 |
| 后台与工作台 | `store`、`workbench_router`、`service` | 独立数据库和端口上的进程互斥、工作台读写、重启、邮件脱敏和手机配对 |

可重复的对照入口在 `research/`、`tests/`、`vision/tests/`。其中 `research/verify_harnessmm.py` 比较原流程和测试版实际发出的本地请求，以及准备交给 DeepSeek 的完整判型请求。Python 保留为对照，正式切换以 Rust 正常工作线程整单通过为准。
