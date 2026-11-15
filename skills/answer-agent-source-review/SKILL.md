---
name: answer-agent-source-review
description: 用本地模型九类编号判断学生意图，再复用首次 DeepSeek 题面核验，建立原消息与版本绑定。
---

# Answer Agent 题面与归属

短上下文执行时，只读本文件和上一环节的私有交接产物；按真实任务 ID 调原工具读取所需证据。原后台仍负责当前版本、已完成跳过和未知结果回读，不需要带入整段历史。

执行 `python -X utf8 -B -m tools.answer_agent_stage status --stage source-review --task-id 原采集任务ID`。运行入口是原 AutomaticAnswerRuntime → personal_answer_intake.resolve_next；不要在技能里另写一个网页请求或创建第二条收题记录。

原 Collector 准入时先用本地 Qwen 读取[九类编号](references/student-intent.md)，只输出 category 整数；题面阶段复用该记录，旧记录缺分类才补一次。脚本不按关键词判意图。真实 ACK 和媒体就绪后，DeepSeek 沿用分类，核对原图、题面和具体题目的真实关联。作业帮题面只作参考。学生明确题号只处理指定题；未指定时按用户设置讲同一篇全部实际印刷小题。保持一条原消息、一次 ACK、同一材料，各小题有独立版本。

新分类写入原 audit，输入不变和重启均复用；已冻结的旧网页请求继续原请求，不重新分类或提交。编号7–9沿原消息登记为非提问，不生成答案或计绩效，绝不改变真实发送者身份。多个并行题仍核对明确题号、引用和既有绑定，不猜最近题。追问沿原题面和教学会话，只答新增原话；补图或实质更正只重做受影响部分。题面不清保留具体缺口，不因分类简短或排版不完美反复拦截。

当前环节的输入、输出、成功条件和逐状态恢复动作见 [执行与异常分支](references/conditions.md)。出现对应状态才读本环节分支，不加载其他环节全文。
