---
name: answer-agent-recovery
description: 恢复 Answer Agent 重启、网络或模型失败、登录失效与发送未知，优先只读证据并继续原任务。
---

# Answer Agent 中断恢复

只读当前原任务和上一产物，先核对来源、学生、目标、版本、哈希、实际提交和回执。已完成的直接跳过；未知先原请求只读核验。不能重建业务库、回退游标、伪造完成、换账号/群或清除未知来继续。

读取：`python -X utf8 -B -m tools.answer_agent_stage status --stage recovery --task-id 原真实ID`。

按 [执行与异常分支](references/conditions.md) 选择一个原恢复入口：网页未提交准备、复用旧稿质量、只补本地检查、原生未提交草稿或未知发送回读。返回证据充分的成功结果后导出当前 handoff，交原后台；拒绝时保持具体状态，不盲试下一种写操作。

人工只回复“收到”不代表答案完成；人工完整交付由原入口登记真实正文、目标、时间和来源。缺工具时报告实际缺口，不用补发或补造运行替代。

只有处理严格原生取证或既有特殊例外时再读 [完整恢复细节](references/recovery-details.md)。

窗口与工具使用固定代号，出现具体报错时查 [错误代号对应表](references/error-codes.md)。代号不能放行原安全门禁。
