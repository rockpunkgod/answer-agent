# Answer Agent 错误代号

代号固定、只追加、不复用。原始错误码和原证据继续保留。回执分类描述不能确认的原因，不改变 SEND_UNKNOWN，不授予自动重试。缺旧证据时明确归为证据不足或旧异常未细分，不能臆断未发送。

| 代号 | 原始错误 | 环节 | 中文含义 | 下一步 |
| --- | --- | --- | --- | --- |
| AA-RCV-001 | TimeoutError | receive | 等待窗口资源超时 | 等当前窗口操作结束，沿原轮询继续；不重置游标。 |
| AA-RCV-002 | NATIVE_PROCESS_UNAVAILABLE | receive | 企业微信窗口暂不可读 | 核对原进程与绑定窗口，使用原恢复入口。 |
| AA-RCV-003 | NATIVE_HISTORY_NAME_AND_SECOND_PRECISION_REQUIRED | receive | 来源姓名或秒级时间未读全 | 重读原消息证据；不能补造学生或时间。 |
| AA-RCV-004 | NATIVE_SOURCE_WINDOW_CHANGED | receive | 采集窗口绑定变化 | 停止该来源，恢复原已绑定窗口后核对。 |
| AA-RCV-005 | REVIEWED_WINDOW_SIZE_CHANGED | receive | 已核验窗口尺寸变化 | 恢复原窗口布局或沿原绑定入口重核。 |
| AA-RCV-006 | WECOM_BOUND_HEADER_CHANGED | receive | 会话标题与绑定不符 | 停止该会话操作，核对原群名与窗口。 |
| AA-RCV-007 | WECOM_BOUND_ACCOUNT_CHANGED | receive | 登录账号与绑定不符 | 核对本次授权账号，不换目标绕过。 |
| AA-RCV-008 | NATIVE_GROUP_CURSOR_CHANGED | receive | 群采集游标不一致 | 保留原游标和证据，修复对应游标读取。 |
| AA-MED-001 | SOURCE_ORIGINAL_IMAGE_NOT_READY | media | 原题图片尚未就绪 | 继续原缓存归档与视觉关联，不拿缩略图代替。 |
| AA-MED-002 | EGO_STUDENT_ATTACHMENT_CHANGED | media | 原图附件发生变化 | 按原哈希核对文件，只重做受影响环节。 |
| AA-SRC-001 | SOURCE_RELATION_REQUIRES_REVIEW | source-review | 题目上下文归属待核对 | 保留同学生原上下文，进入原归属核验。 |
| AA-SRC-002 | SOURCE_UNDERSTANDING_INPUT_CHANGED | source-review | 题面识别输入变化 | 核对补图或更正，不能覆盖旧冻结输入。 |
| AA-SRC-003 | SOURCE_QUESTION_CLARITY_OR_TYPE_REQUIRES_REVIEW | source-review | 题面或题型证据不足 | 保留具体缺口，核对学生原图和原话。 |
| AA-SRC-004 | MATCH_REQUIRES_REVIEW | question-match | 原图与候选尚未核验一致 | 沿原网页核验处理具体差异，不能照搬参考答案。 |
| AA-SRC-005 | SOURCE_INTENT_REQUIRES_REVIEW | source-review | 旧意图识别结果需恢复 | 保留原请求，进入当前意图分类恢复分支。 |
| AA-WEB-001 | EGO_LOGIN_REQUIRED | teach | 网页登录失效 | 恢复已授权账号；验证码由用户完成。 |
| AA-WEB-002 | LOGIN_OR_SESSION_MISMATCH | teach | 网页账号或会话不匹配 | 核对原会话与提交记录，不直接新建重提。 |
| AA-WEB-003 | EGO_PAGE_HAS_UNRESOLVED_REQUEST | teach | 该网页有未核验请求 | 先只读回原请求，不能覆盖它。 |
| AA-WEB-004 | EGO_OUTCOME_UNKNOWN_USE_READONLY_CAPTURE | teach | 网页请求结果未知 | 仅原参数捕获，不重复提交。 |
| AA-WEB-005 | EGO_NOT_CAPTURED_USE_READONLY_CAPTURE | teach | 网页结果尚未完整捕获 | 沿原提交记录继续读取，不另发请求。 |
| AA-WEB-006 | CAPTURE_CHANGED | teach | 已捕获文件校验不符 | 停止复用，保留原文件和实际哈希。 |
| AA-WEB-007 | PREPARATION_INCOMPLETE_MANUAL_CHECK | teach | 网页准备中断待核验 | 只用有原日志证明的受限准备恢复。 |
| AA-GEN-001 | ANSWER_DRAFT_CHECK_FAILED | teach | 原稿本地检查失败 | 读取具体检查错误；仅匹配的原恢复入口可接续。 |
| AA-GEN-002 | ANSWER_DRAFT_CHECK_REQUIRES_REVIEW | teach | 原稿检查有待处理项 | 按原文、答案、模块三项政策处理，不反复改排版。 |
| AA-GEN-003 | ANSWER_QUALITY_REQUIRES_REVIEW | teach | 答疑质量未通过 | 沿原会话处理实质问题，不直接发送。 |
| AA-GEN-004 | EGO_ANSWER_OPTION_REQUIRES_REVIEW | teach | 输出选项与原题待核对 | 核对学生版本和实际选项，不猜字母。 |
| AA-GEN-005 | ANSWER_SOURCE_CHECK_MISSING_OR_STALE | teach | 题面检查关联失效 | 已捕获结果只补原本地关联；真实更正走原版本流程。 |
| AA-SEND-001 | SEND_UNKNOWN | delivery | 发送结果未知 | 原 inspect-send 只读核验，禁止盲目重发。 |
| AA-SEND-002 | NO_UNAMBIGUOUS_UI_EVIDENCE | delivery | 尚无唯一实际交付回读 | 保留未知，核对原自身气泡和正文。 |
| AA-SEND-003 | DELIVERY_PART_UNKNOWN | delivery | 某个分段交付未知 | 只核验当前段，已确认段保持完成。 |
| AA-SEND-004 | DRAFT_VERIFICATION_FAILED | delivery | 发送前草稿回读未通过 | 证明未提交后由原 repair-draft 取证。 |
| AA-SEND-005 | COMPLETE_EDITOR_ROWS_NOT_CLEAR | delivery | 完整编辑框文字不够清晰 | 读取原完整像素行，不降低文字核对门槛。 |
| AA-SEND-006 | EXACT_BACKGROUND_DRAFT_REQUIRED | delivery | 草稿与原正文不完全对应 | 保留未提交草稿，核对实际文字和原分段。 |
| AA-SEND-007 | EXACT_ORIGINAL_BACKGROUND_DRAFT_REQUIRED | delivery | 原草稿恢复核对未通过 | 不清空重输，不改原正文或分段哈希。 |
| AA-SEND-008 | PART_SEND_UNKNOWN | delivery | 分段回读未确认 | 只沿原分段回读，不重新发送。 |
| AA-SEND-009 | ACTUAL_GROUP_SOURCE_REQUIRED | delivery | 真实来源证据不充分 | 回收题阶段核对原身份、时间和来源。 |
| AA-SEND-010 | ORIGINAL_BOUND_BACKGROUND_GROUP_TASK_REQUIRED | delivery | 发送任务不符合原目标绑定 | 核对原绑定与来源，不改成其他群。 |
| AA-SEND-011 | MANUAL_REPLY_REQUIRES_READBACK_NO_DUPLICATE_SEND | delivery | 已有人工作答，需核验登记 | 先核验人工实际完成的环节，不重复外发。 |
| AA-SEND-012 | AUTOMATIC_SEND_RETRIES_EXHAUSTED | delivery | 原发送恢复次数已用完 | 保留实际尝试与证据，不能清零重发。 |
| AA-SEND-013 | DESKTOP_BUSY | delivery | 企业微信交互资源正被占用 | 按原有界等待接续，不抢占正在进行的操作。 |
| AA-REC-001 | MANUAL_REPLY_REQUIRES_READBACK | recovery | 人工回复待核验登记 | 收到与完整答案分开登记，不能一并跳过。 |
| AA-REC-002 | LOCAL_CHECK_REPAIR_NOT_ALLOWED | recovery | 不符合本地检查恢复条件 | 保留原拒绝原因，不尝试通用重置。 |
| AA-REC-003 | QUALITY_PROVEN_UNSUBMITTED_PREPARATION_REQUIRED | recovery | 缺少质量请求未提交证明 | 已提交或不明时只能读原请求。 |
| AA-LLM-001 | OLLAMA_MODEL_NOT_INSTALLED | runtime | 本地模型尚不可用 | 沿原安装与启动配置恢复，不暗中换模型。 |
| AA-LLM-002 | OLLAMA_INCOMPLETE_RESPONSE | runtime | 小模型输出不完整 | 保留本次调用，未执行原工具，不声称已完成。 |
| AA-LLM-003 | OLLAMA_FIXED_REQUEST_CHANGED | runtime | 小模型改变了固定请求 | 拒绝执行，检查当前 MD 与产物。 |
| AA-LLM-004 | OLLAMA_UNEXPECTED_TOOL_CALL | runtime | 小模型返回了未授权工具调用 | 拒绝执行，保留原响应证据。 |
| AA-OPS-001 | WORKBENCH_CONFIG_RESTART_REQUIRED | runtime | 运行配置与本机文件不一致 | 由原受限更新入口等待空闲后加载配置。 |
| AA-OPS-002 | WORKBENCH_UNAVAILABLE | runtime | 原工作台暂不可连接 | 启动原入口，连接恢复前保留上次状态。 |
| AA-OPS-003 | RESTART_WAITS_FOR_ORIGINAL_WORKERS | runtime | 更新等待原任务结束 | 等原 worker 空闲，不强杀。 |
| AA-OPS-004 | RESTART_SEND_IN_PROGRESS | runtime | 当前有发送正在进行 | 等原发送与回读结束，不能中断重发。 |
| AA-OPS-005 | RESTART_NATIVE_CALL_PENDING | runtime | 原生调用尚未结束 | 保留原调用并等待，不重复操作。 |
| AA-CTX-001 | HANDOFF_PRODUCT_CHANGED | runtime | 交接产物哈希不一致 | 从原任务重新导出索引，不重跑业务。 |
| AA-CTX-002 | HANDOFF_INSTRUCTION_CHANGED_EXPORT_AGAIN | runtime | 当前说明已更新 | 重新导出当前交接文件，已完成结果仍复用。 |
| AA-CTX-003 | HANDOFF_CONTEXT_TOO_LARGE | runtime | 单次交接超过小模型上下文 | 按现存单题 run/Outbox 导出更小索引。 |
| AA-UI-001 | MONITOR_STATE_UNAVAILABLE | runtime | 监视状态暂时不可读取 | 保留上次状态，按同代号查原工作台错误日志。 |
| AA-LLM-005 | LOCAL_DISPATCH_RESULT_UNRECORDED | runtime | 本地调用进程已结束，结果未登记 | 先读原工具与业务结果，不因进程结束重做未知动作。 |
| AA-RCP-001 | READBACK_TIMEOUT | delivery | 回读等待超时 | 只读重查原请求，不重新提交发送。 |
| AA-RCP-002 | READBACK_OWN_BUBBLE_MISSING | delivery | 未找到自身新增气泡 | 保留未知，核对原自身消息与目标。 |
| AA-RCP-003 | READBACK_BODY_MISMATCH | delivery | 回读正文与原稿不一致 | 保存实际文字与原哈希，不发第二份覆盖。 |
| AA-RCP-004 | READBACK_EDITOR_NOT_EMPTY | delivery | 发送后编辑框仍有文字 | 已有提交意图仍保持未知，只查原现场。 |
| AA-RCP-005 | READBACK_TEXT_UNCLEAR | delivery | 气泡文字清晰度不足 | 保留原图与实际置信度，不能靠降门槛确认。 |
| AA-RCP-006 | READBACK_CONTEXT_NOT_UNIQUE | delivery | 会话连续性不能唯一确认 | 核对原前后气泡锚点，不凭相似答案确认。 |
| AA-RCP-007 | READBACK_TARGET_UNVERIFIED | delivery | 回读目标或来源核验未通过 | 恢复原目标证据后只读检查，不能换群重发。 |
| AA-RCP-008 | READBACK_EVIDENCE_INCOMPLETE | delivery | 原回读证据字段不足 | 保存已有证据，补可核验的原请求读取。 |
| AA-RCP-009 | READBACK_EXCEPTION | delivery | 回读过程发生异常 | 查看同条记录的原异常码与证据，保持未知。 |
| AA-RCP-010 | SEND_EXECUTION_INTERRUPTED | delivery | 提交阶段异常，结果未确定 | 先核对原生提交日志，不能把异常当未发送。 |
| AA-RCP-011 | NATIVE_ACK_RECEIPT_UNCONFIRMED | delivery | 旧收到回执未核验 | 保留原 ACK 未知与真实来源，用原入口只读核验。 |
| AA-RCP-012 | BACKGROUND_SEND_BASELINE_MISSING | delivery | 缺少原发送基线 | 保留未知，不用新截图冒充旧基线。 |
| AA-RCP-013 | BACKGROUND_SEND_INTENT_CHANGED | delivery | 原提交绑定或日志不符 | 停止确认，核对原正文哈希、目标与提交记录。 |
| AA-RCP-014 | RECOVERY_CHECK_FAILED | delivery | 旧回读异常，未保留细分原因 | 不猜原因，按原证据补读和维护。 |
| AA-RCP-015 | SEND_EXCEPTION | delivery | 旧提交异常，未保留细分原因 | 核对原提交边界，不擅自认定没发。 |
| AA-RCP-016 | AUTOMATIC_DISPATCH_INTERRUPTED | delivery | 原调度中断，发送结果未定 | 沿原记录继续回读，不新建同内容任务。 |
| AA-INT-001 | LOCAL_INTENT_MODEL_UNAVAILABLE | source-review | 本地意图模型暂不可连接 | 恢复原 Ollama 服务后重试当前分类，不重新收题或发收到。 |
| AA-INT-002 | LOCAL_INTENT_RESPONSE_INCOMPLETE | source-review | 本地意图响应未完整结束 | 本次没有进入教学，恢复后只重试同条分类。 |
| AA-INT-003 | LOCAL_INTENT_CATEGORY_INVALID | source-review | 本地意图编号格式不符 | 按当前九类说明重试分类；不交脚本猜意图。 |
| AA-SEND-014 | DELIVERY_MENTION_BINDING_CHANGED | delivery | 首段学生绑定或姓名发生变化 | 核对原消息可信绑定，不能换名或换人发送。 |
| AA-SEND-015 | DELIVERY_MENTION_NAME_INVALID | delivery | 首段学生姓名不能原样发送 | 核对原来源姓名，不由模型编造昵称。 |
| AA-RCV-009 | WECOM_IN_USE_BY_OPERATOR | receive | 企业微信正在前台使用 | 切回其他软件后沿原任务继续，不抢焦点。 |
| AA-RCV-010 | WECOM_BECAME_FOREGROUND | receive | 操作期间企业微信变为前台 | 停下输入，核对原草稿；未提交不能当作已发送。 |
| AA-RCV-011 | WECOM_WINDOW_MINIMIZED | receive | 企业微信已最小化 | 保留原游标；后台轮询不主动显示或激活窗口。 |
| AA-RCV-012 | BACKGROUND_LAYOUT_REQUIRES_REBIND | receive | 窗口高度或所属显示器已改变 | 保留实际画面并重新校准布局，不强制拉回窗口。 |
| AA-RCV-013 | BACKGROUND_LAYOUT_ANCHOR_NOT_UNIQUE | receive | 后台面板位置未唯一核对 | 沿当前真实截图核对面板，不缩放旧坐标猜位置。 |
| AA-RCV-014 | BACKGROUND_LAYOUT_REFERENCE_CHANGED | receive | 原后台布局参考发生变化 | 核对原截图哈希，不能用新截图冒充旧绑定。 |
| AA-RCV-015 | BACKGROUND_LAYOUT_REGIONS_OUTSIDE_CAPTURE | receive | 后台区域超出实际截图 | 停止该操作，按实际窗口核对区域。 |
| AA-SEND-016 | BACKGROUND_MOUSE_MESSAGE_NOT_QUEUED | delivery | 后台点击未能投递 | 保留原阶段与提交边界；已开始提交时仍须回读。 |
| AA-SEND-017 | BACKGROUND_MOUSE_RELEASE_NOT_QUEUED | delivery | 后台点击释放未能投递 | 停止后续操作，按原提交日志核验，不直接重发。 |
| AA-SEND-018 | BACKGROUND_TEXT_MESSAGE_NOT_QUEUED | delivery | 后台文字投递中断 | 先读实际未提交草稿，只按原前缀恢复，不重新输入整段。 |
| AA-RCV-016 | BACKGROUND_BITMAP_AND_RECIPIENT_COORDINATES_DIFFER | receive | 截图与客户端坐标比例不符 | 核对当前窗口和缩放，不用旧坐标点击。 |
| AA-RCV-017 | WECOM_WINDOW_CHANGED | receive | 企业微信窗口或进程已变化 | 暂停该原生操作，沿原授权重新核验窗口；不改游标或发送记录。 |
| AA-RCV-018 | CALENDAR_CLIENT_PROCESS_CHANGED | receive | 日历证据属于旧客户端进程 | 用当前同账号客户端重新读取原生年月，不能填入主机年份。 |
| AA-RCV-019 | BACKGROUND_HISTORY_BUTTON_NOT_UNIQUE | receive | 未唯一找到原聊天记录入口 | 核对实际工具栏截图，不能点击顶部智能助理或猜坐标。 |
