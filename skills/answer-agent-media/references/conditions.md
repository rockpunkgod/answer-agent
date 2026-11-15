# 原图小任务的分支

输入：实际采集 ID。输出：原程序归档的原图路径、哈希、多图/补图关联索引；题面识别仍交 source-review，不让本地模型读图猜题。

| 实际状态 | 下一步 |
| --- | --- |
| CACHED_ORIGINAL / CLIENT_EXPORTED_IMAGE / READY | 原工具复核哈希后交题面阶段，已归档的图不再保存一遍 |
| WAITING_LOCAL_CACHE / WAITING_MEDIA | 等原后台视觉比对与缓存落盘；保持独立 ACK，不点击另存为 |
| 多张同源图 | 由原媒体包保持顺序，交全部原图；不只拿首图 |
| 补图 / 更正 | 原工具更新受影响版本；其余有效阶段复用 |
| 多候选无法唯一关联 / 只有缩略图 / 模糊 | 保留具体缺口，交网页 DeepSeek 的原核验分支；不能把相似图当原图 |
| 哈希变动 / 原文件缺失 | 停使用该图，重查原缓存证据；不改哈希或用截图顶替原图 |

读取：`python -X utf8 -B -m tools.answer_agent_stage status --stage media --task-id 实际采集ID`。缓存读取不使用全局剪贴板、不抢主机焦点。
