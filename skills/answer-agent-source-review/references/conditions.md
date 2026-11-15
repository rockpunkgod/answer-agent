# 题面与归属小任务的分支

输入：同一采集 ID、已归档媒体及程序保存的原话/上下文。输出：原语义决策、实际题型/题号/选项版本、后续 run ID；不输出教学答案。

| 实际结果 | 下一步 |
| --- | --- |
| 原 ACK/媒体尚缺 | 等相应阶段，不绕门禁提交 |
| 图片及原网页结果均完成，但任务仍是 WAITING_MEDIA | 原 refresh_received_media 核验已归档文件后推进原等待状态，ACK 不重发。旧版本已因此停住且全部网页结果完整时，用 recover-source 复用这些结果恢复原任务，不重做搜题/核验 |
| 原生多图附带文字要求 | 原媒体包先通过各消息自己的来源证据补齐全部图片，再将同一学生的相邻原话与图片作为待核对候选，一次交网页核验。保留每条真实 ID、原话和时间；相邻时间本身不认定同题，网页须明确确认全部来源 |
| 同材料补图的独立 ACK 已实际确认 | 网页核验同材料后继续原媒体绑定，保留补图 ACK 的真实回执与时间，不再要求回到 PENDING。只取消从未尝试的重复待发 ACK；SENDING / SEND_UNKNOWN 仍不得取消或假定成功 |
| 已有 CONFIRMED / 已解析当前版本 | 复用原决策和 links 中的 run，不再识别一次 |
| 本地返回 category 1–6 | 保存并沿用该编号；网页只核对题面及具体题目关联，不再判一次意图 |
| 本地返回 category 7–9 | 原消息标记非提问，不建立答疑或绩效；真实发送者身份不变 |
| 已有相同输入分类 | 复用原 audit，不重新问本地模型 |
| LOCAL_INTENT_MODEL_UNAVAILABLE / RESPONSE_INCOMPLETE | 保留原消息及收到回执，恢复本机服务后只重试分类 |
| LOCAL_INTENT_CATEGORY_INVALID | 读取九类说明修正格式；不让脚本猜、不重发收到 |
| 网页返回 CLEAR | 原程序校验真实字段并排原队列，沿用本地意图 |
| CLEAR 但教学模块写成 single_choice 等题目形式 | 保留原捕获，在同一会话只校正一次结构：让网页从当前已启用模块中判断实际题型，并补齐原媒体包真实 ID；不由脚本猜模块，不改原文。确属未支持模块仍 REVIEW。已因此停住且原捕获完整时，使用同一 recover-source 入口恢复原捕获，首请求不重提 |
| state=REVIEW / SOURCE_RELATION_REQUIRES_REVIEW | 保存具体缺图/归属/版本问题；不猜最近题或强改题型 |
| FOLLOWUP，旧会话/题面有效 | 沿原上下文，只处理新增原话，不重新搜题/全文识别 |
| SUPPLEMENT / CORRECTION | 只重做受影响环节，停旧稿发送 |
| WHOLE_MATERIAL | 按实际印刷题号逐题保留；跨材料不混批，不补造题号 |
| 用户已完整手动回复 | 原登记核验后跳过生成/发送；只有“收到”继续答疑 |
| 已有 SUBMITTED / CAPTURED | 进入 recovery 原请求读取；不能新建请求伪装恢复 |
| SOURCE_UNDERSTANDING_INPUT_CHANGED | 输入确实变动时按原更正流程；否则保留冻结输入并报具体阻塞 |
| 原生媒体准备因附件未就绪失败，子请求又在已关闭空间前停止 | 只有已暂停且空闲的答疑 worker、原根请求尚未 STARTED、原生来源重新核验通过，并有已登录空白页证据时，使用 `python -X utf8 -B -m tools.answer_agent_ollama run recover-source --stage source-review --task-id 原根采集ID`。原工具只接受终止日志证明尚未进入页面的准备失败，保留全部原记录，之后由原 worker 合并核验；SUBMITTED / UNKNOWN 一律不适用 |

执行是原 `AutomaticAnswerRuntime → personal_answer_intake.resolve_next`，状态命令见本 Skill。不要在本段手写另一条网页提示或新来源。
