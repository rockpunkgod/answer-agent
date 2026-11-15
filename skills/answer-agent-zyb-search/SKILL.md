---
name: answer-agent-zyb-search
description: 对已授权的学生题图运行本机作业帮图片检索，提取完整原题候选并恢复已保存结果；不生成教学答案。
---

# Answer Agent 作业帮搜题

短上下文执行时，只读本文件和上一环节的私有交接产物；按真实任务 ID 调原工具读取所需证据。原后台仍负责当前版本、已完成跳过和未知结果回读，不需要带入整段历史。

执行 `python -X utf8 -B -m tools.answer_agent_stage status --stage zyb-search --task-id 原run_ID`；服务检查用 `python -X utf8 -B -m tools.production_control status`，必要时 `start-zyb`。本机服务必须为 127.0.0.1:8080，健康检查实际返回成功。

实际检索由原 source intake / question_matching.prepare_input 调用 helpdesk.zyb_search.search_originals，不另开临时 HTTP 请求。读取私有 zyb-search.local.toml 授权和 allowed image hashes；本机服务仍会上传题图到作业帮。已获测试图上传授权，不自动扩大为全部学生图片。

从 decoded.mainPageInfo 的 tidInfo.question.content 提取完整材料、题干、印刷题号和选项；广告、视频、答案和解析不进入模型题面输入。无印刷号不编号，不用截断片段声称完整原题。保留原响应私有证据。

已完成请求按原图哈希复用；超时或中断标 UNAVAILABLE/未知，不谎称无命中、不自动重复上传。原图变更阻断。搜题结果不授予发送、版本确认或绩效权限。

当前环节的输入、输出、成功条件和逐状态恢复动作见 [执行与异常分支](references/conditions.md)。出现对应状态才读本环节分支，不加载其他环节全文。
