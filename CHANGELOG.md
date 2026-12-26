# 更新日志

## v1.0.0

首个版本。

- `on_llm_request` 请求前裁剪历史上下文，不修改 AstrBot 原始聊天记录
- 清理旧历史里的 `system_reminder`、`affection_context`、`impression_context`、`meme_context` 等注入块及通用 `*_context` 标签
- 历史图片/音频/视频替换为占位文本
- 截断旧 tool 输出与旧 tool_calls 长参数（保持 JSON 合法）
- 按 user 消息分轮，保留最近 `keep_recent_turns` 轮，并在超过 `max_context_tokens` 时继续丢弃最早的轮次
- 被丢弃轮次生成简短摘要，按内容 sha1 去重，注入系统提示 `<context_manager_summary>`，不重复追加
- 每条 user/assistant 摘要行格式 `用户：… / 助手：…`，摘要长度可配置
- 会话摘要和上次统计持久化到 `state.json`，原子写入
- 命令：`/上下文管理`（状态）、`/上下文重置`（默认仅管理员）、`/上下文帮助`，命令可省略 `/` 且中英文别名齐全
- 不调用任何额外模型，纯规则实现
