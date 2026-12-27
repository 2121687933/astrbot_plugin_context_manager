"""冒烟测试：造最小 AstrBot 桩，验证 v1.3.0 上下文管理与用量指令。"""

from __future__ import annotations

import asyncio
import copy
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


class FakeTextPart:
    def __init__(self, text: str):
        self.type = "text"
        self.text = text
        self._no_save = False

    def mark_as_temp(self):
        self._no_save = True
        return self


def _make_stubs() -> None:
    astrbot = types.ModuleType("astrbot")
    astrbot.__path__ = []  # type: ignore[attr-defined]
    api = types.ModuleType("astrbot.api")

    class _Logger:
        def __init__(self):
            self.records: list[str] = []

        def warning(self, *a, **k):
            self.records.append(" ".join(str(x) for x in a))

        def info(self, *a, **k):
            self.records.append(" ".join(str(x) for x in a))

        def debug(self, *a, **k):
            pass

        def error(self, *a, **k):
            self.records.append(" ".join(str(x) for x in a))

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

    core = types.ModuleType("astrbot.core")
    core.__path__ = []  # type: ignore[attr-defined]
    agent = types.ModuleType("astrbot.core.agent")
    agent.__path__ = []  # type: ignore[attr-defined]
    message = types.ModuleType("astrbot.core.agent.message")
    message.TextPart = FakeTextPart
    sys.modules["astrbot.core"] = core
    sys.modules["astrbot.core.agent"] = agent
    sys.modules["astrbot.core.agent.message"] = message


class FakeConfig(dict):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.saved = 0

    async def save_config_async(self):
        self.saved += 1
        return True


class FakeContext:
    def __init__(self, conf):
        self.conf = conf
        self.provider = None
        self.conversation_manager = None

    def get_config(self, umo=None):
        return self.conf

    async def get_using_provider_async(self, umo=None, **kwargs):
        return self.provider


class FakeProvider:
    def __init__(self, max_tokens=1000000, model="deepseek/deepseek-flash"):
        self.provider_config = {
            "model": model,
            "max_context_tokens": max_tokens,
        }


class FakeConversation:
    def __init__(self, history=None, token_usage=0):
        self.history = json.dumps(history or [], ensure_ascii=False)
        self.token_usage = token_usage


class FakeConversationManager:
    def __init__(self, conversation=None):
        self.conversation = conversation

    async def get_curr_conversation_id(self, umo):
        return "cid" if self.conversation is not None else None

    async def get_conversation(self, umo, cid):
        return self.conversation


class FakeEvent:
    def __init__(self, umo="qqgroup:10001", admin=False, sender_id="", message_str=""):
        self.unified_msg_origin = umo
        self._admin = admin
        self.sender_id = sender_id
        self.message_str = message_str
        self.stopped = False

    def get_sender_id(self):
        return self.sender_id

    def is_admin(self):
        return self._admin

    def stop_event(self):
        self.stopped = True

    def plain_result(self, text):
        return SimpleNamespace(text=text)


def _make_contexts(n: int = 6) -> list[dict]:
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


def _setup_diary() -> None:
    base = DATA_ROOT / "astrbot_plugin_memory_diary"
    base.mkdir(parents=True, exist_ok=True)
    (base / "auto_diary_users.json").write_text(
        json.dumps({"users": {"10001": {"umo": "qqgroup:10001", "name": "主人"}}}),
        encoding="utf-8",
    )
    raw = (
        "今天和主人一起吃了米饭，很开心。\n"
        "<knowledge_notes>插件噪声</knowledge_notes>\n"
        "<self>鲸鱼娘</self>\n"
        "【显式交代】运行资料\n"
    )
    with zipfile.ZipFile(base / "diary_test.zip", "w") as zf:
        zf.writestr("diaries/20261225.md", raw)
    (base / "diary_registry.json").write_text(
        json.dumps({"files": {"diary_test.zip": {"owner": "10001", "updated": "2026-12-25"}}}),
        encoding="utf-8",
    )


def _part_text(part) -> str:
    if isinstance(part, dict):
        return str(part.get("text") or "")
    return str(getattr(part, "text", "") or "")


async def _collect(agen):
    return [x async for x in agen]


def _new_plugin(plugin_mod, conf):
    astr_conf = FakeConfig(
        {
            "agent": {
                "config": {
                    "compression": {
                        "max_turns": -1,
                        "trim_turns": 1,
                        "overflow_strategy": "llm_compress",
                    }
                }
            }
        }
    )
    context = FakeContext(astr_conf)
    plugin = plugin_mod.ContextManagerPlugin(context=context, config=conf)
    return plugin, context


async def test_read_only_hook(plugin_mod) -> None:
    print("== 只读钩子与增量摘要 ==")
    cfg = {
        "enabled": True,
        "keep_recent_turns": 2,
        "summary_max_chars": 2000,
        "diary_enabled": False,
        "log_compactions": False,
    }
    plugin, ctx = _new_plugin(plugin_mod, cfg)
    event = FakeEvent("qqgroup:10001", sender_id="10001")
    req = SimpleNamespace(
        contexts=_make_contexts(6),
        system_prompt="BASE_SYSTEM_PROMPT",
        extra_user_content_parts=[FakeTextPart("已有提示")],
        session_id="req-session-ignored",
    )
    before_ctx = copy.deepcopy(req.contexts)
    before_sys = req.system_prompt
    await plugin.on_llm_request(event, req)

    check("hook does not touch req.contexts", req.contexts == before_ctx)
    check("hook does not touch system_prompt", req.system_prompt == before_sys)
    check("hook appends exactly one temporary summary part", len(req.extra_user_content_parts) == 2)
    summary_part = req.extra_user_content_parts[-1]
    summary_text = _part_text(summary_part)
    check(
        "summary part has long-term summary",
        "<context_manager_summary>" in summary_text
        and "用户：用户0" in summary_text
        and "用户5" not in summary_text,
        summary_text,
    )
    check("summary part is marked temporary", getattr(summary_part, "_no_save", False) is True)
    check("existing extra part is untouched", _part_text(req.extra_user_content_parts[0]) == "已有提示")

    rec = plugin.store.get_session(event.unified_msg_origin)
    check("stored summary exists", rec["summary"].count("用户：用户0") == 1, rec["summary"])
    check(
        "stored stats counts old turns",
        rec["stats"]["short_term_turns"] == 1 and rec["stats"]["older_turns"] == 5,
        str(rec["stats"]),
    )
    check("stored stats says summary injected", rec["stats"]["summary_injected"] is True)

    req2 = SimpleNamespace(
        contexts=_make_contexts(6),
        system_prompt="BASE",
        extra_user_content_parts=[],
        session_id="x",
    )
    await plugin.on_llm_request(FakeEvent("qqgroup:10001", sender_id="10001"), req2)
    check("second request still marks summary injected", len(req2.extra_user_content_parts) == 1)
    rec2 = plugin.store.get_session(event.unified_msg_origin)
    check("summary not duplicated in store", rec2["summary"].count("用户：用户0") == 1, rec2["summary"])
    check("second request newly summarized 0", rec2["stats"]["newly_summarized_turns"] == 0)

    # 已有摘要标签时不重复追加
    req3 = SimpleNamespace(
        contexts=_make_contexts(6),
        system_prompt="BASE",
        extra_user_content_parts=[FakeTextPart("<context_manager_summary>已有</context_manager_summary>")],
    )
    await plugin.on_llm_request(FakeEvent("qqgroup:10001", sender_id="10001"), req3)
    check("existing summary tag prevents duplicate", len(req3.extra_user_content_parts) == 1)


async def test_diary_and_three_layers(plugin_mod) -> None:
    print("== 日记读取与去重 ==")
    _setup_diary()
    cfg = {
        "enabled": True,
        "keep_recent_turns": 2,
        "summary_max_chars": 2000,
        "diary_enabled": True,
        "log_compactions": False,
    }
    plugin, ctx = _new_plugin(plugin_mod, cfg)
    event = FakeEvent("qqgroup:10001", sender_id="10001")
    req = SimpleNamespace(
        contexts=_make_contexts(6),
        system_prompt="BASE",
        extra_user_content_parts=[],
    )
    await plugin.on_llm_request(event, req)
    texts = [_part_text(p) for p in req.extra_user_content_parts]
    diary_parts = [t for t in texts if "<memory_diary>" in t]
    check("summary and diary both appended as tail temp parts", len(texts) == 2 and len(diary_parts) == 1, texts)
    check("diary content cleaned", "米饭" in diary_parts[0] and "插件噪声" not in diary_parts[0] and "显式交代" not in diary_parts[0], diary_parts[0])
    check("diary part temporary", all(getattr(p, "_no_save", False) for p in req.extra_user_content_parts))
    rec = plugin.store.get_session(event.unified_msg_origin)
    check("diary stats injected", rec["stats"]["diary_injected"] is True and rec["stats"]["diary_chars"] > 0)

    # memory_diary 插件已注入：不删除、不重复（换新会话，避免沿用上一个会话的长期摘要）
    existing = FakeTextPart("<memory_diary>原有日记块</memory_diary>")
    req2 = SimpleNamespace(
        contexts=_make_contexts(1),
        system_prompt="BASE",
        extra_user_content_parts=[existing],
    )
    await plugin.on_llm_request(FakeEvent("qqgroup:10002", sender_id="10001"), req2)
    check("existing diary block preserved", _part_text(req2.extra_user_content_parts[0]) == "<memory_diary>原有日记块</memory_diary>")
    check("existing diary not duplicated", len(req2.extra_user_content_parts) == 1)
    rec2 = plugin.store.get_session("qqgroup:10002")
    check("stats record diary_existing", rec2["stats"]["diary_existing"] is True and rec2["stats"]["diary_injected"] is False)

    # 未知发言人同一群：fail closed，不注入日记
    req3 = SimpleNamespace(contexts=_make_contexts(2), system_prompt="BASE", extra_user_content_parts=[])
    await plugin.on_llm_request(FakeEvent("qqgroup:10001", sender_id="99999"), req3)
    check("unknown sender does not get diary", all("<memory_diary>" not in _part_text(p) for p in req3.extra_user_content_parts))
    rec3 = plugin.store.get_session("qqgroup:10001")
    check("unknown sender stats records diary error", "未匹配" in rec3["stats"].get("diary_error", ""), str(rec3["stats"]))


async def test_commands_and_native_config(plugin_mod) -> None:
    print("== 命令与原生配置应用 ==")
    cfg = {
        "enabled": True,
        "keep_recent_turns": 2,
        "diary_enabled": False,
        "log_compactions": False,
        "reset_admin_only": True,
    }
    plugin, ctx = _new_plugin(plugin_mod, cfg)
    status = await _collect(plugin.cmd_status(FakeEvent("qqgroup:10001", message_str="/上下文管理")))
    check("status command returns plain result", len(status) == 1)
    check("status warns native compression not enabled", "未启用" in status[0].text and "上下文管理 应用" in status[0].text, status[0].text)

    denied = await _collect(plugin.cmd_status(FakeEvent("qqgroup:10001", admin=False, message_str="/上下文管理 应用")))
    check("non-admin apply rejected", "管理员" in denied[0].text)
    check("rejected apply leaves config unchanged", ctx.conf["agent"]["config"]["compression"]["max_turns"] == -1)

    applied = await _collect(plugin.cmd_status(FakeEvent("qqgroup:10001", admin=True, message_str="/上下文管理 应用")))
    comp = ctx.conf["agent"]["config"]["compression"]
    check("admin apply succeeds", "已把当前配置" in applied[0].text, applied[0].text)
    check("native max_turns set to plugin window", comp["max_turns"] == 2 and comp["trim_turns"] == 1, str(comp))
    check("native config saved", ctx.conf.saved >= 1)
    check("apply preserves unrelated native settings", comp["overflow_strategy"] == "llm_compress")

    status2 = await _collect(plugin.cmd_status(FakeEvent("qqgroup:10001", message_str="/上下文管理")))
    check("status shows native limit applied", "已应用，最多保留最近 2 轮" in status2[0].text, status2[0].text)

    # 状态统计展示
    req = SimpleNamespace(contexts=_make_contexts(6), system_prompt="BASE", extra_user_content_parts=[])
    await plugin.on_llm_request(FakeEvent("qqgroup:10001", sender_id="10001"), req)
    status3 = await _collect(plugin.cmd_status(FakeEvent("qqgroup:10001", message_str="/上下文状态")))
    check(
        "status shows three layers",
        "短期上下文" in status3[0].text
        and "长期摘要" in status3[0].text
        and "日记：已关闭" in status3[0].text,
        status3[0].text,
    )
    check("status event stopped", FakeEvent("x", message_str="/上下文管理").stopped is False)

    # 重置权限
    denied_reset = await _collect(plugin.cmd_reset(FakeEvent("qqgroup:10001", admin=False)))
    check("non-admin reset rejected", "管理员" in denied_reset[0].text)
    check("rejected reset keeps summary", bool(plugin.store.get_session("qqgroup:10001")["summary"]))
    ok_reset = await _collect(plugin.cmd_reset(FakeEvent("qqgroup:10001", admin=True)))
    check("admin reset succeeds", "已清空" in ok_reset[0].text)
    check("reset clears summary", plugin.store.get_session("qqgroup:10001")["summary"] == "")

    help_msgs = await _collect(plugin.cmd_help(FakeEvent("qqgroup:10001")))
    check(
        "help lists commands",
        "/上下文管理" in help_msgs[0].text
        and "/上下文重置" in help_msgs[0].text
        and "/上下文用量" in help_msgs[0].text,
    )
    fresh = await _collect(plugin.cmd_status(FakeEvent("qqgroup:none", message_str="/上下文管理")))
    check("status for fresh session", "还没有" in fresh[0].text, fresh[0].text)


async def test_disabled_and_summary_off(plugin_mod) -> None:
    print("== 关闭开关 ==")
    plugin, _ = _new_plugin(plugin_mod, {"enabled": False, "keep_recent_turns": 1})
    req = SimpleNamespace(contexts=_make_contexts(4), system_prompt="S", extra_user_content_parts=[])
    before = copy.deepcopy(req.contexts)
    await plugin.on_llm_request(FakeEvent("qqgroup:off", sender_id="10001"), req)
    check("disabled leaves contexts untouched", req.contexts == before)
    check("disabled leaves system prompt untouched", req.system_prompt == "S")
    check("disabled adds no extra parts", req.extra_user_content_parts == [])

    plugin2, _ = _new_plugin(
        plugin_mod,
        {"enabled": True, "keep_recent_turns": 2, "summary_enabled": False, "diary_enabled": False},
    )
    req2 = SimpleNamespace(contexts=_make_contexts(6), system_prompt="S", extra_user_content_parts=[])
    await plugin2.on_llm_request(FakeEvent("qqgroup:sumoff", sender_id="10001"), req2)
    check("summary disabled adds no extra parts", req2.extra_user_content_parts == [])


async def test_usage_command(plugin_mod) -> None:
    print("== 上下文空间用量指令 ==")
    cfg = {
        "enabled": True,
        "keep_recent_turns": 4,
        "diary_enabled": False,
        "log_compactions": False,
    }
    plugin, ctx = _new_plugin(plugin_mod, cfg)
    history = _make_contexts(3)
    ctx.provider = FakeProvider(max_tokens=200000, model="deepseek/deepseek-flash")
    ctx.conversation_manager = FakeConversationManager(
        FakeConversation(history=history, token_usage=50000)
    )

    event = FakeEvent("qqgroup:10001", message_str="/上下文用量")
    msgs = await _collect(plugin.cmd_usage(event))
    text = msgs[0].text
    check("usage command stops event", event.stopped is True)
    check(
        "usage prints model and provider limit",
        "模型：deepseek/deepseek-flash" in text
        and "上下文上限：200,000 tokens（当前模型配置）" in text,
        text,
    )
    check(
        "usage prints real token usage and remaining",
        "已用：50,000 tokens（25.00%）" in text
        and "剩余：150,000 tokens（75.00%）" in text
        and "█" in text and "░" in text,
        text,
    )
    check(
        "usage prints history count and source",
        "对话历史：6 条消息 / 3 轮" in text
        and "数据来源：最近一次模型调用的 token 统计" in text,
        text,
    )
    check("usage prints three-layer status", "长期摘要/日记" in text, text)

    alt = await _collect(
        plugin.cmd_status(FakeEvent("qqgroup:10001", message_str="/上下文管理 用量"))
    )
    check("status subcommand delegates to usage", "本对话上下文空间使用情况" in alt[0].text)

    # 没有真实用量时按历史估算，并标注估算
    ctx.conversation_manager = FakeConversationManager(
        FakeConversation(
            history=[
                {"role": "user", "content": "abcd"},
                {"role": "assistant", "content": "你好"},
            ],
            token_usage=0,
        )
    )
    ctx.provider = FakeProvider(max_tokens=1000)
    estimated = await _collect(
        plugin.cmd_usage(FakeEvent("qqgroup:10001", message_str="/上下文空间"))
    )
    check(
        "usage falls back to history estimate",
        "已用：2 tokens（0.20%（估算））" in estimated[0].text
        and "数据来源：根据对话历史估算（尚无模型用量记录）" in estimated[0].text,
        estimated[0].text,
    )

    # 超上限提示
    ctx.conversation_manager = FakeConversationManager(
        FakeConversation(history=history, token_usage=1500)
    )
    over = await _collect(
        plugin.cmd_usage(FakeEvent("qqgroup:10001", message_str="/上下文用量"))
    )
    check(
        "usage reports overflow",
        "超出上限：500 tokens" in over[0].text and "150.00%" in over[0].text,
        over[0].text,
    )

    # 无对话记录且无 provider：降级但不抛异常
    ctx.provider = None
    ctx.conversation_manager = FakeConversationManager(None)
    none = await _collect(
        plugin.cmd_usage(FakeEvent("qqgroup:none", message_str="/上下文用量"))
    )
    check(
        "usage handles missing conversation and provider",
        "上下文上限：未知" in none[0].text
        and "当前会话还没有保存的对话" in none[0].text
        and "已用：0 tokens" in none[0].text,
        none[0].text,
    )


def main() -> int:
    print("== smoke_test: 上下文管理插件 v1.3.0 ==")
    _make_stubs()
    sys.path.insert(0, str(PARENT))
    plugin_mod = importlib.import_module("astrbot_plugin_context_manager.main")
    check("plugin registered class", hasattr(plugin_mod, "ContextManagerPlugin"))
    check("hook priority is -100", plugin_mod.ContextManagerPlugin.on_llm_request._llm_priority == -100)
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(test_read_only_hook(plugin_mod))
        loop.run_until_complete(test_diary_and_three_layers(plugin_mod))
        loop.run_until_complete(test_commands_and_native_config(plugin_mod))
        loop.run_until_complete(test_usage_command(plugin_mod))
        loop.run_until_complete(test_disabled_and_summary_off(plugin_mod))
    finally:
        loop.close()
        TMP.cleanup()
    print(f"\n结果：{PASS} 通过，{FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
