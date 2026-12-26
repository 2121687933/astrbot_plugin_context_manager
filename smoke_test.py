"""冒烟测试：造最小的 AstrBot 桩，验证 main.py 的钩子/命令/配置接线。"""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
import tempfile
import types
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
    def __init__(self, umo="qqgroup:10001", admin=False):
        self.unified_msg_origin = umo
        self._admin = admin
        self.stopped = False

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
        },
    )
    s = plugin._settings()
    check("keep_recent_turns clamped to >=1", s.keep_recent_turns == 1)
    check("max_context_tokens clamped to >=0", s.max_context_tokens == 0)
    check("summary_max_chars clamped", s.summary_max_chars == 100)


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
    finally:
        loop.close()
        TMP.cleanup()
    print(f"\n结果：{PASS} 通过，{FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
