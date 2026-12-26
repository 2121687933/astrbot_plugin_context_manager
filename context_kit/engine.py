"""Context compaction engine for the AstrBot context manager plugin.

The functions here are deliberately dependency-free and offline-testable:
they trim a copy of an OpenAI-style message list before it is sent to the model.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any

DEFAULT_STRIP_TAGS = (
    "system_reminder",
    "affection_context",
    "impression_context",
    "meme_context",
    "long_term_memory",
    "context_memory",
    "memory_diary",
    "knowledge_base_context",
)

_GENERIC_CONTEXT_TAG_RE = re.compile(
    r"<([a-zA-Z][\w-]*_context)\b[^>]*>.*?</\1\s*>", re.S | re.I
)
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")
_WS_RE = re.compile(r"\s+")
_MEDIA_TYPES = {
    "image_url",
    "input_image",
    "image",
    "audio_url",
    "input_audio",
    "audio",
    "video_url",
    "video",
}


@dataclass
class CompactionSettings:
    max_context_tokens: int = 6000
    keep_recent_turns: int = 4
    max_tool_result_chars: int = 400
    max_old_message_chars: int = 1200
    max_tool_arg_chars: int = 300
    strip_injected: bool = True
    strip_media: bool = True
    summary_enabled: bool = True
    summary_max_chars: int = 500
    extra_strip_tags: list[str] = field(default_factory=list)


@dataclass
class CompactionStats:
    before_messages: int = 0
    after_messages: int = 0
    before_tokens: int = 0
    after_tokens: int = 0
    dropped_turns: int = 0
    dropped_messages: int = 0
    stripped_blocks: int = 0
    stripped_media: int = 0
    truncated_tool_results: int = 0
    truncated_messages: int = 0
    truncated_tool_args: int = 0
    summary_changed: bool = False
    summary_chars: int = 0
    summary_injected: bool = False
    diary_injected: bool = False
    diary_chars: int = 0
    diary_entries: int = 0
    diary_source: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SummaryState:
    summary: str = ""
    sigs: list[str] = field(default_factory=list)


@dataclass
class _Counts:
    stripped_blocks: int = 0
    stripped_media: int = 0
    truncated_tool_results: int = 0
    truncated_messages: int = 0
    truncated_tool_args: int = 0

    def add(self, other: "_Counts") -> None:
        self.stripped_blocks += other.stripped_blocks
        self.stripped_media += other.stripped_media
        self.truncated_tool_results += other.truncated_tool_results
        self.truncated_messages += other.truncated_messages
        self.truncated_tool_args += other.truncated_tool_args


def _compile_tags(extra_tags: Any) -> list[str]:
    tags: list[str] = []
    raw_items: list[str] = []
    if isinstance(extra_tags, str):
        raw_items = extra_tags.replace("，", ",").split(",")
    elif isinstance(extra_tags, (list, tuple, set)):
        raw_items = [str(x) for x in extra_tags]
    raw_items = [t.strip().strip("<>/ ") for t in raw_items if str(t).strip()]
    for tag in list(DEFAULT_STRIP_TAGS) + raw_items:
        low = tag.lower()
        if low and low not in tags:
            tags.append(low)
    return tags


def strip_blocks(text: str, tags: list[str] | tuple[str, ...] | None = None) -> tuple[str, int]:
    """Remove known injected XML-ish blocks from a text and return (clean, count)."""
    if not isinstance(text, str) or not text:
        return text, 0
    if tags is None:
        tags = list(DEFAULT_STRIP_TAGS)
    count = 0
    clean = text
    for tag in tags:
        tag_re = re.escape(tag)
        pattern = re.compile(
            rf"<{tag_re}\b[^>]*>.*?</{tag_re}\s*>", re.S | re.I
        )
        clean, n = pattern.subn("", clean)
        count += n
        self_close = re.compile(rf"<{tag_re}\b[^>]*/>", re.I)
        clean, n = self_close.subn("", clean)
        count += n
    clean, n = _GENERIC_CONTEXT_TAG_RE.subn("", clean)
    count += n
    clean = re.sub(r"\n{3,}", "\n\n", clean).strip()
    return clean, count


def _plain_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, dict):
                if "text" in part and str(part.get("type", "")) in (
                    "text",
                    "input_text",
                    "",
                ):
                    parts.append(str(part.get("text") or ""))
                elif str(part.get("type", "")) in ("text", "input_text"):
                    parts.append(str(part.get("text") or ""))
            elif isinstance(part, str):
                parts.append(part)
        return " ".join(p for p in parts if p)
    if content is None:
        return ""
    return str(content)


def _text_tokens(text: str) -> int:
    if not text:
        return 0
    cjk = len(_CJK_RE.findall(text))
    other = len(text) - cjk
    return int(cjk * 0.9 + other * 0.3 + 0.5)


def estimate_message_tokens(msg: Any) -> int:
    if not isinstance(msg, dict):
        return 0
    total = 4
    content = msg.get("content")
    if isinstance(content, str):
        total += _text_tokens(content)
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, dict):
                ptype = str(part.get("type", ""))
                if "text" in ptype or "text" in part:
                    total += _text_tokens(str(part.get("text") or ""))
                elif "image" in ptype:
                    total += 85
                elif "audio" in ptype:
                    total += 200
                elif "video" in ptype:
                    total += 300
                else:
                    try:
                        total += _text_tokens(json.dumps(part, ensure_ascii=False))
                    except Exception:
                        total += 10
            elif isinstance(part, str):
                total += _text_tokens(part)
    elif content is not None:
        total += _text_tokens(str(content))
    for call in msg.get("tool_calls") or []:
        try:
            total += _text_tokens(json.dumps(call, ensure_ascii=False))
        except Exception:
            total += 10
    return total


def estimate_context_tokens(contexts: list[dict] | None) -> int:
    if not isinstance(contexts, list):
        return 0
    return sum(estimate_message_tokens(m) for m in contexts)


def split_turns(messages: list[Any]) -> tuple[list[Any], list[list[Any]]]:
    """Split a message list into (pre-user prefix, [user-turn, ...])."""
    if not isinstance(messages, list) or not messages:
        return [], []
    starts = [
        i
        for i, m in enumerate(messages)
        if isinstance(m, dict) and m.get("role") == "user"
    ]
    if not starts:
        return list(messages), []
    prefix = list(messages[: starts[0]])
    groups: list[list[Any]] = []
    for idx, start in enumerate(starts):
        end = starts[idx + 1] if idx + 1 < len(starts) else len(messages)
        groups.append(list(messages[start:end]))
    return prefix, groups


def truncate_text(
    text: str, limit: int, marker: str = "\n…[已压缩]…\n"
) -> str:
    if not isinstance(text, str) or limit <= 0 or len(text) <= limit:
        return text
    if limit <= len(marker) + 8:
        return text[:limit]
    remain = limit - len(marker)
    head = max(1, int(remain * 0.65))
    tail = remain - head
    return text[:head] + marker + (text[-tail:] if tail > 0 else "")


def _shorten_values(obj: Any, limit: int) -> Any:
    if isinstance(obj, str):
        return truncate_text(obj, limit, " …") if len(obj) > limit else obj
    if isinstance(obj, list):
        return [_shorten_values(x, limit) for x in obj]
    if isinstance(obj, dict):
        return {k: _shorten_values(v, limit) for k, v in obj.items()}
    return obj


def _truncate_tool_calls(tool_calls: Any, limit: int) -> tuple[Any, int]:
    if not isinstance(tool_calls, list) or limit <= 0:
        return tool_calls, 0
    changed = 0
    result: list[Any] = []
    for call in tool_calls:
        if not isinstance(call, dict):
            result.append(call)
            continue
        new_call = copy.deepcopy(call)
        fn = new_call.get("function")
        if isinstance(fn, dict):
            args = fn.get("arguments")
            new_args = args
            if isinstance(args, str) and len(args) > limit:
                try:
                    parsed = json.loads(args)
                    shortened = _shorten_values(parsed, limit)
                    new_args = json.dumps(shortened, ensure_ascii=False)
                except Exception:
                    new_args = truncate_text(args, limit, " …")
                if new_args != args:
                    changed += 1
                    fn["arguments"] = new_args
            elif isinstance(args, dict):
                try:
                    raw = json.dumps(args, ensure_ascii=False)
                except Exception:
                    raw = ""
                if len(raw) > limit:
                    fn["arguments"] = _shorten_values(args, limit)
                    changed += 1
        result.append(new_call)
    return result, changed


def _media_placeholder(part: dict) -> str:
    ptype = str(part.get("type", "")).lower()
    if "image" in ptype:
        return "[历史图片已省略]"
    if "audio" in ptype:
        return "[历史音频已省略]"
    if "video" in ptype:
        return "[历史视频已省略]"
    return "[历史媒体已省略]"


def _sanitize_content(
    content: Any,
    settings: CompactionSettings,
    tags: list[str],
    role: str,
) -> tuple[Any, int, int]:
    """Clean text blocks and media inside one message's content."""
    blocks = 0
    media = 0
    if isinstance(content, str):
        if settings.strip_injected and role in ("user", "system"):
            content, n = strip_blocks(content, tags)
            blocks += n
        if content == "" and settings.strip_injected:
            content = "[该条历史消息已省略]"
        return content, blocks, media
    if not isinstance(content, list):
        return content, blocks, media

    new_parts: list[Any] = []
    for part in content:
        if isinstance(part, dict):
            ptype = str(part.get("type", "")).lower()
            if settings.strip_injected and role in ("user", "system") and (
                ptype in ("text", "input_text") or "text" in part
            ):
                text = part.get("text")
                if isinstance(text, str):
                    clean, n = strip_blocks(text, tags)
                    blocks += n
                    if not clean:
                        continue
                    new_part = copy.deepcopy(part)
                    new_part["text"] = clean
                    new_parts.append(new_part)
                    continue
            if settings.strip_media and ptype in _MEDIA_TYPES:
                media += 1
                new_parts.append({"type": "text", "text": _media_placeholder(part)})
                continue
            new_parts.append(copy.deepcopy(part))
        elif isinstance(part, str):
            clean = part
            if settings.strip_injected and role in ("user", "system"):
                clean, n = strip_blocks(part, tags)
                blocks += n
            if clean:
                new_parts.append(clean)
        else:
            new_parts.append(part)
    if not new_parts:
        new_parts = [{"type": "text", "text": "[该条历史消息已省略]"}]
    return new_parts, blocks, media


def _truncate_content_text(text: str, limit: int) -> str:
    if limit <= 0 or len(text) <= limit:
        return text
    return truncate_text(text, limit)


def _truncate_message_content(
    content: Any, limit: int
) -> tuple[Any, bool]:
    if limit <= 0:
        return content, False
    if isinstance(content, str):
        new = _truncate_content_text(content, limit)
        return new, new != content
    if isinstance(content, list):
        changed = False
        new_parts: list[Any] = []
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                old = part["text"]
                new_text = _truncate_content_text(old, limit)
                if new_text != old:
                    changed = True
                    new_part = copy.deepcopy(part)
                    new_part["text"] = new_text
                    new_parts.append(new_part)
                    continue
            new_parts.append(copy.deepcopy(part))
        return new_parts, changed
    return content, False


def _sanitize_message(
    msg: Any,
    settings: CompactionSettings,
    tags: list[str],
    is_recent: bool,
) -> tuple[Any, _Counts]:
    counts = _Counts()
    if not isinstance(msg, dict):
        return msg, counts
    new_msg = copy.deepcopy(msg)
    role = str(new_msg.get("role") or "")

    content, blocks, media = _sanitize_content(
        new_msg.get("content"), settings, tags, role
    )
    counts.stripped_blocks += blocks
    counts.stripped_media += media
    if content is not None:
        new_msg["content"] = content

    if not is_recent:
        if role == "tool":
            new_content, changed = _truncate_message_content(
                new_msg.get("content"), settings.max_tool_result_chars
            )
            if changed:
                new_msg["content"] = new_content
                counts.truncated_tool_results += 1
        elif role in ("assistant", "user"):
            new_content, changed = _truncate_message_content(
                new_msg.get("content"), settings.max_old_message_chars
            )
            if changed:
                new_msg["content"] = new_content
                counts.truncated_messages += 1
            if role == "assistant" and new_msg.get("tool_calls"):
                new_calls, changed_calls = _truncate_tool_calls(
                    new_msg.get("tool_calls"), settings.max_tool_arg_chars
                )
                if changed_calls:
                    new_msg["tool_calls"] = new_calls
                    counts.truncated_tool_args += changed_calls

    return new_msg, counts


def _sanitize_group(
    group: list[Any],
    settings: CompactionSettings,
    tags: list[str],
    is_recent: bool,
) -> tuple[list[Any], _Counts]:
    totals = _Counts()
    out: list[Any] = []
    for msg in group:
        new_msg, c = _sanitize_message(msg, settings, tags, is_recent)
        totals.add(c)
        out.append(new_msg)
    return out, totals


def _clean_text(text: str, limit: int = 70) -> str:
    text = _WS_RE.sub(" ", text or "").strip()
    if len(text) > limit:
        text = text[:limit] + "…"
    return text


def _summarize_group(group: list[Any]) -> str:
    user_text = ""
    assistant_text = ""
    for msg in group:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role not in ("user", "assistant"):
            continue
        text = _clean_text(_plain_text(msg.get("content")))
        if not text:
            continue
        if role == "user" and not user_text:
            user_text = text
        elif role == "assistant":
            assistant_text = text
    parts: list[str] = []
    if user_text:
        parts.append("用户：" + user_text)
    if assistant_text:
        parts.append("助手：" + assistant_text)
    return " / ".join(parts)


def _group_sig(group: list[Any]) -> str:
    try:
        raw = json.dumps(group, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:
        raw = repr(group)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _as_state(summary_state: Any) -> SummaryState:
    if isinstance(summary_state, SummaryState):
        return SummaryState(summary_state.summary or "", list(summary_state.sigs or []))
    if isinstance(summary_state, dict):
        return SummaryState(
            str(summary_state.get("summary") or ""),
            list(summary_state.get("sigs") or []),
        )
    return SummaryState()


def compact_contexts(
    contexts: list[dict] | None,
    settings: CompactionSettings,
    summary_state: Any = None,
    now: float | None = None,
) -> tuple[list[dict], CompactionStats, SummaryState]:
    """Return (trimmed_contexts, stats, updated_summary_state).

    The input list is never modified in place. ``summary_state`` can be a
    SummaryState or a dict with ``summary``/``sigs``.
    """
    stats = CompactionStats()
    state = _as_state(summary_state)
    if not isinstance(contexts, list) or not contexts:
        return ([] if contexts is None else list(contexts)), stats, state

    stats.before_messages = len(contexts)
    stats.before_tokens = estimate_context_tokens(contexts)
    tags = _compile_tags(settings.extra_strip_tags)
    keep_n = max(1, int(settings.keep_recent_turns))

    working = [copy.deepcopy(m) if isinstance(m, dict) else m for m in contexts]
    prefix, groups = split_turns(working)

    dropped_units: list[list[Any]] = []
    kept_groups: list[list[Any]] = []

    if groups:
        start = max(0, len(groups) - keep_n)
        recent_groups = groups[start:]
        old_groups = groups[:start]
        for idx, group in enumerate(recent_groups):
            # Only the newest turn is left untouched; older turns that are
            # still kept get old tool outputs / long text shortened.
            is_latest = idx == len(recent_groups) - 1
            clean_group, counts = _sanitize_group(group, settings, tags, is_latest)
            stats.stripped_blocks += counts.stripped_blocks
            stats.stripped_media += counts.stripped_media
            stats.truncated_tool_results += counts.truncated_tool_results
            stats.truncated_messages += counts.truncated_messages
            stats.truncated_tool_args += counts.truncated_tool_args
            kept_groups.append(clean_group)
        for group in old_groups:
            clean_group, counts = _sanitize_group(group, settings, tags, False)
            stats.stripped_blocks += counts.stripped_blocks
            stats.stripped_media += counts.stripped_media
            stats.truncated_tool_results += counts.truncated_tool_results
            stats.truncated_messages += counts.truncated_messages
            stats.truncated_tool_args += counts.truncated_tool_args
            dropped_units.append(clean_group)
            stats.dropped_turns += 1
        if prefix:
            clean_prefix, counts = _sanitize_group(prefix, settings, tags, False)
            stats.stripped_blocks += counts.stripped_blocks
            stats.stripped_media += counts.stripped_media
            stats.truncated_tool_results += counts.truncated_tool_results
            stats.truncated_messages += counts.truncated_messages
            stats.truncated_tool_args += counts.truncated_tool_args
            dropped_units.insert(0, clean_prefix)

        if settings.max_context_tokens > 0:
            while (
                len(kept_groups) > 1
                and sum(estimate_message_tokens(m) for g in kept_groups for m in g)
                > settings.max_context_tokens
            ):
                dropped_units.append(kept_groups.pop(0))
                stats.dropped_turns += 1

        summary_enabled = bool(settings.summary_enabled)
        if summary_enabled and dropped_units:
            lines = state.summary.splitlines() if state.summary else []
            sigs = list(state.sigs)
            seen = set(sigs)
            new_lines: list[str] = []
            for unit in dropped_units:
                sig = _group_sig(unit)
                if sig in seen:
                    continue
                seen.add(sig)
                sigs.append(sig)
                line = _summarize_group(unit)
                if line:
                    new_lines.append(line)
            if new_lines:
                lines.extend(new_lines)
                if settings.summary_max_chars > 0:
                    while (
                        len(lines) > 1
                        and len("\n".join(lines)) > settings.summary_max_chars
                    ):
                        lines.pop(0)
                    summary = "\n".join(lines)
                    if len(summary) > settings.summary_max_chars:
                        summary = truncate_text(summary, settings.summary_max_chars, "…")
                else:
                    summary = "\n".join(lines)
                state.summary = summary
                stats.summary_changed = True
            state.sigs = sigs[-300:]
        new_contexts = [m for g in kept_groups for m in g]
    else:
        # No user turns at all: keep everything, only clean it up.
        clean_prefix, counts = _sanitize_group(prefix, settings, tags, True)
        stats.stripped_blocks += counts.stripped_blocks
        stats.stripped_media += counts.stripped_media
        stats.truncated_tool_results += counts.truncated_tool_results
        stats.truncated_messages += counts.truncated_messages
        stats.truncated_tool_args += counts.truncated_tool_args
        new_contexts = clean_prefix

    stats.after_messages = len(new_contexts)
    stats.after_tokens = estimate_context_tokens(new_contexts)
    stats.dropped_messages = max(0, stats.before_messages - stats.after_messages)
    stats.summary_chars = (
        len(state.summary) if settings.summary_enabled else 0
    )
    return new_contexts, stats, state
