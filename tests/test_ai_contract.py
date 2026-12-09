# -*- coding: utf-8 -*-
"""AI 对话端到端契约测试：真实插件 HTTP 端点 + 桥接 PluginClient（离线，假 AstrBot 宿主）。

为什么需要它：桥接侧与插件侧各自都有单元测试，但两边都用假对象 mock 掉对方——
一旦 `/api/ai_chat` 的 JSON 字段、鉴权方式、状态码或错误结构漂移，两套单测仍然会
全绿，直到真机上线才暴露。这里用 `tests/test_plugin_lifecycle.py` 的假 AstrBot 宿主
加载**真实插件源码**，在 127.0.0.1 的随机端口起**真实 HTTP 服务**，再用桥接侧真实的
`PluginClient.ai_chat()` 发请求，覆盖两端契约的一致性。

用法：python3 -B tests/test_ai_contract.py
"""
from __future__ import annotations

import asyncio
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
# 复用插件生命周期测试里的假宿主加载器：只替代未安装的 AstrBot API。
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_plugin_lifecycle import load_plugin  # noqa: E402

from xtc_qq_bridge.plugin_client import PluginClient  # noqa: E402

PLUGIN = load_plugin()


class _FakeProvider:
    """假的 AstrBot 对话模型：记录调用参数，返回可预测的回复。"""

    def __init__(self, reply_prefix: str = "AI 回复：", fail: Exception | None = None):
        self.calls: list[dict] = []
        self.reply_prefix = reply_prefix
        self.fail = fail

    async def text_chat(self, prompt=None, session_id=None, contexts=None,
                        system_prompt=None):
        self.calls.append({"prompt": prompt, "session_id": session_id,
                           "contexts": contexts, "system_prompt": system_prompt})
        if self.fail is not None:
            raise self.fail
        return types.SimpleNamespace(completion_text=f"{self.reply_prefix}{prompt}")


class _FakePersonaManager:
    """假的 AstrBot PersonaManager：覆盖按名称查、默认人格两个路径。"""

    def __init__(self):
        self.personas_v3 = [
            {
                "name": "猫娘",
                "prompt": "你是猫娘",
                "begin_dialogs": [],
                "_begin_dialogs_processed": [
                    {"role": "user", "content": "开场白", "_no_save": True},
                    {"role": "assistant", "content": "喵", "_no_save": True},
                ],
            },
            {"name": "default", "prompt": "你是默认助手",
             "begin_dialogs": [], "_begin_dialogs_processed": []},
        ]
        self.default_calls = 0

    def get_persona_v3_by_id(self, name):
        return next((p for p in self.personas_v3 if p["name"] == name), None)

    async def get_default_persona_v3(self, umo=None):
        self.default_calls += 1
        return self.get_persona_v3_by_id("default")

    async def get_persona(self, persona_id):
        raise ValueError(f"Persona with ID {persona_id} does not exist.")


class _FakeContext:
    """插件 AI 适配层需要的上下文：对话模型 + AstrBot 人格管理。"""

    def __init__(self, provider):
        self._provider = provider
        self.persona_manager = _FakePersonaManager()

    def get_using_provider(self):
        return self._provider


class AIContractTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.provider = _FakeProvider()
        self.plugin = PLUGIN.Main(_FakeContext(self.provider))
        self.plugin.config = {"http_port": 0, "token": "contract-token",
                              "ai_system_prompt": ""}
        await self.plugin.initialize()
        port = self.plugin._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"

    async def asyncTearDown(self):
        await self.plugin.terminate()

    async def test_roundtrip_ok_and_contexts(self):
        """正常往返：桥接的字段/鉴权/响应解析与插件实现一致，多轮上下文原样送达模型。"""
        client = PluginClient(self.base_url, "contract-token")
        contexts = [
            {"role": "user", "content": "上一轮问题"},
            {"role": "assistant", "content": "上一轮回答"},
        ]
        result = await asyncio.to_thread(
            client.ai_chat, "现在几点了", session_id="xtc-watch-ai",
            contexts=contexts, timeout=10)
        self.assertIsInstance(result, dict, result)
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(result.get("reply"), "AI 回复：现在几点了")
        self.assertEqual(self.provider.calls[-1]["prompt"], "现在几点了")
        self.assertEqual(self.provider.calls[-1]["session_id"], "xtc-watch-ai")
        self.assertEqual(self.provider.calls[-1]["contexts"], contexts)

    async def test_wrong_token_rejected(self):
        """鉴权不一致必须失败：桥接侧看到的是 None（连不上/401），由上层提示检查 token。"""
        client = PluginClient(self.base_url, "wrong-token")
        result = await asyncio.to_thread(client.ai_chat, "你好", timeout=10)
        self.assertIsNone(result, result)

    async def test_provider_error_becomes_business_failure(self):
        """模型报错要变成 ok=false + 可读原因（而不是让 HTTP 连接挂掉）。"""
        broken = _FakeProvider(fail=RuntimeError("模型服务 500"))
        plugin = PLUGIN.Main(_FakeContext(broken))
        plugin.config = {"http_port": 0, "token": "token-2", "ai_system_prompt": ""}
        await plugin.initialize()
        try:
            port = plugin._httpd.server_address[1]
            client = PluginClient(f"http://127.0.0.1:{port}", "token-2")
            result = await asyncio.to_thread(client.ai_chat, "你好", timeout=10)
            self.assertIsInstance(result, dict, result)
            self.assertFalse(result.get("ok"), result)
            self.assertIn("模型服务 500", str(result.get("error") or ""))
        finally:
            await plugin.terminate()

    async def test_system_prompt_reaches_provider(self):
        """插件配置 ai_system_prompt 非空时要作为 system_prompt 传给 AstrBot 模型。"""
        provider = _FakeProvider()
        plugin = PLUGIN.Main(_FakeContext(provider))
        plugin.config = {"http_port": 0, "token": "token-3",
                         "ai_system_prompt": "你是一个温和的儿童助手"}
        await plugin.initialize()
        try:
            port = plugin._httpd.server_address[1]
            client = PluginClient(f"http://127.0.0.1:{port}", "token-3")
            result = await asyncio.to_thread(client.ai_chat, "讲个笑话", timeout=10)
            self.assertTrue(result.get("ok"), result)
            # 默认人格的 prompt 会拼在 ai_system_prompt 前面（AstrBot 原版组合方式）。
            self.assertTrue(
                provider.calls[-1]["system_prompt"].endswith("你是一个温和的儿童助手"),
                repr(provider.calls[-1]["system_prompt"]))
        finally:
            await plugin.terminate()


    async def test_persona_by_name_and_channel_context(self):
        """桥接指定人格 + 渠道说明：插件按名称取人格、去内部键前插开场白、拼系统提示。"""
        client = PluginClient(self.base_url, "contract-token")
        channel = "渠道说明：来自小天才手表；已知 QQ 群：472805002"
        result = await asyncio.to_thread(
            client.ai_chat, "你好", persona="猫娘",
            channel_context=channel, timeout=10)
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(result.get("persona"), "猫娘")
        call = self.provider.calls[-1]
        self.assertEqual(call["system_prompt"], "你是猫娘\n\n" + channel)
        self.assertEqual(call["contexts"][:2], [
            {"role": "user", "content": "开场白"},
            {"role": "assistant", "content": "喵"},
        ])

    async def test_invalid_persona_reports_available_names(self):
        """人格名写错必须失败并列出可用名单，不能静默用默认人格。"""
        client = PluginClient(self.base_url, "contract-token")
        before = len(self.provider.calls)
        result = await asyncio.to_thread(
            client.ai_chat, "你好", persona="不存在的人格", timeout=10)
        self.assertFalse(result.get("ok"), result)
        error = str(result.get("error") or "")
        self.assertIn("找不到", error)
        self.assertIn("猫娘", error)
        self.assertEqual(len(self.provider.calls), before, "写错人格不应调用模型")

    async def test_default_persona_used_when_not_specified(self):
        """不指定人格时使用 AstrBot 默认人格（get_default_persona_v3(None)）。"""
        client = PluginClient(self.base_url, "contract-token")
        result = await asyncio.to_thread(client.ai_chat, "hi", timeout=10)
        self.assertTrue(result.get("ok"), result)
        self.assertGreaterEqual(self.plugin.context.persona_manager.default_calls, 1)
        self.assertEqual(self.provider.calls[-1]["system_prompt"], "你是默认助手")

    async def test_long_message_rejected(self):
        """输入超过 4000 字：插件返回业务失败，不调用模型。"""
        client = PluginClient(self.base_url, "contract-token")
        before = len(self.provider.calls)
        result = await asyncio.to_thread(
            client.ai_chat, "长" * 4001, timeout=10)
        self.assertFalse(result.get("ok"), result)
        self.assertIn("上限 4000", str(result.get("error") or ""))
        self.assertEqual(len(self.provider.calls), before)


def main() -> int:
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(AIContractTests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
