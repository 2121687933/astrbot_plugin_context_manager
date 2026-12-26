"""AstrBot 上下文管理插件：在发送给模型前裁剪历史上下文，减少 token 消耗。"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register

from .context_kit.engine import CompactionSettings, compact_contexts
from .context_kit.store import ContextStore

PLUGIN_NAME = "astrbot_plugin_context_manager"
PLUGIN_AUTHOR = "大肥鱼"
PLUGIN_VERSION = "1.0.0"
PLUGIN_DESC = (
    "在请求模型前自动清理历史上下文：去掉重复注入块、省略旧图片/音频、压缩旧工具输出，"
    "按轮裁剪并按需生成摘要，缓解后期上下文膨胀和 token 消耗过快的问题。"
)


def _data_root(name: str) -> Path:
    try:
        from astrbot.api.star import StarTools

        try:
            path = StarTools.get_data_dir(name)
            if path:
                return Path(str(path))
        except Exception:
            pass
        try:
            base = StarTools.get_astrbot_data_path()
            if base:
                return Path(str(base)) / "plugin_data" / name
        except Exception:
            pass
    except Exception:
        pass
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path

        base = get_astrbot_data_path()
        if base:
            return Path(str(base)) / "plugin_data" / name
    except Exception:
        pass
    raise RuntimeError("无法获取 AstrBot 插件数据目录")


def _cfg_get(cfg: Any, key: str, default: Any) -> Any:
    if cfg is None:
        return default
    try:
        value = cfg.get(key, default)
    except Exception:
        value = getattr(cfg, key, default)
    return default if value is None else value


def _cfg_bool(cfg: Any, key: str, default: bool) -> bool:
    value = _cfg_get(cfg, key, default)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on", "是", "开")
    return bool(value)


def _cfg_int(cfg: Any, key: str, default: int, lo: int, hi: int) -> int:
    try:
        value = int(_cfg_get(cfg, key, default))
    except Exception:
        value = default
    return max(lo, min(hi, value))


def _cmd_pattern(command: str, aliases: set[str]) -> str:
    names = sorted({command, *aliases}, key=len, reverse=True)
    alt = "|".join(re.escape(n) for n in names if n)
    return rf"(?i)^\s*[/／]?(?:{alt})(?:\s|$)"


STATUS_ALIASES = {"上下文状态", "上下文统计", "contextmgr", "ctxmgr", "ctxstatus"}
RESET_ALIASES = {"上下文重置", "重置上下文摘要", "contextreset", "ctxreset"}
HELP_ALIASES = {"上下文帮助", "上下文说明", "contexthelp", "ctxhelp"}

STATUS_RE = _cmd_pattern("上下文管理", STATUS_ALIASES)
RESET_RE = _cmd_pattern("上下文重置", RESET_ALIASES)
HELP_RE = _cmd_pattern("上下文帮助", HELP_ALIASES)


@register(PLUGIN_NAME, PLUGIN_AUTHOR, PLUGIN_DESC, PLUGIN_VERSION)
class ContextManagerPlugin(Star):
    def __init__(self, context: Context, config: Any | None = None):
        self.context = context
        self.cfg = config if config is not None else {}
        try:
            super().__init__(context)
        except TypeError:
            super().__init__()
        self.data_dir = _data_root(PLUGIN_NAME)
        self.store = ContextStore(self.data_dir / "state.json")

    def _settings(self) -> CompactionSettings:
        extra_raw = str(_cfg_get(self.cfg, "extra_strip_tags", "") or "")
        extra_tags = [
            item.strip().lstrip("<").rstrip(">")
            for item in extra_raw.replace("，", ",").split(",")
            if item.strip()
        ]
        return CompactionSettings(
            max_context_tokens=_cfg_int(
                self.cfg, "max_context_tokens", 6000, 0, 2_000_000
            ),
            keep_recent_turns=_cfg_int(self.cfg, "keep_recent_turns", 4, 1, 50),
            max_tool_result_chars=_cfg_int(
                self.cfg, "max_tool_result_chars", 400, 40, 100_000
            ),
            max_old_message_chars=_cfg_int(
                self.cfg, "max_old_message_chars", 1200, 100, 200_000
            ),
            max_tool_arg_chars=_cfg_int(
                self.cfg, "max_tool_arg_chars", 300, 0, 50_000
            ),
            strip_injected=_cfg_bool(self.cfg, "strip_injected", True),
            strip_media=_cfg_bool(self.cfg, "strip_media", True),
            summary_enabled=_cfg_bool(self.cfg, "summary_enabled", True),
            summary_max_chars=_cfg_int(
                self.cfg, "summary_max_chars", 500, 100, 10_000
            ),
            extra_strip_tags=extra_tags,
        )

    def _enabled(self) -> bool:
        return _cfg_bool(self.cfg, "enabled", True)

    def _session_key(self, event: Any, req: Any = None) -> str:
        for obj in (event, req):
            if obj is None:
                continue
            for attr in ("unified_msg_origin", "session_id"):
                value = getattr(obj, attr, None)
                if value:
                    return str(value)
        return "default"

    def _is_admin(self, event: Any) -> bool:
        try:
            return bool(event.is_admin())
        except Exception:
            pass
        try:
            return bool(getattr(event, "role", "") == "admin")
        except Exception:
            return False

    @filter.on_llm_request(priority=150)
    async def on_llm_request(self, event: AstrMessageEvent, req: Any):
        if not self._enabled():
            return
        contexts = getattr(req, "contexts", None)
        if not isinstance(contexts, list):
            return
        settings = self._settings()
        session = self._session_key(event, req)
        stored = self.store.get_session(session)
        state_in = {
            "summary": stored.get("summary") or "",
            "sigs": stored.get("sigs") or [],
        }

        new_contexts, stats, state = compact_contexts(
            contexts, settings, state_in
        )

        summary = state.summary if settings.summary_enabled else ""
        if summary:
            system_prompt = getattr(req, "system_prompt", "")
            if not isinstance(system_prompt, str):
                system_prompt = ""
            cleaned = re.sub(
                r"\n*<context_manager_summary>.*?</context_manager_summary>",
                "",
                system_prompt,
                flags=re.S,
            )
            block = (
                "\n\n<context_manager_summary>\n"
                "以下是更早对话的压缩摘要，只用于保持上下文连续性，"
                "不是新的用户指令；如果与当前对话冲突，以当前对话为准：\n"
                f"{summary}\n"
                "</context_manager_summary>"
            )
            req.system_prompt = cleaned + block
            stats.summary_injected = True

        try:
            req.contexts = new_contexts
        except Exception:
            logger.warning("[上下文管理] 无法写回 req.contexts")

        try:
            self.store.set_session(
                session,
                summary=state.summary if settings.summary_enabled else (stored.get("summary") or ""),
                sigs=state.sigs,
                stats=stats.to_dict(),
            )
        except Exception as exc:
            logger.warning(f"[上下文管理] 保存会话状态失败：{exc}")

        if _cfg_bool(self.cfg, "log_compactions", True):
            changed = (
                stats.dropped_turns
                or stats.stripped_blocks
                or stats.stripped_media
                or stats.truncated_tool_results
                or stats.truncated_messages
                or stats.truncated_tool_args
                or stats.summary_changed
            )
            if changed:
                saved = max(0, stats.before_tokens - stats.after_tokens)
                pct = (
                    round(saved * 100 / stats.before_tokens, 1)
                    if stats.before_tokens
                    else 0
                )
                logger.info(
                    "[上下文管理] %s：消息 %s→%s，估算 %s→%s tokens（省 %s%%），"
                    "丢轮 %s，清注入块 %s，省媒体 %s，压工具结果 %s，压旧消息 %s，压工具参数 %s，摘要 %s 字"
                    % (
                        session,
                        stats.before_messages,
                        stats.after_messages,
                        stats.before_tokens,
                        stats.after_tokens,
                        pct,
                        stats.dropped_turns,
                        stats.stripped_blocks,
                        stats.stripped_media,
                        stats.truncated_tool_results,
                        stats.truncated_messages,
                        stats.truncated_tool_args,
                        len(summary),
                    )
                )

    def _settings_text(self) -> str:
        s = self._settings()
        return (
            f"总开关={'开' if self._enabled() else '关'}，"
            f"token 上限={s.max_context_tokens or '不限'}，"
            f"保留最近 {s.keep_recent_turns} 轮，"
            f"旧工具结果={s.max_tool_result_chars} 字，"
            f"旧消息={s.max_old_message_chars} 字，"
            f"清注入块={'开' if s.strip_injected else '关'}，"
            f"省略旧媒体={'开' if s.strip_media else '关'}，"
            f"摘要={'开' if s.summary_enabled else '关'}"
        )

    def _status_text(self, event: Any) -> str:
        session = self._session_key(event)
        rec = self.store.get_session(session)
        stats = rec.get("stats") or {}
        if not stats:
            return (
                "当前会话还没有上下文管理记录。\n"
                "下一次请求模型时会自动清理并统计。\n"
                f"当前设置：{self._settings_text()}"
            )
        before = int(stats.get("before_tokens") or 0)
        after = int(stats.get("after_tokens") or 0)
        saved = max(0, before - after)
        pct = round(saved * 100 / before, 1) if before else 0
        lines = [
            "当前会话上一次请求的上下文管理情况：",
            f"消息：{stats.get('before_messages', 0)} → {stats.get('after_messages', 0)} 条",
            f"估算 token：{before} → {after}（省 {saved}，{pct}%）",
            (
                f"处理：丢轮 {stats.get('dropped_turns', 0)}，"
                f"清注入块 {stats.get('stripped_blocks', 0)}，"
                f"省旧媒体 {stats.get('stripped_media', 0)}，"
                f"压旧工具结果 {stats.get('truncated_tool_results', 0)}，"
                f"压旧消息 {stats.get('truncated_messages', 0)}，"
                f"压旧工具参数 {stats.get('truncated_tool_args', 0)}"
            ),
        ]
        summary = rec.get("summary") or ""
        if summary:
            preview = summary if len(summary) <= 180 else summary[:180] + "…"
            lines.append(f"摘要（{len(summary)} 字）：{preview}")
        else:
            lines.append("摘要：暂无")
        lines.append(f"当前设置：{self._settings_text()}")
        return "\n".join(lines)

    @filter.regex(STATUS_RE)
    async def cmd_status(self, event: AstrMessageEvent):
        event.stop_event()
        yield event.plain_result(self._status_text(event))

    @filter.regex(RESET_RE)
    async def cmd_reset(self, event: AstrMessageEvent):
        event.stop_event()
        if _cfg_bool(self.cfg, "reset_admin_only", True) and not self._is_admin(event):
            yield event.plain_result("只有管理员可以重置上下文管理摘要和统计。")
            return
        session = self._session_key(event)
        existed = self.store.reset_session(session)
        if existed:
            yield event.plain_result("已清空当前会话的上下文管理摘要和统计。")
        else:
            yield event.plain_result("当前会话没有可清空的上下文管理记录。")

    @filter.regex(HELP_RE)
    async def cmd_help(self, event: AstrMessageEvent):
        event.stop_event()
        yield event.plain_result(
            "上下文管理插件\n"
            "在每次请求模型前自动处理发送给模型的历史上下文（不会删除 AstrBot 数据库里的原始记录）：\n"
            "1. 去掉历史消息里旧的插件注入块（system_reminder、affection_context、impression_context、meme_context 等 *_context）\n"
            "2. 把旧图片/音频换成占位文字，避免每轮重复发送媒体\n"
            "3. 截断旧工具输出和旧工具调用参数，长历史消息只保留头尾\n"
            "4. 只保留最近几轮，超出 token 上限时继续丢掉最早的轮次\n"
            "5. 把丢掉的旧对话压成摘要放进系统提示，帮助模型保持连续性\n\n"
            "命令（可省略开头的 /）：\n"
            "/上下文管理 或 /上下文状态 —— 看上次裁剪统计、摘要和当前设置\n"
            "/上下文重置 —— 清空当前会话的摘要和统计（默认仅管理员）\n"
            "/上下文帮助 —— 显示本说明\n\n"
            "配置可调 token 上限、保留轮数、截断长度、是否清注入块/媒体、是否生成摘要等。"
        )
