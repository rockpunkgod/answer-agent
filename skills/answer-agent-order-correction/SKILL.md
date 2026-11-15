---
name: answer-agent-order-correction
description: 在作业帮候选可能换题号或换选项顺序时，同一 DeepSeek 会话追加一次校正，使输出与学生原图顺序一致。
---

# Answer Agent 原题顺序校正

短上下文执行时，只读本文件和上一环节的私有交接产物；按真实任务 ID 调原工具读取所需证据。原后台仍负责当前版本、已完成跳过和未知结果回读，不需要带入整段历史。

执行 `python -X utf8 -B -m tools.answer_agent_stage status --stage order-correction --task-id 原采集任务ID`。原 personal_answer_intake 自动调用 source_order_correction.correct_once，无需调度模型自行另发提示。

首次识别有作业帮候选时追加一次原图对照：按学生实际印刷题号及 A–D 位置重排；同一篇多题在一次请求中核对，普通追问不加请求。候选提示未经独立版本确认，因此可能相同也可能有换序，不能直接套参考答案字母。

程序要求材料、题干、选项文字集合、身份、题型、意图和现有版本不变，仅题号/顺序可校正；漏题、混题、重复选项、否定/数字或内容变化都停止。仍模糊则 REVIEW，不继续教学。校正后才创建/确认学生题目版本，后续 ANSWER 和选项检查沿用该版本。

STARTED/CONFIRMED、原请求/会话、输出哈希持久保存。已捕获直接复用；SUBMITTED/未知只读恢复，禁止换请求 ID 再问。此校正的真实网页效果尚须当前测试题验收，不把离线检查当交付。

当前环节的输入、输出、成功条件和逐状态恢复动作见 [执行与异常分支](references/conditions.md)。出现对应状态才读本环节分支，不加载其他环节全文。
