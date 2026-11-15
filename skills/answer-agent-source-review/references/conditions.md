# 题面与归属小任务的分支

输入：同一采集 ID、已归档媒体及程序保存的原话/上下文。输出：原语义决策、实际题型/题号/选项版本、后续 run ID；不输出教学答案。

| 实际结果 | 下一步 |
| --- | --- |
| 原 ACK/媒体尚缺 | 等相应阶段，不绕门禁提交 |
| 已有 CONFIRMED / 已解析当前版本 | 复用原决策和 links 中的 run，不再识别一次 |
| 网页返回 CLEAR | 原程序校验真实字段并排原队列，本地模型只转交产物 |
| state=REVIEW / SOURCE_RELATION_REQUIRES_REVIEW | 保存具体缺图/归属/版本问题；不猜最近题或强改题型 |
| FOLLOWUP，旧会话/题面有效 | 沿原上下文，只处理新增原话，不重新搜题/全文识别 |
| SUPPLEMENT / CORRECTION | 只重做受影响环节，停旧稿发送 |
| WHOLE_MATERIAL | 按实际印刷题号逐题保留；跨材料不混批，不补造题号 |
| 用户已完整手动回复 | 原登记核验后跳过生成/发送；只有“收到”继续答疑 |
| 已有 SUBMITTED / CAPTURED | 进入 recovery 原请求读取；不能新建请求伪装恢复 |
| SOURCE_UNDERSTANDING_INPUT_CHANGED | 输入确实变动时按原更正流程；否则保留冻结输入并报具体阻塞 |

执行是原 `AutomaticAnswerRuntime → personal_answer_intake.resolve_next`，状态命令见本 Skill。不要在本段手写另一条网页提示或新来源。
