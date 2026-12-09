# -*- coding: utf-8 -*-
"""插件 AI 对话端点离线测试：/api/ai_chat、_do_ai_chat、ai_chat_request。

全部离线：假 AstrBot 宿主 + 假 provider，不需要真实模型、网络或 AstrBot。
用法：python3 -B tests/test_plugin_ai.py
"""
from __future__ import annotations

import asyncio
import json
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))

# 复用生命周期测试的假宿主加载器（该模块有 __main__ 保护，导入不会跑测试）。
from test_plugin_lifecycle import load_plugin  # noqa: E402

PLUGIN = load_plugin()


class RecLogger:
    """记录日志，供断言异常确实打了 warning。"""

    def __init__(self):
        self.lines = []

    def _rec(self, level, msg, *args):
        self.lines.append((level, str(msg) % args if args else str(msg)))

    def info(self, msg, *args):
        self._rec("info", msg, *args)

    def warning(self, msg, *args):
        self._rec("warning", msg, *args)

    def error(self, msg, *args):
        self._rec("error", msg, *args)

    def exception(self, msg, *args):
        self._rec("exception", msg, *args)

    def text(self, level=None):
        return "\n".join(m for lv, m in self.lines if level is None or lv == level)


class FakeProvider:
    """假对话模型：记录 text_chat 的调用参数，可模拟异常/慢响应/签名差异。"""

    def __init__(self, reply="AI 回复", *, response=None, error=None,
                 reject_system_prompt=False, delay=0.0):
        self.reply = reply
        self.response = response
        self.error = error
        self.reject_system_prompt = reject_system_prompt
        self.delay = delay
        self.calls = []

    async def text_chat(self, **kwargs):
        self.calls.append(dict(kwargs))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        if self.reject_system_prompt and "system_prompt" in kwargs:
            raise TypeError(
                "text_chat() got an unexpected keyword argument 'system_prompt'")
        if self.response is not None:
            return self.response
        return types.SimpleNamespace(completion_text=self.reply)


class EmptyResponse:
    """completion_text 为空、str() 也为空：模拟"模型没有返回内容"。"""

    completion_text = ""

    def __str__(self):
        return ""


class FakeGenerator:
    """假 llm_generate：模拟新版要求 chat_provider_id、旧版不接受该参数。"""

    def __init__(self, reply="兜底回复"):
        self.reply = reply
        self.calls = []

    async def __call__(self, **kwargs):
        self.calls.append(dict(kwargs))
        if "chat_provider_id" not in kwargs:
            raise TypeError("llm_generate() missing required argument: chat_provider_id")
        return types.SimpleNamespace(completion_text=self.reply)


class FakePersonaManager:
    """假 PersonaManager：模拟 AstrBot 4.29.4 的同步/异步混合查询接口。"""

    def __init__(self, *, personas=None, default=None, db_personas=None,
                 by_name=None):
        # personas_v3 是 WebUI 里可用人格列表，用于"找不到"时提示可用名单
        self.personas_v3 = list(personas or [])
        self.default_persona = "默认"
        self._default = default
        self._db = dict(db_personas or {})
        self._v3 = dict(by_name or {})
        self.name_queries = []
        self.db_queries = []
        self.default_queries = []

    def get_persona_v3_by_id(self, name):
        """4.29.4 里是**同步**方法、按 name 匹配。"""
        self.name_queries.append(name)
        return self._v3.get(name)

    async def get_persona(self, persona_id):
        """按数据库 ID 查 Persona；不存在时与 AstrBot 一样抛 ValueError。"""
        self.db_queries.append(persona_id)
        if persona_id not in self._db:
            raise ValueError(f"persona {persona_id} not found")
        return self._db[persona_id]

    async def get_default_persona_v3(self, umo=None):
        self.default_queries.append(umo)
        return self._default


def make_plugin(provider=None, *, generator=None, config=None, no_provider_api=False,
                persona_manager=None):
    """构造插件实例；provider=None 表示宿主返回"没有可用模型"。"""
    context = types.SimpleNamespace()
    if not no_provider_api:
        context.get_using_provider = lambda: provider
    if generator is not None:
        context.llm_generate = generator
    if persona_manager is not None:
        # 只在显式传入时挂载：老宿主/旧测试没有 persona_manager，插件必须安静跳过。
        context.persona_manager = persona_manager
    plugin = PLUGIN.Main(context)
    plugin.config = dict(config or {})
    return plugin


class DoAiChatTests(unittest.IsolatedAsyncioTestCase):
    """协程层：调模型、签名降级、llm_generate 兜底、取消、错误结构。"""

    async def test_success_returns_reply_and_passes_contract_arguments(self):
        provider = FakeProvider("你好，我是 AI")
        plugin = make_plugin(provider)
        contexts = [{"role": "user", "content": "上一句"},
                    {"role": "assistant", "content": "上一答"}]
        result = await plugin._do_ai_chat("现在的问题", "session-1", contexts)
        self.assertTrue(result["ok"])
        self.assertEqual("你好，我是 AI", result["reply"])
        kwargs = provider.calls[0]
        self.assertEqual("现在的问题", kwargs["prompt"])
        self.assertEqual("session-1", kwargs["session_id"])
        self.assertIs(contexts, kwargs["contexts"], "contexts 必须原样传给模型")
        self.assertNotIn("system_prompt", kwargs, "未配置提示词时不应传空参数")

    async def test_missing_contexts_defaults_to_empty_list(self):
        provider = FakeProvider()
        plugin = make_plugin(provider)
        result = await plugin._do_ai_chat("问题")
        self.assertTrue(result["ok"])
        self.assertEqual([], provider.calls[0]["contexts"])

    async def test_provider_none_reports_unconfigured_model(self):
        plugin = make_plugin(None)
        result = await plugin._do_ai_chat("问题")
        self.assertFalse(result["ok"])
        self.assertIn("未配置可用的对话模型", result["error"])

    async def test_missing_provider_api_also_reports_unconfigured_model(self):
        plugin = make_plugin(no_provider_api=True)
        result = await plugin._do_ai_chat("问题")
        self.assertFalse(result["ok"])
        self.assertIn("未配置可用的对话模型", result["error"])

    async def test_provider_exception_becomes_business_failure(self):
        logger = RecLogger()
        plugin = make_plugin(FakeProvider(error=ValueError("provider 崩了")))
        plugin.logger = logger
        result = await plugin._do_ai_chat("问题")
        self.assertFalse(result["ok"])
        self.assertIn("AI 调用异常", result["error"])
        self.assertIn("ValueError", result["error"])
        self.assertIn("provider 崩了", result["error"])
        self.assertIn("AI 调用异常", logger.text("warning"),
                      "异常必须记一条 warning，方便排查")

    async def test_system_prompt_is_forwarded_when_configured(self):
        provider = FakeProvider()
        plugin = make_plugin(provider, config={"ai_system_prompt": "  你是手表助手  "})
        result = await plugin._do_ai_chat("问题")
        self.assertTrue(result["ok"])
        self.assertEqual("你是手表助手", provider.calls[0]["system_prompt"])

    async def test_type_error_on_system_prompt_retries_without_it(self):
        provider = FakeProvider(reject_system_prompt=True)
        plugin = make_plugin(provider, config={"ai_system_prompt": "你是手表助手"})
        result = await plugin._do_ai_chat("问题", "s", [])
        self.assertTrue(result["ok"], result)
        self.assertEqual(2, len(provider.calls))
        self.assertIn("system_prompt", provider.calls[0])
        self.assertNotIn("system_prompt", provider.calls[1])

    async def test_empty_reply_is_reported_as_failure(self):
        provider = FakeProvider(response=EmptyResponse())
        plugin = make_plugin(provider)
        result = await plugin._do_ai_chat("问题")
        self.assertFalse(result["ok"])
        self.assertIn("没有返回内容", result["error"])

    async def test_llm_generate_fallback_retries_with_chat_provider_id(self):
        generator = FakeGenerator("兜底回复")
        plugin = make_plugin(FakeProvider(error=RuntimeError("provider 不可用")),
                             generator=generator)
        result = await plugin._do_ai_chat("问题", "s", [])
        self.assertTrue(result["ok"], result)
        self.assertEqual("兜底回复", result["reply"])
        self.assertEqual(2, len(generator.calls))
        self.assertNotIn("chat_provider_id", generator.calls[0])
        self.assertIsNone(generator.calls[1]["chat_provider_id"])

    async def test_cancelled_error_propagates_instead_of_becoming_business_error(self):
        provider = FakeProvider(delay=30)
        plugin = make_plugin(provider)
        task = asyncio.create_task(plugin._do_ai_chat("问题"))
        for _ in range(50):
            if provider.calls:
                break
            await asyncio.sleep(0.01)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task


class PersonaTests(unittest.IsolatedAsyncioTestCase):
    """人格选择：按名称/ID、默认人格、找不到即失败、提示词组合与开场上下文。"""

    async def test_persona_by_name_sets_prompt_and_prepends_clean_dialogs(self):
        pm = FakePersonaManager(by_name={"猫娘": {
            "name": "猫娘", "prompt": "你是猫娘",
            "_begin_dialogs_processed": [
                {"role": "user", "content": "你好", "_no_save": True},
                {"role": "assistant", "content": "喵"},
            ],
        }})
        provider = FakeProvider()
        plugin = make_plugin(provider, persona_manager=pm)
        contexts = [{"role": "user", "content": "之前的问题"}]
        result = await plugin._do_ai_chat("现在的问题", "s", contexts, persona="猫娘")
        self.assertTrue(result["ok"], result)
        self.assertEqual("猫娘", result["persona"])
        kwargs = provider.calls[0]
        self.assertTrue(kwargs["system_prompt"].startswith("你是猫娘"))
        self.assertEqual([
            {"role": "user", "content": "你好"},
            {"role": "assistant", "content": "喵"},
            {"role": "user", "content": "之前的问题"},
        ], kwargs["contexts"])
        # 内部标记 _no_save 不能透传给 provider
        self.assertNotIn("_no_save",
                         json.dumps(kwargs["contexts"], ensure_ascii=False))

    async def test_database_id_hit_converts_to_v3_when_available(self):
        db = types.SimpleNamespace(persona_id="p-9", system_prompt="数据库旧提示",
                                   begin_dialogs=["旧开场"])
        pm = FakePersonaManager(
            db_personas={"别名": db},
            by_name={"p-9": {"name": "真名", "prompt": "v3 提示",
                             "_begin_dialogs_processed": []}})
        provider = FakeProvider()
        plugin = make_plugin(provider, persona_manager=pm)
        result = await plugin._do_ai_chat("问题", "s", [], persona="别名")
        self.assertTrue(result["ok"], result)
        self.assertEqual("真名", result["persona"])
        self.assertEqual("v3 提示", provider.calls[0]["system_prompt"])
        self.assertEqual(["别名"], pm.db_queries)

    async def test_database_id_hit_without_v3_uses_persona_fields(self):
        db = types.SimpleNamespace(persona_id="db-1", system_prompt="数据库人格提示",
                                   begin_dialogs=["开场白"])
        pm = FakePersonaManager(db_personas={"db-1": db})
        provider = FakeProvider()
        plugin = make_plugin(provider, persona_manager=pm)
        result = await plugin._do_ai_chat("问题", "s", [], persona="db-1")
        self.assertTrue(result["ok"], result)
        self.assertEqual("db-1", result["persona"])
        self.assertEqual("数据库人格提示", provider.calls[0]["system_prompt"])

    async def test_no_persona_uses_astrbot_default_persona(self):
        pm = FakePersonaManager(default={"name": "默认人格", "prompt": "默认提示"})
        provider = FakeProvider()
        plugin = make_plugin(provider, persona_manager=pm)
        result = await plugin._do_ai_chat("问题", "s", [])
        self.assertTrue(result["ok"], result)
        self.assertEqual("默认人格", result["persona"])
        self.assertEqual("默认提示", provider.calls[0]["system_prompt"])
        self.assertEqual([None], pm.default_queries,
                         "无人格时必须按 AstrBot 默认配置取默认人格（umo=None）")

    async def test_unknown_persona_fails_and_lists_available_names(self):
        logger = RecLogger()
        pm = FakePersonaManager(personas=[{"name": "猫娘"}, {"name": "助手"}])
        provider = FakeProvider()
        plugin = make_plugin(provider, persona_manager=pm)
        plugin.logger = logger
        result = await plugin._do_ai_chat("问题", "s", [], persona="不存在")
        self.assertFalse(result["ok"])
        self.assertIn("找不到", result["error"])
        self.assertIn("猫娘", result["error"])
        self.assertIn("助手", result["error"])
        self.assertEqual([], provider.calls, "找不到人格时不能调用模型")
        self.assertIn("找不到", logger.text("warning"))

    async def test_config_persona_is_default_but_request_wins(self):
        pm = FakePersonaManager(by_name={
            "配置人格": {"name": "配置人格", "prompt": "配置提示"},
            "请求人格": {"name": "请求人格", "prompt": "请求提示"},
        })
        provider = FakeProvider()
        plugin = make_plugin(provider, persona_manager=pm,
                             config={"ai_persona": "配置人格"})
        result = await plugin._do_ai_chat("问题", "s", [])
        self.assertEqual("配置人格", result["persona"])
        self.assertEqual("配置提示", provider.calls[0]["system_prompt"])

        result = await plugin._do_ai_chat("问题", "s", [], persona="请求人格")
        self.assertEqual("请求人格", result["persona"])
        self.assertEqual("请求提示", provider.calls[1]["system_prompt"])

    async def test_prompt_composition_order_persona_config_channel(self):
        pm = FakePersonaManager(by_name={
            "猫娘": {"name": "猫娘", "prompt": "你是猫娘"}})
        provider = FakeProvider()
        plugin = make_plugin(provider, persona_manager=pm,
                             config={"ai_system_prompt": "配置提示"})
        result = await plugin._do_ai_chat(
            "问题", "s", [], persona="猫娘",
            channel_context="当前来自小天才手表")
        self.assertTrue(result["ok"], result)
        self.assertEqual("你是猫娘\n\n配置提示\n\n当前来自小天才手表",
                         provider.calls[0]["system_prompt"])

    async def test_empty_persona_prompt_still_replies_without_system_prompt(self):
        pm = FakePersonaManager(by_name={
            "空人格": {"name": "空人格", "prompt": "   ",
                       "_begin_dialogs_processed": []}})
        provider = FakeProvider()
        plugin = make_plugin(provider, persona_manager=pm)
        result = await plugin._do_ai_chat("问题", "s", [], persona="空人格")
        self.assertTrue(result["ok"], result)
        self.assertEqual("空人格", result["persona"])
        self.assertNotIn("system_prompt", provider.calls[0],
                         "人格提示词为空且无附加提示时不应传空 system_prompt")

    async def test_message_over_limit_fails_before_calling_provider(self):
        provider = FakeProvider()
        plugin = make_plugin(provider)
        limit = PLUGIN._AI_MAX_MESSAGE_CHARS
        result = await plugin._do_ai_chat("长" * (limit + 1))
        self.assertFalse(result["ok"])
        self.assertEqual(f"问题太长（{limit + 1} 字，上限 {limit} 字），请精简后再发",
                         result["error"])
        self.assertEqual([], provider.calls)

    async def test_legacy_request_without_new_fields_is_unchanged(self):
        provider = FakeProvider("旧回复")
        plugin = make_plugin(provider)  # 旧假宿主没有 persona_manager
        contexts = [{"role": "user", "content": "上一句"}]
        result = await plugin._do_ai_chat("问题", "s", contexts)
        self.assertEqual({"ok": True, "reply": "旧回复"}, result)
        self.assertIs(contexts, provider.calls[0]["contexts"])
        self.assertNotIn("system_prompt", provider.calls[0])


class AiChatRequestTests(unittest.IsolatedAsyncioTestCase):
    """HTTP 线程入口：投递到事件循环、超时、未初始化/已停止的错误结构。"""

    async def asyncSetUp(self):
        self.provider = FakeProvider("直接回复")
        self.plugin = make_plugin(self.provider)
        self.loop = asyncio.get_running_loop()
        self.plugin._loop = self.loop

    async def test_normal_request_returns_ok_reply(self):
        result = await asyncio.to_thread(
            self.plugin.ai_chat_request, "问题", "s-1", [], 5)
        self.assertEqual({"ok": True, "reply": "直接回复"}, result)
        self.assertEqual("s-1", self.provider.calls[0]["session_id"])

    async def test_too_long_message_returns_business_error_without_submitting(self):
        limit = PLUGIN._AI_MAX_MESSAGE_CHARS
        result = self.plugin.ai_chat_request("长" * (limit + 1))
        self.assertFalse(result["ok"])
        self.assertIn(f"{limit + 1} 字", result["error"])
        self.assertIn(f"上限 {limit} 字", result["error"])
        self.assertIn("请精简后再发", result["error"])
        self.assertEqual([], self.provider.calls, "超长问题不能投递给模型")
        self.assertEqual(set(), self.plugin._http_futures, "超长问题不能占用事件循环")

    async def test_timeout_returns_timeout_error_and_cancels_work(self):
        self.provider.delay = 30
        # 契约下限是 5 秒；为了用例快速且仍用 0.2 秒验证超时，临时放宽下限和余量。
        with patch.object(PLUGIN, "_AI_TIMEOUT_MIN", 0.05), \
                patch.object(PLUGIN, "_AI_TIMEOUT_MARGIN", 0.1):
            result = await asyncio.to_thread(
                self.plugin.ai_chat_request, "问题", "s", [], 0.2)
        self.assertFalse(result["ok"])
        self.assertIn("超时", result["error"])
        self.assertIn("0.2", result["error"])
        for _ in range(100):
            if not self.plugin._http_futures:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(set(), self.plugin._http_futures,
                         "超时后必须取消并移除底层协程")

    async def test_uninitialized_plugin_returns_not_ready(self):
        self.plugin._loop = None
        result = await asyncio.to_thread(
            self.plugin.ai_chat_request, "问题", "s", [], 5)
        self.assertFalse(result["ok"])
        self.assertEqual(PLUGIN._AI_NOT_READY_ERROR, result["error"])

    async def test_stopped_plugin_returns_not_ready(self):
        self.plugin._stopping = True
        result = await asyncio.to_thread(
            self.plugin.ai_chat_request, "问题", "s", [], 5)
        self.assertFalse(result["ok"])
        self.assertEqual(PLUGIN._AI_NOT_READY_ERROR, result["error"])


class TimeoutClampTests(unittest.TestCase):
    def test_timeout_clamped_to_contract_range(self):
        self.assertEqual(5, PLUGIN._clamp_ai_timeout(0))
        self.assertEqual(5, PLUGIN._clamp_ai_timeout(0.2))
        self.assertEqual(120, PLUGIN._clamp_ai_timeout(999))
        self.assertEqual(60, PLUGIN._clamp_ai_timeout(None))
        self.assertEqual(60, PLUGIN._clamp_ai_timeout("abc"))
        self.assertEqual(30, PLUGIN._clamp_ai_timeout(30))


class _FakeHttpPlugin:
    """/api/ai_chat 测试用宿主替身：只记录分发参数并回固定结果。"""

    def __init__(self, result=None, token=""):
        self.config = {"token": token}
        self._token_warned = False
        self.result = result if result is not None else {"ok": True, "reply": "hi"}
        self.calls = []

    def _lg(self):
        return RecLogger()

    def ai_chat_request(self, message, session_id, contexts, timeout,
                        persona="", channel_context=""):
        self.calls.append((message, session_id, contexts, timeout,
                           persona, channel_context))
        return self.result


class HttpEndpointTests(unittest.TestCase):
    """HTTP 层：鉴权、坏 JSON、缺 message、正常 200、未就绪 503。"""

    def _handler(self, plugin, body):
        handler = PLUGIN._HttpHandler.__new__(PLUGIN._HttpHandler)
        handler.path = "/api/ai_chat"
        handler.headers = {}
        handler.plugin = plugin
        handler._read_json = lambda: body
        handler.replies = []
        handler._json = lambda obj, code=200: handler.replies.append((obj, code))
        return handler

    def test_endpoint_is_whitelisted_and_documented(self):
        self.assertIn("/api/ai_chat", PLUGIN._HttpHandler.__doc__)
        source = (ROOT / "astrbot_plugin_xtc_bridge/main.py").read_text(encoding="utf-8")
        self.assertIn('"/api/ai_chat"', source)

    def test_unauthorized_returns_401(self):
        plugin = _FakeHttpPlugin(token="secret")
        handler = self._handler(plugin, {"message": "你好"})
        handler.do_POST()
        self.assertEqual(1, len(handler.replies))
        self.assertEqual(401, handler.replies[0][1])
        self.assertEqual([], plugin.calls)

    def test_bad_json_returns_400(self):
        handler = self._handler(_FakeHttpPlugin(), None)
        handler.do_POST()
        self.assertEqual(1, len(handler.replies))
        self.assertEqual(400, handler.replies[0][1])
        self.assertEqual("bad json", handler.replies[0][0]["error"])

    def test_missing_message_returns_400(self):
        plugin = _FakeHttpPlugin()
        handler = self._handler(plugin, {"session_id": "s"})
        handler.do_POST()
        self.assertEqual(400, handler.replies[0][1])
        self.assertEqual([], plugin.calls, "缺 message 时不能调用模型")

    def test_blank_message_returns_400(self):
        plugin = _FakeHttpPlugin()
        handler = self._handler(plugin, {"message": "   "})
        handler.do_POST()
        self.assertEqual(400, handler.replies[0][1])

    def test_normal_request_returns_200_and_contract_json(self):
        plugin = _FakeHttpPlugin({"ok": True, "reply": "AI 回复"})
        contexts = [{"role": "user", "content": "在吗"}]
        handler = self._handler(plugin, {
            "message": "你好", "session_id": "s-9",
            "contexts": contexts, "timeout": 30,
        })
        handler.do_POST()
        self.assertEqual(1, len(handler.replies))
        body, code = handler.replies[0]
        self.assertEqual(200, code)
        self.assertEqual({"ok": True, "reply": "AI 回复"}, body)
        self.assertEqual([("你好", "s-9", contexts, 30, "", "")], plugin.calls)

    def test_persona_and_channel_context_are_forwarded(self):
        plugin = _FakeHttpPlugin(
            {"ok": True, "reply": "AI 回复", "persona": "猫娘"})
        handler = self._handler(plugin, {
            "message": "你好", "session_id": "s-1",
            "persona": "猫娘", "channel_context": "当前来自小天才手表",
        })
        handler.do_POST()
        body, code = handler.replies[0]
        self.assertEqual(200, code)
        self.assertEqual("猫娘", body["persona"])
        self.assertEqual(
            [("你好", "s-1", [], 60, "猫娘", "当前来自小天才手表")],
            plugin.calls)

    def test_message_too_long_returns_200_business_failure(self):
        plugin = _FakeHttpPlugin()
        limit = PLUGIN._AI_MAX_MESSAGE_CHARS
        handler = self._handler(plugin, {"message": "长" * (limit + 1)})
        handler.do_POST()
        body, code = handler.replies[0]
        self.assertEqual(200, code, "超长问题属于业务失败，不能返回 500/400")
        self.assertFalse(body["ok"])
        self.assertIn(f"{limit + 1} 字", body["error"])
        self.assertIn(f"上限 {limit} 字", body["error"])
        self.assertEqual([], plugin.calls, "超长问题不能调用模型")

    def test_defaults_are_applied(self):
        plugin = _FakeHttpPlugin({"ok": True, "reply": "AI 回复"})
        handler = self._handler(plugin, {"message": "你好"})
        handler.do_POST()
        self.assertEqual(200, handler.replies[0][1])
        self.assertEqual([("你好", "xtc-watch-ai", [], 60, "", "")], plugin.calls)

    def test_plugin_not_ready_returns_503(self):
        handler = self._handler(None, {"message": "你好"})
        handler.do_POST()
        self.assertEqual(1, len(handler.replies))
        self.assertEqual(503, handler.replies[0][1])
        self.assertFalse(handler.replies[0][0]["ok"])

    def test_loop_unavailable_maps_to_503(self):
        plugin = _FakeHttpPlugin(
            {"ok": False, "error": PLUGIN._AI_NOT_READY_ERROR})
        handler = self._handler(plugin, {"message": "你好"})
        handler.do_POST()
        self.assertEqual(503, handler.replies[0][1])
        self.assertEqual(PLUGIN._AI_NOT_READY_ERROR,
                         handler.replies[0][0]["error"])

    def test_business_failure_stays_200(self):
        plugin = _FakeHttpPlugin(
            {"ok": False, "error": "AstrBot 未配置可用的对话模型，请先在 WebUI 配置 Provider"})
        handler = self._handler(plugin, {"message": "你好"})
        handler.do_POST()
        self.assertEqual(200, handler.replies[0][1])
        self.assertFalse(handler.replies[0][0]["ok"])


class SchemaTests(unittest.TestCase):
    def test_conf_schema_has_ai_system_prompt(self):
        schema = json.loads(
            (ROOT / "astrbot_plugin_xtc_bridge/_conf_schema.json").read_text("utf-8"))
        self.assertIn("ai_system_prompt", schema)
        self.assertEqual("string", schema["ai_system_prompt"]["type"])
        self.assertEqual("", schema["ai_system_prompt"]["default"])

    def test_conf_schema_has_ai_persona(self):
        schema = json.loads(
            (ROOT / "astrbot_plugin_xtc_bridge/_conf_schema.json").read_text("utf-8"))
        self.assertIn("ai_persona", schema)
        self.assertEqual("string", schema["ai_persona"]["type"])
        self.assertEqual("", schema["ai_persona"]["default"])
        self.assertIn("人格", schema["ai_persona"]["description"])

    def test_readme_documents_endpoint_and_config(self):
        readme = (ROOT / "astrbot_plugin_xtc_bridge/README.md").read_text("utf-8")
        self.assertIn("/api/ai_chat", readme)
        self.assertIn("ai_system_prompt", readme)
        self.assertIn("ai_persona", readme)
        self.assertIn("channel_context", readme)
        self.assertIn("persona", readme)
        self.assertIn("4000", readme)


if __name__ == "__main__":
    unittest.main()
