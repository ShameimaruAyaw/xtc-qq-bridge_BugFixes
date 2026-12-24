# -*- coding: utf-8 -*-
"""离线测试：QQ 除纯文字/图片/@ 提及外的特殊消息过滤（插件 + Webhook 双端）。

覆盖：
1. qq_webhook.filter_special_text：
   - 保留纯文字与 @ 提及（@all -> @全体成员，优先 @昵称、退回 @QQ号）；
   - 剔除语音/视频/文件/小黄脸/引用/卡片/合并转发/戳一戳等 CQ 码；
   - 兜底过滤扁平化的 JSON/XML 卡片，不误伤普通 JSON 文本；
   - 带插件头 `[MM-DD HH:MM] [昵称] ` 时正文滤空不残留空头部；
2. qq_webhook.extract_message & HTTP 回调：
   - OneBot 数组段仅留 text + at（image 走 extract_images），其余特殊段剔除；
   - 纯特殊消息回 200 IGNORED，不触发转发；
   - webhook.filter_special_messages=False 时关闭过滤；
3. AstrBot 插件：
   - on_all_message：保留 Plain / At（含 @机器人自己、@all） / Image，剔除 Reply/Face/Record/Video/Json；
   - 纯特殊消息静默忽略；
   - /小天才 发送 仅含特殊内容时回复明确提示，不静默无反应；
   - filter_special_messages=False 时关闭过滤。

用法：python3 -B tests/test_qq_special_filter.py
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import threading
import types
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

from xtc_qq_bridge.qq_webhook import (  # noqa: E402
    create_webhook_server,
    extract_images,
    extract_message,
    filter_special_text,
)


class WebhookFilterTests(unittest.TestCase):
    def test_filter_special_text_cq_and_at(self):
        # 保留 @ 提及（昵称 / QQ号 / 全体成员），剔除其余 CQ 码
        s = (
            "[CQ:reply,id=123]"
            "[CQ:at,qq=10002,name=小明] "
            "[CQ:at,qq=10003] "
            "[CQ:at,qq=all] "
            "晚上一起吃饭[CQ:face,id=14][CQ:record,file=a.amr][CQ:video,file=b.mp4]"
        )
        self.assertEqual(filter_special_text(s), "@小明 @10003 @全体成员 晚上一起吃饭")

        # 纯特殊 CQ 码 -> 空串
        self.assertEqual(filter_special_text("[CQ:record,file=1.amr]"), "")
        self.assertEqual(filter_special_text("[CQ:forward,id=999][CQ:poke,type=1]"), "")

    def test_filter_special_text_cards_and_header(self):
        json_card = json.dumps({
            "app": "com.tencent.structmsg",
            "ver": "1.0.0.1",
            "prompt": "[分享] 某链接",
            "meta": {"news": {"title": "hello"}},
        }, ensure_ascii=False)
        xml_card = '<?xml version="1.0" encoding="UTF-8"?><msg serviceID="1" brief="[分享]"><item/></msg>'

        self.assertEqual(filter_special_text(json_card), "")
        self.assertEqual(filter_special_text(xml_card), "")

        # 普通 JSON 文本（无 app+meta/ver 结构）不应被误杀
        normal_json = '{"x": 1, "y": "hello"}'
        self.assertEqual(filter_special_text(normal_json), normal_json)

        # 带插件头时，正文滤空 -> 整条返回空串（不留孤立头部）
        self.assertEqual(filter_special_text(f"[12-24 10:00] [张三] {json_card}"), "")
        self.assertEqual(filter_special_text("[12-24 10:00] [张三] [CQ:face,id=1]"), "")
        # 正文非空时保留头部
        self.assertEqual(
            filter_special_text("[12-24 10:00] [张三] [CQ:at,qq=all] 通知[CQ:face,id=1]"),
            "[12-24 10:00] [张三] @全体成员 通知",
        )

    def test_extract_message_onebot_segments_and_switch(self):
        class FakeBridge:
            def __init__(self, enabled=True):
                self.cfg = {"webhook": {"filter_special_messages": enabled}}

            def qq_sender_allowed(self, qq, group=""):
                return True

        # OneBot 数组段：保留 text + at，忽略 reply/face/record/json/image
        ev = {
            "post_type": "message",
            "user_id": "10001",
            "raw_message": "[CQ:reply,id=1][CQ:at,qq=20002,name=小红] 你好[CQ:face,id=5][CQ:image,url=https://a.com/1.jpg]",
            "message": [
                {"type": "reply", "data": {"id": "1"}},
                {"type": "at", "data": {"qq": "20002", "name": "小红"}},
                {"type": "text", "data": {"text": " 你好"}},
                {"type": "face", "data": {"id": "5"}},
                {"type": "record", "data": {"file": "v.amr"}},
                {"type": "json", "data": {"data": "{}"}},
                {"type": "image", "data": {"url": "https://a.com/1.jpg"}},
            ],
        }
        self.assertEqual(extract_message(ev, FakeBridge(True)), "@小红 你好")
        self.assertEqual(extract_images(ev), [{"url": "https://a.com/1.jpg"}])

        # 纯语音消息 -> None
        ev_voice = {
            "post_type": "message",
            "user_id": "10001",
            "raw_message": "[CQ:record,file=v.amr]",
            "message": [{"type": "record", "data": {"file": "v.amr"}}],
        }
        self.assertIsNone(extract_message(ev_voice, FakeBridge(True)))

        # 关闭开关 -> 原样透传 raw_message
        self.assertEqual(extract_message(ev_voice, FakeBridge(False)), "[CQ:record,file=v.amr]")

    def test_webhook_http_ignores_pure_special_message(self):
        forwarded = []

        class FakeBridge:
            cfg = {"webhook": {"filter_special_messages": True}}

            def qq_sender_allowed(self, qq, group=""):
                return True

            def forward_to_xiaotiancai(self, text, user="", group="", request_id="", images=None):
                forwarded.append((text, images))
                return True

        srv = create_webhook_server(FakeBridge(), host="127.0.0.1", port=0, token="tk")
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}/qq_callback"
            payload = json.dumps({
                "post_type": "message",
                "user_id": "10001",
                "raw_message": "[CQ:record,file=1.amr]",
                "message": [{"type": "record", "data": {"file": "1.amr"}}],
            }).encode("utf-8")
            req = urllib.request.Request(
                url, data=payload, method="POST",
                headers={"Content-Type": "application/json", "X-Bridge-Token": "tk"},
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.read(), b"IGNORED")
            self.assertEqual(forwarded, [])
        finally:
            srv.shutdown()
            srv.server_close()


class AstrBotPluginFilterTests(unittest.TestCase):
    def _load_plugin_class(self):
        astrbot = types.ModuleType("astrbot")
        api = types.ModuleType("astrbot.api")
        star = types.ModuleType("astrbot.api.star")

        class _Star:
            def __init__(self, context=None, config=None):
                self.context = context
                self.config = config or {}

        star.Star = _Star
        api.star = star
        ev_mod = types.ModuleType("astrbot.api.event")
        ev_mod.AstrMessageEvent = object

        class _Filter:
            class EventMessageType:
                ALL = "all"

            @staticmethod
            def command(*a, **k):
                return lambda fn: fn

            @staticmethod
            def event_message_type(*a, **k):
                return lambda fn: fn

        ev_mod.filter = _Filter
        core = types.ModuleType("astrbot.core")
        msg_mod = types.ModuleType("astrbot.core.message")
        mer_mod = types.ModuleType("astrbot.core.message.message_event_result")
        mer_mod.MessageChain = object
        star_mod = types.ModuleType("astrbot.core.star")
        flt_mod = types.ModuleType("astrbot.core.star.filter")
        cmd_mod = types.ModuleType("astrbot.core.star.filter.command")
        cmd_mod.GreedyStr = str

        stubs = {
            "astrbot": astrbot, "astrbot.api": api, "astrbot.api.star": star,
            "astrbot.api.event": ev_mod, "astrbot.core": core,
            "astrbot.core.message": msg_mod,
            "astrbot.core.message.message_event_result": mer_mod,
            "astrbot.core.star": star_mod, "astrbot.core.star.filter": flt_mod,
            "astrbot.core.star.filter.command": cmd_mod,
        }
        with patch.dict(sys.modules, stubs):
            spec = importlib.util.spec_from_file_location(
                "test_xtc_plugin_filter", ROOT / "astrbot_plugin_xtc_bridge" / "main.py")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            for v in vars(mod).values():
                if isinstance(v, type) and issubclass(v, _Star) and v is not _Star:
                    return v
        raise RuntimeError("未找到插件类")

    def test_plugin_all_message_and_command_filter(self):
        PluginCls = self._load_plugin_class()
        plugin = PluginCls(context=None, config={
            "command_mode": False,
            "allow_from": ["10001"],
            "allow_groups": [],
            "filter_special_messages": True,
        })

        class Plain:
            def __init__(self, text):
                self.text = text

        class At:
            def __init__(self, qq, name=""):
                self.qq = qq
                self.name = name

        class AtAll:
            pass

        class Image:
            def __init__(self, url):
                self.url = url
                self.file = ""

        class Record:
            pass

        class Face:
            pass

        class Reply:
            pass

        class FakeEvent:
            def __init__(self, text, chain):
                self.message_str = text
                self.message_obj = types.SimpleNamespace(message=chain, message_str=text)
                self.session = types.SimpleNamespace(platform_id="qq")
                self.result = None

            def get_sender_id(self):
                return "10001"

            def get_sender_name(self):
                return "测试用户"

            def get_group_id(self):
                return ""

            def get_self_id(self):
                return "99999"

            def plain_result(self, s):
                return s

            def set_result(self, r):
                self.result = r

        posted = []

        async def fake_forward(payload):
            posted.append(payload)
            return "OK"

        plugin._forward_to_python = fake_forward

        # 1) 混合消息：保留 @机器人自己 + @全体成员 + Plain + Image，过滤 Reply/Face/Record
        ev_mix = FakeEvent("raw", [
            Reply(),
            At("99999", "机器人"),
            Plain(" "),
            AtAll(),
            Plain(" 大家看图"),
            Face(),
            Record(),
            Image("https://qq.com/a.png"),
        ])
        asyncio.run(plugin.on_all_message(ev_mix))
        self.assertEqual(len(posted), 1)
        self.assertTrue(posted[0]["message"].endswith(" @机器人 @全体成员 大家看图"))
        self.assertEqual(posted[0]["images"], [{"url": "https://qq.com/a.png"}])

        # 2) 纯特殊消息：静默忽略，不转发
        ev_special = FakeEvent("[语音]", [Reply(), Record(), Face()])
        asyncio.run(plugin.on_all_message(ev_special))
        self.assertEqual(len(posted), 1)

        # 3) Plain 中扁平化 JSON 卡片：静默忽略
        card = json.dumps({"app": "com.tencent.miniapp", "ver": "1.0", "meta": {}})
        ev_card = FakeEvent(card, [Plain(card)])
        asyncio.run(plugin.on_all_message(ev_card))
        self.assertEqual(len(posted), 1)

        # 4) /小天才 发送 纯特殊内容 -> 回复明确提示，不调用 _send_flow
        send_calls = []

        async def fake_send_flow(event, content, images=None):
            send_calls.append((content, images))

        plugin._send_flow = fake_send_flow
        ev_cmd_bad = FakeEvent("/小天才 发送 [CQ:record,file=1.amr]", [])
        asyncio.run(plugin.on_xtc_command(ev_cmd_bad, "发送 [CQ:record,file=1.amr]"))
        self.assertEqual(len(send_calls), 0)
        self.assertIn("特殊内容", ev_cmd_bad.result or "")

        # 5) /小天才 发送 含 @ 与小黄脸 -> 保留 @ 与文字，过滤小黄脸
        ev_cmd_ok = FakeEvent("/小天才 发送 [CQ:at,qq=10002,name=小明] 过来[CQ:face,id=1]", [])
        asyncio.run(plugin.on_xtc_command(ev_cmd_ok, "发送 [CQ:at,qq=10002,name=小明] 过来[CQ:face,id=1]"))
        self.assertEqual(len(send_calls), 1)
        self.assertEqual(send_calls[0][0], "@小明 过来")

        # 6) 关闭开关后不再过滤
        plugin.config["filter_special_messages"] = False
        ev_off = FakeEvent("[语音]", [Record()])
        asyncio.run(plugin.on_all_message(ev_off))
        self.assertEqual(len(posted), 2)
        self.assertTrue(posted[1]["message"].endswith(" [语音]"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
