"""冒烟测试：造最小的 AstrBot 桩，验证 main.py 的钩子/命令/配置接线。"""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
import tempfile
import types
import zipfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent
PARENT = ROOT.parent
TMP = tempfile.TemporaryDirectory()
DATA_ROOT = Path(TMP.name) / "plugin_data"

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


def _make_stubs() -> None:
    astrbot = types.ModuleType("astrbot")
    astrbot.__path__ = []  # type: ignore[attr-defined]
    api = types.ModuleType("astrbot.api")

    class _Logger:
        def warning(self, *a, **k):
            pass

        def info(self, *a, **k):
            pass

        def debug(self, *a, **k):
            pass

        def error(self, *a, **k):
            pass

    api.logger = _Logger()
    event_mod = types.ModuleType("astrbot.api.event")

    class AstrMessageEvent:
        pass

    class _Filter:
        def on_llm_request(self, priority: int = 0):
            def deco(fn):
                fn._llm_priority = priority
                return fn

            return deco

        def regex(self, pattern: str):
            def deco(fn):
                fn._regex = pattern
                return fn

            return deco

        def command(self, *args, **kwargs):
            def deco(fn):
                return fn

            return deco

    event_mod.AstrMessageEvent = AstrMessageEvent
    event_mod.filter = _Filter()

    star_mod = types.ModuleType("astrbot.api.star")

    class Context:
        pass

    class Star:
        def __init__(self, context=None):
            self._super_context = context

    def register(*args, **kwargs):
        def deco(cls):
            cls._reg = args
            return cls

        return deco

    class StarTools:
        @staticmethod
        def get_data_dir(name="", *args, **kwargs):
            p = DATA_ROOT / (name or "plugin")
            p.mkdir(parents=True, exist_ok=True)
            return p

        @staticmethod
        def get_astrbot_data_path():
            return Path(TMP.name)

    star_mod.Context = Context
    star_mod.Star = Star
    star_mod.register = register
    star_mod.StarTools = StarTools

    sys.modules["astrbot"] = astrbot
    sys.modules["astrbot.api"] = api
    sys.modules["astrbot.api.event"] = event_mod
    sys.modules["astrbot.api.star"] = star_mod


class FakeEvent:
    def __init__(self, umo="qqgroup:10001", admin=False, sender_id=""):
        self.unified_msg_origin = umo
        self._admin = admin
        self.sender_id = sender_id
        self.stopped = False

    def get_sender_id(self):
        return self.sender_id

    def is_admin(self):
        return self._admin

    def stop_event(self):
        self.stopped = True

    def plain_result(self, text):
        return SimpleNamespace(text=text)


def _make_contexts(n: int = 6) -> list:
    ctx = []
    for i in range(n):
        ctx.append(
            {
                "role": "user",
                "content": f"用户{i}的问题 <affection_context>旧注入{i}</affection_context>",
            }
        )
        ctx.append({"role": "assistant", "content": f"助手{i}的回答"})
    return ctx


async def _collect(agen):
    return [x async for x in agen]


async def test_hook_and_commands(plugin_mod):
    cfg = {
        "enabled": True,
        "keep_recent_turns": 2,
        "max_context_tokens": 0,
        "summary_max_chars": 2000,
        "log_compactions": False,
    }
    plugin = plugin_mod.ContextManagerPlugin(context=None, config=cfg)
    event = FakeEvent("qqgroup:10001", admin=False)
    req = SimpleNamespace(
        contexts=_make_contexts(6),
        system_prompt="BASE_SYSTEM_PROMPT",
        session_id="req-session-ignored-when-umo",
    )
    await plugin.on_llm_request(event, req)

    check("hook trims to last 2 turns", len(req.contexts) == 4, str(len(req.contexts)))
    check("hook keeps latest turn", req.contexts[-2]["content"].startswith("用户5"), req.contexts[-2]["content"])
    check("hook removes injected blocks", all("affection_context" not in json.dumps(m, ensure_ascii=False) for m in req.contexts))
    check(
        "hook injects summary into system_prompt",
        req.system_prompt.startswith("BASE_SYSTEM_PROMPT")
        and "<context_manager_summary>" in req.system_prompt
        and "用户：用户0" in req.system_prompt,
        req.system_prompt,
    )

    session_dir = plugin.data_dir
    state_file = session_dir / "state.json"
    check("state.json persisted", state_file.exists())
    state = json.loads(state_file.read_text(encoding="utf-8"))
    rec = state["sessions"][event.unified_msg_origin]
    check("stored summary", rec["summary"].startswith("用户："))
    check("stored stats", rec["stats"]["dropped_turns"] == 4, str(rec["stats"]))

    # 同一会话第二次请求：摘要不重复
    req2 = SimpleNamespace(contexts=_make_contexts(6), system_prompt="BASE", session_id="x")
    await plugin.on_llm_request(FakeEvent("qqgroup:10001"), req2)
    check(
        "summary block not duplicated across requests",
        req2.system_prompt.count("<context_manager_summary>") == 1,
        req2.system_prompt,
    )
    rec2 = json.loads(state_file.read_text(encoding="utf-8"))["sessions"][event.unified_msg_origin]
    check("summary not duplicated in store", rec2["summary"].count("用户：用户0") == 1, rec2["summary"])

    # 状态命令
    status_msgs = await _collect(plugin.cmd_status(FakeEvent("qqgroup:10001")))
    text = status_msgs[0].text
    check("status command returns plain result", len(status_msgs) == 1)
    check("status shows stats", "上一次请求" in text and "丢轮 4" in text and "摘要" in text, text)
    check("status event stopped", FakeEvent("x").stopped is False)

    # 非管理员重置被拒
    deny_msgs = await _collect(plugin.cmd_reset(FakeEvent("qqgroup:10001", admin=False)))
    check("non-admin reset rejected", "管理员" in deny_msgs[0].text, deny_msgs[0].text)
    rec3 = plugin.store.get_session("qqgroup:10001")
    check("rejected reset keeps summary", bool(rec3["summary"]))

    # 管理员重置成功
    ok_msgs = await _collect(plugin.cmd_reset(FakeEvent("qqgroup:10001", admin=True)))
    check("admin reset succeeds", "已清空" in ok_msgs[0].text, ok_msgs[0].text)
    check("reset clears summary", plugin.store.get_session("qqgroup:10001")["summary"] == "")

    # 帮助命令
    help_msgs = await _collect(plugin.cmd_help(FakeEvent("qqgroup:10001")))
    check("help lists commands", "/上下文管理" in help_msgs[0].text and "/上下文重置" in help_msgs[0].text)

    # 重置后新会话状态
    empty_status = await _collect(plugin.cmd_status(FakeEvent("qqgroup:none")))
    check("status for fresh session", "还没有" in empty_status[0].text, empty_status[0].text)


async def test_disabled_and_extra_tags(plugin_mod):
    plugin = plugin_mod.ContextManagerPlugin(
        context=None,
        config={"enabled": False, "keep_recent_turns": 1},
    )
    req = SimpleNamespace(contexts=_make_contexts(4), system_prompt="S", session_id="x")
    before = req.system_prompt
    await plugin.on_llm_request(FakeEvent("qqgroup:off"), req)
    check("disabled plugin leaves contexts untouched", len(req.contexts) == 8)
    check("disabled plugin leaves system_prompt untouched", req.system_prompt == before)

    plugin2 = plugin_mod.ContextManagerPlugin(
        context=None,
        config={
            "enabled": True,
            "keep_recent_turns": 1,
            "max_context_tokens": 0,
            "extra_strip_tags": "my_tag, other_tag",
            "summary_enabled": False,
            "reset_admin_only": False,
        },
    )
    ctx = [
        {
            "role": "user",
            "content": "正文<my_tag>额外块</my_tag><other_tag>x</other_tag><affection_context>y</affection_context>",
        },
        {"role": "assistant", "content": "答"},
    ]
    req2 = SimpleNamespace(contexts=ctx, system_prompt="S", session_id="x")
    await plugin2.on_llm_request(FakeEvent("qqgroup:extra"), req2)
    merged = json.dumps(req2.contexts, ensure_ascii=False)
    check("extra_strip_tags cleaned", "my_tag" not in merged and "other_tag" not in merged and "affection_context" not in merged)
    check("extra_strip_tags keeps real text", "正文" in merged)

    msgs = await _collect(plugin2.cmd_reset(FakeEvent("qqgroup:extra", admin=False)))
    check("reset_admin_only false allows reset", "已清空" in msgs[0].text or "没有" in msgs[0].text, msgs[0].text)


async def test_config_clamping(plugin_mod):
    plugin = plugin_mod.ContextManagerPlugin(
        context=None,
        config={
            "keep_recent_turns": 0,
            "max_tool_result_chars": 1,
            "max_old_message_chars": 1,
            "summary_max_chars": 1,
            "max_context_tokens": -5,
            "diary_max_chars": 1,
            "diary_max_entries": 100,
        },
    )
    s = plugin._settings()
    check("keep_recent_turns clamped to >=1", s.keep_recent_turns == 1)
    check("max_context_tokens clamped to >=0", s.max_context_tokens == 0)
    check("summary_max_chars clamped", s.summary_max_chars == 100)
    check("diary_max_chars clamped", plugin._diary_max_chars() == 100)
    check("diary_max_entries clamped", plugin._diary_max_entries() == 20)


def _write_zip(path: Path, entries: dict[str, str]) -> None:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, content in entries.items():
            zf.writestr(name, content)


async def test_diary_three_layers(plugin_mod):
    memory_dir = DATA_ROOT / "astrbot_plugin_memory_diary"
    memory_dir.mkdir(parents=True, exist_ok=True)
    (memory_dir / "auto_diary_users.json").write_text(
        json.dumps(
            {
                "users": {
                    "u1": {"umo": "qqgroup:diary1", "name": "主人"},
                    "u2": {"umo": "qqgroup:diary2", "name": "客人"},
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    _write_zip(
        memory_dir / "diary_u1.zip",
        {
            "diaries/20261225.md": "更早的旧日记",
            "diaries/20261226.md": (
                "主人今天和机器人聊了天。\n"
                "<meme_context>不该出现的表情块</meme_context>\n"
                "【显式交代】\n<knowledge_notes>备注知识块</knowledge_notes>"
            ),
        },
    )
    _write_zip(
        memory_dir / "diary_u2.zip",
        {"diaries/20261226.md": "这是客人的日记内容。"},
    )
    (memory_dir / "diary_registry.json").write_text(
        json.dumps(
            {
                "version": 1,
                "files": {
                    "diary_u1.zip": {
                        "owner": "u1",
                        "updated": "2026-12-26 04:00:00",
                    },
                    "diary_u2.zip": {
                        "owner": "u2",
                        "updated": "2026-12-26 04:00:00",
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    check(
        "hook priority runs after memory_diary",
        getattr(plugin_mod.ContextManagerPlugin.on_llm_request, "_llm_priority", None)
        == -100,
    )

    cfg = {
        "enabled": True,
        "keep_recent_turns": 2,
        "max_context_tokens": 0,
        "summary_max_chars": 1000,
        "log_compactions": False,
        "diary_enabled": True,
        "diary_max_entries": 1,
        "diary_max_chars": 500,
    }
    plugin = plugin_mod.ContextManagerPlugin(context=None, config=cfg)
    old_part = SimpleNamespace(
        text="<memory_diary>\n旧的原始日记注入\n</memory_diary>", temp=True
    )
    other_part = SimpleNamespace(text="普通临时内容", temp=True)
    req = SimpleNamespace(
        contexts=_make_contexts(3),
        system_prompt="BASE\n\n<memory_diary>系统提示里的旧注入</memory_diary>",
        extra_user_content_parts=[old_part, other_part],
        session_id="req-x",
    )
    event = FakeEvent("qqgroup:diary1", sender_id="u1")
    await plugin.on_llm_request(event, req)
    sp = req.system_prompt
    check(
        "diary injected once into system_prompt",
        sp.count("<memory_diary>") == 1
        and "主人今天和机器人聊了天" in sp
        and "旧的原始日记注入" not in sp
        and "系统提示里的旧注入" not in sp,
        sp,
    )
    check(
        "diary latest entry only",
        "更早的旧日记" not in sp and "2026-12-26" in sp,
        sp,
    )
    check(
        "diary noise cleaned in prompt",
        "meme_context" not in sp
        and "显式交代" not in sp
        and "备注知识块" not in sp,
        sp,
    )
    parts = req.extra_user_content_parts
    check(
        "old memory_diary user part removed",
        all("memory_diary" not in getattr(p, "text", "") for p in parts),
    )
    check(
        "other temp user part kept",
        any("普通临时内容" in getattr(p, "text", "") for p in parts),
    )
    rec = plugin.store.get_session("qqgroup:diary1")
    stats = rec["stats"]
    check(
        "diary stats saved",
        stats.get("diary_injected") is True
        and stats.get("diary_entries") == 1
        and stats.get("diary_chars", 0) > 0,
        str(stats),
    )

    status_msgs = await _collect(plugin.cmd_status(event))
    text = status_msgs[0].text
    check(
        "status shows all three layers",
        "短期上下文" in text and "长期摘要" in text and "日记：已注入" in text,
        text,
    )

    # u2 只读自己的日记
    req2 = SimpleNamespace(contexts=_make_contexts(2), system_prompt="BASE", session_id="y")
    await plugin.on_llm_request(FakeEvent("qqgroup:diary2", sender_id="u2"), req2)
    check(
        "other user gets own diary only",
        "这是客人的日记内容" in req2.system_prompt
        and "主人今天和机器人聊了天" not in req2.system_prompt,
        req2.system_prompt,
    )

    # 未知发言人即使在同一群也不得拿群主的日记；原有注入保持不变
    req3 = SimpleNamespace(
        contexts=_make_contexts(2),
        system_prompt="BASE\n<memory_diary>原样保留</memory_diary>",
        extra_user_content_parts=[
            SimpleNamespace(text="<memory_diary>原样保留的临时块</memory_diary>")
        ],
        session_id="z",
    )
    await plugin.on_llm_request(FakeEvent("qqgroup:diary1", sender_id="999"), req3)
    check(
        "unknown sender no diary injection and old kept",
        "原样保留" in req3.system_prompt
        and "主人今天和机器人聊了天" not in req3.system_prompt
        and req3.system_prompt.count("<memory_diary>") == 1
        and any(
            "原样保留的临时块" in getattr(p, "text", "")
            for p in req3.extra_user_content_parts
        ),
        req3.system_prompt,
    )
    rec3 = plugin.store.get_session("qqgroup:diary1")
    check("unknown sender stats no diary", rec3["stats"].get("diary_injected") is False)

    # 关闭日记读取：不动原有 memory_diary 注入
    plugin_off = plugin_mod.ContextManagerPlugin(
        context=None,
        config={**cfg, "diary_enabled": False},
    )
    req4 = SimpleNamespace(
        contexts=_make_contexts(2),
        system_prompt="BASE\n<memory_diary>关闭时保留</memory_diary>",
        session_id="w",
    )
    await plugin_off.on_llm_request(
        FakeEvent("qqgroup:diary1", sender_id="u1"), req4
    )
    check(
        "diary disabled preserves original injection",
        req4.system_prompt.count("<memory_diary>") == 1
        and "关闭时保留" in req4.system_prompt
        and "主人今天和机器人聊了天" not in req4.system_prompt,
        req4.system_prompt,
    )

    # 固定 diary_user_id 时优先读取指定用户日记
    plugin_fixed = plugin_mod.ContextManagerPlugin(
        context=None,
        config={**cfg, "diary_user_id": "u1"},
    )
    req5 = SimpleNamespace(contexts=_make_contexts(2), system_prompt="BASE", session_id="v")
    await plugin_fixed.on_llm_request(
        FakeEvent("qqgroup:diary2", sender_id="u2"), req5
    )
    check(
        "fixed diary_user_id overrides sender",
        "主人今天和机器人聊了天" in req5.system_prompt
        and "这是客人的日记内容" not in req5.system_prompt,
        req5.system_prompt,
    )


def main() -> int:
    print("== smoke_test: 上下文管理插件接线 ==")
    _make_stubs()
    sys.path.insert(0, str(PARENT))
    plugin_mod = importlib.import_module("astrbot_plugin_context_manager.main")
    check("plugin registered class", hasattr(plugin_mod, "ContextManagerPlugin"))
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(test_hook_and_commands(plugin_mod))
        loop.run_until_complete(test_disabled_and_extra_tags(plugin_mod))
        loop.run_until_complete(test_config_clamping(plugin_mod))
        loop.run_until_complete(test_diary_three_layers(plugin_mod))
    finally:
        loop.close()
        TMP.cleanup()
    print(f"\n结果：{PASS} 通过，{FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
