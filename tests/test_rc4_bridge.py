# -*- coding: utf-8 -*-
"""回归测试：1.0.0-rc.4 桥接主链路的 6 个缺陷（离线，不需要设备）。

每个用例都对应一条真实缺陷，**修复前必然失败、修复后必须通过**：
  A1 无标签图片/表情的"打点键"与"判重键"不一致 -> 同一张媒体转发两次
  A2 `_last_ok_read_ts` 在补发前被刷新 -> 中断后按中断时长放宽的逻辑失效
  A3 补发把"显示时间的兜底估算"当成消息年龄 -> 安静后的无标签媒体被误判超旧、空身份污染历史
  A4 照片"气泡截图 -> 缓存原图"导致内容哈希变化 -> 同一张照片发两次
  A5 webhook 白名单字符串写法在两条链路语义不一致（命令侧按字符迭代）
  A6 `/小天才 历史消息`、`查看图片` 回写失败仍被当成已回复 -> 记 done 永不重试

另外覆盖"不能回退"的三类既有行为：文字消息、有标签媒体、补发/实时两条路径。

用法：python3 -B tests/test_rc4_bridge.py
"""
from __future__ import annotations

import queue
import shutil
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

try:  # Windows 控制台默认 GBK，中文用例名会整条丢失
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

from xtc_qq_bridge import bridge as bridge_mod  # noqa: E402
from xtc_qq_bridge.msg_log import MessageLog  # noqa: E402

_checks = 0
_fails: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    global _checks
    _checks += 1
    print(f"[{'PASS' if ok else 'FAIL'}] {label}" + (f"  {detail}" if detail else ""))
    if not ok:
        _fails.append(label + (f" — {detail}" if detail else ""))


# ------------------------------------------------------------------ 测试替身
class _Silent:
    def debug(self, *a, **k): pass
    def info(self, *a, **k): pass
    def warning(self, *a, **k): pass
    def error(self, *a, **k): pass
    def exception(self, *a, **k): pass


class _Capture(_Silent):
    """记录 warning（A6 的"超过重试上限记一条 warning"要能验证）。"""

    def __init__(self):
        self.warnings: list[str] = []

    def warning(self, msg, *a, **k):
        self.warnings.append(str(msg))


class FakeForwarder:
    """记录"真的发出去"的文本/图片，以及 QQ 查询调用。"""

    def __init__(self):
        self.sent: list[str] = []
        self.images: list[tuple] = []
        self.replies: list[tuple[str, str]] = []
        self.reminds: list[tuple] = []
        self.reply_ok = True
        self.image_ok = True          # 图片发送结果（查看图片重试用例要能切成失败）

    def send(self, target_type, target_id, message):
        self.sent.append(message)
        return True

    def send_detail(self, target_type, target_id, message):
        self.sent.append(message)
        return True, ""

    def send_image(self, target_type, target_id, image_b64, caption=""):
        self.images.append((target_type, str(target_id), image_b64, caption))
        return self.image_ok, ("" if self.image_ok else "测试桩：图片发送失败")

    def reply_result(self, request_id, message):
        self.replies.append((request_id, message))
        return self.reply_ok

    def qq_remind(self, group_id, qq_id, text=""):
        self.reminds.append((str(group_id), str(qq_id), text))
        return {"ok": True}

    def qq_search(self, keyword, allow_from, allow_groups, limit=30):
        return {"ok": True, "people": []}

    def qq_online(self, minutes, allow_from, allow_groups):
        return {"ok": True, "total": 0, "sessions": []}


class FakeAdb:
    """轮询需要的最小 ADB：永远在线、dump 总能成功。"""

    def is_connected(self) -> bool:
        return True

    def ensure_connected(self) -> bool:
        return True

    def poke_awake(self) -> None:
        pass

    def wake_if_asleep(self) -> bool:
        return False

    def dump_ui(self, retries: int = 2, delay: float = 0.3):
        return ET.fromstring("<hierarchy/>")

    def is_in_foreground(self, package, use_cache: bool = True) -> bool:
        return True


class FakeXtc:
    """固定在聊天页的假 App：气泡列表由用例给定，可以反复读到同一组消息。"""

    STATE_CHAT = "chat"
    STATE_LIST = "list"
    STATE_LOGIN = "login"
    STATE_POPUP = "popup"
    STATE_BACKGROUND = "background"
    STATE_OTHER = "other"
    STATE_BLIND = "blind"
    STATE_TEXT: dict = {}
    IMAGE_TEXT = "图片"

    def __init__(self, bubbles, contact="小宝", text="图片", time_label="",
                 kind="image"):
        self.bubbles = [dict(b) for b in bubbles]
        self.contact = contact
        self.text = text              # None = 实时路径读不到最新消息（只走补发）
        self.time_label = time_label
        self.kind = kind
        self.adb = FakeAdb()
        self.package = "com.xtc.watch"
        self.open_chat_calls: list[str] = []
        self.last_open_reason = ""
        # B3 入口收敛 + A6 回执/初始化用例用到的可观测状态
        self.messages: list[str] = []      # send_message 收到的文本
        self.input_clean_calls = 0
        self.learned = 0                   # learn_send_point 调用次数
        self.send_ok = True
        self.settled = 0

    def _chat_matches_contact(self, contact: str, root=None) -> bool:
        return self.contact == contact

    def open_chat(self, contact: str) -> bool:
        self.open_chat_calls.append(contact)
        self.last_open_reason = "测试桩：本轮不真正导航"
        return False

    def dismiss_blockers(self) -> bool:
        return False

    def settle(self) -> bool:
        self.settled += 1
        return False

    def launch(self) -> bool:
        return True

    def login_state(self, force: bool = False) -> str:
        return "logged_in"

    def _dump_with_retry(self, attempts: int = 2):
        return ET.fromstring("<hierarchy/>")

    def send_message(self, text: str) -> bool:
        self.messages.append(text)
        return self.send_ok

    def ensure_input_clean(self) -> str:
        self.input_clean_calls += 1
        return "文字模式已就绪（测试桩）"

    def learn_send_point(self) -> bool:
        self.learned += 1
        return True

    def blind_send_ready(self) -> bool:
        return True

    def app_state_with_root(self, attempts: int = 2):
        return self.STATE_CHAT, ET.fromstring("<hierarchy/>")

    def chat_title(self, root=None) -> str:
        return self.contact

    def get_latest_message(self, root=None):
        if self.text is None:
            return None, None, "", "", []
        return self.contact, self.text, self.time_label, "", []

    def latest_kind(self) -> str:
        return self.kind

    def message_kind(self, root, text) -> str:
        return self.kind

    def _chat_bubbles(self, root, include_own: bool = False):
        return [dict(b) for b in self.bubbles]

    def _is_system_msg(self, text) -> bool:
        return str(text).startswith("发送成功")

    def is_in_chat(self, root=None) -> bool:
        return True

    def chat_view_bounds(self, root):
        return None

    def recover(self, contact=""):
        return self.STATE_CHAT


_SEQ = {"n": 0}


def tmp_root() -> Path:
    return Path(tempfile.mkdtemp(prefix=".rc4bridge_"))


def cleanup(root: Path) -> None:
    shutil.rmtree(root, ignore_errors=True)


def make_bridge(root: Path, cfg_extra: dict | None = None, logger=None):
    """建一个桥接实例，并把所有持久化状态换成本次用例专用的临时文件。"""
    _SEQ["n"] += 1
    n = _SEQ["n"]
    cfg = {"target": {"qq_private": "10001", "xtc_contact": "小宝"},
           "xiaotiancai": {}, "webhook": {}, "emoji": {}}
    for k, v in (cfg_extra or {}).items():
        if isinstance(v, dict) and isinstance(cfg.get(k), dict):
            cfg[k] = {**cfg[k], **v}
        else:
            cfg[k] = v
    fwd = FakeForwarder()
    br = bridge_mod.MessageBridge(cfg, adb=None, xtc=None, forwarder=fwd,
                                  logger=logger if logger is not None else _Silent())
    br.msgs = MessageLog(path=str(root / f"msgs{n}.json"), cap=0, shard_size=0)
    br.history = bridge_mod.HistoryFilter(store_path=str(root / f"history{n}.json"))
    br.echo = bridge_mod.EchoFilter(store_path=str(root / f"echo{n}.json"))
    br._cmd_done_file = str(root / f"cmd_done{n}.json")
    br.media_store = None          # 不往真实数据目录写历史图片
    br.forwarder = fwd
    return br, fwd


def make_backlog_bridge(root: Path, bubbles, cfg_extra: dict | None = None):
    """只测补发/实时判重：假 App 提供气泡列表，实时路径默认读不到消息。"""
    br, fwd = make_bridge(root, cfg_extra)
    xtc = FakeXtc(bubbles, text=None, kind="text")
    br.xtc = xtc
    br.adb = xtc.adb
    br._catchup_screens = 0        # 不向上翻屏（用例只测当前可见区）
    br._catchup_deep_every = 0     # 关闭深度扫描，避免额外轮次干扰
    return br, fwd, xtc


def install_forward_spy(br, run_job: bool = True) -> list[dict]:
    """把"入队"换成可观测包装（真实打点照旧），返回每次入队的记录。

    run_job=True 时同步执行转发任务 —— 线上是工作线程异步执行，状态变化一致；
    run_job=False 用来模拟"转发还没完成（比一个轮询间隔还慢）"。
    """
    real_queue = br._queue_forward
    calls: list[dict] = []

    def wrapper(contact, text, label, sticker=None, display_label="", kind="",
                media_hash=""):
        calls.append({"contact": contact, "text": text, "label": label,
                      "kind": kind, "media_hash": media_hash, "sticker": sticker})
        real_queue(contact, text, label, sticker=sticker,
                   display_label=display_label, kind=kind, media_hash=media_hash)
        if run_job:
            drain_forward_jobs(br)

    br._queue_forward = wrapper
    return calls


def drain_forward_jobs(br) -> int:
    """把队列里的转发任务同步执行掉（等价于工作线程干活）。"""
    n = 0
    while True:
        try:
            job = br._job_queue.get_nowait()
        except queue.Empty:
            break
        if job[0] != "forward":
            continue
        _, c, t, lbl, sticker, disp, kind, mhash = job
        br._do_forward_job(c, t, lbl, sticker=sticker, display_label=disp,
                           kind=kind, media_hash=mhash)
        n += 1
    return n


def run_poll(br, seconds: float) -> None:
    """让轮询线程跑一小段时间（模拟"过了若干个轮询间隔"）。"""
    br.running = True
    t = threading.Thread(target=br._poll_loop, daemon=True)
    t.start()
    time.sleep(seconds)
    br.running = False
    t.join(3)
    if t.is_alive():               # 兜底：绝不让一个卡住的线程拖住整个测试
        check("轮询线程能正常退出", False, "3 秒内没有退出")


PHOTO_A = b"\x89PNG\r\n\x1a\n" + b"photo-A" * 40
PHOTO_B = b"\xff\xd8\xff\xe0" + b"photo-B-original" * 40
SHOT_A = b"\x89PNG\r\n\x1a\n" + b"screenshot-A" * 30
SHOT_B = b"\x89PNG\r\n\x1a\n" + b"screenshot-B" * 30


def _photo_bubble(text="图片", label=""):
    return {"text": text, "own_label": label, "time_label": label,
            "image": True, "sticker": False}


class _FakeMediaStore:
    """历史图片仓库的替身：只认一个编码，返回固定字节。"""

    def __init__(self, code: str, data: bytes):
        self.code = code
        self.data = data

    def load(self, code: str) -> bytes:
        return self.data if str(code) == self.code else b""

    def path_of(self, code: str):
        return None


def _cmd_round(br, side: str, text: str, label: str) -> bool:
    """模拟一轮"轮询发现命令 + 工作线程执行"，返回本轮是否真的执行了命令。

    与线上顺序一致：`_cmd_text_handled` 判重 -> `_maybe_xtc_cmd` 入队 ->
    工作线程 `_handle_cmd_job`（成功写 done / 失败进退避）。
    """
    if br._cmd_text_handled(side, text, label):
        return False
    before = br._job_queue.qsize()
    br._maybe_xtc_cmd(side, text, label)
    if br._job_queue.qsize() == before:
        return False
    job = br._job_queue.get_nowait()
    if job[0] != "cmd":
        return False
    handler = getattr(br, "_handle_cmd_job", None)
    if callable(handler):
        handler(job[1])
    else:
        # 旧实现（rc.4 基线）的工作线程逻辑：成功写 done、失败只复位 seen_text。
        # 保留它，是为了让本用例在**未修复**的代码上也能跑出"重复执行/无限重试"的
        # 红灯，而不是因为缺方法直接 AttributeError。
        ident = br._cmd_pending.pop(job[1], None)
        ok = br._do_cmd_job(job[1])
        if ok and ident is not None:
            br._cmd_done_add(ident[0], job[1], ident[1])
        elif not ok and ident is not None:
            with br._cmd_lock:
                if br._cmd_seen_text.get((ident[0], job[1])) == ident[1]:
                    br._cmd_seen_text.pop((ident[0], job[1]), None)
    return True


# ------------------------------------------------------------------ A1
def test_a1_unlabeled_media_enqueued_once_while_forwarding() -> None:
    """A1：媒体取图成功、异步转发耗时 > 一个轮询间隔，下轮读到同一气泡（无标签）。

    修复前：入队时 dedup 打的是 media_hash 点，实时/补发的首次判重只看 label（空串），
    异步转发还没写完 history -> 同一张图被下一轮再入队一次。
    """
    root = tmp_root()
    try:
        br, fwd, xtc = make_backlog_bridge(root, [_photo_bubble()])
        br._poll_interval = 0.05
        br._capture_sticker = lambda *a, **k: {"data": PHOTO_A, "kind": "png",
                                              "source": "cache"}
        # 实时路径也要能读到这条（无时间标签的照片）
        xtc.text, xtc.kind, xtc.time_label = "图片", "image", ""
        calls = install_forward_spy(br, run_job=False)   # 转发"还没完成"
        run_poll(br, 0.5)                                # 约 10 个轮询间隔
        check("无标签图片只入队一次（正在异步转发也不再入队）",
              len(calls) == 1, f"入队 {len(calls)} 次: {[c['text'] for c in calls]}")
        # 工作线程随后把任务做完
        drain_forward_jobs(br)
        check("同一张图只发送一次", len(fwd.images) == 1, f"images={len(fwd.images)}")
        # 再跑若干轮：历史已有内容哈希，仍不重复
        run_poll(br, 0.2)
        check("转发完成后继续轮询仍不重复", len(calls) == 1, f"入队 {len(calls)} 次")

        # 标签"时有时无"：第一轮读到时间标签、下一轮读不到，也必须是同一身份
        br2, fwd2, xtc2 = make_backlog_bridge(root, [_photo_bubble(label="10:00")])
        br2._poll_interval = 0.05
        xtc2.text, xtc2.kind, xtc2.time_label = "图片", "image", "10:00"
        br2._capture_sticker = lambda *a, **k: {"data": PHOTO_A, "kind": "png",
                                               "source": "cache"}
        calls2 = install_forward_spy(br2, run_job=False)
        run_poll(br2, 0.15)                  # 第一轮：带标签
        xtc2.time_label = ""                 # 之后读不到标签
        xtc2.bubbles = [_photo_bubble(label="")]
        run_poll(br2, 0.3)
        check("标签时有时无时同一张图仍只入队一次",
              len(calls2) == 1, f"入队 {len(calls2)} 次")
    finally:
        cleanup(root)


def test_a1_text_and_labeled_media_still_once() -> None:
    """A1 的反向保护：文字消息、有标签媒体（实时 + 补发）都仍然只发一次。"""
    root = tmp_root()
    try:
        # ① 无标签文字：靠"同文本即已处理"的保守判重，只发一次
        br, fwd, xtc = make_backlog_bridge(root, [])
        br._poll_interval = 0.05
        xtc.text, xtc.kind, xtc.time_label = "晚安", "text", ""
        calls = install_forward_spy(br, run_job=True)
        run_poll(br, 0.3)
        check("文字消息只转发一次", len(calls) == 1 and len(fwd.sent) == 1,
              f"入队 {len(calls)} / 发送 {len(fwd.sent)}")

        # ② 有标签媒体（实时路径）
        br2, fwd2, xtc2 = make_backlog_bridge(root, [_photo_bubble(label="10:00")])
        br2._poll_interval = 0.05
        xtc2.text, xtc2.kind, xtc2.time_label = "图片", "image", "10:00"
        br2._capture_sticker = lambda *a, **k: {"data": PHOTO_A, "kind": "png",
                                               "source": "cache"}
        calls2 = install_forward_spy(br2, run_job=True)
        run_poll(br2, 0.4)
        check("有标签媒体（实时）只发送一次", len(calls2) == 1 and len(fwd2.images) == 1,
              f"入队 {len(calls2)} / 图片 {len(fwd2.images)}")

        # ③ 有标签媒体（补发路径）：第一次补发，第二次撞历史
        br3, fwd3, _ = make_backlog_bridge(root, [_photo_bubble(label="10:00")])
        br3._capture_sticker = lambda *a, **k: {"data": PHOTO_A, "kind": "png",
                                               "source": "cache"}
        calls3 = install_forward_spy(br3, run_job=True)
        n1 = br3._forward_backlog(ET.fromstring("<hierarchy/>"), "小宝")
        n2 = br3._forward_backlog(ET.fromstring("<hierarchy/>"), "小宝")
        check("有标签媒体（补发）第一次补发、第二次不重复",
              n1 == 1 and n2 == 0 and len(fwd3.images) == 1 and len(calls3) == 1,
              f"n1={n1} n2={n2} images={len(fwd3.images)}")
    finally:
        cleanup(root)


# ------------------------------------------------------------------ A2
def test_a2_outage_gap_reaches_backlog_before_timestamp_refresh() -> None:
    """A2：中断 3 小时后第一轮补发，`_stale_limit()` 必须是"中断时长 + 60 秒"。

    修复前：轮询在进入补发**之前**就把 `_last_ok_read_ts` 刷成现在，gap≈0，
    中断期间 2 小时前的积压被当成"超过 catchup_max_age（30 分钟）"跳过并写进历史。
    """
    root = tmp_root()
    try:
        old_lbl = (datetime.now() - timedelta(hours=2)).strftime("%m-%d %H:%M")
        bubble = {"text": "两小时前的积压", "own_label": old_lbl,
                  "time_label": old_lbl}
        br, fwd, xtc = make_backlog_bridge(
            root, [bubble], {"xiaotiancai": {"catchup_max_age": 1800}})
        br._poll_interval = 0.05
        br._last_ok_read_ts = time.time() - 3 * 3600     # 中断了 3 小时
        limits: list[float] = []
        real_backlog = br._forward_backlog

        def spy_backlog(root_el, contact):
            # 记录**补发里实际看到的**年龄上限（这正是修复点）
            limits.append(br._stale_limit())
            return real_backlog(root_el, contact)

        br._forward_backlog = spy_backlog
        calls = install_forward_spy(br, run_job=True)
        run_poll(br, 0.2)
        check("补发拿到的上限 >= 中断时长 + 60 秒",
              bool(limits) and limits[0] >= 3 * 3600 + 60,
              f"limits[0]={limits[0] if limits else None}")
        check("中断期间 2 小时前的积压消息被补发",
              len(calls) == 1 and "两小时前的积压" in calls[0]["text"],
              f"入队 {len(calls)} 次")
        check("补发之后才刷新「上次成功读界面」",
              time.time() - br._last_ok_read_ts < 5,
              f"age={time.time() - br._last_ok_read_ts:.1f}s")
        check("连续运行时上限恢复成 catchup_max_age",
              br._stale_limit() == 1800, str(br._stale_limit()))

        # 第二轮：换一条"同样两小时前"的新消息 -> 连续运行应判超龄并跳过
        calls.clear()
        xtc.bubbles = [{"text": "另一条两小时前的", "own_label": old_lbl,
                        "time_label": old_lbl}]
        run_poll(br, 0.15)
        check("连续运行时仍只补 catchup_max_age 以内",
              len(calls) == 0, f"入队 {len(calls)} 次")
        # 注意：真实轮询里 get_latest_message 在聊天窗口模式下 contact 为 None，
        # 补发是按 `contact or ""` 记历史的（这是既有约定），所以这里用 "" 查。
        check("超龄消息被记进历史（不会每轮再翻出来）",
              br.history.seen("xtc", "", "另一条两小时前的", old_lbl))
    finally:
        cleanup(root)


# ------------------------------------------------------------------ A2（续）
def test_a2_truncated_catchup_keeps_relaxed_window() -> None:
    """A2：补发被"等原图"截断时不能刷新读界面时刻，否则没补完的积压会被判超龄。

    轮询在补发之后刷新 `_last_ok_read_ts`，但必须只在**这一轮补发走到底**时刷新：
    被"等原图/扫描上限"截断说明中断期间的积压还没补完，刷新会让下一轮立刻恢复严格，
    剩下的消息被当成"太旧"永久记进历史。
    """
    root = tmp_root()
    try:
        bubble = {"text": "图片", "own_label": "", "time_label": "",
                  "image": True, "sticker": False}
        br, fwd, xtc = make_backlog_bridge(
            root, [bubble], {"xiaotiancai": {"catchup_max_age": 1800}})
        br._poll_interval = 0.05
        br._order_hold_secs = 45
        br._last_ok_read_ts = time.time() - 3 * 3600
        br._capture_sticker = lambda *a, **k: {"data": PHOTO_A, "kind": "png",
                                              "source": "cache"}
        # 制造"有图片在等原图"的状态：`_forward_backlog` 本轮会直接返回（被截断）
        key = br._fwd_key("小宝", "图片", "")
        now = time.monotonic()
        br._pending_media[key] = {"tries": 1, "first_ts": now,
                                  "next_ts": now + 100, "contact": "小宝",
                                  "text": "图片", "label": "", "disp": ""}
        run_poll(br, 0.15)
        check("补发被截断（等原图）时没有刷新读界面时刻",
              time.time() - br._last_ok_read_ts >= 3 * 3600 - 60,
              f"age={time.time() - br._last_ok_read_ts:.0f}s")
        # 等原图结束后补发能走到底 -> 恢复正常刷新
        br._pending_media.clear()
        run_poll(br, 0.15)
        check("补发走到底后恢复刷新读界面时刻",
              time.time() - br._last_ok_read_ts < 5,
              f"age={time.time() - br._last_ok_read_ts:.1f}s")
    finally:
        cleanup(root)


# ------------------------------------------------------------------ A3
def test_a3_unlabeled_media_not_stale_after_quiet_period() -> None:
    """A3：安静 2 小时后的无标签照片不能被"显示时间兜底估算"判成旧消息。

    修复前：`age = _label_age(ident or disp_lbl)`，ident 为空时用"上一条已入库消息的时间"
    估算年龄 -> 2 小时 > 30 分钟 -> 跳过，并把 (文本, "") 写进 7 天历史，
    此后所有无标签图片/表情都会命中历史被静默丢弃。
    """
    root = tmp_root()
    try:
        br, fwd, xtc = make_backlog_bridge(
            root, [_photo_bubble()], {"xiaotiancai": {"catchup_max_age": 1800}})
        br._last_ok_read_ts = time.time()        # 连续运行：只补 30 分钟以内
        # 上一条已入库消息是 2 小时前的 -> 显示时间兜底估算会把它当"消息时间"
        br.msgs.append("xtc", "小宝", "两小时前的文字", t=time.time() - 2 * 3600)
        photos = [PHOTO_A, PHOTO_B]
        picked = {"i": 0}

        def fake_capture(*a, **k):
            data = photos[min(picked["i"], len(photos) - 1)]
            return {"data": data, "kind": "png", "source": "cache"}

        br._capture_sticker = fake_capture
        calls = install_forward_spy(br, run_job=True)
        n1 = br._forward_backlog(ET.fromstring("<hierarchy/>"), "小宝")
        check("安静两小时后的无标签照片不被跳过",
              n1 == 1 and len(fwd.images) == 1, f"n1={n1} images={len(fwd.images)}")
        check("没有把空身份 (文本, \"\") 写进历史",
              br.history.seen("xtc", "小宝", "图片", "") is False)
        # 第二张无标签照片：内容不同 -> 仍能正常转发
        picked["i"] = 1
        n2 = br._forward_backlog(ET.fromstring("<hierarchy/>"), "小宝")
        check("第二张无标签照片仍能正常转发",
              n2 == 1 and len(fwd.images) == 2, f"n2={n2} images={len(fwd.images)}")
        # 有标签的旧消息：仍按原规则跳过（不能因为 A3 的回退把这条规则弄丢）
        old_lbl = (datetime.now() - timedelta(hours=5)).strftime("%m-%d %H:%M")
        xtc.bubbles = [{"text": "五小时前的旧消息", "own_label": old_lbl,
                        "time_label": old_lbl}]
        calls.clear()
        n3 = br._forward_backlog(ET.fromstring("<hierarchy/>"), "小宝")
        check("有标签的旧消息仍按原规则跳过", n3 == 0 and len(calls) == 0, f"n3={n3}")
        check("超龄跳过时按自己的时间标签记历史",
              br.history.seen("xtc", "小宝", "五小时前的旧消息", old_lbl))
    finally:
        cleanup(root)


# ------------------------------------------------------------------ A4
def test_a4_screenshot_then_original_sent_once() -> None:
    """A4：同一气泡先发气泡截图（哈希 A）、原图落盘后再读（哈希 B）只能发一次。"""
    root = tmp_root()
    try:
        br, fwd, xtc = make_backlog_bridge(root, [_photo_bubble()])
        br._catchup_max_age = 0
        # 第一轮：原图还没落盘 -> 只能发气泡截图
        br._capture_sticker = lambda *a, **k: {"data": SHOT_A, "kind": "png",
                                              "source": "screenshot"}
        calls = install_forward_spy(br, run_job=True)
        n1 = br._forward_backlog(ET.fromstring("<hierarchy/>"), "小宝")
        check("原图未就绪时先按气泡截图发一次",
              n1 == 1 and len(fwd.images) == 1 and len(calls) == 1,
              f"n1={n1} images={len(fwd.images)}")
        # 第二轮：原图落盘；本轮为找原图抠下的气泡截图（ref）与上次同一张
        br._capture_sticker = lambda *a, **k: {"data": PHOTO_B, "kind": "jpg",
                                              "source": "cache", "ref": SHOT_A}
        calls.clear()
        n2 = br._forward_backlog(ET.fromstring("<hierarchy/>"), "小宝")
        check("同一气泡的原图不再发第二次",
              n2 == 0 and len(calls) == 0 and len(fwd.images) == 1,
              f"n2={n2} images={len(fwd.images)}")
        check("原图哈希被记进历史（截图指纹过期后也不会再发）",
              br.history.seen("xtc", "小宝", "图片",
                              br._media_hash({"data": PHOTO_B})))
        # 第三轮：原图仍是最新一条 -> 靠历史继续挡住
        n3 = br._forward_backlog(ET.fromstring("<hierarchy/>"), "小宝")
        check("后续轮次也不会再发同一张原图", n3 == 0 and len(fwd.images) == 1, f"n3={n3}")

        # 真正不同的两张照片（标签不同）各发一次
        br2, fwd2, xtc2 = make_backlog_bridge(
            root, [_photo_bubble(label="09-01 10:00")])
        br2._capture_sticker = lambda *a, **k: {"data": PHOTO_A, "kind": "png",
                                               "source": "cache"}
        install_forward_spy(br2, run_job=True)
        n4 = br2._forward_backlog(ET.fromstring("<hierarchy/>"), "小宝")
        xtc2.bubbles = [_photo_bubble(label="09-01 11:00")]
        br2._capture_sticker = lambda *a, **k: {"data": PHOTO_B, "kind": "jpg",
                                               "source": "cache"}
        n5 = br2._forward_backlog(ET.fromstring("<hierarchy/>"), "小宝")
        check("标签不同的两张照片各发一次",
              n4 == 1 and n5 == 1 and len(fwd2.images) == 2,
              f"n4={n4} n5={n5} images={len(fwd2.images)}")

        # 真正不同的两张**无标签**照片：截图/原图都不同，不能被指纹误挡
        br3, fwd3, xtc3 = make_backlog_bridge(root, [_photo_bubble()])
        br3._capture_sticker = lambda *a, **k: {"data": PHOTO_A, "kind": "png",
                                               "source": "cache", "ref": SHOT_A}
        install_forward_spy(br3, run_job=True)
        m1 = br3._forward_backlog(ET.fromstring("<hierarchy/>"), "小宝")
        br3._capture_sticker = lambda *a, **k: {"data": PHOTO_B, "kind": "png",
                                               "source": "cache", "ref": SHOT_B}
        m2 = br3._forward_backlog(ET.fromstring("<hierarchy/>"), "小宝")
        check("内容不同的两张无标签照片仍各发一次",
              m1 == 1 and m2 == 1 and len(fwd3.images) == 2,
              f"m1={m1} m2={m2} images={len(fwd3.images)}")
    finally:
        cleanup(root)


# ------------------------------------------------------------------ A5
def test_a5_webhook_allow_scope_semantics() -> None:
    """A5：白名单字符串/整数/列表三种写法的 scope 结果一致，提醒命令能匹配群号。"""
    root = tmp_root()
    try:
        scopes = []
        for allow_from in ("10001", 10001, ["10001"], [10001]):
            br, _ = make_bridge(root, {"webhook": {"allow_from": allow_from,
                                                   "allow_groups": "123456789"}})
            scopes.append(br._qq_scope())
        check("字符串/整数/列表写法得到同一份 scope",
              all(s == (["10001"], ["123456789"]) for s in scopes), str(scopes))

        # 群号写成字符串时，提醒命令必须能匹配（旧实现拆成 ['1','2',...] 永远不匹配）
        br, fwd = make_bridge(root, {"webhook": {"allow_groups": "123456789",
                                                 "allow_from": "10001"}})
        out = br._cmd_remind("123456789 20002 记得喝水")
        check("字符串写法的群号能匹配提醒命令",
              "已提醒" in out and fwd.reminds == [("123456789", "20002", "记得喝水")],
              f"out={out!r} reminds={fwd.reminds}")
        # 不在白名单的群仍然拒绝
        out2 = br._cmd_remind("999999 20002 喂")
        check("不在白名单的群仍然拒绝", "不在白名单" in out2, out2)
        # 反向链路同一语义：整数写法不再 TypeError，且号码被放行
        br2, _ = make_bridge(root, {"webhook": {"allow_from": 10001}})
        check("反向白名单整数写法可用",
              br2.qq_sender_allowed("10001") is True
              and br2.qq_sender_allowed("20002") is False)
    finally:
        cleanup(root)


# ------------------------------------------------------------------ A6
def test_a6_history_commands_report_writeback_failure() -> None:
    """A6：历史消息 / 查看图片 回写失败必须返回 False（不记 done、下轮重试）。"""
    root = tmp_root()
    try:
        br, fwd = make_bridge(root)
        br._reply_into_xtc = lambda text: False
        check("历史消息回写失败 -> _do_cmd_job 返回 False",
              br._do_cmd_job("/小天才 历史消息") is False)
        check("查看图片回写失败 -> _do_cmd_job 返回 False",
              br._do_cmd_job("/小天才 查看图片 deadbeef0000") is False)
        check("_do_history_job 如实返回 False",
              br._do_history_job(5, "", True) is False)
        check("_do_history_media_job 如实返回 False",
              br._do_history_media_job("deadbeef0000", "") is False)
        # 对照：成功路径行为不变
        br._reply_into_xtc = lambda text: True
        check("关于成功时返回 True", br._do_cmd_job("/小天才 关于") is True)
        check("历史消息成功时返回 True",
              br._do_cmd_job("/小天才 历史消息") is True)
        check("查看图片成功时返回 True",
              br._do_cmd_job("/小天才 查看图片 deadbeef0000") is True)
        check("_do_history_job 成功时返回 True", br._do_history_job(5, "", True) is True)
        # 参数错误仍回帮助列表（不再被当成"已执行成功"）
        ok = br._do_cmd_job("/小天才 历史消息 999")
        check("参数错误时回帮助列表且写回成功", ok is True and bool(fwd.replies) is False)
    finally:
        cleanup(root)


# ------------------------------------------------------------------ B3 轮询侧守卫
def test_b3_poll_skips_wrong_chat() -> None:
    """B3：轮询停在"不是目标联系人"的聊天里时，不读消息、不跑补发，并尝试导航。

    B3 主修复在 `open_chat`（AGENT rc4/adb 提交），但它只在被调用时生效；轮询在
    "已经在聊天页"时不会再调它。这里覆盖轮询侧守卫：标题读得到且与目标不符
    （用户手动切到别人的聊天）时不能把别人的消息当孩子的消息转发。
    """
    root = tmp_root()
    try:
        br, fwd, xtc = make_backlog_bridge(root, [_photo_bubble()])
        br._poll_interval = 0.05
        xtc.text, xtc.kind, xtc.time_label = "图片", "image", ""
        br._capture_sticker = lambda *a, **k: {"data": PHOTO_A, "kind": "png",
                                              "source": "cache"}
        xtc.contact = "奶奶"                 # App 停在别人的聊天里
        calls = install_forward_spy(br)
        run_poll(br, 0.4)
        check("停在别人聊天里时不入队任何消息", len(calls) == 0,
              f"入队 {len(calls)} 次: {[c['text'] for c in calls]}")
        check("检测到不是目标联系人并尝试导航回目标聊天",
              xtc.open_chat_calls == ["小宝"], f"open_chat 调用 {xtc.open_chat_calls}")

        # 导航回目标聊天后恢复读取与转发
        xtc.contact = "小宝"
        xtc.open_chat_calls = []
        run_poll(br, 0.3)
        check("回到目标聊天后恢复读取与转发", len(calls) >= 1,
              f"入队 {len(calls)} 次")
        check("目标聊天下不触发导航", xtc.open_chat_calls == [],
              f"open_chat 调用 {xtc.open_chat_calls}")
    finally:
        cleanup(root)


# ------------------------------------------------------------------ B3 入口收敛
def test_b3_catchup_requires_target_chat() -> None:
    """B3 遗留：`--catchup` 停在别人的聊天里时不能补发别人的消息。

    旧实现只在 `not is_in_chat()` 时才 `open_chat`：停在「奶奶」的聊天里执行
    `--catchup`，它认为"已经在聊天页"，于是把奶奶家的私事当孩子消息补发，
    抬头还写「小宝」。现在无条件 open_chat + dump 后再核对一次标题。
    """
    root = tmp_root()
    try:
        br, fwd, xtc = make_backlog_bridge(
            root, [{"text": "奶奶家的私事", "own_label": "", "time_label": ""}])
        xtc.contact = "奶奶"
        forward_calls: list = []
        br._do_forward_job = lambda *a, **k: forward_calls.append((a, k))
        n = br.catchup_now()
        check("停在别人的聊天里时 --catchup 不补发",
              n == 0 and not forward_calls, f"n={n} forward={len(forward_calls)}")
        check("--catchup 无条件尝试进入目标聊天（不再信任 is_in_chat）",
              xtc.open_chat_calls == ["小宝"], str(xtc.open_chat_calls))

        # 对照：成功进入目标聊天后仍能正常补发
        def nav_ok(contact):
            xtc.contact = contact
            xtc.open_chat_calls.append(contact)
            return True

        xtc.open_chat = nav_ok
        n2 = br.catchup_now()
        check("进入目标聊天后 --catchup 正常补发",
              n2 == 1 and len(forward_calls) == 1,
              f"n2={n2} forward={len(forward_calls)}")
    finally:
        cleanup(root)


def test_b3_reply_into_xtc_requires_target_chat() -> None:
    """B3 遗留：命令回执不能因为"已经在某个聊天页"就写进别人的会话。"""
    root = tmp_root()
    try:
        br, fwd = make_bridge(root)
        xtc = FakeXtc([], contact="奶奶")
        br.xtc = xtc
        ok = br._reply_into_xtc("命令结果")
        check("停在别人聊天里时命令回执不发送",
              ok is False and xtc.messages == [], f"ok={ok} messages={xtc.messages}")
        check("回执入口无条件尝试进入目标聊天",
              xtc.open_chat_calls == ["小宝"], str(xtc.open_chat_calls))
        check("没发出去就不写回声表", br.echo.is_echo("命令结果") is False)

        xtc.contact = "小宝"
        xtc.open_chat = lambda c: True
        ok2 = br._reply_into_xtc("命令结果2")
        check("进入目标聊天后正常回执",
              ok2 is True and xtc.messages == ["命令结果2"],
              f"ok2={ok2} messages={xtc.messages}")
        check("成功发出后写回声表", br.echo.is_echo("命令结果2") is True)
    finally:
        cleanup(root)


def test_b3_init_only_learns_in_target_chat() -> None:
    """B3 遗留：初始化第 4 步不能把"已经在某个聊天页"当成已就位。

    旧实现 `if is_in_chat(): msgs.append("已在聊天页")`，接着第 5/6 步就在**别人的
    聊天**里清输入框、学"发送按钮坐标"，预输入会把 QQ 消息盲点进别人的会话。
    """
    root = tmp_root()
    try:
        br, fwd = make_bridge(root)
        xtc = FakeXtc([], contact="奶奶")
        br.xtc = xtc
        br._do_init_job("")
        check("初始化无条件尝试进入目标聊天（3 次重试）",
              xtc.open_chat_calls == ["小宝", "小宝", "小宝"], str(xtc.open_chat_calls))
        check("未进入目标聊天时不学发送按钮坐标", xtc.learned == 0, str(xtc.learned))
        check("未进入目标聊天时不清理输入框",
              xtc.input_clean_calls == 0, str(xtc.input_clean_calls))

        xtc2 = FakeXtc([], contact="小宝")
        xtc2.open_chat = lambda c: True
        br.xtc = xtc2
        br._do_init_job("")
        check("确认在目标聊天后才清输入框并学发送按钮坐标",
              xtc2.input_clean_calls == 1 and xtc2.learned == 1,
              f"clean={xtc2.input_clean_calls} learned={xtc2.learned}")
    finally:
        cleanup(root)


def test_b3_blind_send_gate_requires_verified_title() -> None:
    """B3 的**发送侧**泄漏：停在「小宝的妈妈」聊天里时预输入门闩不能放行「小宝」。

    `_blind_send_allowed` 用"包含式"比标题，旧轮询又在读标题/校验**之前**就刷新
    `_chat_ok_ts`，于是 "小宝" in "小宝的妈妈" 成立 -> 预输入把 QQ 消息盲点进
    别人的聊天。现在只有标题确认就是目标联系人才刷新这个门闩。
    """
    root = tmp_root()
    try:
        br, fwd, xtc = make_backlog_bridge(root, [])
        br._poll_interval = 0.05
        xtc.contact = "小宝的妈妈"
        xtc.text, xtc.kind, xtc.time_label = "晚安", "text", ""
        calls = install_forward_spy(br)
        run_poll(br, 0.15)
        check("标题不是目标（小宝的妈妈 vs 小宝）时不允许预输入盲发",
              br._blind_send_allowed("小宝") is False,
              f"title={br._chat_ok_title!r} ts_ok={br._chat_ok_ts}")
        check("停在别人聊天里时不转发任何消息", len(calls) == 0,
              f"入队 {len(calls)} 次: {[c['text'] for c in calls]}")
    finally:
        cleanup(root)


# ------------------------------------------------------------------ B5 命令身份
def test_b5_cmd_identity_uses_last_nonempty_label() -> None:
    """B5 遗留：日期节点滚出屏幕后标签变空，同一条命令不能被再执行一次。"""
    root = tmp_root()
    try:
        br, fwd = make_bridge(root)
        br._reply_into_xtc = lambda text: True
        cmd = "/小天才 帮助"
        check("带标签 16:18 时执行一次", _cmd_round(br, "watch", cmd, "16:18") is True)
        check("日期节点消失（标签为空）后不再执行",
              _cmd_round(br, "watch", cmd, "") is False)
        check("再跑一轮仍不执行", _cmd_round(br, "watch", cmd, "") is False)
        check("新时间组 17:20 会再执行一次",
              _cmd_round(br, "watch", cmd, "17:20") is True)
        check("新组之后标签又消失也不重复",
              _cmd_round(br, "watch", cmd, "") is False)

        own = "/小天才 关于"
        check("家长侧：带标签执行", _cmd_round(br, "own", own, "16:18") is True)
        check("家长侧：标签消失不执行", _cmd_round(br, "own", own, "") is False)
        check("家长侧：新标签再执行一次", _cmd_round(br, "own", own, "17:20") is True)

        # 标签**始终**读不到：同组相同命令只执行一次（有意的保守语义）
        br2, _ = make_bridge(root)
        br2._reply_into_xtc = lambda text: True
        check("标签恒空时第一次执行", _cmd_round(br2, "watch", cmd, "") is True)
        check("标签恒空时同一条命令只执行一次",
              _cmd_round(br2, "watch", cmd, "") is False)
        check("标签恒空时再跑仍不执行", _cmd_round(br2, "watch", cmd, "") is False)

        # A6 的失败复位路径也必须走**同一个有效标签**：标签变空后仍要能重试
        br3, _ = make_bridge(root)
        br3._reply_into_xtc = lambda text: False
        br3._CMD_RETRY_BACKOFF = (0.0, 0.0, 0.0)
        check("首次执行（失败）", _cmd_round(br3, "watch", cmd, "16:18") is True)
        check("失败后标签消失仍会重试（沿用有效标签）",
              _cmd_round(br3, "watch", cmd, "") is True)
    finally:
        cleanup(root)


# ------------------------------------------------------------------ A6 重试上限/退避
def test_a6_cmd_retry_bounded_with_backoff() -> None:
    """A6 遗留：失败重试必须有次数上限 + 退避，不能每 2 秒无限重跑。"""
    root = tmp_root()
    try:
        capture = _Capture()
        br, fwd = make_bridge(root, logger=capture)
        br._reply_into_xtc = lambda text: False
        br._CMD_RETRY_BACKOFF = (0.0, 0.0, 0.0)   # 用例不必真的等 80 秒
        cmd = "/小天才 关于"
        rounds = [_cmd_round(br, "watch", cmd, "16:18") for _ in range(4)]
        check("连续失败 4 轮只执行 3 次并最终停止重试",
              rounds == [True, True, True, False], str(rounds))
        check("超过上限后写 done（同一条命令不再重试）",
              br._cmd_done_has("watch", cmd, "16:18") is True)
        check("超过上限后清掉退避状态", br._cmd_retries == {}, str(br._cmd_retries))
        check("超过上限记一条 warning",
              any("已停止重试" in w for w in capture.warnings), str(capture.warnings))
        check("用户重新输入（新时间组）照常执行",
              _cmd_round(br, "watch", cmd, "17:00") is True)

        # 默认节奏：第 1 次失败后 5 秒才允许重试（不会每 2 秒重跑）
        br2, _ = make_bridge(root)
        br2._reply_into_xtc = lambda text: False
        check("默认退避节奏是 5s/15s/60s",
              tuple(br2._CMD_RETRY_BACKOFF) == (5.0, 15.0, 60.0),
              str(br2._CMD_RETRY_BACKOFF))
        check("第一次失败会真的执行", _cmd_round(br2, "watch", cmd, "16:18") is True)
        rec = br2._cmd_retries.get(("watch", cmd), {})
        wait = float(rec.get("next") or 0.0) - time.monotonic()
        check("第一次失败后约 5s 才能重试", 3.0 <= wait <= 5.5, f"wait={wait:.2f}")
        check("退避窗口内不会立刻重跑", _cmd_round(br2, "watch", cmd, "") is False)
    finally:
        cleanup(root)


def test_a6_view_image_retry_does_not_resend_image() -> None:
    """A6 遗留：查看图片的回执失败重试时，不能把整张图再发一遍。"""
    root = tmp_root()
    try:
        br, fwd = make_bridge(root)
        code = "abc123def456"
        br.msgs.append("xtc", "小宝", "图片", media=code)
        br.media_store = _FakeMediaStore(code, PHOTO_A)
        replies: list[str] = []
        state = {"ok": False}

        def reply(text):
            replies.append(text)
            return state["ok"]

        br._reply_into_xtc = reply
        r1 = br._do_history_media_job(code, "")
        check("第一次：图发出去了但回执失败 -> 返回 False",
              r1 is False and len(fwd.images) == 1, f"r1={r1} images={len(fwd.images)}")
        state["ok"] = True
        r2 = br._do_history_media_job(code, "")
        check("回执失败重试时 send_image 只被调用 1 次",
              r2 is True and len(fwd.images) == 1, f"r2={r2} images={len(fwd.images)}")
        check("重试补上了回执", len(replies) == 2 and "已重新发送" in replies[-1],
              str(replies))
        r3 = br._do_history_media_job(code, "")
        check("命令完成后再执行一次仍会重发图（标记已清）",
              r3 is True and len(fwd.images) == 2, f"r3={r3} images={len(fwd.images)}")

        # 图本身没发成功 -> 重试仍要发图
        br2, fwd2 = make_bridge(root)
        br2.msgs.append("xtc", "小宝", "图片", media=code)
        br2.media_store = _FakeMediaStore(code, PHOTO_A)
        fwd2.image_ok = False
        state2 = {"ok": False}
        br2._reply_into_xtc = lambda text: state2["ok"]
        r4 = br2._do_history_media_job(code, "")
        check("图片发送失败 -> 返回 False",
              r4 is False and len(fwd2.images) == 1, f"r4={r4} images={len(fwd2.images)}")
        fwd2.image_ok = True
        state2["ok"] = True
        r5 = br2._do_history_media_job(code, "")
        check("图没发成功时重试仍会发图",
              r5 is True and len(fwd2.images) == 2, f"r5={r5} images={len(fwd2.images)}")
    finally:
        cleanup(root)


# ------------------------------------------------------------------ main
def main() -> int:
    tests = [
        test_a1_unlabeled_media_enqueued_once_while_forwarding,
        test_a1_text_and_labeled_media_still_once,
        test_a2_outage_gap_reaches_backlog_before_timestamp_refresh,
        test_a2_truncated_catchup_keeps_relaxed_window,
        test_a3_unlabeled_media_not_stale_after_quiet_period,
        test_a4_screenshot_then_original_sent_once,
        test_a5_webhook_allow_scope_semantics,
        test_a6_history_commands_report_writeback_failure,
        test_b3_poll_skips_wrong_chat,
        test_b3_catchup_requires_target_chat,
        test_b3_reply_into_xtc_requires_target_chat,
        test_b3_init_only_learns_in_target_chat,
        test_b3_blind_send_gate_requires_verified_title,
        test_b5_cmd_identity_uses_last_nonempty_label,
        test_a6_cmd_retry_bounded_with_backoff,
        test_a6_view_image_retry_does_not_resend_image,
    ]
    for fn in tests:
        print(f"--- {fn.__name__} ---")
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            check(f"{fn.__name__} 未抛异常", False,
                  f"{type(exc).__name__}: {exc}")

    if _fails:
        print(f"\n✗ rc4 桥接回归 {len(_fails)}/{_checks} 项失败：")
        for f in _fails:
            print(f"    - {f}")
        return 1
    print(f"\n✓ rc4 桥接回归 {_checks} 项检查全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
