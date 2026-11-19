# 已读位置实现与审查

本文对应[原设计](read-cursor.md)。源码默认使用 `shadow`：同一批画面上比较两种定位结果，原读取器决定哪些消息入库。发送回执始终由发送器独立确认。此改动尚未安装，也没有改变任何群的开关。

## 对照原设计

| 原设计 | 实现位置 | 可审查的行为 |
|---|---|---|
| §2 E1、E7、§4.4 视口 | `cursor.Viewport`、`vision.parse_chat`、`reader.visit` | 对当前群采帧，按实时聊天区向下滚动，比较连续两帧的聊天区摘要。OCR 在过滤浮钮前取出“回到最新位置／N 条新消息”信号。稳定、没有浮钮、最后一个气泡底端距输入区 10–60 像素时确认到底。新模式最多尝试 3 轮，每轮最多 25 次向下滚动。缺少足够证据时保留原读位，交给该群已有退避。 |
| §3.7、§4.4 共用窗口 | `Viewport.page_up/restore`、`ReaderMixin._older_pages`、`fill_context`、`fetch_originals`、`DeliveryMixin._recover_delivery`、`RecordMixin.open_records` | 翻页前复读标题和原画面，翻页后等客户端加载并核对标题。结束后重新定位底部。入库前再次检查目标群及最新画面摘要。发现切群时不向新群滚轮；同群画面中途变化则本次重读。转发详情保留自己的独立滚动条与拼页算法，关闭详情回主聊天窗时走同一套回底逻辑。 |
| §3.2、§3.6、§4.1 断点与版本 | `cursor.Observation`、`CursorState.captured/from_legacy`、`reader._read_view/visit` | 同一个 `read_boundary:{群}` 保留旧签名、最后消息 ID 和旧格式尾部，附加 `cursor_state`。它包含最多 32 个观察、时间标签、解析器版本及可确定的末条发送记录 ID。数据库已先提交消息时优先用库内尾部。旧转发卡片继续经 `records.collapse_cards` 归一；旧图像解析版本先借现有映射迁移，再交新定位器。半截气泡不进入匹配。 |
| §3.3、§6.2 确认发送 | `delivery.send_due`、`cursor.SendLedger` | 只有正常提交后读到新增气泡，或重启后原回执恢复成功，才在同一 SQLite 事务写入 ACK／段号、原文台账并清除 pending。记录群、工单、种类、从 0 起的段序、确认时间和原文；每群保留 300 条，定位取最近 60 条。准备发送、结果未知、手动确认均不会制造客户端回执。 |
| §4.2 台账、序列 | `Locator.match_ledger/match_sequence` | 台账文字按归一化长度覆盖率至少 0.92、相似度至少 0.90 匹配。短 ACK 要求台账原文带学生前缀且归一化文字完全相同。已保存的末条气泡、台账条目及当前可见气泡要能对应；重复候选无独立定位力。序列独立评分，考虑邻接长度、长文字、发送者、时间与页深。 |
| §4.2 时间、否决 | `clock_time`、`annotate_clocks`、`Locator.match_clock/veto/locate` | 按采集时刻解析绝对分钟，包括跨午夜、相对日期和明确日期。排除日期倒退超过两天的候选和超过 15 屏的纯序列匹配。不同位置前两名分差不足 0.10 时放弃这次选点。时间粗边界须有上下时间标签夹住边界，且仍在重同步时限内；同分钟存在歧义时退回找其他证据。 |
| §4.3 读取、降级 | `reader._read_view/_first_read_boundary/ingest` | 新模式从最新画面开始，每往上翻一屏重新评分。高置信台账或序列确定后只接收其后的消息，时间粗边界单独记事件。过期或最多 15 屏仍无可靠点（包括全屏截断）时，回到本次的最新画面，复用已有首次读取与历史去重规则。确定前不推进游标。原算法沿用 15／30／配置上限的重试。 |
| §5、§6.1、§6.4 记录与回放 | `cursor.CaseRecorder`、`reader._read_view`、`tools/cursor_replay.py` | 记录定位失败、日期错配、降级及并跑分歧；跨群时只可保存最后一次已核对群的聊天区域。PNG 和 JSON 在本机数据目录的 `cursor-cases` 下。记录时清理过期案例，默认 14 天；该目录已加入 Git 忽略。记录采集时刻、页序和重叠、旧决定、新证据及首次读取降级位置。失败案例没有预填正确答案。 |

## 模式、切换和回退

设置页的“已读位置”使用现有 `/api/settings`、`config.coerce/save` 和工作进程热加载。三个模式共用原群配置、队列、工单和发送事务。

- `legacy` 用原边界算法。主窗仍校验标题并恢复视口，保留发送台账和失败案例。
- `shadow` 是默认值。仍按旧算法入库；同一组实际看过的页面中，新旧决定首次不一致时记工作台事件并留案例，不为影子定位另滚一次屏。稳定以外的两项到底信号仅作比较证据。
- `active` 使用三项到底证据和新定位结果。审核通过后可在设置页选择；需要回退时选 `shadow` 或 `legacy`。下一个任务热加载，同一读位继续使用。这些操作均不要求清库、重建游标或重发旧段。

相较原设计，台账锚点还有一个时间顺序要求：上次读取停止后才确认发送的段落，可能排在尚未读取的学生消息之后；不能拿它直接跨过这些消息。只有能对应上次已处理末条气泡的发送才参与台账定位。读游标从不凭台账给待回读的发件标记成功。

## 回放与验收

在本机保存案例后，从截图独立确定第一条未读消息；不要从原定位器复制预期结果。在 `case.json` 的 `expected` 填 `{"first_unread_index":7,"first_unread_fingerprint":"..."}`（`view` 下标从 0 起），或填写 `{"no_new":true}`、`{"refuse":true}`。旧的末条已读指纹标注只有唯一命中时才可计分。命令在仓库根目录执行：

```powershell
python -X utf8 -B tools/cursor_replay.py
python -X utf8 -B -m doctest docs/read-cursor-implementation.md
node --check helpdesk/autopilot/ui/app.js
git diff --check
```

第一条命令只在本机回放案例，可在末尾指定一个或多个案例目录。它按记录的采集时间和页序评分，将结果分为正确、正确拒绝、错误推进、漏读和拒绝；列出应定位／应拒绝的样本数。未标注、标注歧义、证据缺失及需要更多页的案例单列，不计入可评分分母。首次读取降级有独立的实际降级边界，不能按“没有高置信锚点”直接算作正确拒绝。

第二条命令检查下面的纯数据例子。两个相同的“收到”夹着一条未读消息时，台账不能任取后一个。未确认到底时，连一个完全匹配的气泡也不应产生未读后缀。

    >>> from datetime import datetime, timezone
    >>> from helpdesk.autopilot.cursor import CursorState, Locator, Observation
    >>> now = datetime(2026, 11, 19, tzinfo=timezone.utc)
    >>> ack = Observation('right', 'text', fingerprint='example收到', text='＠example 收到')
    >>> unread = Observation('left', 'text', fingerprint='question', text='question')
    >>> state = CursorState(observations=[ack], saved_at=now.isoformat())
    >>> ledger = [dict(id=1, kind='ack', text=ack.text, at=now.isoformat())]
    >>> Locator().locate([ack, unread], state, ledger, now=now).boundary
    0
    >>> Locator().locate([ack, unread, ack], state, ledger, now=now).boundary is None
    True
    >>> Locator().locate([ack], state, ledger, bottom_confirmed=False, now=now).new([ack])
    []

**本轮合成检查。** 使用非学生内容、临时 SQLite 和受控窗口输入，检查了三个模式、重复 ACK、长段 OCR 漂移、日期倒退、同分钟歧义、深翻弱证据、15 屏降级、误切群、浮钮及上下边距、部分提交后重启和数据库先于画面快照前进。另走原发送事务，确认提交待回读时不写台账，重启后补得回执才记 ACK，后续正文只确认一次。没有启动企业微信收发或模型请求。

**仍待现场验收（原 §6.5–6、§7）。** 本机检查时真实案例为 0，可评分分母为 0。尚需采集并独立标注 E1–E7、对照并跑分歧；在「测试」群验证长回答分段、刷屏、跨 3 小时间隔、转发卡片和切群。随后观察连续三个值守夜的旧消息误收、超过 15 屏回查，以及发送是否因定位停留超过 5 分钟。三个到底信号在不同布局、稀疏会话的覆盖也需现场确认；当前新模式缺少这些信号时会自动退避。源码通过本地检查不代表达到切换门槛。
