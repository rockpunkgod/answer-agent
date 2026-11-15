---
name: answer-agent-source-review
description: 调用 Answer Agent 既有首次 DeepSeek 题面识别，区分新题、同题追问、补图和更正，并建立原消息与版本绑定。
---

# Answer Agent 题面与归属

短上下文执行时，只读本文件和上一环节的私有交接产物；按真实任务 ID 调原工具读取所需证据。原后台仍负责当前版本、已完成跳过和未知结果回读，不需要带入整段历史。

执行 `python -X utf8 -B -m tools.answer_agent_stage status --stage source-review --task-id 原采集任务ID`。运行入口是原 AutomaticAnswerRuntime → personal_answer_intake.resolve_next；不要在技能里另写一个网页请求或创建第二条收题记录。

真实 ACK 和已核验媒体就绪后，按后台冻结配置让 DeepSeek 首次识别；作业帮题面只作参考，学生原图与原话优先。学生明确题号只处理指定题；未指定时按用户设置讲同一篇全部实际印刷小题。保持一条原消息、一次 ACK、同一材料，各小题有独立版本，不混不同学生或不同材料。

有多个并行题时用明确题号、引用和既有绑定，不能猜最近一题。普通同题追问由脚本原样复用旧会话，不重复全文理解；新图或实质更正才重新核验。模糊/缺题/关联不明保留具体缺口，不猜内容、不为通过而改题型。识别完成后由原共享语义和队列接续顺序校正、核验与教学。

当前环节的输入、输出、成功条件和逐状态恢复动作见 [执行与异常分支](references/conditions.md)。出现对应状态才读本环节分支，不加载其他环节全文。
