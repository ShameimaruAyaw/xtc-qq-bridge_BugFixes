# -*- coding: utf-8 -*-
"""小天才端 AI 对话（桥接侧）离线测试：不需要设备、AstrBot 或网络。

覆盖：
* AIChatHistory 的追加/裁剪/持久化/清空/多会话隔离/容量上限；
* PluginClient.ai_chat 的 URL、鉴权头、JSON 载荷与失败返回；
* `/小天才 对话` 的命令分发（入队、用法、清空、未启用/非插件模式）；
* 工作线程一轮：成功写历史、失败不写历史、超长回复截断、异常不杀线程；
* 配置默认值（enabled/history 默认 true）与 history=false 不创建文件。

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

    def ai_chat(self, message, session_id="", contexts=None, timeout=60.0):
        with self.lock:
            self.calls.append({"message": message, "session_id": session_id,
                               "contexts": list(contexts or []), "timeout": timeout})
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


def _cfg(**ai_cfg) -> dict:
    return {
        "forward": {"mode": "plugin",
                    "plugin": {"base_url": "http://127.0.0.1:11452", "token": "tok"}},
        "ai_chat": ai_cfg,
    }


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
                                  {"bad": "忽略"}], timeout=12)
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
        check("ai_chat HTTP 超时 = timeout+10", captured.get("timeout") == 22,
              str(captured.get("timeout")))
    finally:
        plugin_client_mod.urllib.request.urlopen = orig

    # ok=false：原样把插件错误交给调用方
    def fake_fail(req, timeout=None):
        return _Resp({"ok": False, "error": "模型忙"})

    try:
        plugin_client_mod.urllib.request.urlopen = fake_fail
        out = PluginClient(base_url="http://127.0.0.1:1", token="tok").ai_chat("x")
        check("ai_chat 返回 ok=false", out == {"ok": False, "error": "模型忙"}, str(out))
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
          and br._ai_max_reply == 900 and br._ai_session_id == "xtc-watch-ai",
          f"{br._ai_history_max}/{br._ai_timeout}/{br._ai_max_reply}/{br._ai_session_id}")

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

    # 超长回复截断
    new_data_dir()
    br5 = _Harness(_cfg(max_reply_chars=50))
    br5._ai_client = _FakeAI([{"ok": True, "reply": "x" * 200}])
    br5._start_ai_chat()
    try:
        br5.fetch_ai_chat("长一点")
        check("超长回复已写回", wait_until(lambda: bool(br5.replies), 5))
        reply = br5.replies[-1]
        check("按 max_reply_chars 截断", reply.startswith("x" * 50), reply[:60])
        check("截断带说明", "截断" in reply, reply[-30:])
        check("截断后长度合理",
              len(reply) <= 50 + len("（回复过长，已截断）"), str(len(reply)))
    finally:
        br5._stop_ai_chat()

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
