---
name: answer-agent-media
description: 从企业微信本地图片缓存核对和归档题图，处理多图、补图、清晰度与原图哈希；避免另存为和剪贴板操作。
---

# Answer Agent 本地题图

执行 `python -X utf8 -B -m tools.answer_agent_stage status --stage media --task-id 原采集任务ID`。复用 helpdesk.wecom_image_cache.WeComImageCache 的 refresh、match、archive 及原采集媒体记录；已有工作流负责补入附件，不能手造学生消息或替换原时间。

优先只读已落盘缓存，以真实群、发送者和消息气泡证据关联，不按文件日期挑图。缩略图、完整尺寸缓存、客户端导出和已验证发送者原始编码分别标明。不同编码不能任挑一个冒充唯一原图；歧义保留所有证据，仍有内容冲突则等待核验。

一题多图与文字补充保留各自原消息 ID、哈希和真实时间，由原题面归属流程确认同篇；不能仅凭相隔很近合并。补图或更正到达后核验版本再放行待发稿。模型上传前、恢复后均检查文件哈希。不使用复制图片、全局剪贴板或另存为来承诺无干扰；窗口变化和用户正用客户端时停止对应动作。

