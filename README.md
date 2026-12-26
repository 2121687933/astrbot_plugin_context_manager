# 上下文管理

解决机器人聊久了以后上下文越来越大、每次请求都要把全部历史塞给模型、token 消耗越来越快的问题。

从 v1.1.0 起，插件把“每次发给模型的上下文”整理成三层，而不是把 AstrBot 里的全部历史原样读取：

1. **短期上下文**：只保留最近几轮对话，并清理历史里的重复注入块、旧图片/音频和过长的工具输出。
2. **长期上下文摘要**：被裁剪掉的旧轮次压成简短摘要，跨请求保留，下次继续带上。
3. **日记文件**：如果装了记忆日记插件（`astrbot_plugin_memory_diary`），读取属于当前发言人的最近日记，清理日记里夹带的系统块后按字数上限注入。

它不会修改 AstrBot 数据库里的原始聊天记录，只在每次请求模型前整理「准备发给模型的内容」。因此随时可以调参数、关插件，原始记录都还在，长期摘要也能通过命令重置。

## 三层上下文怎么工作

每次请求模型前，在 `on_llm_request` 钩子（优先级 -100，晚于记忆日记插件的默认优先级 0）里：

1. **短期上下文清理**
   - 去掉历史里的重复注入块：例如旧 user 消息里累积的 `system_reminder`、`<affection_context>`、`<impression_context>`、`<meme_context>`、`<memory_diary>`、`<long_term_memory>`、`<context_memory>` 等，以及一般性的 `*_context` 标签。
   - 省略旧图片/音频/视频：把历史消息里的多媒体 part 换成 `[历史图片已省略]` 这类占位文字。
   - 压缩旧工具输出和旧参数：较早轮次的 `tool` 结果只保留头尾（默认 400 字）；旧 assistant 的 `tool_calls` 长参数会尽量安全地缩短并保持 JSON 合法（默认 300 字）；旧长消息头尾截断（默认 1200 字）。
   - 按轮保留：按 `role == "user"` 分轮，只保留最近 `keep_recent_turns` 轮（默认 4）；更早的轮次进入长期摘要。
   - 按 token 上限继续裁剪：估算剩余短期上下文 token，超过 `max_context_tokens`（默认 6000）时从最早的轮次继续丢，至少保留最近一轮。
2. **长期上下文摘要**
   - 把被丢弃的旧轮次压成「用户：… / 助手：…」的简短摘要，追加到系统提示的 `<context_manager_summary>` 块里。
   - 摘要不调用模型；每个旧轮次按内容 sha1 去重，同一批旧对话不会每次重复追加。
   - 摘要保存在插件数据目录里，跨请求保留；超出字数上限时删去最旧的摘要行。
3. **日记文件**
   - 自动在同一级 `plugin_data` 下查找 `astrbot_plugin_memory_diary` 的数据目录。
   - 通过 `auto_diary_users.json` 和 `diary_registry.json` 按当前发言人的 QQ 号/会话 UMO 匹配日记归属，只读取本人的最新日记压缩包。
   - 清理日记里的 `【显式交代】`、`【…背景备注】` 等运行资料以及残留的系统注入块，保留真正的日记正文和 `<self>`/`<explicit>` 内文，再按 `diary_max_chars` 截断。
   - 在优先级 -100 时，会把记忆日记插件默认注入的原始 `<memory_diary>` 块替换成清理、截断后的版本，避免同一份日记被重复读取。
   - **读不到、路径错误或匹配不到当前发言人时不注入**，也不会串用别人的日记；此时保留原有日记注入行为不变。

最新一轮不做工具输出/长文本截断，以保持当前对话质量；短期上下文里保留的较早轮次仍会截断旧工具输出和长文本；所有历史消息里的重复注入块和旧媒体都会被清理。

## 安装

1. 把 `astrbot_plugin_context_manager` 整个目录放进 AstrBot 的 `data/plugins/`
2. 面板里重载插件（或重启 AstrBot）
3. 确保插件在启用列表里（AstrBot 的 `cmd_config.json` 里的 `plugin_set` 白名单）
4. 无需额外安装依赖

插件数据保存在插件数据目录的 `astrbot_plugin_context_manager/state.json`（即 AstrBot 的 `data/plugin_data/astrbot_plugin_context_manager/state.json`），记录每个会话的长期摘要、摘要去重签名和上次统计。不会回退写入插件目录或当前工作目录。

## 命令

中英文都能用，开头的 `/` 可以省略。

| 命令 | 别名 | 说明 |
| --- | --- | --- |
| `/上下文管理` | `/上下文状态`、`/上下文统计`、`/contextmgr`、`/ctxmgr`、`/ctxstatus` | 看当前会话上一次请求的短期上下文统计、长期摘要预览、日记注入情况和当前设置 |
| `/上下文重置` | `/重置上下文摘要`、`/contextreset`、`/ctxreset` | 清空当前会话的长期摘要、统计（默认仅管理员） |
| `/上下文帮助` | `/上下文说明`、`/contexthelp`、`/ctxhelp` | 显示说明 |

注意：本插件没有注册 `/上下文` 这个命令，避免和 long_memory 等插件的命令冲突。

## 配置

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `enabled` | true | 总开关 |
| `max_context_tokens` | 6000 | 短期上下文估算 token 上限；0 表示不按 token 丢弃 |
| `keep_recent_turns` | 4 | 短期上下文保留最近几轮，最少 1 |
| `max_tool_result_chars` | 400 | 旧 tool 输出最多保留字数（最新一轮不截断） |
| `max_old_message_chars` | 1200 | 旧 user/assistant 长消息最多保留字数（最新一轮不截断） |
| `max_tool_arg_chars` | 300 | 旧 tool_calls 参数最多保留字数；0 关闭 |
| `strip_injected` | true | 清理历史里的 `system_reminder`、`*_context` 等注入块 |
| `strip_media` | true | 省略历史里的旧图片/音频/视频 |
| `summary_enabled` | true | 启用长期上下文摘要 |
| `summary_max_chars` | 500 | 长期摘要最大字数，超出删去最旧的行 |
| `diary_enabled` | true | 读取并注入记忆日记文件 |
| `diary_user_id` | 空 | 固定日记用户 ID；留空按当前发言人自动匹配 |
| `diary_max_entries` | 1 | 读取最近几篇日记，1-20 |
| `diary_max_chars` | 1500 | 注入日记总字数上限，100-20000 |
| `diary_path` | 空 | 自定义日记 zip/md/目录路径（相对路径基于 `plugin_data`） |
| `extra_strip_tags` | 空 | 额外要清理的标签名，用逗号分隔 |
| `log_compactions` | true | 发生裁剪/清理或日记注入变化时输出 `[上下文管理]` 日志 |
| `reset_admin_only` | true | 重置命令仅管理员可用 |

## 排错

**token 还是很高**：先发 `/上下文管理` 看上次请求的短期上下文估算、长期摘要和日记注入情况。如果最近一轮本身就很大，可以把 `keep_recent_turns` 调小、把 `max_context_tokens` 调低；如果是工具输出特别长，降低 `max_tool_result_chars`；如果日记太长，降低 `diary_max_chars`。

**摘要没生成**：检查 `summary_enabled` 是否为 true，以及是否真的发生了丢轮（`keep_recent_turns` 超过历史轮数且 token 未超限时不会丢轮，自然没有摘要）。

**日记没注入**：确认 `diary_enabled` 为 true、记忆日记插件的数据目录里存在当前发言人的 `auto_diary_users.json` / `diary_registry.json` 记录和对应压缩包；也可以临时在 `diary_path` 指到一份 zip/md 测试。群聊里默认按发言人各自归属匹配，不会把主人的日记注入给其他人；单人使用的机器人可以填 `diary_user_id` 固定读取某人日记。

**命令没反应**：多半是 `plugin_set` 白名单没加 `astrbot_plugin_context_manager`，或者 AstrBot 版本过旧。

## 目录

```
astrbot_plugin_context_manager/
├── main.py                    插件入口：请求钩子、命令、配置读取、日记注入
├── context_kit/
│   ├── engine.py              纯函数上下文清理/裁剪/摘要引擎
│   ├── diary.py               记忆日记读取、归属匹配与清理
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
