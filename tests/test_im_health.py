# -*- coding: utf-8 -*-
"""IM 连接健康与自愈回归测试（离线，不连小天才服务器）。

背景（线上实际故障）：桥接跑一段时间后"看起来活着但收不到消息"，重启即恢复。
根因有两类，本文件分别覆盖：

1. `fetch_messages` 绕过 `ImSession._io_lock` 直接收发同一 TLS 连接，与心跳线程
   并发时 OpenSSL 状态会错乱（线上出现过 SIGABRT / 连接卡死）；而且它把断链异常
   全吞掉，坏连接永远不会触发重建。
2. 桥接轮询把"IM 空闲没有新消息"当成"读不到界面"，每 6 轮就 recover 一次 ——
   空闲时每分钟左右重建一次 TLS 会话，进一步放大并发风险，也浪费资源。

修复后语义：
* `sync_fetch` 持 IO 锁；无数据超时 = 正常空闲；对端关闭/TLS 错误 = 标记 dead 并抛错；
* 心跳失败标记 dead；`alive()` 变 False，拉取/发送前会重建会话；
* `ensure_healthy()` 看门狗：坏连接或长期没有成功同步就重建；
* 桥接轮询对 IM 空闲不重连，健康交给适配层。

用法：python3 -B tests/test_im_health.py
"""
from __future__ import annotations

import sys
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from xtc_qq_bridge.im import session as session_mod  # noqa: E402
from xtc_qq_bridge.im.server_xtc import ServerXiaotiancai  # noqa: E402

_checks = 0
_fails: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    global _checks
    _checks += 1
    print(f"[{'PASS' if ok else 'FAIL'}] {label}" + (f"  {detail}" if detail else ""))
    if not ok:
        _fails.append(label + (f" — {detail}" if detail else ""))


# ------------------------------------------------------------------ ImSession 假连接
class FakeTLS:
    """按脚本返回数据的假 TLS socket；记录并发重叠与关闭。"""

    def __init__(self, script=None, recv_sleep: float = 0.0):
        self.script = list(script or [])
        self.sent: list[bytes] = []
        self.closed = False
        self.timeout = None
        self.recv_sleep = recv_sleep
        self._busy = False
        self._guard = threading.Lock()
        self.overlap = False

    def _enter(self):
        with self._guard:
            if self._busy:
                self.overlap = True
            self._busy = True

    def _exit(self):
        with self._guard:
            self._busy = False

    def settimeout(self, t):
        self.timeout = t

    def sendall(self, data):
        self._enter()
        try:
            self.sent.append(bytes(data))
        finally:
            self._exit()

    def recv(self, n):
        self._enter()
        try:
            if self.recv_sleep:
                time.sleep(self.recv_sleep)
            if not self.script:
                raise TimeoutError("idle")
            item = self.script.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item
        finally:
            self._exit()

    def close(self):
        self.closed = True


def make_session(tls, log=None) -> session_mod.ImSession:
    """绕开真实 TLS 握手，构造一个可测的 ImSession。"""
    s = object.__new__(session_mod.ImSession)
    s._io_lock = threading.RLock()
    s._closed = False
    s._dead = False
    s._log = log or (lambda *a, **k: None)
    s._tls = tls
    s.rid = 2000
    s._keepalive_thread = None
    s._keepalive_stop = None
    return s


# ------------------------------------------------------------------ 1. sync_fetch 语义
def test_sync_fetch_idle_returns_empty() -> None:
    tls = FakeTLS(script=[])          # 立刻超时：空闲
    s = make_session(tls)
    data = s.sync_fetch(b"req")
    check("空闲时 sync_fetch 返回空 bytes", data == b"", repr(data))
    check("空闲超时不算连接失效", s.alive() is True)
    check("sync_fetch 发出请求", tls.sent == [b"req"], repr(tls.sent))
    check("空闲超时被设为 6 秒", tls.timeout == 6.0, repr(tls.timeout))


def test_sync_fetch_returns_frames_then_idle() -> None:
    tls = FakeTLS(script=[b"abc", b"def"])
    s = make_session(tls)
    data = s.sync_fetch(b"req")
    check("多帧数据全部返回", data == b"abcdef", repr(data))
    check("读到数据后仍保持可用", s.alive() is True)


def test_sync_fetch_eof_marks_dead() -> None:
    tls = FakeTLS(script=[b""])       # 对端关闭
    s = make_session(tls)
    try:
        s.sync_fetch(b"req")
        check("EOF 应抛 ConnectionError", False)
    except ConnectionError as exc:
        check("EOF 应抛 ConnectionError", True, str(exc))
    check("EOF 后连接标记为不可用", s.alive() is False)
    # 已坏连接不再尝试收发
    try:
        s.sync_fetch(b"req2")
        check("坏连接再次调用应抛错", False)
    except ConnectionError:
        check("坏连接再次调用应抛错", True)


def test_sync_fetch_tls_error_marks_dead() -> None:
    tls = FakeTLS(script=[OSError("connection reset")])
    s = make_session(tls)
    try:
        s.sync_fetch(b"req")
        check("OSError 应抛 ConnectionError", False)
    except ConnectionError:
        check("OSError 应抛 ConnectionError", True)
    check("OSError 后连接标记为不可用", s.alive() is False)


def test_sync_fetch_is_serialized_with_other_io() -> None:
    """同一连接的收发必须互斥：并发 sync_fetch 不能出现 recv/send 重叠。"""
    tls = FakeTLS(script=[b"a", b"b", b"c"], recv_sleep=0.005)
    s = make_session(tls)

    def worker():
        try:
            s.sync_fetch(b"req", idle_timeout=0.05)
        except Exception:  # noqa: BLE001
            pass

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    check("并发拉取没有出现 TLS 收发重叠", tls.overlap is False)


# ------------------------------------------------------------------ 2. 心跳失败标记 dead
def test_heartbeat_failure_marks_dead() -> None:
    tls = FakeTLS(script=[])          # 心跳无响应
    s = make_session(tls)
    ok = s.heartbeat(timeout=0.01)
    check("心跳无响应返回 False", ok is False)
    check("心跳失败后连接标记为不可用", s.alive() is False)


def test_heartbeat_on_dead_session_returns_false() -> None:
    tls = FakeTLS(script=[b"x"])
    s = make_session(tls)
    s._dead = True
    check("坏连接心跳直接返回 False", s.heartbeat(timeout=0.01) is False)
    check("坏连接心跳不再发数据", tls.sent == [])


# ------------------------------------------------------------------ 3. 服务层会话重建
class FakeSession:
    def __init__(self, alive: bool = True):
        self._alive = alive
        self.close_calls = 0
        self.fetch_result = ([], 0)
        self.fetch_error: Exception | None = None
        self.fetch_calls = 0

    def alive(self) -> bool:
        return self._alive

    def close(self) -> None:
        self.close_calls += 1
        self._alive = False

    def sync_fetch(self, request: bytes) -> bytes:
        return b""

    def send_text(self, peer, text, cred):
        return 200


def make_server() -> ServerXiaotiancai:
    """绕开网络：构造一个只保留必要状态的 ServerXiaotiancai。"""
    s = object.__new__(ServerXiaotiancai)
    s._lock = threading.RLock()
    s._session = None
    s._pending = []
    s._last_fetch = 0.0
    s._fetch_interval = 0.0
    s._sync_key = 0
    s._sync_fail = 0
    s._last_sync_ok = time.time()
    s._health_log_ts = 0.0
    s._health_timeout = 180.0
    s._next_health_try = 0.0
    s._current_kind = ""
    s._media_url = ""
    s._target_contact = "小宝"
    s._current_contact = "小宝"
    s._current_peer = 123
    s.cred = {"im_sender_account_id": 1, "im_regist_id": 2}
    logs: list[str] = []
    s.log = lambda lvl, msg: logs.append(f"{lvl}:{msg}")
    s.logs = logs
    return s


def test_ensure_session_rebuilds_dead() -> None:
    s = make_server()
    dead = FakeSession(alive=False)
    s._session = dead
    fresh = FakeSession(alive=True)
    s._open_session = lambda: fresh
    got = s._ensure_session()
    check("坏会话会被关闭并重建", got is fresh and dead.close_calls == 1,
          f"got_fresh={got is fresh} close={dead.close_calls}")
    check("重建时记录 warning 日志",
          any("连接已失效" in x for x in s.logs), repr(s.logs[-2:]))


def test_with_session_retries_once_after_failure() -> None:
    s = make_server()
    first, second = FakeSession(), FakeSession()
    seq = [first, second]

    def fake_ensure():
        sess = seq.pop(0)
        s._session = sess          # 真实 `_ensure_session` 会写回 self._session
        return sess

    s._ensure_session = fake_ensure
    calls = {"n": 0}

    def fn(sess):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("broken pipe")
        return "ok"

    out = s._with_session(fn)
    check("首次失败后重建再试成功", out == "ok" and calls["n"] == 2, repr(calls))
    check("失败时旧会话被关闭", first.close_calls == 1, repr(first.close_calls))


def test_get_latest_message_idle_does_not_reconnect() -> None:
    s = make_server()
    sess = FakeSession(alive=True)
    s._session = sess
    s.recover = lambda *a, **k: (_ for _ in ()).throw(AssertionError("空闲不应重连"))
    s.fetch_messages = lambda sync_key=0: ([], 0)
    s._last_sync_ok = 0.0            # 故意很旧，只要拉取成功就应刷新
    result = s.get_latest_message()
    check("空闲轮询返回空消息", result == (None, None, "", "", []), repr(result))
    check("成功拉取后刷新健康时间戳", time.time() - s._last_sync_ok < 1.0)


def test_fetch_failure_triggers_rebuild() -> None:
    s = make_server()
    s._session = FakeSession(alive=True)
    recovered = {"n": 0}
    s.recover = lambda *a, **k: recovered.__setitem__("n", recovered["n"] + 1) or True
    calls = {"n": 0}

    def fetch(sync_key=0):
        calls["n"] += 1
        raise ConnectionError("reset by peer")

    s.fetch_messages = fetch
    s.get_latest_message()
    check("单次拉取失败先记日志不立即重建", recovered["n"] == 0)
    s.get_latest_message()
    check("连续两次失败会重建会话", recovered["n"] == 1, repr(recovered))


def test_dead_session_before_fetch_rebuilds() -> None:
    s = make_server()
    s._session = FakeSession(alive=False)
    recovered = {"n": 0}
    s.recover = lambda *a, **k: recovered.__setitem__("n", recovered["n"] + 1) or True
    s.fetch_messages = lambda sync_key=0: ([], 0)
    s.get_latest_message()
    check("拉取前发现坏连接会立即重建", recovered["n"] == 1, repr(recovered))


def test_ensure_healthy_watchdog() -> None:
    s = make_server()
    s._session = FakeSession(alive=True)
    recovered = {"n": 0}
    s.recover = lambda *a, **k: recovered.__setitem__("n", recovered["n"] + 1) or True
    check("健康连接返回 True", s.ensure_healthy() is True)
    check("健康时不重建", recovered["n"] == 0)
    s._last_sync_ok = time.time() - 9999   # 长时间没有成功同步
    s._next_health_try = 0.0               # 清掉重建退避，模拟退避窗口已过
    s.ensure_healthy()
    check("长期无成功同步会触发重建", recovered["n"] == 1, repr(recovered))
    s._session = FakeSession(alive=False)
    s._next_health_try = 0.0
    s.ensure_healthy()
    check("连接已坏会触发重建", recovered["n"] == 2, repr(recovered))
    check("健康检查失败有 warning 日志",
          any("健康检查" in x or "健康" in x for x in s.logs))


# ------------------------------------------------------------------ 4. 桥接轮询不再对空闲误重连
def test_core_im_idle_does_not_recover() -> None:
    from test_rc4_bridge import FakeXtc, make_bridge, run_poll

    class IdleImXtc(FakeXtc):
        uses_ui = False

        def __init__(self):
            super().__init__([], text=None, kind="text")
            self.ensure_calls = 0
            self.recover_calls = 0

        def app_state_with_root(self, attempts=2):
            return self.STATE_CHAT, ET.fromstring("<hierarchy/>")

        def ensure_healthy(self) -> bool:
            self.ensure_calls += 1
            return True

        def recover(self, *a, **k):
            self.recover_calls += 1
            return self.STATE_CHAT

    root = Path(__import__("tempfile").mkdtemp(prefix=".im_health_"))
    try:
        br, _fwd = make_bridge(root)
        xtc = IdleImXtc()
        br.xtc = xtc
        br.adb = xtc.adb
        br._poll_interval = 0.05
        br._catchup_screens = 0
        br._catchup_deep_every = 0
        run_poll(br, 0.5)
        check("IM 空闲时轮询会做健康检查", xtc.ensure_calls > 0, str(xtc.ensure_calls))
        check("IM 空闲时不再误触发界面自愈", xtc.recover_calls == 0,
              str(xtc.recover_calls))
    finally:
        __import__("shutil").rmtree(root, ignore_errors=True)


def test_core_ui_idle_still_recovers() -> None:
    from test_rc4_bridge import FakeXtc, make_bridge, run_poll

    class IdleUiXtc(FakeXtc):
        uses_ui = True

        def __init__(self):
            super().__init__([], text=None, kind="text")
            self.recover_calls = 0

        def app_state_with_root(self, attempts=2):
            return self.STATE_CHAT, ET.fromstring("<hierarchy/>")

        def recover(self, *a, **k):
            self.recover_calls += 1
            return self.STATE_CHAT

    root = Path(__import__("tempfile").mkdtemp(prefix=".ui_health_"))
    try:
        br, _fwd = make_bridge(root)
        xtc = IdleUiXtc()
        br.xtc = xtc
        br.adb = xtc.adb
        br._poll_interval = 0.05
        br._catchup_screens = 0
        br._catchup_deep_every = 0
        run_poll(br, 0.5)
        check("ADB 模式空闲仍按连续失败自愈", xtc.recover_calls >= 1,
              str(xtc.recover_calls))
    finally:
        __import__("shutil").rmtree(root, ignore_errors=True)


# ------------------------------------------------------------------ main
def main() -> int:
    tests = [
        test_sync_fetch_idle_returns_empty,
        test_sync_fetch_returns_frames_then_idle,
        test_sync_fetch_eof_marks_dead,
        test_sync_fetch_tls_error_marks_dead,
        test_sync_fetch_is_serialized_with_other_io,
        test_heartbeat_failure_marks_dead,
        test_heartbeat_on_dead_session_returns_false,
        test_ensure_session_rebuilds_dead,
        test_with_session_retries_once_after_failure,
        test_get_latest_message_idle_does_not_reconnect,
        test_fetch_failure_triggers_rebuild,
        test_dead_session_before_fetch_rebuilds,
        test_ensure_healthy_watchdog,
        test_core_im_idle_does_not_recover,
        test_core_ui_idle_still_recovers,
    ]
    for fn in tests:
        print(f"--- {fn.__name__} ---")
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            check(f"{fn.__name__} 未抛异常", False, f"{type(exc).__name__}: {exc}")

    if _fails:
        print(f"\n✗ IM 健康回归 {len(_fails)}/{_checks} 项失败：")
        for f in _fails:
            print(f"    - {f}")
        return 1
    print(f"\n✓ IM 健康回归 {_checks} 项检查全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
