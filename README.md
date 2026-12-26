# 上下文管理

解决机器人聊久了以后上下文越来越大、token 消耗越来越快的问题。

它不会修改 AstrBot 数据库里的原始聊天记录，只在每次请求模型前，把「准备发给模型的历史上下文」清理和裁剪一遍。因此你随时可以调参数、关插件，原始记录都还在。

## 它做了什么

每次请求模型前，在 `on_llm_request` 钩子里：

1. **去掉历史里的重复注入块**：例如旧 user 消息里累积的 `system_reminder`、`<affection_context>`、`<impression_context>`、`<meme_context>`、`<long_term_memory>`、`<context_memory>` 等，以及一般性的 `*_context` 标签。
2. **省略旧图片/音频**：把历史消息里的图片、音频、视频 part 换成 `[历史图片已省略]` 这类占位文字，不再每轮重复发送媒体。
3. **压缩旧工具输出和旧参数**：较早轮次的 `tool` 结果只保留头尾（默认 400 字）；旧 assistant 的 `tool_calls` 长参数会尽量安全地缩短并保持 JSON 合法（默认 300 字）；旧长消息头尾截断（默认 1200 字）。
4. **按轮保留最近对话**：按 `role == "user"` 分轮，只保留最近 `keep_recent_turns` 轮（默认 4）。最早的轮次会被丢弃。
5. **按 token 上限继续裁剪**：估算剩余上下文 token，超过 `max_context_tokens`（默认 6000）时从最早的轮次继续丢，至少保留最近一轮。
6. **生成摘要**：把被丢弃的旧轮次压成「用户：… / 助手：…」的简短摘要，追加到系统提示的 `<context_manager_summary>` 块里。摘要不调用模型；每一轮的内容按 sha1 去重，所以同一批旧对话不会每次重复追加。摘要保存在插件数据目录里，跨请求保留。

最新一轮不做工具输出/长文本截断，以保持当前对话质量；保留的较早轮次仍会截断旧工具输出和长文本；所有历史消息的重复注入块和旧媒体都会被清理。

## 安装

1. 把 `astrbot_plugin_context_manager` 整个目录放进 AstrBot 的 `data/plugins/`
2. 面板里重载插件（或重启 AstrBot）
3. 确保插件在启用列表里（AstrBot 的 `cmd_config.json` 里的 `plugin_set` 白名单）
4. 无需额外安装依赖

插件数据保存在插件数据目录的 `astrbot_plugin_context_manager/state.json`（即 AstrBot 的 `data/plugin_data/astrbot_plugin_context_manager/state.json`），记录每个会话的摘要、摘要去重签名和上次统计。不会回退写入插件目录或当前工作目录。

## 命令

中英文都能用，开头的 `/` 可以省略。

| 命令 | 别名 | 说明 |
| --- | --- | --- |
| `/上下文管理` | `/上下文状态`、`/上下文统计`、`/contextmgr`、`/ctxmgr`、`/ctxstatus` | 看当前会话上一次裁剪统计、摘要预览和当前设置 |
| `/上下文重置` | `/重置上下文摘要`、`/contextreset`、`/ctxreset` | 清空当前会话的摘要和统计（默认仅管理员） |
| `/上下文帮助` | `/上下文说明`、`/contexthelp`、`/ctxhelp` | 显示说明 |

注意：本插件没有注册 `/上下文` 这个命令，避免和 long_memory 等插件的命令冲突。

## 配置

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `enabled` | true | 总开关 |
| `max_context_tokens` | 6000 | 发给模型的历史上下文估算 token 上限；0 表示不按 token 丢弃 |
| `keep_recent_turns` | 4 | 保留最近几轮，最少 1 |
| `max_tool_result_chars` | 400 | 旧 tool 输出最多保留字数（最近几轮不截断） |
| `max_old_message_chars` | 1200 | 旧 user/assistant 长消息最多保留字数（最近几轮不截断） |
| `max_tool_arg_chars` | 300 | 旧 tool_calls 参数最多保留字数；0 关闭 |
| `strip_injected` | true | 清理历史里的 `system_reminder` 和 `*_context` 注入块 |
| `strip_media` | true | 省略历史里的旧图片/音频/视频 |
| `summary_enabled` | true | 启用被丢弃对话的摘要 |
| `summary_max_chars` | 500 | 摘要最大字数，超出删去最旧的行 |
| `extra_strip_tags` | 空 | 额外要清理的标签名，用逗号分隔 |
| `log_compactions` | true | 发生裁剪/清理时输出 `[上下文管理]` 日志 |
| `reset_admin_only` | true | 重置命令仅管理员可用 |

## 排错

**token 还是很高**：先发 `/上下文状态` 看上次请求的估算和建议。如果最近一轮本身就很大，可以把 `keep_recent_turns` 调小、把 `max_context_tokens` 调低；如果是工具输出特别长，降低 `max_tool_result_chars`。

**摘要没生成**：检查 `summary_enabled` 是否为 true，以及是否真的发生了丢轮（`keep_recent_turns` 超过历史轮数且 token 未超限时不会丢轮，自然没有摘要）。

**摘要会丢旧内容吗**：摘要只保留每个旧轮次的用户与助手短文本，默认最多 500 字，旧的摘要行会被删掉。原始记录仍在 AstrBot 数据库里。

**命令没反应**：多半是 `plugin_set` 白名单没加 `astrbot_plugin_context_manager`，或者 AstrBot 版本过旧。

## 目录

```
astrbot_plugin_context_manager/
├── main.py                    插件入口：请求钩子、命令、配置读取
├── context_kit/
│   ├── engine.py              纯函数上下文清理/裁剪/摘要引擎
│   └── store.py               会话摘要与统计 JSON 存储
├── _conf_schema.json          配置项
├── metadata.yaml              插件元信息
├── selfcheck.py               离线自检（不依赖 AstrBot）
└── smoke_test.py              冒烟测试（造 AstrBot 桩）
```

## 测试

```bash
python selfcheck.py
python smoke_test.py
```
