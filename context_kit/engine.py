"""Read-only context analysis for the AstrBot context manager plugin.

The plugin must never rewrite the model's existing message prefix (doing so
breaks prompt caching and was rejected by the plugin market).  The functions
here only *read* an OpenAI-style message list to:

* count user turns and estimate how many turns are "short term";
* maintain an extractive long-term summary for turns older than the short-term
  window.

Actual short-term truncation is delegated to AstrBot's own context manager
(``agent.config.compression.max_turns``).  ``strip_blocks`` and
``truncate_text`` are also reused by the memory-diary reader.
"""

from __future__ import annotations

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
_WS_RE = re.compile(r"\s+")


@dataclass
class CompactionSettings:
    keep_recent_turns: int = 4
    summary_enabled: bool = True
    summary_max_chars: int = 500
    extra_strip_tags: list[str] = field(default_factory=list)


@dataclass
class CompactionStats:
    before_messages: int = 0
    total_turns: int = 0
    short_term_turns: int = 0
    older_turns: int = 0
    newly_summarized_turns: int = 0
    summary_changed: bool = False
    summary_chars: int = 0
    summary_injected: bool = False
    diary_injected: bool = False
    diary_existing: bool = False
    diary_chars: int = 0
    diary_entries: int = 0
    diary_source: str = ""
    diary_error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SummaryState:
    summary: str = ""
    sigs: list[str] = field(default_factory=list)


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
        pattern = re.compile(rf"<{tag_re}\b[^>]*>.*?</{tag_re}\s*>", re.S | re.I)
        clean, n = pattern.subn("", clean)
        count += n
        self_close = re.compile(rf"<{tag_re}\b[^>]*/>", re.I)
        clean, n = self_close.subn("", clean)
        count += n
    clean, n = _GENERIC_CONTEXT_TAG_RE.subn("", clean)
    count += n
    clean = re.sub(r"\n{3,}", "\n\n", clean).strip()
    return clean, count


def truncate_text(text: str, limit: int, marker: str = "\n…[已压缩]…\n") -> str:
    if not isinstance(text, str) or limit <= 0 or len(text) <= limit:
        return text
    if limit <= len(marker) + 8:
        return text[:limit]
    remain = limit - len(marker)
    head = max(1, int(remain * 0.65))
    tail = remain - head
    return text[:head] + marker + (text[-tail:] if tail > 0 else "")


_EMOJI_TOKEN_RE = re.compile(
    "[\u200d\u2600-\u27bf\ufe00-\ufe0f\U0001f000-\U0001faff]"
)
_IMAGE_TOKEN_ESTIMATE = 765
_AUDIO_TOKEN_ESTIMATE = 500


def estimate_text_tokens(text: str) -> int:
    """估算文本 token 数，规则与 AstrBot 默认 EstimateTokenCounter 一致。"""
    if not isinstance(text, str) or not text:
        return 0
    if text.isascii():
        return int(len(text) * 0.3)
    chinese_count = sum(1 for c in text if "\u4e00" <= c <= "\u9fff")
    emoji_count = len(_EMOJI_TOKEN_RE.findall(text))
    other_count = len(text) - chinese_count - emoji_count
    return int(chinese_count * 0.6 + emoji_count * 2.0 + other_count * 0.3)


def estimate_context_tokens(messages: list[Any] | None) -> int:
    """粗略估算对话消息列表的上下文 token 数（仅在缺少 provider 用量时回退）。"""
    if not isinstance(messages, list) or not messages:
        return 0
    total = 0
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if isinstance(content, str):
            total += estimate_text_tokens(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, str):
                    total += estimate_text_tokens(part)
                    continue
                if not isinstance(part, dict):
                    continue
                ptype = str(part.get("type") or "")
                if ptype in ("image_url", "input_image", "image"):
                    total += _IMAGE_TOKEN_ESTIMATE
                elif ptype in ("audio_url", "input_audio", "audio"):
                    total += _AUDIO_TOKEN_ESTIMATE
                elif ptype in ("thinking", "reasoning", "think"):
                    total += estimate_text_tokens(
                        str(part.get("thinking") or part.get("text") or "")
                    )
                else:
                    total += estimate_text_tokens(str(part.get("text") or ""))
        tool_calls = msg.get("tool_calls")
        if tool_calls:
            try:
                total += estimate_text_tokens(
                    json.dumps(tool_calls, ensure_ascii=False, default=str)
                )
            except Exception:
                total += estimate_text_tokens(str(tool_calls))
    return total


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
            elif isinstance(part, str):
                parts.append(part)
        return " ".join(p for p in parts if p)
    if content is None:
        return ""
    return str(content)


def split_turns(messages: list[Any]) -> tuple[list[Any], list[list[Any]]]:
    """Split a message list into (pre-user prefix, [user-turn, ...]).

    Read-only: the returned lists contain references to the original messages.
    """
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


def _clean_text(text: str, limit: int = 70) -> str:
    text = _WS_RE.sub(" ", text or "").strip()
    if len(text) > limit:
        text = text[:limit] + "…"
    return text


def _summarize_group(group: list[Any], tags: list[str]) -> str:
    user_text = ""
    assistant_text = ""
    for msg in group:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role not in ("user", "assistant"):
            continue
        raw = _plain_text(msg.get("content"))
        if role in ("user", "assistant"):
            raw, _ = strip_blocks(raw, tags)
        text = _clean_text(raw)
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


def _fit_summary(text: str, max_chars: int) -> str:
    """Bound the summary keeping the most recent lines/facts."""
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    lines = text.splitlines()
    while len(lines) > 1 and len("\n".join(lines)) > max_chars:
        lines.pop(0)
    text = "\n".join(lines)
    if len(text) > max_chars:
        text = "…" + text[-(max_chars - 1):] if max_chars > 1 else text[-max_chars:]
    return text


def analyze_contexts(
    contexts: list[dict] | None,
    settings: CompactionSettings,
    summary_state: Any = None,
) -> tuple[CompactionStats, SummaryState]:
    """Inspect existing contexts and update the long-term summary.

    The input ``contexts`` list and its messages are never modified.  The
    caller must only *append* the returned summary as temporary tail content;
    actual short-term turn limiting is done by AstrBot's native context manager.
    """
    stats = CompactionStats()
    state = _as_state(summary_state)
    if not isinstance(contexts, list) or not contexts:
        stats.summary_chars = len(state.summary) if settings.summary_enabled else 0
        return stats, state

    stats.before_messages = len(contexts)
    tags = _compile_tags(settings.extra_strip_tags)
    # The request hook sees history before the current user turn is appended.
    # AstrBot's native max_turns counts the current (unfinished) turn toward
    # the limit, so with max_turns=N and trim_turns=1 only N-1 prior turns
    # remain in the native short-term window. Summarize everything older so
    # the summary window and the native truncation stay aligned.
    keep_n = max(0, int(settings.keep_recent_turns) - 1)
    _prefix, groups = split_turns(contexts)
    stats.total_turns = len(groups)
    if not groups:
        stats.summary_chars = len(state.summary) if settings.summary_enabled else 0
        return stats, state

    start = max(0, len(groups) - keep_n)
    old_groups = groups[:start]
    stats.short_term_turns = len(groups) - len(old_groups)
    stats.older_turns = len(old_groups)

    if settings.summary_enabled and old_groups:
        sigs = list(state.sigs)
        seen = set(sigs)
        new_lines: list[str] = []
        for group in old_groups:
            sig = _group_sig(group)
            if sig in seen:
                continue
            seen.add(sig)
            sigs.append(sig)
            line = _summarize_group(group, tags)
            if line:
                new_lines.append(line)
                stats.newly_summarized_turns += 1
        if new_lines:
            existing = state.summary.strip()
            merged = "\n".join(
                part for part in (existing, "\n".join(new_lines)) if part
            )
            state.summary = _fit_summary(merged, int(settings.summary_max_chars))
            stats.summary_changed = True
        state.sigs = sigs[-300:]

    stats.summary_chars = len(state.summary) if settings.summary_enabled else 0
    return stats, state
