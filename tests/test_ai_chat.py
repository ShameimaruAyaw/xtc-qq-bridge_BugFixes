# -*- coding: utf-8 -*-
"""小天才端 AI 对话（桥接侧）离线测试：不需要设备、AstrBot 或网络。

覆盖：
* AIChatHistory 的追加/裁剪/持久化/清空/多会话隔离/容量上限；
* PluginClient.ai_chat 的 URL、鉴权头、JSON 载荷与失败返回；
* `/小天才 对话` 的命令分发（入队、用法、清空、未启用/非插件模式）；
* 工作线程一轮：成功写历史、失败不写历史、超长回复截断并按单条上限分条、
  persona/channel_context 透传、异常不杀线程；
* 配置默认值（enabled/history 默认 true、max_reply_chars 默认 1800）与
  history=false 不创建文件。

用法：python3 -B tests/test_ai_chat.py
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

try:  # Windows 控制台默认 GBK，中文用例名会整条丢失
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

from xtc_qq_bridge import runtime_paths  # noqa: E402
from xtc_qq_bridge.ai_history import AIChatHistory  # noqa: E402
from xtc_qq_bridge.bridge.ai_chat import AIChatMixin  # noqa: E402
from xtc_qq_bridge.bridge import ai_chat as ai_chat_mod  # noqa: E402
from xtc_qq_bridge.bridge.commands import CommandMixin  # noqa: E402
from xtc_qq_bridge.bridge.history import HistoryMixin  # noqa: E402
from xtc_qq_bridge import plugin_client as plugin_client_mod  # noqa: E402
from xtc_qq_bridge.plugin_client import PluginClient  # noqa: E402

_checks = 0
_fails: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    global _checks
    _checks += 1
    print(f"[{'PASS' if ok else 'FAIL'}] {label}" + (f"  {detail}" if detail else ""))
    if not ok:
        _fails.append(label + (f" — {detail}" if detail else ""))


# ------------------------------------------------------------------ 测试替身
class _Logger:
    def __init__(self):
        self.lines: list[tuple[str, str]] = []

    def _add(self, level: str, msg, *a, **k):
        self.lines.append((level, str(msg)))

    def debug(self, msg, *a, **k): self._add("debug", msg, *a, **k)
    def info(self, msg, *a, **k): self._add("info", msg, *a, **k)
    def warning(self, msg, *a, **k): self._add("warning", msg, *a, **k)
    def error(self, msg, *a, **k): self._add("error", msg, *a, **k)
    def exception(self, msg, *a, **k): self._add("exception", msg, *a, **k)


class _FakeAI:
    """按顺序返回预设结果；Exception 结果会被抛出（验证线程兜底）。"""

    def __init__(self, results):
        self.results = list(results)
        self.calls: list[dict] = []
        self.lock = threading.Lock()

    def ai_chat(self, message, session_id="", contexts=None, timeout=60.0,
                persona="", channel_context=""):
        with self.lock:
            self.calls.append({"message": message, "session_id": session_id,
                               "contexts": list(contexts or []), "timeout": timeout,
                               "persona": persona,
                               "channel_context": channel_context})
            result = self.results.pop(0) if self.results else {"ok": False,
                                                               "error": "无预设结果"}
        if isinstance(result, BaseException):
            raise result
        return result


class _Harness(CommandMixin, AIChatMixin, HistoryMixin):
    """最小桥接：只组合命令/AI/帮助三个 mixin，不碰 ADB 与真实数据目录。"""

    _XTC_USAGE = ("用法（测试）：\n"
                  "/小天才 搜索 <昵称>          找人\n"
                  "/小天才 关于                  版本")

    def __init__(self, cfg: dict | None = None, logger=None):
        self.cfg = cfg or {}
        self.logger = logger or _Logger()
        self._xtc_cmd_prefix = "/小天才"
        self._log_seen: dict[str, float] = {}
        self.replies: list[str] = []
        self.reply_ok = True
        # 模拟 core.__init__ 的读取/夹取（AIChatMixin 自己不管这个配置）
        try:
            limit = int((self.cfg.get("xiaotiancai") or {}).get("max_text_chars", 900))
        except (TypeError, ValueError):
            limit = 900
        self._xtc_max_text_chars = max(50, min(limit, 4000))
        self._init_ai_chat()

    def _reply_into_xtc(self, text: str) -> bool:
        self.replies.append(str(text))
        return self.reply_ok


class _Resp:
    def __init__(self, obj: dict, status: int = 200):
        self._body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.status = status

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


# ------------------------------------------------------------------ 临时数据目录
_DIRS: list[Path] = []
_DATA = {"dir": Path(tempfile.mkdtemp(prefix=".aichat_data_"))}
_DIRS.append(_DATA["dir"])
_ORIG_DATA_PATH = runtime_paths.data_path


def _fake_data_path(name: str) -> Path:
    return _DATA["dir"] / name


runtime_paths.data_path = _fake_data_path


def new_data_dir() -> Path:
    d = Path(tempfile.mkdtemp(prefix=".aichat_data_"))
    _DIRS.append(d)
    _DATA["dir"] = d
    return d


def _cfg(max_text_chars=None, **ai_cfg) -> dict:
    cfg = {
        "forward": {"mode": "plugin",
                    "plugin": {"base_url": "http://127.0.0.1:11452", "token": "tok"}},
        "ai_chat": ai_cfg,
        # 渠道上下文用例要能验证号码确实来自配置
        "target": {"xtc_contact": "小宝", "qq_private": "10001", "qq_group": "20002"},
        "webhook": {"allow_from": ["30003"], "allow_groups": ["40004"]},
    }
    if max_text_chars is not None:
        cfg["xiaotiancai"] = {"max_text_chars": max_text_chars}
    return cfg


def wait_until(pred, timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return bool(pred())


def _roles(rows: list[dict]) -> list[str]:
    return [r.get("role") for r in rows]


# ------------------------------------------------------------------ AIChatHistory
def test_history() -> None:
    root = new_data_dir() / "ai_history.json"
    h = AIChatHistory(path=str(root), max_messages=4)
    for i in range(6):
        h.append("s1", "user", f"u{i}")
        h.append("s1", "assistant", f"a{i}")
    rows = h.recent("s1")
    check("历史按 history_max_messages 裁剪", len(rows) == 4, str(len(rows)))
    check("裁剪后保留最新消息",
          [r["content"] for r in rows] == ["u4", "a4", "u5", "a5"],
          str([r["content"] for r in rows]))
    check("recent 返回 role/content（不带 ts）",
          all(set(r) == {"role", "content"} for r in rows))
    check("recent(limit) 可取更少", [r["content"] for r in h.recent("s1", 2)]
          == ["u5", "a5"])

    h.flush()
    check("历史文件已落盘", root.exists())
    raw = json.loads(root.read_text(encoding="utf-8"))
    check("文件格式 version=1", raw.get("version") == 1)
    check("文件里按 session_id 分桶",
          list((raw.get("sessions") or {}).keys()) == ["s1"])
    h2 = AIChatHistory(path=str(root), max_messages=4)
    check("重启后能读回同一上下文",
          [r["content"] for r in h2.recent("s1")] == ["u4", "a4", "u5", "a5"])

    h.append("s2", "user", "另一个会话")
    check("多会话互不串味", [r["content"] for r in h.recent("s1")]
          == ["u4", "a4", "u5", "a5"] and
          [r["content"] for r in h.recent("s2")] == ["另一个会话"])

    check("clear(session) 只清指定会话", h.clear("s1") is True)
    check("清空后该会话为空", h.recent("s1") == [])
    check("清空不影响其它会话", [r["content"] for r in h.recent("s2")] == ["另一个会话"])
    h3 = AIChatHistory(path=str(root), max_messages=4)
    check("清空结果已持久化", h3.recent("s1") == [] and
          [r["content"] for r in h3.recent("s2")] == ["另一个会话"])

    check("clear() 清空全部", h.clear() is True and h.recent("s2") == [])

    # 单会话硬上限 200 条
    h4 = AIChatHistory(path=str(new_data_dir() / "cap.json"), max_messages=500)
    for i in range(250):
        h4.append("s", "user", f"m{i}")
    capped = h4.recent("s", 1000)
    check("单会话最多保留 200 条", len(capped) == 200, str(len(capped)))
    check("超过 200 条时淘汰最旧", capped[0]["content"] == "m50", capped[0]["content"])

    # 最多 20 个会话（LRU）
    h5 = AIChatHistory(path=str(new_data_dir() / "sessions.json"), max_messages=2)
    for i in range(25):
        h5.append(f"s{i}", "user", f"内容{i}")
    check("最多保留 20 个会话", h5.recent("s4") == [] and h5.recent("s5") != [])
    check("最近使用的会话仍在", [r["content"] for r in h5.recent("s24")] == ["内容24"])


# ------------------------------------------------------------------ PluginClient.ai_chat
def test_plugin_client() -> None:
    orig = plugin_client_mod.urllib.request.urlopen
    captured: dict = {}

    def fake_ok(req, timeout=None):
        captured["req"] = req
        captured["timeout"] = timeout
        return _Resp({"ok": True, "reply": "你好呀"})

    try:
        plugin_client_mod.urllib.request.urlopen = fake_ok
        c = PluginClient(base_url="http://127.0.0.1:11452/", token="tok")
        out = c.ai_chat("在吗", session_id="s1",
                        contexts=[{"role": "user", "content": "上一句"},
                                  {"bad": "忽略"}], timeout=12,
                        persona="小暖", channel_context="来自手表")
        req = captured.get("req")
        check("ai_chat 返回插件 JSON", out == {"ok": True, "reply": "你好呀"}, str(out))
        check("ai_chat 请求 /api/ai_chat",
              req is not None and req.full_url.endswith("/api/ai_chat"),
              getattr(req, "full_url", ""))
        check("ai_chat 带 X-Bridge-Token",
              req is not None and req.headers.get("X-bridge-token") == "tok",
              str(getattr(req, "headers", {})))
        payload = json.loads((req.data or b"{}").decode("utf-8"))
        check("ai_chat 请求体 message/session_id",
              payload.get("message") == "在吗" and payload.get("session_id") == "s1",
              str(payload))
        check("ai_chat 请求体 contexts 只含合法项",
              payload.get("contexts") == [{"role": "user", "content": "上一句"}],
              str(payload.get("contexts")))
        check("ai_chat 请求体 timeout", payload.get("timeout") == 12,
              str(payload.get("timeout")))
        check("ai_chat 请求体 persona", payload.get("persona") == "小暖", str(payload))
        check("ai_chat 请求体 channel_context",
              payload.get("channel_context") == "来自手表", str(payload))
        check("ai_chat HTTP 超时 = timeout+10", captured.get("timeout") == 22,
              str(captured.get("timeout")))
    finally:
        plugin_client_mod.urllib.request.urlopen = orig

    # ok=false：原样把插件错误交给调用方
    def fake_fail(req, timeout=None):
        captured["req"] = req
        return _Resp({"ok": False, "error": "模型忙"})

    try:
        plugin_client_mod.urllib.request.urlopen = fake_fail
        out = PluginClient(base_url="http://127.0.0.1:1", token="tok").ai_chat("x")
        check("ai_chat 返回 ok=false", out == {"ok": False, "error": "模型忙"}, str(out))
        payload = json.loads((captured.get("req").data or b"{}").decode("utf-8"))
        check("persona/channel_context 为空时不传字段",
              "persona" not in payload and "channel_context" not in payload,
              str(payload))
    finally:
        plugin_client_mod.urllib.request.urlopen = orig

    # 连不上/超时/HTTP 503 -> None
    def fake_error(req, timeout=None):
        raise RuntimeError("boom")

    try:
        plugin_client_mod.urllib.request.urlopen = fake_error
        check("ai_chat 连接异常返回 None",
              PluginClient(base_url="http://127.0.0.1:1").ai_chat("x") is None)
    finally:
        plugin_client_mod.urllib.request.urlopen = orig

    def fake_503(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 503, "busy", {}, None)

    try:
        plugin_client_mod.urllib.request.urlopen = fake_503
        check("ai_chat HTTP 503 返回 None",
              PluginClient(base_url="http://127.0.0.1:1").ai_chat("x") is None)
    finally:
        plugin_client_mod.urllib.request.urlopen = orig

    # 非 ASCII token 走 access_token 查询串（_auth_request 既有行为）
    def fake_token(req, timeout=None):
        captured["req"] = req
        return _Resp({"ok": True, "reply": "ok"})

    try:
        plugin_client_mod.urllib.request.urlopen = fake_token
        PluginClient(base_url="http://127.0.0.1:1", token="令牌").ai_chat("x")
        req = captured.get("req")
        check("非 ASCII token 走 access_token",
              req is not None and "access_token=" in req.full_url
              and "X-bridge-token" not in req.headers,
              getattr(req, "full_url", ""))
    finally:
        plugin_client_mod.urllib.request.urlopen = orig


# ------------------------------------------------------------------ 命令分发
def test_commands() -> None:
    new_data_dir()
    br = _Harness(_cfg())
    check("配置默认 enabled=true", br._ai_enabled is True)
    check("配置默认 history=true", br._ai_history_enabled is True)
    check("配置默认值",
          br._ai_history_max == 20 and br._ai_timeout == 60.0
          and br._ai_max_reply == 1800 and br._ai_session_id == "xtc-watch-ai",
          f"{br._ai_history_max}/{br._ai_timeout}/{br._ai_max_reply}/{br._ai_session_id}")
    check("默认不使用自定义人格（留空 = AstrBot 默认）", br._ai_persona == "")
    ctx = br._ai_channel_context
    check("渠道上下文说明来自小天才手表", "小天才手表" in ctx and "不是 QQ" in ctx, ctx[:120])
    check("渠道上下文含对话对象昵称", "小宝" in ctx, ctx[:160])
    check("渠道上下文含配置的 QQ 目标/白名单",
          all(x in ctx for x in ("10001", "20002", "30003", "40004")), ctx)
    check("渠道上下文含 QQ 能力边界说明", "无法" in ctx or "不可用" in ctx, ctx)
    check("渠道上下文长度 <= 800", len(ctx) <= 800, str(len(ctx)))

    brp = _Harness(_cfg(persona="温柔姐姐", channel_hint="家长在旁边"))
    check("persona 配置读取", brp._ai_persona == "温柔姐姐", brp._ai_persona)
    check("channel_hint 追加到上下文", "家长在旁边" in brp._ai_channel_context,
          brp._ai_channel_context[-80:])

    # 完全没配置 QQ 目标时要明确说"未配置"，不能编造号码
    brn = _Harness({"forward": {"mode": "log"}, "ai_chat": {}})
    check("未配置 QQ 目标时如实说明",
          "未配置" in brn._ai_channel_context, brn._ai_channel_context)

    check("帮助列表含 对话", "对话" in br._xtc_usage(), br._xtc_usage())
    check("对话 帮助写回成功", br._do_cmd_job("/小天才 帮助") is True)
    check("帮助回复含 对话", "对话" in br.replies[-1])

    before = br._ai_queue.qsize()
    check("/小天才 对话 你好 返回成功", br._do_cmd_job("/小天才 对话 你好") is True)
    check("对话内容已入队", br._ai_queue.qsize() == before + 1)
    check("入队后不立即回复", br.replies[-1] != "你好" if br.replies else True)
    check("队列里就是用户问题", br._ai_queue.get_nowait() == "你好")

    n = len(br.replies)
    check("无参数返回用法", br._do_cmd_job("/小天才 对话") is True)
    check("用法含子命令与清空", "对话 <内容>" in br.replies[-1] and
          "清空" in br.replies[-1], br.replies[-1])
    check("无参数不入队", br._ai_queue.qsize() == 0 and len(br.replies) == n + 1)

    # 清空
    br._ai_history.append(br._ai_session_id, "user", "旧问题")
    br._ai_history.append(br._ai_session_id, "assistant", "旧回答")
    check("清空前有上下文", len(br._ai_history.recent(br._ai_session_id)) == 2)
    check("对话 清空 返回成功", br._do_cmd_job("/小天才 对话 清空") is True)
    check("清空回复正确", br.replies[-1] == "已清空 AI 对话上下文", br.replies[-1])
    check("清空后上下文为空", br._ai_history.recent(br._ai_session_id) == [])

    # 别名（含大小写）
    for cmd in ("/小天才 ai 你好", "/小天才 AI 你好", "/小天才 聊天 你好"):
        ok = br._do_cmd_job(cmd)
        queued = br._ai_queue.get_nowait() if br._ai_queue.qsize() else ""
        check(f"{cmd} 可入队", ok is True and queued == "你好", f"{ok}/{queued!r}")

    # 未启用
    br2 = _Harness(_cfg(enabled=False))
    out = br2.fetch_ai_chat("你好")
    check("未启用时 fetch 返回错误文本", isinstance(out, str) and "未开启" in out, str(out))
    check("未启用时不会入队", br2._ai_queue.qsize() == 0)
    check("未启用时清空返回未开启", br2.clear_ai_chat_history() is False)
    check("未启用时命令仍能回复", br2._do_cmd_job("/小天才 对话 你好") is True)
    check("未启用时回复错误文本", "未开启" in br2.replies[-1], br2.replies[-1])

    # forward.mode 不是 plugin
    br3 = _Harness({"forward": {"mode": "log"}, "ai_chat": {}})
    check("非插件模式不建客户端", br3._ai_client is None)
    check("非插件模式不建历史对象", br3._ai_history is None)
    out = br3.fetch_ai_chat("你好")
    check("非插件模式立即返回错误", isinstance(out, str) and "plugin" in out, str(out))
    check("非插件模式不会入队", br3._ai_queue.qsize() == 0)

    # 配置字符串布尔值容错
    br4 = _Harness(_cfg(enabled="false"))
    check("enabled 字符串 false 也能关掉", br4._ai_enabled is False)


# ------------------------------------------------------------------ 工作线程
def test_worker() -> None:
    new_data_dir()
    br = _Harness(_cfg())
    fake = _FakeAI([{"ok": True, "reply": "  我是AI  "},
                    {"ok": True, "reply": "第二句"}])
    br._ai_client = fake
    br._start_ai_chat()
    try:
        check("成功轮次入队返回 None", br.fetch_ai_chat("你好") is None)
        check("工作线程已回复", wait_until(lambda: len(br.replies) >= 1, 5),
              str(br.replies))
        check("回复去首尾空白", br.replies[-1] == "我是AI", br.replies[-1])
        rows = br._ai_history.recent(br._ai_session_id)
        check("成功轮次写入 user+assistant",
              _roles(rows) == ["user", "assistant"]
              and rows[0]["content"] == "你好" and rows[1]["content"] == "我是AI",
              str(rows))
        check("首次请求 contexts 为空", fake.calls[0]["contexts"] == [],
              str(fake.calls[0]["contexts"]))
        check("请求带 session_id/timeout",
              fake.calls[0]["session_id"] == "xtc-watch-ai"
              and fake.calls[0]["timeout"] == 60.0)
        check("首次请求 persona 为空（用 AstrBot 默认人格）",
              fake.calls[0]["persona"] == "", str(fake.calls[0]["persona"]))
        check("首次请求带渠道上下文",
              "小天才手表" in fake.calls[0]["channel_context"],
              fake.calls[0]["channel_context"][:100])

        check("第二轮入队", br.fetch_ai_chat("继续") is None)
        check("第二轮已回复", wait_until(lambda: len(br.replies) >= 2, 5))
        check("第二轮把上一轮作为上下文",
              fake.calls[1]["contexts"] == [
                  {"role": "user", "content": "你好"},
                  {"role": "assistant", "content": "我是AI"}],
              str(fake.calls[1]["contexts"]))
    finally:
        br._stop_ai_chat()
    check("停止后上下文已落盘（可重启读回）",
          len(AIChatHistory(path=str(_DATA["dir"] / "ai_chat_history.json"),
                            max_messages=20).recent("xtc-watch-ai")) == 4)

    # ok=false：只回错误，不写历史
    new_data_dir()
    br2 = _Harness(_cfg())
    br2._ai_client = _FakeAI([{"ok": False, "error": "模型忙"}])
    br2._start_ai_chat()
    try:
        br2.fetch_ai_chat("会失败")
        check("插件失败也会写回错误", wait_until(lambda: bool(br2.replies), 5))
        check("插件失败文案", br2.replies[-1] == "AI 对话失败：模型忙", br2.replies[-1])
        check("失败不写历史", br2._ai_history.recent(br2._ai_session_id) == [])
    finally:
        br2._stop_ai_chat()

    # 连不上插件（None）：同样只回错误
    new_data_dir()
    br3 = _Harness(_cfg())
    br3._ai_client = _FakeAI([None])
    br3._start_ai_chat()
    try:
        br3.fetch_ai_chat("连不上")
        check("插件无响应也会写回错误", wait_until(lambda: bool(br3.replies), 5))
        check("插件无响应文案", "AI 对话失败" in br3.replies[-1], br3.replies[-1])
        check("无响应不写历史", br3._ai_history.recent(br3._ai_session_id) == [])
    finally:
        br3._stop_ai_chat()

    # 客户端抛异常：线程必须活着，下一条还能处理
    new_data_dir()
    br4 = _Harness(_cfg())
    br4._ai_client = _FakeAI([RuntimeError("boom"), {"ok": True, "reply": "活下来了"}])
    br4._start_ai_chat()
    try:
        br4.fetch_ai_chat("第一条")
        check("客户端异常也会回错误", wait_until(lambda: bool(br4.replies), 5))
        check("异常不杀线程", br4._ai_thread is not None and br4._ai_thread.is_alive())
        br4.fetch_ai_chat("第二条")
        check("异常后仍能处理下一条", wait_until(lambda: len(br4.replies) >= 2, 5))
        check("第二条成功", br4.replies[-1] == "活下来了", br4.replies[-1])
    finally:
        br4._stop_ai_chat()

    # 逐段发送：默认 1800 总上限 + 900 单条上限 -> 2 段
    new_data_dir()
    br5 = _Harness(_cfg())
    br5._ai_client = _FakeAI([{"ok": True, "reply": "x" * 2000}])
    br5._start_ai_chat()
    try:
        br5.fetch_ai_chat("长一点")
        marker = "（回复过长，已截断）"
        check("超长回复已分条写回", wait_until(lambda: len(br5.replies) >= 2, 5),
              str(len(br5.replies)))
        chunks = list(br5.replies)
        check("默认总上限 1800 + 单条 900 -> 2 段", len(chunks) == 2, str(len(chunks)))
        check("每段不超过单条上限", all(len(c) <= 900 for c in chunks),
              str([len(c) for c in chunks]))
        full = "".join(chunks)
        check("截断后总长 = max_reply_chars", len(full) == 1800, str(len(full)))
        check("末尾带截断说明", full.endswith(marker), full[-20:])
        rows = br5._ai_history.recent(br5._ai_session_id)
        check("历史存截断后的总文本", rows[-1]["content"] == full,
              str(rows[-1])[:80])
    finally:
        br5._stop_ai_chat()

    # 自定义上限：300 字总上限、100 字单条 -> 3 段
    new_data_dir()
    br5b = _Harness(_cfg(max_reply_chars=300, max_text_chars=100))
    br5b._ai_client = _FakeAI([{"ok": True, "reply": "y" * 500}])
    br5b._start_ai_chat()
    try:
        br5b.fetch_ai_chat("再长一点")
        check("自定义上限分 3 段", wait_until(lambda: len(br5b.replies) >= 3, 5),
              str(len(br5b.replies)))
        chunks = list(br5b.replies)
        check("3 段且每段 <=100",
              len(chunks) == 3 and all(len(c) <= 100 for c in chunks),
              str([len(c) for c in chunks]))
        check("拼接后长度 = 总上限", len("".join(chunks)) == 300,
              str(len("".join(chunks))))
    finally:
        br5b._stop_ai_chat()

    # 人格透传 + 插件返回的实际人格写日志
    new_data_dir()
    brp = _Harness(_cfg(persona="温柔姐姐"))
    fakep = _FakeAI([{"ok": True, "reply": "好", "persona": "温柔姐姐"}])
    brp._ai_client = fakep
    brp._start_ai_chat()
    try:
        brp.fetch_ai_chat("用谁回答")
        check("人格回复已写回", wait_until(lambda: bool(brp.replies), 5))
        check("请求透传 persona", fakep.calls[0]["persona"] == "温柔姐姐",
              str(fakep.calls[0]))
        check("请求透传 channel_context",
              "小天才手表" in fakep.calls[0]["channel_context"],
              fakep.calls[0]["channel_context"][:100])
        check("日志记录实际使用人格",
              any("使用人格" in m and "温柔姐姐" in m for _, m in brp.logger.lines),
              str(brp.logger.lines[-5:]))
    finally:
        brp._stop_ai_chat()

    # 分段中途失败：只重试失败段，失败即停（不重发前面的段）
    new_data_dir()
    br5c = _Harness(_cfg(max_reply_chars=300, max_text_chars=100))
    seen: list[str] = []
    calls = {"n": 0}

    def flaky(text):
        calls["n"] += 1
        seen.append(text)
        # 第 2 段与它的那次重试都失败（第 1 段正常，第 3 段不应被尝试）
        return calls["n"] not in (2, 3)

    br5c._reply_into_xtc = flaky
    orig_sleep = ai_chat_mod.time.sleep
    ai_chat_mod.time.sleep = lambda _s: None
    try:
        ok = br5c._reply_ai_text("a" * 100 + "b" * 100 + "c" * 100)
    finally:
        ai_chat_mod.time.sleep = orig_sleep
    check("第 2 段重试仍失败 -> 返回 False", ok is False)
    check("失败段之后不再发送", calls["n"] == 3, str(calls["n"]))
    check("只重试失败段（不重复第 1 段）",
          len(seen) == 3 and seen[1] == seen[2] and seen[0] != seen[1],
          str([len(x) for x in seen]))

    # history=false：完全不创建/读取文件
    data_dir = new_data_dir()
    br6 = _Harness(_cfg(history=False))
    check("history=false 不建历史对象", br6._ai_history is None)
    br6._ai_client = _FakeAI([{"ok": True, "reply": "不记上下文"}])
    br6._start_ai_chat()
    try:
        br6.fetch_ai_chat("你好")
        check("history=false 仍能回复", wait_until(lambda: bool(br6.replies), 5))
    finally:
        br6._stop_ai_chat()
    check("history=false 不创建文件",
          (data_dir / "ai_chat_history.json").exists() is False)

    # 配置夹取
    br7 = _Harness(_cfg(timeout=1, history_max_messages=999, max_reply_chars=0))
    check("timeout 夹到 5..120", br7._ai_timeout == 5.0, str(br7._ai_timeout))
    check("history_max_messages 有上限", br7._ai_history_max == 200,
          str(br7._ai_history_max))
    check("max_reply_chars 至少为 1", br7._ai_max_reply == 1, str(br7._ai_max_reply))
    br8 = _Harness(_cfg(max_reply_chars=99999))
    check("max_reply_chars 最多 8000", br8._ai_max_reply == 8000,
          str(br8._ai_max_reply))


# ------------------------------------------------------------------ 入口
def main() -> int:
    print("===== AI 对话桥接侧测试 =====")
    try:
        test_history()
        test_plugin_client()
        test_commands()
        test_worker()
    finally:
        runtime_paths.data_path = _ORIG_DATA_PATH
        for d in _DIRS:
            shutil.rmtree(d, ignore_errors=True)
    print(f"\n===== 结果：{_checks - len(_fails)} 通过 / {len(_fails)} 失败 =====")
    if _fails:
        print("失败项：")
        for f in _fails:
            print(" -", f)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
