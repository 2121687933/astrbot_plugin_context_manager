"""读取并清理记忆日记插件（memory_diary）的日记文件。

本模块只依赖标准库和同包引擎，便于离线自检。读取遵循 fail-closed：
无法确认日记归属当前发送者时不返回任何内容，避免串看别人的日记。
"""

from __future__ import annotations

import json
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .engine import strip_blocks, truncate_text

MEMORY_DIARY_PLUGIN = "astrbot_plugin_memory_diary"
DEFAULT_MAX_ENTRIES = 1
DEFAULT_MAX_CHARS = 1500
_MAX_ZIP_ENTRY_BYTES = 1024 * 1024

# 日记正文里可能夹带的系统/插件注入块；清理后只留真正的日记文字。
DIARY_STRIP_TAGS = (
    "memory_diary",
    "system_reminder",
    "affection_context",
    "impression_context",
    "meme_context",
    "long_term_memory",
    "context_memory",
    "knowledge_base_context",
    "knowledge_notes",
    "interest_knowledge",
    "local_file_access",
    "persona_guard",
    "knowledge_base",
)

_NOTE_HEADER_RE = re.compile(
    r"【(?:显式交代|[^】\n]{1,30}背景备注)】"
)
_TAG_ALT = "|".join(re.escape(tag) for tag in DIARY_STRIP_TAGS)
_LEFTOVER_TAG_RE = re.compile(rf"</?(?:{_TAG_ALT})\b[^>]*>", re.I)
_KEEP_INNER_TAG_RE = re.compile(r"</?(?:self|explicit)\b[^>]*>", re.I)
_REWRITE_SELF_RE = re.compile(
    r"<rewrite_self\b[^>]*>.*?</rewrite_self\s*>", re.S | re.I
)
_SYSTEM_MARK_RE = re.compile(r"[（(]\s*System\s*[)）]", re.I)
_DATE_RE = re.compile(r"(?<!\d)(\d{8})(?!\d)")


@dataclass
class DiaryResult:
    """一次日记读取的结果。"""

    text: str = ""
    entries: list[str] = field(default_factory=list)
    owner: str = ""
    source: str = ""
    skipped: int = 0
    error: str = ""

    @property
    def ok(self) -> bool:
        return bool(self.text) and not self.error


def clean_diary_text(text: str) -> str:
    """去掉日记里的系统注入块和插件备注，留下真正的日记正文。"""
    if not isinstance(text, str) or not text.strip():
        return ""

    # 记忆日记文件会在正文后拼接「显式交代 / 背景备注」等运行资料；
    # 那些不是日记，从第一个这类标题处截断。
    match = _NOTE_HEADER_RE.search(text)
    if match:
        text = text[: match.start()]

    text = _REWRITE_SELF_RE.sub("", text)
    for _ in range(3):
        new_text, _ = strip_blocks(text, list(DIARY_STRIP_TAGS))
        if new_text == text:
            break
        text = new_text

    text = _LEFTOVER_TAG_RE.sub("", text)
    # <self> / <explicit> 是日记正文的标记，保留里面的文字。
    text = _KEEP_INNER_TAG_RE.sub("", text)
    text = _SYSTEM_MARK_RE.sub("", text)

    lines: list[str] = []
    for line in text.splitlines():
        line = re.sub(r"[ \t]+", " ", line).rstrip()
        lines.append(line)
    text = "\n".join(lines)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _date_key(name: str) -> str:
    match = _DATE_RE.search(Path(name).stem)
    return match.group(1) if match else "00000000"


def _date_label(name: str) -> str:
    key = _date_key(name)
    if key == "00000000":
        return Path(name).stem
    return f"{key[:4]}-{key[4:6]}-{key[6:8]}"


def _decode(raw: bytes) -> str:
    return raw.decode("utf-8-sig", errors="replace")


def _read_text_file(path: Path, limit: int = _MAX_ZIP_ENTRY_BYTES) -> str:
    with path.open("rb") as fh:
        return _decode(fh.read(limit))


def _combine_entries(
    raw_entries: list[tuple[str, str]],
    *,
    max_entries: int,
    max_chars: int,
) -> DiaryResult:
    """raw_entries 已按最新在前排序，元素为 (文件名, 原文)。"""
    result = DiaryResult()
    parts: list[str] = []
    total = 0
    sep = "\n\n"
    trunc_marker = "\n…[日记已截断]…\n"

    for name, raw in raw_entries:
        if len(result.entries) >= max_entries:
            break
        cleaned = clean_diary_text(raw)
        if not cleaned:
            result.skipped += 1
            continue
        label = f"【{_date_label(name)} 日记】"
        body = f"{label}\n{cleaned}"
        remaining = max_chars - total - (len(sep) if parts else 0)
        if remaining <= 0:
            break
        if len(body) > remaining:
            if not parts:
                parts.append(truncate_text(body, max_chars, trunc_marker))
                result.entries.append(label)
            elif remaining >= 120:
                parts.append(truncate_text(body, remaining, trunc_marker))
                result.entries.append(label)
            break
        parts.append(body)
        result.entries.append(label)
        total += len(body) + (len(sep) if len(parts) > 1 else 0)
    result.text = sep.join(parts).strip()
    return result


def _zip_entries(path: Path) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    with zipfile.ZipFile(path) as zf:
        names = [
            n
            for n in zf.namelist()
            if n.lower().endswith(".md")
            and (
                n.lower().startswith("diaries/")
                or (len(Path(n).stem) == 8 and Path(n).stem.isdigit())
            )
        ]
        names.sort(key=lambda n: (_date_key(n), n), reverse=True)
        for name in names:
            try:
                with zf.open(name) as fh:
                    raw = fh.read(_MAX_ZIP_ENTRY_BYTES)
            except Exception:
                continue
            out.append((name, _decode(raw)))
    return out


def _dir_entries(path: Path) -> list[tuple[str, str]]:
    diary_dir = path / "diaries"
    base = diary_dir if diary_dir.is_dir() else path
    files = [p for p in base.glob("*.md") if p.is_file()]
    files.sort(key=lambda p: (_date_key(p.name), p.name), reverse=True)
    return [(p.name, _read_text_file(p)) for p in files]


def read_diary_path(
    path: str | Path,
    *,
    max_entries: int = DEFAULT_MAX_ENTRIES,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> DiaryResult:
    """直接从 zip / 目录 / 单个 md 文件读取并清理日记。"""
    try:
        max_entries = max(1, min(20, int(max_entries)))
    except Exception:
        max_entries = DEFAULT_MAX_ENTRIES
    try:
        max_chars = max(100, min(20000, int(max_chars)))
    except Exception:
        max_chars = DEFAULT_MAX_CHARS

    p = Path(path).expanduser()
    result = DiaryResult(source=str(p))
    if not p.exists():
        result.error = "日记路径不存在"
        return result
    try:
        if p.is_dir():
            raw_entries = _dir_entries(p)
        elif p.suffix.lower() == ".zip":
            raw_entries = _zip_entries(p)
        elif p.suffix.lower() == ".md":
            raw_entries = [(p.name, _read_text_file(p))]
        else:
            result.error = "不支持的日记路径类型（请使用 zip、md 文件或目录）"
            return result
    except (OSError, zipfile.BadZipFile) as exc:
        result.error = f"读取日记失败：{exc}"
        return result
    if not raw_entries:
        result.error = "没有找到日记文件"
        return result

    combined = _combine_entries(
        raw_entries, max_entries=max_entries, max_chars=max_chars
    )
    combined.source = str(p)
    combined.skipped = result.skipped + combined.skipped
    if result.error and not combined.error:
        combined.error = result.error
    return combined


def _load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return None


def _resolve_owner_archive(
    base_dir: Path,
    *,
    sender_id: str,
    umo: str,
    configured_user_id: str,
) -> tuple[str, Path | None, str]:
    """返回 (owner, archive_path, error)。"""
    owner = str(configured_user_id or "").strip()
    users: dict[str, Any] = {}
    if not owner:
        users_data = _load_json(base_dir / "auto_diary_users.json")
        if not isinstance(users_data, dict):
            return "", None, "未找到 auto_diary_users.json"
        raw_users = users_data.get("users")
        if not isinstance(raw_users, dict):
            return "", None, "auto_diary_users.json 格式不正确"
        users = raw_users

        sid = str(sender_id or "").strip()
        if sid:
            # 明确知道发言人时只能按发言人匹配。群聊 UMO 对全群相同，
            # 不能拿 UMO 兜底，否则会把群主的日记注入给其他群成员。
            if sid in users:
                owner = sid
        elif umo:
            matches = [
                str(k)
                for k, v in users.items()
                if isinstance(v, dict) and str(v.get("umo") or "") == str(umo)
            ]
            if len(matches) == 1:
                owner = matches[0]
    if not owner:
        return "", None, "未匹配到当前发送者的日记用户"

    registry = _load_json(base_dir / "diary_registry.json")
    if not isinstance(registry, dict) or not isinstance(registry.get("files"), dict):
        return owner, None, "未找到有效的日记索引 diary_registry.json"

    matches: list[tuple[str, float, Path]] = []
    for filename, rec in registry["files"].items():
        if not isinstance(rec, dict):
            continue
        if str(rec.get("owner") or "") != owner:
            continue
        archive = base_dir / str(filename)
        if not archive.is_file():
            continue
        try:
            mtime = archive.stat().st_mtime
        except OSError:
            mtime = 0.0
        matches.append((str(rec.get("updated") or ""), mtime, archive))
    if not matches:
        return owner, None, "未找到该用户的日记压缩包"
    matches.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return owner, matches[0][2], ""


def load_diary_for_user(
    data_root: str | Path,
    *,
    sender_id: str = "",
    umo: str = "",
    configured_user_id: str = "",
    max_entries: int = DEFAULT_MAX_ENTRIES,
    max_chars: int = DEFAULT_MAX_CHARS,
    diary_path: str = "",
    memory_diary_dir: str | Path | None = None,
) -> DiaryResult:
    """按当前发送者解析并读取其记忆日记。

    ``data_root`` 是本插件的数据目录；若未显式指定 ``memory_diary_dir``，
    同级查找 ``plugin_data/astrbot_plugin_memory_diary``。
    """
    owner = str(configured_user_id or "").strip()
    configured_path = str(diary_path or "").strip()

    if configured_path:
        path = Path(configured_path).expanduser()
        if not path.is_absolute():
            path = Path(data_root).parent / path
        result = read_diary_path(
            path, max_entries=max_entries, max_chars=max_chars
        )
        result.owner = owner
        return result

    if memory_diary_dir is not None:
        base_dir = Path(memory_diary_dir)
    else:
        base_dir = Path(data_root).parent / MEMORY_DIARY_PLUGIN
    if not base_dir.is_dir():
        return DiaryResult(owner=owner, error="记忆日记插件数据目录不存在")

    try:
        owner, archive, error = _resolve_owner_archive(
            base_dir,
            sender_id=sender_id,
            umo=umo,
            configured_user_id=owner,
        )
    except Exception as exc:
        return DiaryResult(owner=owner, error=f"解析日记归属失败：{exc}")
    if not archive:
        return DiaryResult(owner=owner, error=error)

    result = read_diary_path(archive, max_entries=max_entries, max_chars=max_chars)
    result.owner = owner
    return result
