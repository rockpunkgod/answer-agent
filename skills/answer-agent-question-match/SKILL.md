---
name: answer-agent-question-match
description: 运行 Answer Agent MATCH_THEN_TEACH 首阶段，核对原图、搜题候选、题号和选项映射，阻止不同版本进入教学。
---

# Answer Agent 原图版本核验

短上下文执行时，只读本文件和上一环节的私有交接产物；按真实任务 ID 调原工具读取所需证据。原后台仍负责当前版本、已完成跳过和未知结果回读，不需要带入整段历史。

执行 `python -X utf8 -B -m tools.answer_agent_stage status --stage question-match --task-id 原run_ID`。原队列调用 question_matching.prepare_input / EgoDeepSeekGenerator.match，使用冻结原图和实际候选；不要手改 question_match_result。

DeepSeek核验原图与候选，程序验证实际 candidate_id、题目/材料版本、完整选项双射、否定词、数值和条件。ZYB 原始题面提示不自动升级为已确认 candidate_id。候选不适合而学生题面完整可走 STUDENT_ONLY；材料缺失或关键差异未解决不能假称同题。

读原会话和冻结证据，已提交请求不重放。顺序校正由前段的独立一次请求完成，不由调度模型转写答案。没有通过核验不得上传课程进入教学。恢复后重读原图/候选/捕获哈希，不改旧 run 的冻结策略。

当前环节的输入、输出、成功条件和逐状态恢复动作见 [执行与异常分支](references/conditions.md)。出现对应状态才读本环节分支，不加载其他环节全文。
