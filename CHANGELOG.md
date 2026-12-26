# 更新日志

## v1.2.0

缓存友好重构，修复 v1.1.0 市场审核指出的改写历史/系统提示导致前缀缓存失效的问题。

- 请求钩子改为严格只读：不再赋值或改写 `req.contexts`，不截断旧消息/工具结果/工具参数，不丢弃旧轮次，也不向 `req.system_prompt` 注入或替换内容。
- 长期上下文摘要改为临时尾部内容：只读取窗口外旧轮次做增量摘要（sha1 去重、按字数保留最新行），仅在当前请求尚未包含 `<context_manager_summary>` 时，通过 `TextPart.mark_as_temp()` 追加到 `req.extra_user_content_parts` 尾部；旧版本回退为带 `_no_save` 的文本 part。
- 日记读取同样只追加临时尾部 part：若请求里已有 `<memory_diary>` 块（如记忆日记插件已注入），跳过不重复，不删除现有内容；匹配失败仍 fail-closed。
- 短期上下文裁剪改用 AstrBot 原生上下文压缩：新增管理员命令 `/上下文管理 应用`，把当前配置 `agent.config.compression.max_turns` 设为 `keep_recent_turns`、`trim_turns` 设为 1 并保存；状态和帮助显示原生限制是否已启用。
- 对齐原生轮数窗口：AstrBot 的 `max_turns` 把当前轮计入上限，`trim_turns=1` 时实际保留当前轮加此前 `max_turns-1` 轮；插件因此只保留此前 `max(0, keep_recent_turns-1)` 轮，更早的轮次才生成长期摘要，避免最旧一轮被原生裁掉却漏进摘要。
- 配置精简为 11 项：`enabled`、`keep_recent_turns`、`summary_enabled`、`summary_max_chars`、`diary_enabled`、`diary_user_id`、`diary_max_entries`、`diary_max_chars`、`diary_path`、`log_compactions`、`reset_admin_only`；移除旧的 token 截断、旧文本截断、注入块清理等改写历史的配置项。
- `context_kit/engine.py` 重写为只读的 `analyze_contexts`，统计字段新增 `short_term_turns`、`older_turns`、`newly_summarized_turns`、`summary_changed`、`summary_injected`、`diary_existing`、`diary_error` 等。
- 新增/重写 `selfcheck.py`、`smoke_test.py`，覆盖只读钩子、尾部临时追加、已有标签去重、日记归属、原生配置应用、权限控制和关闭开关。
- 同步更新 README、配置说明、元数据版本号（1.2.0）。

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
