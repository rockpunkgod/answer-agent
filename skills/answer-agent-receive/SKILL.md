---
name: answer-agent-receive
description: 采集或检查 Answer Agent 已绑定企业微信群的新题、追问、补图和更正，保留来源、原始时间及去重游标。
---

# Answer Agent 企业微信收题

在原工作区执行 `python -X utf8 -B -m tools.answer_agent_stage status --stage receive`。需要一次实际增量采集时执行 `python -X utf8 -B -m tools.answer_agent_stage collect --stage receive`；由原 Collector 配置、锁和游标处理，不另建机器人。

只沿当前企业微信账号和已绑定群读取。姓名、群、完整消息时间须来自客户端证据；截图时钟、缓存修改时间和最近学生不能补足身份或源时间。图片与文字原样留存；老师、自身消息、致谢不得当新题，题目更正需使旧稿停发。同一材料不同学生分别处理。

重启继续原游标；连续性不明保留具体错误，不清库或改历史为 LIVE。后台窗口交互仅在批准的第二显示器；不要操作用户正使用的企业微信。Windows 持续源接通程度以运行状态和真实消息为准。缺配置转 $answer-agent-operations，缺媒体转 $answer-agent-media。

原生长记录使用后台有界重叠翻页；跨次复用翻页位置须通过原冻结证据与精确锚点链校验，失败就重新定位原游标。老师消息只能作为翻页锚点，不能据此认定 ACK、交付或绩效。同一日历月跨日仍使用各消息自己的真实日期时间；跨月缺新的客户端日历证据时保留具体阻塞，不凭主机日期推定年份。

