# 收题小任务的分支

输入：上一交接 JSON 的 collector_task_id；没有新题时只读原 Collector 状态。输出：真实采集任务 ID、原消息时间与下一段交接索引。不要把历史导入、模拟记录或教师自发消息当新学生题。

| 实际返回 | 唯一下一步 |
| --- | --- |
| OBSERVED，new_messages=0 / IDLE | 保持原轮询，结束本轮上下文；不造题、不回退游标 |
| 新的真实任务 | 原 ACK 独立推进，media/source-review 读取同一采集 ID |
| DUPLICATE / 已有同源 ID | 复用原任务，继续其第一项未完成工作 |
| PARTIAL_SOURCE_FAILURE / TimeoutError | 查看对应组状态；原发送占用窗口时等下一次轮询，其他群继续，不同时手动切群 |
| NATIVE_SOURCE_WINDOW_CHANGED / REVIEWED_WINDOW_SIZE_CHANGED | 交 operations 的已绑定窗口恢复，不沿旧坐标输入；保留游标 |
| NATIVE_HISTORY_CURSOR_NOT_VISIBLE_NO_REWIND | 原 reader 从冻结截图头查找原游标日期，用客户端日历定位，再寻找完全相同的原位置。定位提示不等于连续性；原锚点未找到仍不收新消息、不重置游标 |
| ACCOUNT / HEADER / SOURCE_CHANGED 类错误 | 停该来源，读原证据；不按相似群名放行 |
| 后台切群后聊天记录面板收起 | 原 Win32 后台沿实际完整群名核验，再匹配原聊天记录工具栏图标打开面板；客户端自行改变宽度须重新读实际画面。不能点顶部智能助理、抢前台或按旧坐标猜 |
| 主聊天有新消息，历史面板仍停在旧消息 | 原 reader 在每次增量读取前核验账号与群，通过原图标后台关闭再打开历史查询，保存刷新前后证据；之后仍须找到原提交游标，不按主聊天时钟补时间、不要求学生重发 |
| NATIVE_TEXT_NOT_CLEAR，实际气泡是白底题图 | 查看同一冻结截图；原图片检测应识别浅色纸张的完整矩形，再走媒体环节。不可降低学生原话置信度，也不可把图片缩略图 OCR 当学生文字 |
| 实际外部联系人昵称为空 | 保存原消息、完整时间和原像素，标记身份待核对，不编造姓名、不排收到；同群后续有可信姓名的消息继续采集。不能让这一条未知身份消息堵住整个群 |
| 登录失效 / 验证码 | 请求用户完成所需登录，不制造可信来源 |

命令：`python -X utf8 -B -m tools.answer_agent_stage status --stage receive --task-id 实际采集ID`；需要一次增量读取时 `python -X utf8 -B -m tools.answer_agent_ollama run collect`。两个命令都不改来源、学生或原始时间。

原轮询可用 `source.first_group` 指定已绑定群的首次读取顺序，随后继续普通轮询；不能新增授权或修改各群游标。原生翻页每次六个滚轮刻度，仍逐页保存重叠截图并核验锚点，不能以翻页速度替代连续性证据。
