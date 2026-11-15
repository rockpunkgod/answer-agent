# 发送与回读小任务的分支

输入：links.answers 中的实际 Outbox ID、原稿与质量回执。输出：原分段计划、各段实际回读、整条交付状态。正式三群优先时沿当前本机范围，测试任务留在原进度。

| 实际状态 / 原因 | 唯一下一步 |
| --- | --- |
| PENDING，原门禁均有效 | 原 worker 调度，不新建相同正文 |
| SENDING | 等原请求回读，不再点发送，不强杀进程 |
| PART_DELIVERED | 只处理下一未确认段；已发段不重发，冻结偏移不改 |
| SENT_UI_CONFIRMED，所有段完整 | 交绩效阶段；点击成功、单段成功不能代替整条确认 |
| SEND_UNKNOWN / PART_SEND_UNKNOWN | `python -X utf8 -B -m tools.answer_agent_ollama run inspect-send --stage delivery --task-id 实际OutboxID`，只读 |
| READBACK_CONTEXT_NOT_UNIQUE 且客户端已重启 | 原请求若保留提交前的完整草稿截图，可核验原正文、全部旧自身气泡、目标、哈希及拍摄早于提交意图，作为当前窗口的回读基线。仍须新增气泡和唯一连续性证明；不能拿事后截图补造基线或重发 |
| 自动滚动使最上方旧气泡截断 | 截断片段不作文字锚点；其余仍须至少两个完整旧气泡逐一核对原像素和全文，以及新增气泡正文和空编辑框。不能把截断片段识别失败当成允许重发 |
| 旧气泡轻微重绘、原文一致但识别分数略降 | 原工具保留实际分数，按完整旧文字、顺序及严格像素差联合核对；只影响旧上下文锚点，不降低新答案正文门槛，不手工填高置信度 |
| 完整短段被长度分数门槛误挡 | 答疑稿各段统一使用现有长文的 0.98 门槛并逐字核对；独立“收到”保持 0.99。编辑框与新气泡都保留真实分数，同一截图的正文结果复用，不在连续性检查中偷偷增加第二个门槛 |
| EDITOR_PAGE_OVERLAP_NOT_UNIQUE 且同一行尾标点识别不一致 | 核对原工具保存的各页实际文字和像素；可用的整行识别不能被漏掉句号的中英文拆分结果覆盖。保留实际分数与候选后用原 repair-draft 重读两端，不能忽略标点差异、清空或重输已存在的正文 |
| FAILED 且原生 submission_attempted=false、DRAFT_REQUIRES_REVIEW | 按下方原 repair-draft 读取当前实际草稿；来源/正文不符仍拒绝，不能手工清空重输 |
| STALE 且唯一原因为旧 SOURCE 关联错误、无 SEND_STARTED | 仅原 repair-source-check 可重新校验；不适用于真实更正/版本过期 |
| 目标/账号/来源/正文/版本不符 | 停该发送，回对应上游修复；不删除门禁 |
| BACKGROUND_TEXT_MESSAGE_NOT_QUEUED / 输入中断 | 文字只进入原 HWND 消息队列；先回读已输入的原前缀，再按未提交草稿恢复缺少部分。投递成功不等于草稿核验或发送成功，禁止重输整段 |
| 发送期间重复教学原文校验导致延迟 | 完整原题/教学/质量核验保留在输入前与提交前；截图、滚动和单个窗口消息只核对实时暂停、目标绑定、正文及版本。原提交意图已记录时仍等该请求回读，不能重发 |
| DELIVERY_MENTION_BINDING_CHANGED / NAME_INVALID | 从原消息核对真实学生绑定及姓名，不由模型换人或填昵称绕过 |
| 新首段 | 回读包含冻结的 @姓名 前缀；后续段按原正文继续，收到回复独立 |
| 用户已手动答过 | 原人工交付登记，不重复外发；“收到”只跳过 ACK |
| 单句超过可靠硬上限 | 保留具体阻塞，不在逗号、字数处截断，不删字 |

后台原生恢复命令全局参数固定为：`python -X utf8 -B -m tools.wecom_cli --database data/native-demo.db --delivery-config data/private/production/delivery.local.json --collector-config data/private/production/collector.local.toml --enable-input`。其后接 `repair-draft 实际OutboxID --evidence 原工具返回的实际证据路径`，或在严格限定的 SOURCE 情况接 `repair-source-check`。不加 --enable-send；命令只取证/安排原重试，不发送。

恢复返回 RETRY_SCHEDULED 后结束本小任务，由原队列发送。返回 UNAVAILABLE 必须照其原因处理，不能重复改状态。新计划仅在句号后断开，中文句号/英文句末句号后的右引号随原句；缩写、小数、选项标签、省略号不当句末。

未知回执按 AA-RCP-* 细分：超时、缺自身气泡、正文不符、编辑框未清空、文字不清、连续性不足、目标核验失败、旧证据不足等。记录各项实际检查、原异常与证据，SEND_UNKNOWN 仍保留；具体分类不能当作允许重发的失败回执。

后台点击改为完整异步消息投递，成功投递不等于发送成功。常驻流程不得为恢复旧坐标显示、还原、移动窗口；横向布局只沿已核验的同一账号及面板像素调整。输入仍须实测无前台激活；检测到激活即停，不能用前后焦点相同冒充全过程无干扰。
