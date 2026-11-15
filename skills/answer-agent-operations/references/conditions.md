# 运行与更新小任务的分支

输入：当前状态、原本机三份配置和已授权范围；输出：原组件状态/恢复回执。不建立第二机器人，不装 Linux 或额外数据库。

| 实际情况 | 动作 |
| --- | --- |
| 工作台未运行 | `./Start-AnswerAgent.ps1 -Silent`，读取实际启动结果 |
| 仅检查/维修，不恢复答疑发送 | `./Start-AnswerAgent.ps1 -Silent -KeepPaused`；原工作台先停在暂停状态，不自行调用 start-configured |
| 已配置，需要本地模型接手持续运行 | `python -X utf8 -B -m tools.answer_agent_ollama run start-configured` |
| 仅原开关被轻量暂停 | `python -X utf8 -B -m tools.answer_agent_ollama run resume`，只恢复原保存开关 |
| WORKBENCH_CONFIG_RESTART_REQUIRED / 刚更新代码 | `python -X utf8 -B -m tools.answer_agent_ollama run restart-configured`；成功 RESTARTED 后 `python -X utf8 -B -m tools.answer_agent_ollama run start-configured` |
| RESTART_WAITS_FOR_ORIGINAL_WORKERS / RESTART_SEND_IN_PROGRESS / RESTART_NATIVE_CALL_PENDING | 保留请求和全部记录，等原调用结束后读状态；不强杀 |
| 本地模型/8080不可用 | 原启动入口恢复必要组件；共享 Ollama 不杀、不换模型或目录 |
| GROUP/ACCOUNT/WINDOW 绑定变化 | 原 connect-groups 只处理授权文件里的三群；缺真实绑定证据就停止，不照旧坐标发 |
| 企业微信重启、旧 HWND/PID 失效 | `python -X utf8 -B -m tools.answer_agent_ollama run connect-groups`；沿原授权核对同一账号、完整群名和当前客户端日历后刷新窗口绑定，旧来源/游标/身份哈希不变。布局不符先保留具体错误，不能拉前台强行输入 |
| 已绑定企业微信被最小化 | 显式 start-configured 可一次恢复同一 HWND/PID 到原批准第二屏并置于其他窗口后面，使用非激活方式；不注入全局键鼠。普通采集不反复恢复窗口，无法保持后台时仍停该操作 |
| 当前只要求正式三群 | 使用原本机正式范围，测试任务与已发记录保留，不把旧测试稿发进正式群 |
| 用户已明确恢复“测试”群验收 | 将既有可信测试绑定加入同一 Collector 的群轮询；保留三群和旧测试任务。测试来源继续标记测试，不计正式绩效；未确认旧草稿不能清空覆盖 |
| 网络/网页暂不可用 | 原持久请求恢复；未知外部动作先读，不能重复上传/发送 |

restart-configured 会先等待原 LIGHT/空闲状态，检查原生调用与 SENDING，再由原受限重启入口只更新项目工作台；不终止企业微信、浏览器或共享模型，不重建业务库。命令响应丢失先 status，不立即重复 restart。

start-configured 是用户明确要求开始/继续完整闭环的入口，会核验当前客户端并解除原全局暂停；只观察、保存或用户仍要求暂停时不调用。普通启动入口现在会自动调用它，内部更新入口用 KeepPaused 保留暂停。
