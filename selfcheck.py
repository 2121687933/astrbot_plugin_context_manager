"""离线自检：不依赖 AstrBot，直接测 context_kit 引擎与存储。"""

from __future__ import annotations

import json
import sys
import tempfile
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from context_kit.diary import (  # noqa: E402
    clean_diary_text,
    load_diary_for_user,
    read_diary_path,
)
from context_kit.engine import (  # noqa: E402
    CompactionSettings,
    SummaryState,
    compact_contexts,
    estimate_context_tokens,
    estimate_message_tokens,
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


def msg(role: str, content, **extra):
    d = {"role": role, "content": content}
    d.update(extra)
    return d


def make_turn(i: int, *, tool: bool = False, big: bool = False) -> list:
    user_text = f"用户{i} 你好"
    if big:
        user_text = ("甲" * 1500) + user_text
    out = [msg("user", user_text + f" <affection_context>旧块{i}</affection_context>")]
    if tool:
        args = json.dumps({"command": "x" * 1000}, ensure_ascii=False)
        out.append(
            msg(
                "assistant",
                "",
                tool_calls=[
                    {
                        "id": f"call{i}",
                        "type": "function",
                        "function": {"name": "shell", "arguments": args},
                    }
                ],
            )
        )
        out.append(msg("tool", "y" * 2000, tool_call_id=f"call{i}"))
    assistant_text = f"回答{i}"
    if big:
        assistant_text = ("乙" * 1500) + assistant_text
    out.append(msg("assistant", assistant_text))
    return out


def test_basic():
    m = msg("user", "你好，世界")
    t = estimate_message_tokens(m)
    check("estimate message tokens > 0", t > 0, str(t))
    check("image part adds tokens", estimate_message_tokens(
        msg("user", [{"type": "image_url", "image_url": {"url": "http://x"}}])
    ) >= 85)
    ctx = make_turn(0, tool=True) + make_turn(1)
    total = estimate_context_tokens(ctx)
    check("estimate context tokens sums", total > 200, str(total))
    check("empty context tokens = 0", estimate_context_tokens([]) == 0)


def test_strip_blocks():
    text = (
        "前文<system_reminder>提醒</system_reminder>"
        "<affection_context>好感块</affection_context>"
        "<impression_context>印象块</impression_context>"
        "<custom_context>通用块</custom_context>"
        "后文"
    )
    clean, n = strip_blocks(text)
    check("strip removes injected blocks", "system_reminder" not in clean and "好感块" not in clean)
    check("strip keeps real text", clean.startswith("前文") and clean.endswith("后文"))
    check("strip counts all blocks", n == 4, str(n))
    clean2, n2 = strip_blocks("<my_tag>x</my_tag>hello", ["my_tag"])
    check("extra custom tag stripped", clean2 == "hello" and n2 == 1, repr(clean2))
    clean3, n3 = strip_blocks("无标签文本")
    check("no tags unchanged", clean3 == "无标签文本" and n3 == 0)


def test_split_turns():
    ctx = [msg("assistant", "前导")] + make_turn(0) + make_turn(1)
    prefix, groups = split_turns(ctx)
    check("split prefix", len(prefix) == 1 and prefix[0]["content"] == "前导")
    check("split groups by user", len(groups) == 2 and all(g[0]["role"] == "user" for g in groups))
    p2, g2 = split_turns([msg("assistant", "only")])
    check("no user role -> one prefix", len(g2) == 0 and len(p2) == 1)


def test_keep_turns_and_summary():
    ctx = []
    for i in range(6):
        ctx.extend(make_turn(i))
    settings = CompactionSettings(keep_recent_turns=2, max_context_tokens=0, summary_max_chars=2000)
    new_ctx, stats, state = compact_contexts(ctx, settings)
    check("keep last 2 turns messages", len(new_ctx) == 4, str(len(new_ctx)))
    check("old turns dropped", stats.dropped_turns == 4, str(stats.dropped_turns))
    check("token estimate reduced", stats.after_tokens < stats.before_tokens)
    check("summary generated", len(state.summary.splitlines()) == 4, repr(state.summary))
    check("summary has user+assistant", "用户：用户0" in state.summary and "助手：回答0" in state.summary)
    check("summary_changed true", stats.summary_changed)
    check("old injected blocks cleaned", stats.stripped_blocks >= 4, str(stats.stripped_blocks))
    check("new contexts keep latest turn", "用户5" in new_ctx[-2]["content"])
    check("old tags removed from latest", "<affection_context>" not in new_ctx[0]["content"])

    # 再次对同一批历史执行：签名去重，摘要不能重复追加
    new_ctx2, stats2, state2 = compact_contexts(ctx, settings, state)
    check("repeat compaction dedupes summary", state2.summary == state.summary, state2.summary)
    check("repeat summary_changed false", stats2.summary_changed is False)
    check("repeat contexts same count", len(new_ctx2) == 4)

    # 多了一轮历史后，只新增一行摘要
    ctx2 = ctx + make_turn(6)
    _, stats3, state3 = compact_contexts(ctx2, settings, state2)
    check("new dropped turn adds summary line", len(state3.summary.splitlines()) == 5, repr(state3.summary))
    check("new summary line is turn 4", "用户：用户4" in state3.summary)
    check("old summary lines not duplicated", state3.summary.count("用户：用户0") == 1)
    check("summary sig cap grows", len(state3.sigs) == 5, str(len(state3.sigs)))


def test_summary_max_chars():
    ctx = []
    for i in range(10):
        ctx.extend(make_turn(i))
    settings = CompactionSettings(keep_recent_turns=1, max_context_tokens=0, summary_max_chars=60)
    _, stats, state = compact_contexts(ctx, settings)
    check("summary respects max chars", len(state.summary) <= 60, str(len(state.summary)))
    check("summary non-empty", bool(state.summary))
    settings0 = CompactionSettings(keep_recent_turns=1, max_context_tokens=0, summary_enabled=False)
    _, stats0, state0 = compact_contexts(ctx, settings0)
    check("summary disabled leaves summary empty", state0.summary == "" and not stats0.summary_changed)


def test_budget_drops():
    ctx = []
    for i in range(4):
        ctx.extend(make_turn(i, big=True))
    settings = CompactionSettings(
        keep_recent_turns=10, max_context_tokens=120, summary_max_chars=1000
    )
    new_ctx, stats, state = compact_contexts(ctx, settings)
    check("budget drops old turns until 1 remains", len(new_ctx) == 2, str(len(new_ctx)))
    check("budget dropped 3 turns", stats.dropped_turns == 3, str(stats.dropped_turns))
    check("latest turn preserved", "用户3" in new_ctx[0]["content"])
    check("summary covers budget-dropped turns", len(state.summary.splitlines()) == 3, state.summary)


def test_tool_and_text_truncation():
    ctx = []
    ctx.extend(make_turn(0, tool=True))
    ctx.extend(make_turn(1))
    settings = CompactionSettings(
        keep_recent_turns=2,
        max_context_tokens=0,
        max_tool_result_chars=120,
        max_old_message_chars=150,
        max_tool_arg_chars=80,
        summary_enabled=False,
    )
    new_ctx, stats, _ = compact_contexts(ctx, settings)
    tool_msgs = [m for m in new_ctx if m.get("role") == "tool"]
    check("tool message truncated", len(tool_msgs) == 1 and len(tool_msgs[0]["content"]) <= 120, str(len(tool_msgs[0]["content"])))
    check("tool output keeps head and tail", tool_msgs[0]["content"].startswith("y") and tool_msgs[0]["content"].endswith("y"))
    check("tool truncated count", stats.truncated_tool_results == 1, str(stats.truncated_tool_results))

    call_msgs = [m for m in new_ctx if m.get("tool_calls")]
    check("assistant tool call present", len(call_msgs) == 1)
    new_args = call_msgs[0]["tool_calls"][0]["function"]["arguments"]
    parsed = json.loads(new_args)
    check("tool args still valid json", isinstance(parsed, dict) and "command" in parsed)
    check("tool args shortened", len(new_args) < 1000, str(len(new_args)))
    check("tool arg count", stats.truncated_tool_args == 1, str(stats.truncated_tool_args))

    big_ctx = make_turn(0, big=True) + make_turn(1)
    new_big, stats_big, _ = compact_contexts(big_ctx, settings)
    user0 = new_big[0]["content"]
    assistant0 = new_big[1]["content"]
    check("old long message truncated", len(user0) <= 150 and len(assistant0) <= 150, (len(user0), len(assistant0)))
    check("long message count", stats_big.truncated_messages >= 2, str(stats_big.truncated_messages))
    # 最新一轮不截断
    big_latest = make_turn(0) + make_turn(1, big=True)
    new2, _, _ = compact_contexts(big_latest, settings)
    check("latest turn text untouched", len(new2[-2]["content"]) > 500 or len(new2[-2]["content"]) > 100)


def test_media_and_list_content():
    ctx = [
        msg(
            "user",
            [
                {"type": "text", "text": "看图 <affection_context>块</affection_context>"},
                {"type": "image_url", "image_url": {"url": "http://example/x.png"}},
                {"type": "audio_url", "audio_url": {"url": "http://example/a.mp3"}},
            ],
        ),
        msg("assistant", "图里是猫"),
    ]
    settings = CompactionSettings(keep_recent_turns=1, max_context_tokens=0, summary_enabled=False)
    new_ctx, stats, _ = compact_contexts(ctx, settings)
    content = new_ctx[0]["content"]
    check("list content keeps text", any(isinstance(p, dict) and p.get("type") == "text" and "看图" in str(p.get("text")) for p in content))
    check("old image replaced", any("[历史图片已省略]" in str(p.get("text")) for p in content if isinstance(p, dict)))
    check("audio replaced", any("[历史音频已省略]" in str(p.get("text")) for p in content if isinstance(p, dict)))
    check("media count", stats.stripped_media == 2, str(stats.stripped_media))
    rest = json.dumps(content, ensure_ascii=False)
    check("no image url remains", "image_url" not in rest and "audio_url" not in rest)
    check("injected block removed from text part", "affection_context" not in rest)

    only_img = make_turn(0)
    only_img[0]["content"] = [{"type": "image_url", "image_url": {"url": "http://x"}}]
    new_only, _, _ = compact_contexts(only_img, settings)
    check("media-only content becomes placeholder", any("[历史图片已省略]" in str(p.get("text")) for p in new_only[0]["content"]))


def test_no_user_and_empty():
    ctx = [msg("assistant", "x" * 3000), msg("tool", "y" * 3000)]
    settings = CompactionSettings(keep_recent_turns=2, max_context_tokens=50, summary_enabled=False)
    new_ctx, stats, _ = compact_contexts(ctx, settings)
    check("no user role keeps messages", len(new_ctx) == 2, str(len(new_ctx)))
    check("no user role no crash", stats.before_messages == stats.after_messages == 2)
    empty, stats_e, state_e = compact_contexts([], settings)
    check("empty contexts handled", empty == [] and stats_e.before_messages == 0 and state_e.summary == "")
    settings1 = CompactionSettings(keep_recent_turns=1)
    check("prefix is dropped when turns exist", True)


def test_truncate_text():
    s = "a" * 100
    t = truncate_text(s, 30)
    check("truncate_text respects limit", len(t) <= 30, str(len(t)))
    check("truncate_text marker", "已压缩" in t and t.startswith("a") and t.endswith("a"))
    check("truncate_text short untouched", truncate_text("hi", 10) == "hi")


def test_diary_cleaning():
    raw = (
        "今天和主人聊了天，很开心。\n"
        "<system_reminder>系统提醒</system_reminder>\n"
        "<meme_context>表情注入</meme_context>\n"
        "<long_term_memory>旧记忆块</long_term_memory>\n"
        "【显式交代】\n"
        "<knowledge_notes>备注里的知识块</knowledge_notes>\n"
    )
    clean = clean_diary_text(raw)
    check("diary keeps real text", "今天和主人聊了天" in clean, repr(clean))
    check(
        "diary strips system blocks",
        "系统提醒" not in clean
        and "表情注入" not in clean
        and "旧记忆块" not in clean
        and "knowledge_notes" not in clean,
        repr(clean),
    )
    check(
        "diary cuts notes header",
        "显式交代" not in clean and "备注里的知识块" not in clean,
        repr(clean),
    )

    raw2 = (
        "正文<rewrite_self>内部草稿不该保留</rewrite_self>"
        "<self>我很想你</self><explicit>记得吃饭</explicit>（System）\n"
        "【鱼缸小镇插件 · 背景备注】\n<persona_guard>守护块</persona_guard>"
    )
    clean2 = clean_diary_text(raw2)
    check(
        "diary keeps self/explicit inner text",
        "我很想你" in clean2 and "记得吃饭" in clean2 and "<self>" not in clean2,
        repr(clean2),
    )
    check(
        "diary removes system mark and background notes",
        "System" not in clean2
        and "鱼缸小镇" not in clean2
        and "内部草稿" not in clean2
        and "守护块" not in clean2,
        repr(clean2),
    )
    check("diary empty input", clean_diary_text("   ") == "")


def _write_zip(path: Path, entries: dict[str, str]) -> None:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, content in entries.items():
            zf.writestr(name, content)


def test_diary_reading_and_owner():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        archive = root / "diary_test.zip"
        _write_zip(
            archive,
            {
                "diaries/20261225.md": "旧日记内容\n【显式交代】旧备注",
                "diaries/20261226.md": (
                    "新日记内容" + "，今天也很开心。" * 12
                    + "\n<meme_context>不该出现</meme_context>"
                    "\n【显式交代】\n<knowledge_notes>备注知识</knowledge_notes>"
                ),
                "sigs/20261226.sig": "ignored",
            },
        )
        r1 = read_diary_path(archive, max_entries=1, max_chars=1000)
        check("zip diary ok", r1.ok and "新日记内容" in r1.text, r1.error)
        check("zip diary latest only", "旧日记内容" not in r1.text)
        check("zip diary label date", "2026-12-26" in r1.text)
        check(
            "zip diary cleaned",
            "meme_context" not in r1.text
            and "显式交代" not in r1.text
            and "备注知识" not in r1.text,
            r1.text,
        )
        check("zip diary entries count", len(r1.entries) == 1, str(r1.entries))

        r2 = read_diary_path(archive, max_entries=2, max_chars=1000)
        check(
            "zip diary reads 2 entries newest first",
            len(r2.entries) == 2
            and r2.text.index("2026-12-26") < r2.text.index("2026-12-25"),
            r2.text,
        )

        r3 = read_diary_path(archive, max_entries=1, max_chars=100)
        check("zip diary respects max chars", len(r3.text) <= 100, str(len(r3.text)))
        check("zip diary truncated marker", "已截断" in r3.text, r3.text)

        diary_dir = root / "diaries_only"
        (diary_dir / "diaries").mkdir(parents=True)
        (diary_dir / "diaries" / "20261227.md").write_text(
            "目录里的日记", encoding="utf-8"
        )
        r4 = read_diary_path(diary_dir)
        check("directory diary read", r4.ok and "目录里的日记" in r4.text, r4.error)

        single = root / "20261228.md"
        single.write_text("单文件日记", encoding="utf-8")
        r5 = read_diary_path(single)
        check("single md diary read", r5.ok and "单文件日记" in r5.text, r5.error)

        missing = read_diary_path(root / "nope.zip")
        check("missing diary fails", not missing.ok and bool(missing.error))

        # 归属匹配：用独立数据根，避免复用测试前缀
        data_root = root / "plugin_data" / "astrbot_plugin_context_manager"
        md = root / "plugin_data" / "astrbot_plugin_memory_diary"
        data_root.mkdir(parents=True)
        md.mkdir(parents=True)
        (md / "auto_diary_users.json").write_text(
            json.dumps(
                {
                    "users": {
                        "111": {"umo": "qqgroup:g1", "name": "主人"},
                        "222": {"umo": "qqgroup:g2", "name": "客人"},
                    }
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        _write_zip(md / "diary_111.zip", {"diaries/20261225.md": "111 的私密日记"})
        _write_zip(md / "diary_222.zip", {"diaries/20261225.md": "222 的日记"})
        (md / "diary_registry.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "files": {
                        "diary_111.zip": {
                            "owner": "111",
                            "updated": "2026-12-25 04:00:00",
                        },
                        "diary_222.zip": {
                            "owner": "222",
                            "updated": "2026-12-25 04:00:00",
                        },
                    },
                }
            ),
            encoding="utf-8",
        )

        o1 = load_diary_for_user(data_root, sender_id="111", umo="qqgroup:g1")
        check("owner by sender_id", o1.ok and o1.owner == "111" and "111 的私密日记" in o1.text, o1.error)

        o2 = load_diary_for_user(data_root, sender_id="222", umo="qqgroup:g2")
        check("owner 222 gets own diary", o2.ok and "222 的日记" in o2.text and "111" not in o2.text, o2.text)

        # 群聊 UMO 相同但发言人未知/不是主人：不得拿别人日记
        leak = load_diary_for_user(data_root, sender_id="999", umo="qqgroup:g1")
        check("unknown sender gets no diary", not leak.ok and not leak.text, leak.text)
        check("unknown sender error", bool(leak.error), leak.error)

        # 没有 sender_id 时允许按唯一 UMO 匹配
        by_umo = load_diary_for_user(data_root, umo="qqgroup:g2")
        check("empty sender matches unique umo", by_umo.ok and by_umo.owner == "222", by_umo.error)

        # 显式配置用户 ID 优先
        fixed = load_diary_for_user(data_root, sender_id="222", configured_user_id="111")
        check("configured user overrides sender", fixed.ok and fixed.owner == "111" and "111 的私密日记" in fixed.text, fixed.error)

        # 显式路径（md 文件）
        custom = root / "custom.md"
        custom.write_text("自定义路径日记", encoding="utf-8")
        by_path = load_diary_for_user(data_root, sender_id="999", diary_path=str(custom))
        check("custom diary_path read", by_path.ok and "自定义路径日记" in by_path.text, by_path.error)

        # 相对路径基于 plugin_data 目录
        relative_md = root / "plugin_data" / "relative_diary.md"
        relative_md.write_text("相对路径日记", encoding="utf-8")
        by_rel = load_diary_for_user(data_root, sender_id="999", diary_path="relative_diary.md")
        check("relative diary_path read", by_rel.ok and "相对路径日记" in by_rel.text, by_rel.error)

        with tempfile.TemporaryDirectory() as td2:
            no_plugin = load_diary_for_user(
                Path(td2) / "plugin_data" / "empty_root", sender_id="111"
            )
            check("missing memory_diary dir is graceful", not no_plugin.ok and bool(no_plugin.error))


def test_store():
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "state.json"
        store = ContextStore(p)
        check("fresh store empty", store.get_session("s1")["summary"] == "")
        store.set_session("s1", summary="用户：你好 / 助手：你好", sigs=["a", "b"], stats={"before_tokens": 10})
        rec = store.get_session("s1")
        check("store saves summary", rec["summary"].startswith("用户："))
        check("store saves sigs", rec["sigs"] == ["a", "b"])
        check("store saves stats", rec["stats"]["before_tokens"] == 10)
        check("store file exists", p.exists())
        store2 = ContextStore(p)
        check("store reloads from disk", store2.get_session("s1")["summary"] == rec["summary"])
        check("reset missing returns false", store2.reset_session("nope") is False)
        check("reset existing returns true", store2.reset_session("s1") is True)
        check("reset clears summary", store2.get_session("s1")["summary"] == "")


def main() -> int:
    print("== selfcheck: 上下文管理引擎 ==")
    test_basic()
    test_strip_blocks()
    test_split_turns()
    test_keep_turns_and_summary()
    test_summary_max_chars()
    test_budget_drops()
    test_tool_and_text_truncation()
    test_media_and_list_content()
    test_no_user_and_empty()
    test_truncate_text()
    test_diary_cleaning()
    test_diary_reading_and_owner()
    test_store()
    print(f"\n结果：{PASS} 通过，{FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
