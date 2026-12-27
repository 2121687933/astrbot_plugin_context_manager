# 上下文管理

解决机器人聊久了以后上下文越来越大、每次请求都把全部历史塞给模型、token 消耗越来越快的问题。

从 v1.2.0 起，插件采用**缓存友好**的三层模式，不再改写已有历史消息，也不修改系统提示；v1.3.0 新增 `/上下文用量` 指令，可随时查看本对话上下文空间占用：

1. **短期上下文**：由 AstrBot 原生上下文压缩按轮数裁剪（管理员发 `/上下文管理 应用` 可一键把原生配置设为最近 `keep_recent_turns` 轮，**含当前轮**）。
2. **长期上下文摘要**：插件只读读取比短期窗口更早的旧轮次，生成「用户：… / 助手：…」的简短摘要，作为**临时尾部内容**追加到当前请求，不写入数据库，也不调用额外模型。
3. **日记文件**：读取属于当前发言人的记忆日记（`astrbot_plugin_memory_diary`），清理运行资料后同样以临时尾部内容追加；如果记忆日记插件已经注入过，则不重复追加。

插件不会修改 `req.contexts`、不会改写旧消息/旧工具结果、不会向 `system_prompt` 写入或替换内容，也不删除已有注入块，因此不会破坏前缀缓存。

## 三层上下文怎么工作

每次请求模型前，在 `on_llm_request` 钩子（优先级 -100，晚于记忆日记插件的默认优先级 0）里：

1. **只读分析历史**
   - 按 `role == "user"` 把 `req.contexts` 分轮。钩子看到的是本轮开始前的历史；AstrBot 原生 `max_turns=keep_recent_turns`（`trim_turns=1`）会保留**当前轮 + 此前 `keep_recent_turns - 1` 轮**，所以插件把此前历史窗口设为 `max(0, keep_recent_turns - 1)` 轮，窗口外的旧轮次才进入长期摘要。
   - 分析时在内存中去掉旧消息里的 `system_reminder`、`*_context` 等注入块，只用于生成干净的摘要，**不回写历史**。
   - 插件不裁剪、不重写、不重新拼接 `req.contexts`。
2. **长期上下文摘要**
   - 把窗口外的旧轮次逐步压成「用户：… / 助手：…」的简短摘要，追加保存在插件数据目录，跨请求累计。
   - 每轮按内容 sha1 去重，同一轮不会重复进入摘要；摘要超出 `summary_max_chars` 时删去最旧的摘要行。
   - 若当前请求中尚未出现 `<context_manager_summary>`，就把摘要封装成临时文本 part 追加到当前请求尾部，不写入历史。
3. **日记文件**
   - 自动在同一级 `plugin_data` 下查找 `astrbot_plugin_memory_diary` 的数据目录。
   - 通过 `auto_diary_users.json` 和 `diary_registry.json` 按当前发言人的 QQ 号/会话 UMO 匹配日记归属，只读取本人的最新日记压缩包。
   - 清理日记里的 `【显式交代】`、`【…背景备注】` 等运行资料以及残留的系统注入块，保留真正的日记正文和 `<self>`/`<explicit>` 内文，再按 `diary_max_chars` 截断。
   - 若请求里已有 `<memory_diary>` 块（例如记忆日记插件已经注入过），本插件不重复追加、不删改原块。
   - **读不到、路径错误或匹配不到当前发言人时不注入**，也不会拿群聊 UMO 兜底串用别人的日记。
4. **短期上下文实际裁剪**
   - 由 AstrBot 原生上下文压缩完成：`agent.config.compression.max_turns = keep_recent_turns`、`trim_turns = 1`。原生统计轮数时当前轮也算一轮，因此 `keep_recent_turns = 4` 表示保留当前轮 + 最近 3 轮此前历史，与插件摘要窗口对齐。
   - 管理员执行 `/上下文管理 应用`，插件会把当前会话配置的原生短期限制设为插件设置的轮数并保存；该命令只修改原生压缩配置，不改历史消息。
   - 如果原生 `max_turns` 仍为 -1（未启用），`/上下文管理` 会提示未启用，此时插件本身不会替你裁剪历史。

追加给模型的临时内容使用 AstrBot 的 `TextPart.mark_as_temp()`（`_no_save` 标记），只存在于当前请求，不进入后续持久化历史；旧版本或测试桩不支持 `TextPart` 时回退为带 `_no_save` 的文本 part。

## 安装

1. 把 `astrbot_plugin_context_manager` 整个目录放进 AstrBot 的 `data/plugins/`
2. 面板里重载插件（或重启 AstrBot）
3. 确保插件在启用列表里（AstrBot 的 `cmd_config.json` 里的 `plugin_set` 白名单）
4. 管理员发一次 `/上下文管理 应用`，启用 AstrBot 原生短期轮数限制
5. 无需额外安装依赖

插件数据保存在插件数据目录的 `astrbot_plugin_context_manager/state.json`（即 AstrBot 的 `data/plugin_data/astrbot_plugin_context_manager/state.json`），记录每个会话的长期摘要、摘要去重签名和上次统计。不会回退写入插件目录或当前工作目录。

## 命令

中英文都能用，开头的 `/` 可以省略。

| 命令 | 别名 | 说明 |
| --- | --- | --- |
| `/上下文管理` | `/上下文状态`、`/上下文统计`、`/contextmgr`、`/ctxmgr`、`/ctxstatus` | 看当前会话上一次请求的三层上下文统计、长期摘要预览、日记状态和原生短期限制状态 |
| `/上下文用量` | `/上下文空间`、`/上下文占用`、`/上下文使用`、`/contextusage`、`/ctxusage`、`/ctxspace`、`/上下文管理 用量` | 查看本对话上下文空间使用情况：模型、上下文上限、已用/剩余 tokens、占用百分比与进度条、历史消息/轮数、原生短期限制、上次摘要/日记状态与数据来源 |
| `/上下文管理 应用` | `/上下文状态 apply` 等 | 管理员：把 AstrBot 原生上下文压缩 `max_turns` 设为插件配置的 `keep_recent_turns` 并保存 |
| `/上下文重置` | `/重置上下文摘要`、`/contextreset`、`/ctxreset` | 清空当前会话的长期摘要、去重记录、统计（默认仅管理员） |
| `/上下文帮助` | `/上下文说明`、`/contexthelp`、`/ctxhelp` | 显示说明 |

注意：本插件没有注册 `/上下文` 这个命令，避免和 long_memory 等插件的命令冲突。

## 配置

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `enabled` | true | 总开关 |
| `keep_recent_turns` | 4 | 短期上下文最多保留几轮（1-50，**含当前轮**）；同时作为原生 `max_turns` 的设置值 |
| `summary_enabled` | true | 启用长期上下文摘要 |
| `summary_max_chars` | 500 | 长期摘要最大字数（100-10000），超出删去最旧的行 |
| `diary_enabled` | true | 读取并追加记忆日记文件 |
| `diary_user_id` | 空 | 固定日记用户 ID；留空按当前发言人自动匹配 |
| `diary_max_entries` | 1 | 读取最近几篇日记（1-20） |
| `diary_max_chars` | 1500 | 追加日记总字数上限（100-20000） |
| `diary_path` | 空 | 自定义日记 zip/md/目录路径（相对路径基于 `plugin_data`） |
| `log_compactions` | true | 长期摘要或日记注入状态变化时输出 `[上下文管理]` 日志 |
| `reset_admin_only` | true | `/上下文管理 应用` 与重置命令仅管理员可用 |

## 排错

**token 还是很高 / 上下文没变短**：先发 `/上下文管理` 看原生短期限制状态。若显示未启用，请管理员发 `/上下文管理 应用`。插件本身只读生成摘要和日记，不会改写历史；真正的轮数裁剪由 AstrBot 原生上下文压缩执行。也可以把 `keep_recent_turns` 调小，再执行一次应用。

**查看本对话上下文空间用了多少**：发送 `/上下文用量`（或 `/上下文管理 用量`）。已用 token 优先取当前会话最近一次模型调用的真实统计（`Conversation.token_usage`）；还没有记录时，会按对话历史与 AstrBot 默认规则估算并标注「估算」。上限按 provider 的 `max_context_tokens` → 模型元数据 → AstrBot 回退上限的顺序读取；如果显示「未知」，请检查当前模型是否配置了上下文上限。

**摘要没生成**：检查 `summary_enabled` 是否为 true，以及此前历史轮数是否超过 `keep_recent_turns - 1`；没有窗口外的旧轮次自然没有摘要。摘要会跨请求累计，不会重复计入同一轮。

**日记没注入**：确认 `diary_enabled` 为 true、记忆日记插件的数据目录里存在当前发言人的 `auto_diary_users.json` / `diary_registry.json` 记录和对应压缩包；也可以临时在 `diary_path` 指到一份 zip/md 测试。群聊默认按发言人各自归属匹配，不会把别人的日记注入给其他成员；单人使用的机器人可以填 `diary_user_id` 固定读取某人日记。若记忆日记插件已经注入过，本插件会跳过重复追加。

**命令没反应**：多半是 `plugin_set` 白名单没加 `astrbot_plugin_context_manager`，或者 AstrBot 版本过旧。

**为什么这样改**：v1.1.0 曾因为每次请求整体替换 `req.contexts`、改写旧消息/工具参数、丢弃旧轮次、修改 `system_prompt` 而破坏前缀缓存，被市场审核驳回。v1.2.0 改为只读历史 + 尾部临时追加 + 原生压缩，避免重写已有上下文。

## 目录

```
astrbot_plugin_context_manager/
├── main.py                    插件入口：只读摘要/日记追加、命令、原生配置应用
├── context_kit/
│   ├── engine.py              只读上下文分析、摘要生成与去重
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
