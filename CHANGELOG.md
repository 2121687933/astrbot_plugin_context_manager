# 更新日志

## v1.1.0

调整为「短期上下文 + 长期上下文摘要 + 日记文件」三层模式。

- 新增记忆日记读取模块 `context_kit/diary.py`：按当前发言人匹配 `astrbot_plugin_memory_diary` 的日记归属，读取最新 zip/目录/md，清理 `【显式交代】`、`【…背景备注】` 等运行资料和残留在日记里的系统注入块，保留 `<self>`/`<explicit>` 内文，按篇数和字数上限截断；匹配失败 fail-closed，不会串用别人的日记。
- `main.py` 钩子优先级改为 `-100`，在记忆日记插件默认注入（优先级 0）之后执行；读到清理后的日记时，替换系统提示和临时 user 内容块里原有的 `<memory_diary>`，避免重复注入；读不到或关闭时不改动原注入。
- 新增配置：`diary_enabled`、`diary_user_id`、`diary_max_entries`、`diary_max_chars`、`diary_path`。
- 摘要文案与状态/帮助/日志改为三层展示：短期上下文、长期摘要、日记注入字数与篇数。
- `state.json` 统计新增 `diary_injected`、`diary_chars`、`diary_entries`、`diary_source` 字段。
- 历史注入块清理范围增加 `memory_diary`。
- 更新配置说明、README、测试用例。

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
