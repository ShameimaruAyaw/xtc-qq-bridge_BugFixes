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


def make_plugin(provider=None, *, generator=None, config=None, no_provider_api=False):
    """构造插件实例；provider=None 表示宿主返回"没有可用模型"。"""
    context = types.SimpleNamespace()
    if not no_provider_api:
        context.get_using_provider = lambda: provider
    if generator is not None:
        context.llm_generate = generator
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

    def ai_chat_request(self, message, session_id, contexts, timeout):
        self.calls.append((message, session_id, contexts, timeout))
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
        self.assertEqual([("你好", "s-9", contexts, 30)], plugin.calls)

    def test_defaults_are_applied(self):
        plugin = _FakeHttpPlugin({"ok": True, "reply": "AI 回复"})
        handler = self._handler(plugin, {"message": "你好"})
        handler.do_POST()
        self.assertEqual(200, handler.replies[0][1])
        self.assertEqual([("你好", "xtc-watch-ai", [], 60)], plugin.calls)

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

    def test_readme_documents_endpoint_and_config(self):
        readme = (ROOT / "astrbot_plugin_xtc_bridge/README.md").read_text("utf-8")
        self.assertIn("/api/ai_chat", readme)
        self.assertIn("ai_system_prompt", readme)


if __name__ == "__main__":
    unittest.main()
