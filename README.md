# Answer Autopilot

企业微信英语答疑桌面程序：盯住开启的群，把学生发来的文字和题目照片合成一道题，用 DeepSeek 按 ANSWER 课程 Skill 写讲解，再发回原群。

## 使用

- 安装位置：`%LOCALAPPDATA%\Programs\AnswerAutopilot\AnswerAutopilot.exe`。双击即启动后台并打开窗口；关掉窗口后台照常运行。
- 所有配置都在窗口里完成：
  - **设置**：DeepSeek Key（可测试连接）、收到提示语、回复开头、轮询与合并等待时间、值守时段、模型、老师名字关键词、企业微信文件目录、课程 Skill 目录、开机自动运行、桌面快捷方式。保存后立即生效，不用重启。
  - **群管理**：添加、移除群，开关单个群，重新读取。群名称要与企业微信里的标题一致，表情符号也要写上。
  - **题目**：查看每道题的原文、原图、识别出的文字和回答；可以改回答后发送、重新生成、重试、跳过，或标记为已回复。
  - **运行日志**：活动记录和程序日志。
- 数据目录：`%LOCALAPPDATA%\AnswerAutopilot`（`config.json`、`autopilot.db`、`deepseek.key`、日志）。

## 工作方式

1. 后台服务（`AnswerAutopilot.exe service`）提供界面和接口，并看护工作进程：工作进程退出，或超过 10 分钟没有心跳，就自动重启。
2. 工作进程（`AnswerAutopilot.exe run`）每轮依次打开开启的群。它只用后台截图、OCR 和发往窗口的消息操作企业微信，不抢前台，不用剪贴板。
3. 新消息按发送者归并。学生停止发消息 `合并等待` 秒后，文字和图片合成一道题。图片按缩略图到企业微信缓存里找原图，再自动判断照片方向后做 OCR。
4. DeepSeek 先判断这是不是需要讲解的问题、属于什么题型，然后按对应课程 Skill 作答。是问题就先回“收到”，再发送讲解。
5. 发送前核对当前群标题。中断后，先在聊天记录里找是否已经发过，避免重复发送。每一步的状态都存在 SQLite 里，失败会退避重试；一个群或一道题出错，不影响其他群和其他题。
6. 首次读取一个群时，最后一条老师或本账号回复之后的学生消息会当作待答题，更早的消息只做记录。

## 开发

接手维护（人或 Agent）先读 [AGENTS.md](AGENTS.md)：里面有用户定下的规矩、模块分工、状态机、修改与发布流程、环境里的坑和排查手册。

```powershell
python -m helpdesk.autopilot            # 从源码启动（后台 + 窗口）
python -m helpdesk.autopilot status     # 状态
python -m helpdesk.autopilot peek       # 只读识别企业微信当前画面
python tools/build_autopilot.py         # 打包并安装到 %LOCALAPPDATA%\Programs\AnswerAutopilot
```

依赖见 `requirements.txt`。打包时会把 `skill_root` 中用到的课程 Skill 文件复制进程序，作为找不到原目录时的后备。
