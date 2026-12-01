# -*- coding: utf-8 -*-
"""rc.4 HTTP/配置/插件/CLI 缺陷回归测试（对应 C1～C5）。

每个用例都对应一条在 1.0.0-rc.3 上复现过的真实缺陷：修复前失败、修复后通过。
全部离线，不需要设备、AstrBot 或网络。

用法：python3 -B tests/test_rc4_http.py
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import tempfile
import threading
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


# --------------------------------------------------------------------- 假 AstrBot 宿主
def load_plugin():
    """加载完整插件源码，仅替代未安装的 AstrBot 宿主 API。"""
    names = (
        "astrbot", "astrbot.api", "astrbot.api.event", "astrbot.core",
        "astrbot.core.message", "astrbot.core.message.message_event_result",
        "astrbot.core.star", "astrbot.core.star.filter",
        "astrbot.core.star.filter.command",
    )
    modules = {name: types.ModuleType(name) for name in names}

    class Star:
        def __init__(self, context):
            self.context = context

    class Chain:
        """够用的 MessageChain：记录 message() 文本，供断言分片内容。"""

        def __init__(self, *args):
            self.texts = list(args)

        def message(self, text):
            self.texts.append(text)
            return self

    modules["astrbot.api"].star = types.SimpleNamespace(Star=Star, Context=object)
    modules["astrbot.api.event"].AstrMessageEvent = object
    modules["astrbot.api.event"].filter = types.SimpleNamespace(
        command=lambda *a, **k: lambda fn: fn,
        event_message_type=lambda *a, **k: lambda fn: fn,
        EventMessageType=types.SimpleNamespace(ALL="all"),
    )
    modules["astrbot.core.message.message_event_result"].MessageChain = Chain
    modules["astrbot.core.star.filter.command"].GreedyStr = str
    spec = importlib.util.spec_from_file_location(
        "xtc_plugin_rc4_test", ROOT / "astrbot_plugin_xtc_bridge/main.py")
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, modules):
        spec.loader.exec_module(module)
    return module


PLUGIN = load_plugin()


class RecLogger:
    """记录日志调用，供断言"告警/错误确实打出来了"。"""

    def __init__(self):
        self.lines: list[tuple[str, str]] = []

    def _rec(self, level, msg, *a):
        self.lines.append((level, str(msg) % a if a else str(msg)))

    def info(self, msg, *a):
        self._rec("info", msg, *a)

    def warning(self, msg, *a):
        self._rec("warning", msg, *a)

    def error(self, msg, *a):
        self._rec("error", msg, *a)

    def exception(self, msg, *a):
        self._rec("exception", msg, *a)

    def text(self, level=None):
        return "\n".join(m for lv, m in self.lines if level is None or lv == level)


class FakeEvent:
    """模拟 AstrMessageEvent 的发送/结果语义。

    `send()` 与 AstrBot 基类/aiocqhttp 适配器一致：真正发送并置
    `_has_send_oper=True`。旧代码的长历史分支完全不经过它（走
    context.send_message 带外发送），所以本类能反向验证 C2。
    """

    def __init__(self, group: str = ""):
        self.sent: list = []
        self.results: list = []
        self._has_send_oper = False
        self._group = group
        self.session = types.SimpleNamespace(platform_id="napcat")

    def get_sender_id(self):
        return "10001"

    def get_group_id(self):
        return self._group

    def get_sender_name(self):
        return "测试用户"

    def plain_result(self, text):
        return text

    def set_result(self, result):
        self.results.append(result)

    async def send(self, chain):
        self.sent.append(chain)
        self._has_send_oper = True


class _Resp:
    """urllib.request.urlopen 的假响应（够 PluginClient 用）。"""

    status = 200

    def __init__(self, body: str):
        self._body = body.encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _CaptureHandler(BaseHTTPRequestHandler):
    """记录收到的 token（请求头 / access_token 查询参数），回固定 JSON。"""

    records: list[dict] = []

    def log_message(self, fmt, *args):  # 静默
        pass

    def do_POST(self):
        parsed = urlparse(self.path)
        try:
            n = int(self.headers.get("Content-Length", 0) or 0)
        except (TypeError, ValueError):
            n = 0
        body = self.rfile.read(n) if n else b"{}"
        _CaptureHandler.records.append({
            "path": parsed.path,
            "query": parse_qs(parsed.query),
            "header": self.headers.get("X-Bridge-Token", "") or "",
            "body": body,
        })
        data = json.dumps({"ok": True, "accepted": True}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class CaptureServer:
    """本地捕获服务：上下文管理器，退出时关闭。"""

    def __init__(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _CaptureHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        _CaptureHandler.records = []
        self.thread.start()
        host, port = self.server.server_address[:2]
        self.base_url = f"http://{host}:{port}"
        return self

    def __exit__(self, *a):
        self.server.shutdown()
        self.server.server_close()
        return False

    @property
    def last(self) -> dict:
        return _CaptureHandler.records[-1]


# ===================================================================== C1
class TokenTests(unittest.TestCase):
    """C1：非 ASCII token 在插件 _auth 与两端 HTTP 头都必须可用。"""

    @staticmethod
    def _handler(plugin, path: str = "", token_header: str = ""):
        handler = PLUGIN._HttpHandler.__new__(PLUGIN._HttpHandler)
        handler.path = path
        handler.headers = {"X-Bridge-Token": token_header} if token_header else {}
        handler.plugin = plugin
        return handler

    @staticmethod
    def _auth_plugin(token: str):
        return types.SimpleNamespace(config={"token": token},
                                     _lg=lambda: RecLogger(),
                                     _token_warned=False)

    def test_plugin_auth_utf8_bytes(self):
        """插件 _auth：café/口令 的请求头与 access_token 查询参数都要通过。"""
        plugin = self._auth_plugin("口令")
        check = PLUGIN._HttpHandler._auth
        self.assertTrue(check(self._handler(plugin, token_header="口令")),
                        "非 ASCII token 放在请求头时旧实现 compare_digest 抛 TypeError→401")
        # 查询参数形式（HTTP 头只能 latin-1，客户端会改走 query）
        query = "access_token=" + "%E5%8F%A3%E4%BB%A4"   # 口令
        self.assertTrue(check(self._handler(plugin, path="/api/forward?" + query)),
                        "access_token 查询参数必须被接受")
        self.assertFalse(check(self._handler(plugin, token_header="错误")),
                         "错误 token 必须仍返回 401")

        cafe = self._auth_plugin("café")
        self.assertTrue(check(self._handler(cafe, token_header="café")),
                        "café 是 latin-1 可编码的，请求头路径也必须通过")
        ascii_plugin = self._auth_plugin("abc")
        self.assertTrue(check(self._handler(ascii_plugin, token_header="abc")),
                        "ASCII token 行为必须保持不变")

        both = self._handler(plugin, path="/api/forward?access_token=%E5%8F%A3%E4%BB%A4",
                             token_header="错误")
        self.assertFalse(check(both),
                         "请求头优先：头不对时不能被查询参数悄悄放行")

    def test_wrong_token_still_401(self):
        """错误 token 仍要在 HTTP 层回 401（不能因为改成字节比较而放行）。"""
        replies: list = []
        handler = self._handler(self._auth_plugin("口令"), path="/api/forward",
                                token_header="错误")
        handler._json = lambda body, code=200: replies.append((body, code))
        handler.do_POST()
        self.assertEqual(1, len(replies), "do_POST 应直接返回 401，不进入转发")
        self.assertEqual(401, replies[0][1])

    def test_plugin_http_post_token_encoding(self):
        """插件 -> 桥接：非 latin-1 token 改走 access_token，café/ASCII 仍走请求头。"""
        with CaptureServer() as cap:
            PLUGIN.Main._http_post(cap.base_url + "/qq_callback", {"message": "x"}, "口令")
            self.assertEqual(["口令"], cap.last["query"].get("access_token"),
                             "中文 token 必须走 percent-encoded 查询参数")
            self.assertEqual("", cap.last["header"], "中文 token 不能塞进请求头")
        with CaptureServer() as cap:
            PLUGIN.Main._http_post(cap.base_url + "/qq_callback", {"message": "x"}, "café")
            self.assertEqual("café", cap.last["header"], "latin-1 token 仍走请求头")
            self.assertNotIn("access_token", cap.last["query"])
        with CaptureServer() as cap:
            PLUGIN.Main._http_post(cap.base_url + "/qq_callback", {"message": "x"}, "abc")
            self.assertEqual("abc", cap.last["header"], "ASCII token 行为不变")

    def test_plugin_client_non_latin1_token_goes_to_query(self):
        """PluginClient：口令 不再抛 UnicodeEncodeError，改走 access_token。"""
        seen = {}

        def fake_urlopen(req, timeout=None):
            seen["url"] = req.full_url
            seen["header"] = req.get_header("X-bridge-token")
            return _Resp('{"ok": true, "accepted": true}')

        from xtc_qq_bridge import plugin_client

        with patch.object(plugin_client.urllib.request, "urlopen", fake_urlopen):
            ok, why = plugin_client.PluginClient(
                base_url="http://127.0.0.1:11452", token="口令").send_detail(
                    "private", "10001", "hi")
        self.assertTrue(ok, why)
        self.assertIsNone(seen["header"], "中文 token 不能进请求头")
        query = parse_qs(urlparse(seen["url"]).query)
        self.assertEqual(["口令"], query.get("access_token"),
                         "中文 token 必须 percent-encoded 后放进 access_token")

    def test_plugin_client_latin1_token_header_unchanged(self):
        """PluginClient：café/ASCII 仍走 X-Bridge-Token 请求头（ASCII 行为不变）。"""
        seen = {}

        def fake_urlopen(req, timeout=None):
            seen["url"] = req.full_url
            seen["header"] = req.get_header("X-bridge-token")
            return _Resp('{"ok": true, "accepted": true}')

        from xtc_qq_bridge import plugin_client

        for token in ("café", "abc"):
            seen.clear()
            with patch.object(plugin_client.urllib.request, "urlopen", fake_urlopen):
                ok, why = plugin_client.PluginClient(
                    base_url="http://127.0.0.1:11452", token=token).send_detail(
                        "private", "10001", "hi")
            self.assertTrue(ok, why)
            self.assertEqual(token, seen["header"])
            self.assertNotIn("access_token", seen["url"])

    def test_plugin_client_query_roundtrip_accepted_by_plugin_auth(self):
        """端到端：PluginClient 组包 -> 本地服务 -> 插件 _auth 的同一套约定。"""
        from urllib.parse import quote

        from xtc_qq_bridge.plugin_client import PluginClient

        with CaptureServer() as cap:
            ok = PluginClient(base_url=cap.base_url, token="口令").reply_result(
                "req1", "结果")
            self.assertTrue(ok, "口令 token 的回执请求不能崩")
            got = (cap.last["query"].get("access_token") or [""])[0]
        self.assertEqual("口令", got, "查询参数解码后必须等于原 token")
        handler = self._handler(self._auth_plugin("口令"),
                                path="/api/result?access_token=" + quote("口令"))
        self.assertTrue(PLUGIN._HttpHandler._auth(handler),
                        "插件 _auth 必须接受客户端用 access_token 传来的中文 token")


# ===================================================================== C5/C2
class FlowTests(unittest.IsolatedAsyncioTestCase):
    """C5：桥接不回 /api/result 时必须给失败反馈；C2：发送后不能触发 LLM。"""

    async def asyncSetUp(self):
        self.plugin = PLUGIN.Main(types.SimpleNamespace())
        self.plugin._loop = asyncio.get_running_loop()

    async def test_timeout_reports_failure_for_every_flow(self):
        event = FakeEvent()

        async def no_result(*args, **kwargs):
            return None

        self.plugin._post_and_wait = no_result
        flows = (
            ("发送", lambda: self.plugin._send_flow(event, "你好")),
            ("登录", lambda: self.plugin._login_flow(event)),
            ("自动登录", lambda: self.plugin._toggle_flow(event, "auto_login")),
            ("初始化", lambda: self.plugin._toggle_flow(event, "init")),
            ("历史消息", lambda: self.plugin._history_flow(event, "20")),
            ("查看图片", lambda: self.plugin._view_image_flow(event, "#abcd1234")),
        )
        for name, flow in flows:
            event.results.clear()
            event._has_send_oper = False
            await flow()
            text = "\n".join(str(r) for r in event.results)
            self.assertIn("未返回结果", text, f"{name} 超时后用户没有任何反馈")
            self.assertTrue(event._has_send_oper,
                            f"{name} 超时反馈后事件仍未标记为已处理（会再触发 LLM）")

    async def test_normal_result_paths_unchanged(self):
        event = FakeEvent()

        async def ok_result(*args, **kwargs):
            return "处理成功"

        self.plugin._post_and_wait = ok_result
        await self.plugin._send_flow(event, "你好")
        self.assertEqual(["处理成功"], event.results)
        await self.plugin._login_flow(event)
        self.assertEqual(["处理成功", "处理成功"], event.results)
        await self.plugin._history_flow(event, "20")
        self.assertEqual(["处理成功", "处理成功", "处理成功"], event.results)
        await self.plugin._view_image_flow(event, "#abcd1234")
        self.assertEqual("处理成功", event.results[-1])

    async def test_long_history_chunks_mark_event_handled(self):
        """C2：>1200 字历史走分片时，必须用 event.send（置 _has_send_oper）。"""
        event = FakeEvent()

        async def long_result(*args, **kwargs):
            return "\n".join(f"第{i}行历史消息内容" for i in range(400))

        self.plugin._post_and_wait = long_result
        await self.plugin._history_flow(event, "30")
        self.assertGreaterEqual(len(event.sent), 2, "长历史必须分成多片发送")
        self.assertEqual([], event.results, "分片路径不应再走 set_result")
        self.assertTrue(event._has_send_oper,
                        "旧实现走 context.send_message 带外发送，标志仍为 False → LLM 会再答一遍")

    async def test_send_fallback_marks_event_handled(self):
        """C2 兜底：影子事件没有 event.send 时按会话直发，也必须补上已处理标志。"""
        event = FakeEvent()
        event.send = None
        calls: list = []

        async def fake_send_message(session, chain):
            calls.append((session, chain))
            return True

        self.plugin.context = types.SimpleNamespace(send_message=fake_send_message)
        await self.plugin._send_plain_to_session(event, "一段长历史")
        self.assertEqual(1, len(calls), "没有 event.send 时要退回 context.send_message")
        self.assertTrue(calls[0][0].endswith("FriendMessage:10001"), calls[0][0])
        self.assertTrue(event._has_send_oper, "带外发送也必须标记事件已处理")


# ===================================================================== C3
class BindTests(unittest.TestCase):
    """C3：host/port 归一；不能静默监听 0.0.0.0；启动失败要干净退出。"""

    def test_normalize_host_and_port(self):
        from xtc_qq_bridge.config import normalize_bind_host, normalize_bind_port

        for value in ("", "   ", None):
            warns: list = []
            self.assertEqual("127.0.0.1",
                             normalize_bind_host(value, where="webhook.host",
                                                 warn=warns.append),
                             f"host={value!r} 必须回落回环地址，不能监听 0.0.0.0")
            self.assertTrue(warns, f"host={value!r} 回落时必须告警")
        self.assertEqual("0.0.0.0", normalize_bind_host("0.0.0.0"),
                         "显式写 0.0.0.0 时应尊重用户选择")
        self.assertEqual("192.168.1.2", normalize_bind_host(" 192.168.1.2 "))
        with self.assertRaises(SystemExit):
            normalize_bind_host(123, where="webhook.host")

        self.assertEqual(5000, normalize_bind_port(5000))
        self.assertEqual(5001, normalize_bind_port("5001"))
        for bad in (None, "", "abc", 0, -1, 70000, True, [], 50.5):
            with self.assertRaises(SystemExit, msg=f"port={bad!r} 必须报错"):
                normalize_bind_port(bad, where="webhook.port")
        self.assertEqual(0, normalize_bind_port(0, allow_zero=True),
                         "内部/测试允许 port=0（系统分配）")

    def test_webhook_server_defensive_bind(self):
        """即使绕过 config 直接调用 create_webhook_server，也不能绑到 0.0.0.0。"""
        from xtc_qq_bridge import qq_webhook

        class _FakeBridge:
            pass

        for host in ("", None):
            srv = qq_webhook.create_webhook_server(
                _FakeBridge(), host=host, port=0, logger=RecLogger())
            try:
                self.assertEqual("127.0.0.1", srv.server_address[0],
                                 f"host={host!r} 不应绑定 0.0.0.0")
            finally:
                srv.server_close()
        with self.assertRaises(ValueError):
            qq_webhook.create_webhook_server(_FakeBridge(), host=123, port=0)
        with self.assertRaises(ValueError):
            qq_webhook.create_webhook_server(_FakeBridge(), host="127.0.0.1", port=None)

    def test_cli_start_webhook_stops_bridge_on_failure(self):
        """CLI：配置非法/端口占用时要停桥接并 SystemExit，不能裸栈。"""
        from xtc_qq_bridge import qq_webhook
        from xtc_qq_bridge.cli import main as cli_main

        class _Bridge:
            def __init__(self):
                self.stopped = False

            def stop(self):
                self.stopped = True

        class _Server:
            def serve_forever(self):
                pass

        created: list = []
        log = RecLogger()

        def fake_create(bridge, **kwargs):
            created.append(kwargs)
            return _Server()

        orig = qq_webhook.create_webhook_server
        try:
            qq_webhook.create_webhook_server = fake_create
            # 正常值：host 缺失用回环，port 缺失用 5000
            bridge = _Bridge()
            srv = cli_main.start_webhook(
                {"webhook": {"enabled": True}}, bridge, log)
            self.assertIsNotNone(srv)
            self.assertEqual("127.0.0.1", created[-1]["host"])
            self.assertEqual(5000, created[-1]["port"])
            self.assertFalse(bridge.stopped)

            # host 为空/null：回落 127.0.0.1 并告警
            for host in ("", None):
                bridge = _Bridge()
                log = RecLogger()
                cli_main.start_webhook(
                    {"webhook": {"enabled": True, "host": host, "port": 5000}},
                    bridge, log)
                self.assertEqual("127.0.0.1", created[-1]["host"])
                self.assertIn("空", log.text("warning"))
                self.assertFalse(bridge.stopped)

            # port 为空/非整数/越界：SystemExit + bridge.stop()
            for port in (None, "abc", 70000):
                bridge = _Bridge()
                with self.assertRaises(SystemExit):
                    cli_main.start_webhook(
                        {"webhook": {"enabled": True, "host": "127.0.0.1",
                                     "port": port}}, bridge, RecLogger())
                self.assertTrue(bridge.stopped,
                                f"port={port!r} 启动失败后必须停掉桥接")

            # 端口占用等 OSError：同样要停桥接
            def boom(bridge, **kwargs):
                raise OSError("[Errno 98] Address already in use")

            qq_webhook.create_webhook_server = boom
            bridge = _Bridge()
            with self.assertRaises(SystemExit):
                cli_main.start_webhook(
                    {"webhook": {"enabled": True, "host": "127.0.0.1",
                                 "port": 5000}}, bridge, RecLogger())
            self.assertTrue(bridge.stopped, "端口占用后必须停掉桥接")

            # 未启用：不创建、不停桥接、返回 None
            bridge = _Bridge()
            qq_webhook.create_webhook_server = fake_create
            self.assertIsNone(cli_main.start_webhook(
                {"webhook": {"enabled": False}}, bridge, log))
            self.assertFalse(bridge.stopped)
        finally:
            qq_webhook.create_webhook_server = orig

    def test_plugin_http_host_normalization(self):
        """插件 http_host 同规则；http_port 非法要给清晰报错。"""
        plugin = PLUGIN.Main(types.SimpleNamespace())
        plugin.config = {"http_host": None, "http_port": 0}
        plugin._start_http()
        try:
            self.assertEqual("127.0.0.1", plugin._httpd.server_address[0],
                             "http_host 为空/null 时不能监听 0.0.0.0")
        finally:
            plugin._httpd.shutdown()
            plugin._httpd.server_close()
            plugin._httpd = None
        with self.assertRaises(ValueError):
            plugin._normalize_http_host(123)
        for bad in (None, "", "abc", True, -1, 70000):
            with self.assertRaises(ValueError, msg=f"http_port={bad!r} 必须报错"):
                plugin._normalize_http_port(bad)
        self.assertEqual(11452, plugin._normalize_http_port("11452"))
        self.assertEqual(0, plugin._normalize_http_port(0))


# ===================================================================== C4
class ForwardModeTests(unittest.TestCase):
    """C4：forward.mode 必须是 plugin/log，未知/空值不能静默降级为只打日志。"""

    def _write_cfg(self, text: str) -> str:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        path = Path(self._tmp.name) / "config.yaml"
        path.write_text(text, encoding="utf-8")
        return str(path)

    def test_load_config_rejects_bad_mode(self):
        from xtc_qq_bridge.config import load_config

        for mode in ("Plugin", "plugin ", "napcat", ""):
            path = self._write_cfg(f"forward:\n  mode: {json.dumps(mode)}\n")
            with self.assertRaises(SystemExit, msg=f"mode={mode!r} 必须拒绝启动") as ctx:
                load_config(path)
            self.assertIn("forward.mode", str(ctx.exception), f"mode={mode!r} 报错要指到字段")
        path = self._write_cfg("forward:\n  mode:\n")
        with self.assertRaises(SystemExit):
            load_config(path)

    def test_load_config_accepts_plugin_and_log(self):
        from xtc_qq_bridge.config import load_config

        for mode in ("plugin", "log"):
            path = self._write_cfg(f"forward:\n  mode: {mode}\n")
            cfg = load_config(path)
            self.assertEqual(mode, cfg["forward"]["mode"])
        # 没写 mode 的旧配置保持历史默认（log），不算"写错"
        cfg = load_config(self._write_cfg("forward:\n  content_dedup_secs: 1\n"))
        self.assertNotIn("mode", cfg["forward"])

    def test_make_forwarder_rejects_unknown_mode(self):
        from xtc_qq_bridge.bridge import LogForwarder, PluginForwarder, make_forwarder

        for mode in ("Plugin", "plugin ", "napcat", ""):
            with self.assertRaises(SystemExit, msg=f"mode={mode!r} 必须显式报错"):
                make_forwarder({"forward": {"mode": mode}})
        with self.assertRaises(SystemExit):
            make_forwarder({"forward": {"mode": None}})
        self.assertIsInstance(make_forwarder({"forward": {"mode": "log"}}), LogForwarder)
        fwd = make_forwarder({"forward": {"mode": "plugin",
                                          "plugin": {"base_url": "http://127.0.0.1:11452",
                                                     "token": "tk"}}})
        self.assertIsInstance(fwd, PluginForwarder)
        self.assertEqual("tk", fwd.client.token)


if __name__ == "__main__":
    unittest.main(verbosity=2)
