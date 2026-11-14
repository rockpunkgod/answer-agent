---
name: answer-agent-performance
description: 按 Answer Agent 原数据库与实际交付生成钦苒每日绩效，保留业务日、夜间、语法和追问计量规则。
---

# Answer Agent 绩效归档

执行 `python -X utf8 -B -m tools.answer_agent_stage status --stage performance`。日报沿用 `python -X utf8 -B -m tools.performance_report --db data/native-demo.db --teacher 钦苒 totals 起始日期 结束日期`；生成用同一命令的 generate 日期。本地统计不等于在线文档已填写。

以学生真实首问时间归类，中国 07:00 / 日本 08:00 换业务日；中国 23:00–次日07:00 为夜间，夜间语法也归夜间。白天语法计语法，其他按原综合口径。纯文字问题同样计入；同篇不同学生各计，已明确归属的梦梦老师对话问题可归钦苒，转发重复原题去重。

追问按已答复的学生追问消息条数，同学生/同业务日/同栏跨题合并，ceil(条数/3)；不足三条计一等量，单位与对应栏一致。感谢、单纯补图、更正说明不自动加量。

仅实际完整交付可确认；测试题、ACK、草稿、部分和 UNKNOWN 不计正式绩效。整篇按最后实际交付时间，不改真实时间让 SLA 过关。11月1–13已手工核对写入原在线表；不得重新覆盖已结日期。在线填表走已授权原文档当前日期/钦苒栏，先核验编辑权限和原值，写后回读，不伪造数据库绩效。

