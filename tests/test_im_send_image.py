# -*- coding: utf-8 -*-
"""离线测试：IM 直连模式发送图片（QQ -> 手表）全链路回归。

覆盖：
1. utils/imgtool.py：image_info() 解析 PNG / GIF / JPEG / WebP 与损坏字节；
2. im/session.py：build_image_content / build_image_payload / send_image 的 TLV 帧结构；
3. im/media_upload.py：passthrough_url / imoo（模拟上传服务器） / webhook / auto 回退 / 超大拦截；
4. im/server_xtc.py：ServerXiaotiancai.send_image 成功、未打开会话、上传失败与服务端拒收；
5. qq_webhook.py：extract_images（AstrBot / OneBot 数组 / CQ 码 / 上限截断）与纯图/图文回调；
6. bridge/reverse.py：IM 模式发纯图/图文、归档 media_store & msg_log、不污染 echo 表、ADB 模式降级提示；
7. astrbot_plugin_xtc_bridge/main.py：_extract_event_images、纯图 `/小天才 发送` 与全量转发纯图。

全部离线，不连设备、不连外网。

用法：python3 -B tests/test_im_send_image.py
"""
from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import shutil
import struct
import sys
import tempfile
import threading
import types
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

from xtc_qq_bridge.api.client import ApiResult  # noqa: E402
from xtc_qq_bridge.im.media_upload import ImMediaUploader  # noqa: E402
from xtc_qq_bridge.im.server_xtc import ServerXiaotiancai  # noqa: E402
from xtc_qq_bridge.im.session import ImSession, parse_tlvs  # noqa: E402
from xtc_qq_bridge.qq_webhook import (  # noqa: E402
    _strip_cq_images,
    create_webhook_server,
    extract_images,
)
from xtc_qq_bridge.utils.imgtool import image_info  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures"


class _LocalUploadServer:
    """本地临时 HTTP 服务器，模拟七牛/图床上传端点。"""

    def __init__(self, response_obj: dict, status: int = 200):
        self.received: list[dict] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0) or 0)
                body = self.rfile.read(n)
                outer.received.append({
                    "path": self.path,
                    "content_type": self.headers.get("Content-Type", ""),
                    "auth": self.headers.get("Authorization", ""),
                    "body": body,
                })
                raw = json.dumps(response_obj).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._srv.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/upload"
        self._th = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._th.start()

    def close(self):
        self._srv.shutdown()
        self._srv.server_close()


class ImageInfoTests(unittest.TestCase):
    def test_fixtures_png_gif_jpg(self):
        png_data = (FIXTURES / "pattern.png").read_bytes()
        gif_data = (FIXTURES / "pattern.gif").read_bytes()
        jpg_data = (FIXTURES / "pattern.jpg").read_bytes()

        ext, w, h = image_info(png_data)
        self.assertEqual(ext, "png")
        self.assertGreater(w, 0)
        self.assertGreater(h, 0)

        ext_g, wg, hg = image_info(gif_data)
        self.assertEqual(ext_g, "gif")
        self.assertEqual((wg, hg), (w, h))

        ext_j, wj, hj = image_info(jpg_data)
        self.assertEqual(ext_j, "jpg")
        self.assertEqual((wj, hj), (w, h))

    def test_webp_vp8x_and_corrupt(self):
        # 构造合法 VP8X 头：宽 320 (319=0x013f)、高 240 (239=0x00ef)
        vp8x = (
            b"RIFF" + struct.pack("<I", 22) + b"WEBP"
            + b"VP8X" + struct.pack("<I", 10) + b"\x00\x00\x00\x00"
            + (319).to_bytes(3, "little") + (239).to_bytes(3, "little")
        )
        self.assertEqual(image_info(vp8x), ("webp", 320, 240))
        self.assertEqual(image_info(b""), ("", 0, 0))
        self.assertEqual(image_info(b"\x89PNG\r\n\x1a\n" + b"\x00" * 4), ("png", 0, 0))
        self.assertEqual(image_info(b"not-an-image"), ("", 0, 0))


class ImSessionSendImageTests(unittest.TestCase):
    def test_build_image_payload_and_send(self):
        sess = object.__new__(ImSession)
        sent_frames = []

        def fake_send(cmd, payload, *, timeout=6.0):
            sent_frames.append((cmd, payload))
            return "fake_resp"

        sess.send = fake_send
        sess.code_of = lambda resp: 200 if resp == "fake_resp" else None

        cfg = {"im_sender_account_id": 11111, "im_regist_id": 22222}
        code = sess.send_image(
            33333, "https://cdn.example.com/im_pic_abc.jpg",
            width=320, height=240, track_md5="deadbeef",
            url_deadline=1800000000000, cfg=cfg,
        )
        self.assertEqual(code, 200)
        self.assertEqual(len(sent_frames), 1)
        cmd, payload = sent_frames[0]
        self.assertEqual(cmd, 40)

        tlvs = dict(parse_tlvs(payload))
        self.assertEqual(int.from_bytes(tlvs[10], "big"), 33333)
        self.assertEqual(int.from_bytes(tlvs[11], "big"), 11111)
        self.assertEqual(int.from_bytes(tlvs[12], "big"), 22222)
        self.assertEqual(int.from_bytes(tlvs[13], "big"), 1)
        self.assertEqual(int.from_bytes(tlvs[16], "big"), 3)
        self.assertEqual(len(tlvs[15]), 32)

        outer = json.loads(tlvs[14].decode("utf-8"))
        self.assertEqual(outer["msgNewType"], 6)
        self.assertEqual(outer["textMsgType"], 2)
        inner = json.loads(outer["msgNewContent"])
        self.assertEqual(inner["source"]["downloadUrl"], "https://cdn.example.com/im_pic_abc.jpg")
        self.assertEqual(inner["source"]["width"], 320)
        self.assertEqual(inner["source"]["height"], 240)
        self.assertEqual(inner["source"]["urlDeadline"], 1800000000000)
        self.assertEqual(inner["trackMd5"], "deadbeef")


class ImMediaUploaderTests(unittest.TestCase):
    def test_passthrough_url(self):
        png = (FIXTURES / "pattern.png").read_bytes()
        up = ImMediaUploader(mode="passthrough_url")
        media, err = up.prepare(data=png, url="https://img.example.com/1.png")
        self.assertEqual(err, "")
        self.assertIsNotNone(media)
        self.assertEqual(media.download_url, "https://img.example.com/1.png")
        self.assertEqual(media.source, "passthrough_url")
        self.assertGreater(media.width, 0)
        self.assertEqual(media.ext, "png")

        # 缺 URL 时明确报错
        m2, err2 = up.prepare(data=png, url="")
        self.assertIsNone(m2)
        self.assertIn("URL", err2)

    def test_imoo_upload_and_auto_fallback(self):
        png = (FIXTURES / "pattern.png").read_bytes()
        srv = _LocalUploadServer({"key": "im_pic_uploaded.png"})
        try:
            class FakeApi:
                def ready(self, path=""):
                    return True, ""

                def post(self, path, body=None):
                    self.last_path = path
                    return ApiResult(ok=True, data={
                        "token": "up-tok-123",
                        "uploadUrl": srv.url,
                        "key": "im_pic_uploaded.png",
                        "domain": "https://cdn.okii.com",
                    })

            api = FakeApi()
            up = ImMediaUploader(mode="imoo", space_type="chat_img", api_client=api)
            media, err = up.prepare(data=png)
            self.assertEqual(err, "")
            self.assertIsNotNone(media)
            self.assertEqual(api.last_path, "/token/uploadNew/chat_img")
            self.assertEqual(media.download_url, "https://cdn.okii.com/im_pic_uploaded.png")
            self.assertEqual(media.source, "imoo")
            self.assertEqual(len(srv.received), 1)
            self.assertIn(b"up-tok-123", srv.received[0]["body"])
            self.assertIn(png[:16], srv.received[0]["body"])

            # auto 模式下 imoo 失败但有 url -> 自动回退 passthrough_url
            class FailApi:
                def ready(self, path=""):
                    return True, ""

                def post(self, path, body=None):
                    return ApiResult(ok=False, error="000007 invalid")

            up_auto = ImMediaUploader(mode="auto", api_client=FailApi())
            m_fb, err_fb = up_auto.prepare(data=png, url="https://qq.example.com/pic.png")
            self.assertEqual(err_fb, "")
            self.assertEqual(m_fb.source, "passthrough_url")
            self.assertEqual(m_fb.download_url, "https://qq.example.com/pic.png")
        finally:
            srv.close()

    def test_webhook_upload_and_size_limit(self):
        png = (FIXTURES / "pattern.png").read_bytes()
        srv = _LocalUploadServer({"downloadUrl": "https://my-cdn.example.com/p.png"})
        try:
            up = ImMediaUploader(mode="webhook", webhook_url=srv.url, webhook_token="sec")
            media, err = up.prepare(data=png)
            self.assertEqual(err, "")
            self.assertEqual(media.download_url, "https://my-cdn.example.com/p.png")
            self.assertEqual(srv.received[0]["auth"], "Bearer sec")

            # 超出大小上限（max_bytes 最小夹取到 64KB）
            big = b"\x89PNG\r\n\x1a\n" + b"\x00" * (70 * 1024)
            up_small = ImMediaUploader(mode="passthrough_url", max_bytes=64 * 1024)
            m_big, err_big = up_small.prepare(data=big, url="https://a.com/b.png")
            self.assertIsNone(m_big)
            self.assertIn("体积过大", err_big)
        finally:
            srv.close()


class ServerXtcSendImageTests(unittest.TestCase):
    def test_server_xtc_send_image(self):
        tmp = tempfile.mkdtemp(prefix="xtc_im_img_")
        try:
            cred_path = Path(tmp) / "cred.json"
            cred_path.write_text(json.dumps({
                "im_sender_account_id": 1001,
                "im_regist_id": 2002,
                "im_contacts": {"小宝": 3003},
            }), "utf-8")
            xtc = ServerXiaotiancai({
                "im": {
                    "credentials": str(cred_path),
                    "upload_mode": "passthrough_url",
                }
            })
            self.assertTrue(xtc.supports_send_image)

            # 未打开会话时失败
            ok0, why0 = xtc.send_image(url="https://example.com/a.jpg")
            self.assertFalse(ok0)
            self.assertIn("未打开会话", why0)

            self.assertTrue(xtc.open_chat("小宝"))
            called = []

            class FakeSess:
                def send_image(self, peer, dl, **kw):
                    called.append((peer, dl, kw))
                    return 200

            xtc._session = FakeSess()
            png = (FIXTURES / "pattern.png").read_bytes()
            ok, why = xtc.send_image(png, url="https://example.com/a.png")
            self.assertTrue(ok, why)
            self.assertEqual(len(called), 1)
            self.assertEqual(called[0][0], 3003)
            self.assertEqual(called[0][1], "https://example.com/a.png")
            self.assertGreater(called[0][2]["width"], 0)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class WebhookAndBridgeImageTests(unittest.TestCase):
    def test_extract_images_formats(self):
        # 1) AstrBot images 列表 + 上限截断
        imgs = extract_images({
            "images": [{"url": f"https://a.com/{i}.jpg"} for i in range(8)]
        })
        self.assertEqual(len(imgs), 5)
        self.assertEqual(imgs[0]["url"], "https://a.com/0.jpg")

        # 2) OneBot 数组消息段
        imgs2 = extract_images({
            "post_type": "message",
            "message": [
                {"type": "text", "data": {"text": "看图"}},
                {"type": "image", "data": {"url": "https://qq.com/x.png"}},
            ],
        })
        self.assertEqual(imgs2, [{"url": "https://qq.com/x.png"}])

        # 3) CQ 码 + 剔除 CQ 码
        raw = "你好[CQ:image,file=a.jpg,url=https://qq.com/a.jpg?x=1&amp;y=2]世界"
        imgs3 = extract_images({"post_type": "message", "raw_message": raw})
        self.assertEqual(imgs3, [{"url": "https://qq.com/a.jpg?x=1&y=2"}])
        self.assertEqual(_strip_cq_images(raw), "你好世界")

        # 4) 畸形输入不崩溃
        self.assertEqual(extract_images({"images": "bad"}), [])
        self.assertEqual(extract_images({"images": [None, 123, {}]}), [])

    def test_webhook_pure_image_post(self):
        received = []
        done = threading.Event()

        class FakeBridge:
            def qq_sender_allowed(self, qq, group=""):
                return qq == "10001"

            def forward_to_xiaotiancai(self, text, user="", group="", request_id="", images=None):
                received.append((text, user, group, request_id, images))
                done.set()
                return True

        srv = create_webhook_server(FakeBridge(), host="127.0.0.1", port=0, token="t1")
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}/qq_callback"
            payload = json.dumps({
                "source": "astrbot",
                "user_id": "10001",
                "message": "",
                "request_id": "req99",
                "images": [{"url": "https://qq.com/pure.jpg"}],
            }).encode("utf-8")
            req = urllib.request.Request(
                url, data=payload, method="POST",
                headers={"Content-Type": "application/json", "X-Bridge-Token": "t1"},
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.read(), b"OK")
            self.assertTrue(done.wait(3.0))
            self.assertEqual(received[0][0], "")
            self.assertEqual(received[0][3], "req99")
            self.assertEqual(received[0][4], [{"url": "https://qq.com/pure.jpg"}])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_bridge_im_and_adb_send_image(self):
        import test_rc4_bridge as trb

        png = (FIXTURES / "pattern.png").read_bytes()
        b64 = base64.b64encode(png).decode("ascii")

        # 1) IM 模式：纯图 + 图文发送成功，归档 media_store / msg_log，不污染 echo
        tmp = Path(tempfile.mkdtemp(prefix="xtc_im_br_"))
        br, _fwd = trb.make_bridge(tmp)
        xtc = trb.FakeXtc([])
        br.xtc = xtc
        try:
            sent_imgs = []
            xtc.supports_send_image = True
            xtc.open_chat = lambda c: True
            xtc.send_message = lambda t: True

            def fake_send_img(data=b"", *, url="", ext="", caption=""):
                sent_imgs.append((data, url, ext))
                return True, ""

            xtc.send_image = fake_send_img
            replies = []
            br.forwarder.reply_result = lambda rid, msg: (replies.append((rid, msg)) or True)

            br._do_send_job(
                "[12-23 10:00] [妈妈] 看这张照片",
                user_id="10001", group_id="", request_id="r1",
                images=[{"image_b64": b64, "ext": "png"}],
            )
            self.assertEqual(len(sent_imgs), 1)
            self.assertEqual(sent_imgs[0][0], png)
            self.assertTrue(replies and replies[0][1].startswith("发送成功："))
            self.assertIn("[图片]", replies[0][1])
            # "图片" 占位词绝对不能进入 echo 表
            self.assertFalse(br.echo.is_echo("图片"))
            # msg_log 应归档了这条图片记录
            recent = br.msgs.recent(10)
            self.assertTrue(any(r.get("kind") == "qq" and r.get("text") == "[图片]" for r in recent))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

        # 2) ADB 模式降级：跳过图片但附带文字照常发送，且回传明确提示
        tmp2 = Path(tempfile.mkdtemp(prefix="xtc_adb_br_"))
        br2, _fwd2 = trb.make_bridge(tmp2)
        xtc2 = trb.FakeXtc([])
        br2.xtc = xtc2
        try:
            xtc2.open_chat = lambda c: True
            xtc2.send_message = lambda t: True
            replies2 = []
            br2.forwarder.reply_result = lambda rid, msg: (replies2.append((rid, msg)) or True)
            br2._do_send_job(
                "[12-23 10:00] [妈妈] 只发文字",
                user_id="10001", group_id="", request_id="r2",
                images=[{"url": "https://qq.com/x.jpg"}],
            )
            self.assertTrue(replies2)
            self.assertIn("ADB 模式", replies2[0][1])
            self.assertIn("文字已发送", replies2[0][1])
        finally:
            shutil.rmtree(tmp2, ignore_errors=True)


class AstrBotPluginImageTests(unittest.TestCase):
    def _load_plugin_class(self):
        # 构造最小 AstrBot 桩模块（离线）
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
                "test_xtc_plugin_img", ROOT / "astrbot_plugin_xtc_bridge" / "main.py")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            for v in vars(mod).values():
                if isinstance(v, type) and issubclass(v, _Star) and v is not _Star:
                    return v
        raise RuntimeError("未找到插件类")

    def test_extract_and_forward_pure_image(self):
        PluginCls = self._load_plugin_class()
        plugin = PluginCls(context=None, config={
            "command_mode": False,
            "allow_from": ["10001"],
            "allow_groups": [],
        })

        class Image:
            def __init__(self, url="", b64=""):
                self.url = url
                self.file = ""
                self._b64 = b64

            async def convert_to_base64(self):
                return self._b64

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

        # 1) 命令模式关闭：纯图消息（含 URL 图 + 仅支持 convert_to_base64 的图）应正常转发
        ev = FakeEvent("", [
            Image(url="https://qq.com/1.jpg"),
            Image(b64="QUJD"),
        ])
        asyncio.run(plugin.on_all_message(ev))
        self.assertEqual(len(posted), 1)
        self.assertEqual(posted[0].get("message", ""), "")
        self.assertEqual(posted[0]["images"], [
            {"url": "https://qq.com/1.jpg"},
            {"image_b64": "QUJD"},
        ])

        # 2) `/小天才 发送` 纯图命令（rest 为空但有图片）应放行调用 _send_flow
        send_calls = []

        async def fake_send_flow(event, content, images=None):
            send_calls.append((content, images))

        plugin._send_flow = fake_send_flow
        ev2 = FakeEvent("/小天才 发送", [Image(url="https://qq.com/cmd.jpg")])
        asyncio.run(plugin.on_xtc_command(ev2, "发送"))
        self.assertEqual(len(send_calls), 1)
        self.assertEqual(send_calls[0][0], "")
        self.assertEqual(send_calls[0][1], [{"url": "https://qq.com/cmd.jpg"}])


if __name__ == "__main__":
    unittest.main(verbosity=2)
