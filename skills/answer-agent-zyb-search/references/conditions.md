# 作业帮检索小任务的分支

输入：同一 run 的原图哈希；输出：原服务 JSON、完整候选与原图关联索引。候选答案不能作为教学稿。

| 返回 | 下一步 |
| --- | --- |
| FINISHED，输入哈希一致 | 复用原 JSON，交 question-match |
| 服务 /healthz 不可用 | operations 启动原 8080 服务，再查原请求状态；不重复上传未知请求 |
| NO_MATCH / 空候选 | 如实交学生原图继续网页核验，不编造 Top2 |
| SKIPPED_NO_CONSENT / 图片未授权 | 不上传作业帮；原图可按已授权原路径答疑，确需新上传授权才问用户 |
| 请求超时，结果不明 | 读原请求/原保存结果，不自动换 ID 再传 |
| JSON 结构变化 / mainPageInfo 不全 | 保留真实 JSON 和具体缺字段；不能宣称已经获得完整阅读材料/选项 |
| 原图哈希不符 | 回 media 查原图，不更改授权白名单 |

状态：`python -X utf8 -B -m tools.answer_agent_stage status --stage zyb-search --task-id 实际runID`。题号、选项换序交下一核验阶段处理。
