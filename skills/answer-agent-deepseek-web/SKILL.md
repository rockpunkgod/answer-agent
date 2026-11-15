---
name: answer-agent-deepseek-web
description: 以最少模型上下文复用 answer-agent 的 DeepSeek 答疑流程。优先已有 CLI、文字控件与固定操作，截图仅兜底；用于本项目网页执行及恢复，不改写 ANSWER 教学规则。
---

# Answer Agent 网页答疑

输入：上一段的当前 run ID、已核验题面/选项版本和固定 ANSWER 索引。输出：原稿、实际质量回执、原 Outbox ID。只调用原网页执行器，不由本地模型讲题或改方法。

命令和逐状态动作见 [执行与异常分支](references/conditions.md)。当前有效的 CAPTURED 直接复用；已提交或未知只读原会话。学生明确小题只讲该题，未指定按已确认设置处理同一材料全部印刷小题。不同学生/材料不混会话。

质量只按原文能对上、答案正确合理、方法不跨模块；排版提示不反复修稿。固定 ANSWER 原文与原检查报告保留。普通追问沿原题上下文，新图/更正只重做受影响环节。网页结果不代表已发送。

登录用实际已授权账户和本机入口，不把凭据交给 DeepSeek、不写进 MD/产物/Git。验证码或无可用凭据工具时请用户本人完成。没有真实回执不声称完成。

只有操作具体网页控件时读 [ego-lite 原流程](references/ego-lite.md)；只有查旧约定/异常代处理边界时读 [完整网页操作](references/workflow-details.md)。
