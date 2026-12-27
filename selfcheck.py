"""离线自检：验证只读摘要分析、日记读取与会话存储。"""

from __future__ import annotations

import copy
import json
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from context_kit.diary import clean_diary_text, load_diary_for_user, read_diary_path  # noqa: E402
from context_kit.engine import (  # noqa: E402
    CompactionSettings,
    SummaryState,
    analyze_contexts,
    estimate_context_tokens,
    estimate_text_tokens,
    split_turns,
    strip_blocks,
    truncate_text,
)
from context_kit.store import ContextStore  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok  {name}")
    else:
        FAIL += 1
        print(f"FAIL  {name} {detail}")


def _messages(turns: int = 6) -> list[dict]:
    out = []
    for i in range(turns):
        out.append(
            {
                "role": "user",
                "content": f"用户{i}的问题\n<affection_context>旧注入{i}</affection_context>",
            }
        )
        out.append(
            {
                "role": "assistant",
                "content": f"助手{i}的回答",
                "tool_calls": [{"id": f"c{i}", "function": {"name": "t", "arguments": "{}"}}],
            }
        )
        out.append({"role": "tool", "content": f"工具{i}结果" * 20})
    return out


def test_engine() -> None:
    print("== engine ==")
    clean, n = strip_blocks("你好 <memory_diary>日记</memory_diary> 结束", ["memory_diary"])
    check("strip_blocks removes known block", clean == "你好  结束" and n == 1, repr(clean))
    clean, n = strip_blocks("前<foo_context>私货</foo_context>后")
    check("strip_blocks removes generic *_context", clean == "前后" and n == 1, repr(clean))
    a = truncate_text("a" * 200, 50)
    check("truncate_text bounds length", len(a) <= 50 and "已压缩" in a, str(len(a)))

    ctx = _messages(6)
    before = copy.deepcopy(ctx)
    settings = CompactionSettings(keep_recent_turns=2, summary_max_chars=2000)
    stats, state = analyze_contexts(ctx, settings)
    check("analyze does not mutate input contexts", ctx == before)
    check("stats counts messages and turns", stats.before_messages == 18 and stats.total_turns == 6, str(stats))
    check("stats separates short and older turns", stats.short_term_turns == 1 and stats.older_turns == 5, str(stats))
    check("stats counts newly summarized turns", stats.newly_summarized_turns == 5, str(stats))
    check(
        "summary includes old turns and skips recent",
        "用户：用户0的问题" in state.summary
        and "助手：助手0的回答" in state.summary
        and "用户5" not in state.summary,
        state.summary,
    )
    check("summary strips injected blocks", "affection_context" not in state.summary, state.summary)
    check("summary snapshot kept note-message raw cleanup", len(state.sigs) == 5, str(len(state.sigs)))

    stats2, state2 = analyze_contexts(ctx, settings, state)
    check("second analysis same contexts is idempotent", not stats2.summary_changed and stats2.newly_summarized_turns == 0)
    check("no duplicate summary lines", state2.summary.count("用户：用户0") == 1, state2.summary)

    ctx2 = ctx + [
        {"role": "user", "content": "用户6的新问题"},
        {"role": "assistant", "content": "助手6的新回答"},
    ]
    stats3, state3 = analyze_contexts(ctx2, settings, state2)
    check("new turn beyond old window is summarized once", stats3.newly_summarized_turns == 1 and "用户：用户5" in state3.summary, state3.summary)

    small = analyze_contexts(ctx, CompactionSettings(keep_recent_turns=2, summary_max_chars=60))
    check("summary respects max chars", len(small[1].summary) <= 60, str(len(small[1].summary)))

    one_turn = analyze_contexts(ctx, CompactionSettings(keep_recent_turns=1, summary_max_chars=2000))
    check(
        "keep_recent_turns=1 summarizes all prior turns",
        one_turn[0].short_term_turns == 0
        and one_turn[0].older_turns == 6
        and one_turn[0].newly_summarized_turns == 6,
        str(one_turn[0]),
    )

    disabled = analyze_contexts(ctx, CompactionSettings(keep_recent_turns=2, summary_enabled=False))
    check("summary disabled leaves state empty", disabled[1].summary == "" and disabled[0].newly_summarized_turns == 0)

    prefix, groups = split_turns([{"role": "system", "content": "s"}, {"role": "user", "content": "u1"}, {"role": "assistant", "content": "a1"}])
    check("split_turns handles system prefix", len(prefix) == 1 and len(groups) == 1)

    stats4, state4 = analyze_contexts(None, settings)
    check("empty contexts is safe", stats4.before_messages == 0 and state4.summary == "")

    check("empty text token estimate is zero", estimate_text_tokens("") == 0)
    check("ascii token estimate", estimate_text_tokens("abcd") == 1)
    check("chinese token estimate", estimate_text_tokens("你好世界") == 2)
    check("emoji token estimate", estimate_text_tokens("😀") == 2)
    check(
        "message list token estimate includes text and media",
        estimate_context_tokens(
            [
                {"role": "user", "content": "abcd"},
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": "x"}},
                        {"type": "audio_url", "audio_url": {"url": "y"}},
                        {"type": "text", "text": "abcd"},
                    ],
                },
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{"function": {"name": "t", "arguments": "{}"}}],
                },
            ]
        )
        >= 1 + 765 + 500 + 1,
    )
    check("empty message list token estimate is zero", estimate_context_tokens(None) == 0)


def test_store() -> None:
    print("== store ==")
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "state.json"
        store = ContextStore(p)
        store.set_session("s1", summary="summary", sigs=["a", "b"], stats={"x": 1})
        check("store persists", p.exists())
        rec = store.get_session("s1")
        check("store roundtrip", rec["summary"] == "summary" and rec["sigs"] == ["a", "b"] and rec["stats"]["x"] == 1)
        store2 = ContextStore(p)
        check("reload reads persisted", store2.get_session("s1")["summary"] == "summary")
        check("reset existing returns true", store2.reset_session("s1"))
        check("reset missing returns false", not store2.reset_session("s1"))
        for i in range(5):
            store2.set_session(f"s{i}", summary=str(i))
        store3 = ContextStore(p, max_sessions=2)
        store3.set_session("new", summary="n")
        check("max_sessions trims", len(store3.all_sessions()) <= 2, str(store3.all_sessions().keys()))


def test_diary() -> None:
    print("== diary ==")
    raw = (
        "今天和主人一起吃了米饭，很开心。\n"
        "<knowledge_notes>插件噪声</knowledge_notes>\n"
        "<self>鲸鱼娘</self>\n"
        "【显式交代】这段不是日记\n"
    )
    cleaned = clean_diary_text(raw)
    check("clean keeps diary text", "米饭" in cleaned and "鲸鱼娘" in cleaned, cleaned)
    check("clean strips notes and plugin blocks", "显式交代" not in cleaned and "插件噪声" not in cleaned, cleaned)

    with tempfile.TemporaryDirectory() as td:
        plugin_data = Path(td) / "plugin_data"
        base = plugin_data / "astrbot_plugin_memory_diary"
        base.mkdir(parents=True)
        (base / "auto_diary_users.json").write_text(
            json.dumps({"users": {"10001": {"umo": "qq:GroupMessage:200", "name": "主人"}}}),
            encoding="utf-8",
        )
        archive_name = "diary_test.zip"
        with zipfile.ZipFile(base / archive_name, "w") as zf:
            zf.writestr("diaries/20261225.md", raw)
            zf.writestr("diaries/20261224.md", "前一天日记")
        (base / "diary_registry.json").write_text(
            json.dumps({"files": {archive_name: {"owner": "10001", "updated": "2026-12-25"}}}),
            encoding="utf-8",
        )
        root = plugin_data / "astrbot_plugin_context_manager"
        root.mkdir(parents=True)
        res = load_diary_for_user(root, sender_id="10001", umo="qq:GroupMessage:200")
        check("load diary matches sender", res.ok and "米饭" in res.text and "2026-12-25" in res.text, res.text + res.error)
        check("load diary truncates entries", len(res.entries) == 1)
        bad = load_diary_for_user(root, sender_id="99999", umo="qq:GroupMessage:200")
        check("fail closed for unknown sender (no UMO fallback)", not bad.ok and "未匹配" in bad.error, bad.text + bad.error)
        fixed = load_diary_for_user(root, configured_user_id="10001", max_chars=100)
        check("configured user reads diary and truncates", fixed.ok and len(fixed.text) <= 100, fixed.text)
        direct = read_diary_path(base / archive_name, max_entries=2)
        check("read_diary_path zip supports entries", direct.ok and len(direct.entries) == 2, str(direct.entries))
        missing = load_diary_for_user(root, sender_id="10001", diary_path="nonexistent.zip")
        check("missing custom diary path errors cleanly", not missing.ok and "不存在" in missing.error)


def main() -> int:
    test_engine()
    test_store()
    test_diary()
    print(f"\n结果：通过 {PASS}，失败 {FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
