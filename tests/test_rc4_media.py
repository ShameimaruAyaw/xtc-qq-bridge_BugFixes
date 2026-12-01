# -*- coding: utf-8 -*-
"""回归测试：A4「照片先截图、后原图」两个遗留问题（离线，不需要设备）。

对应本轮两个缺陷：
  M1 截图指纹 TTL 只有 300 秒（取的是 forward.content_dedup_secs），短于媒体等待
     原图的窗口（emoji.wait_max_secs，默认 1800 秒）。301 秒后原图落盘时指纹已过期，
     历史里只有截图哈希 -> 同一张照片被再发一次。
  M2 `_screenshot_fwd` 跨线程无锁（轮询线程入队时打点、工作线程兜底再打点），
     并发读写/修剪可能抛 `RuntimeError: dictionary changed size during iteration`，
     修剪用 `next(iter(...))` 在空表上也不稳；容量固定 50 条，TTL 拉长后不够用。

修复后必须通过：
  - 301 秒后仍能靠同一气泡的截图指纹认出来（走真实 `_forward_backlog` 路径）；
  - TTL 至少覆盖「等待窗口 + 120 秒」，过期后才失效；
  - 容量随 TTL 调整（>= 200），超出时淘汰最旧、保留最近；
  - 多线程同时 remember/lookup 不抛异常，条数不超过上限。

用法：python3 -B tests/test_rc4_media.py
"""
from __future__ import annotations

import collections
import sys
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

try:  # Windows 控制台默认 GBK，中文用例名会整条丢失
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

# 复用 rc4 桥接测试的离线替身（同一套 FakeXtc / 临时文件隔离 / 入队观察器）
from test_rc4_bridge import (  # noqa: E402
    cleanup,
    install_forward_spy,
    make_backlog_bridge,
    make_bridge,
    tmp_root,
)

_checks = 0
_fails: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    global _checks
    _checks += 1
    print(f"[{'PASS' if ok else 'FAIL'}] {label}" + (f"  {detail}" if detail else ""))
    if not ok:
        _fails.append(label + (f" — {detail}" if detail else ""))


PHOTO_A = b"\x89PNG\r\n\x1a\n" + b"photo-A" * 40
PHOTO_B = b"\xff\xd8\xff\xe0" + b"photo-B-original" * 40
SHOT_A = b"\x89PNG\r\n\x1a\n" + b"screenshot-A" * 30
SHOT_B = b"\x89PNG\r\n\x1a\n" + b"screenshot-B" * 30

CONTACT = "小宝"
TEXT = "图片"


def _photo_bubble(text: str = TEXT, label: str = "") -> dict:
    return {"text": text, "own_label": label, "time_label": label,
            "image": True, "sticker": False}


def _screenshot_key(br, data: bytes) -> tuple:
    return (CONTACT, TEXT, br._media_fingerprint(data))


def _set_age(br, key: tuple, age: float) -> None:
    """把指纹的时间戳改成 age 秒前。

    用例单线程，直接操纵 `_screenshot_fwd` 里的时间戳即可 —— 不 patch 全局
    `time.monotonic`（会连轮询/日志的时钟一起改），也不是绕开真实代码：判定仍然由
    `_screenshot_already_sent` 自己跑。
    """
    br._screenshot_fwd[key] = time.monotonic() - float(age)


def _shift_ages(br, seconds: float) -> None:
    """把所有指纹整体往前推 seconds 秒，模拟"过了这么久"。"""
    for k in list(br._screenshot_fwd):
        br._screenshot_fwd[k] -= float(seconds)


def _table_len(br) -> int:
    return len(br._screenshot_fwd)


# ------------------------------------------------------------------ M1
def test_m1_ttl_covers_media_wait_window() -> None:
    """M1：TTL 必须覆盖「等待原图窗口 + 收尾余量」，301 秒后仍认得出同一气泡。"""
    root = tmp_root()
    try:
        br, _ = make_bridge(root)
        wait = br._media_retry_max_wait
        ttl = br._screenshot_guard_ttl()
        cap = br._screenshot_guard_capacity()
        check("默认等待窗口是 1800 秒", wait == 1800.0, f"wait={wait}")
        check("TTL 覆盖等待窗口 + 120 秒收尾余量",
              ttl >= wait + 120.0, f"ttl={ttl} wait={wait}")
        check("指纹表容量随 TTL 调整（不再死写 50）",
              cap >= 200, f"cap={cap}")

        # 空表查询不能抛异常（旧修剪用 next(iter(...)) 的脆弱点）
        check("空表查询返回 False",
              br._screenshot_already_sent(CONTACT, TEXT, {"ref": SHOT_A}) is False)

        br._remember_screenshot_forward(CONTACT, TEXT,
                                        {"data": SHOT_A, "source": "screenshot"})
        check("刚记下的截图指纹立刻认得出",
              br._screenshot_already_sent(CONTACT, TEXT, {"ref": SHOT_A}) is True)
        check("别的气泡截图不会被误认",
              br._screenshot_already_sent(CONTACT, TEXT, {"ref": SHOT_B}) is False)

        key = _screenshot_key(br, SHOT_A)
        _set_age(br, key, 301.0)      # 旧 TTL=300 时这里已经过期
        check("301 秒后仍能认出同一气泡（回归点）",
              br._screenshot_already_sent(CONTACT, TEXT, {"ref": SHOT_A}) is True)
        check("301 秒后原图路径同样被挡下",
              br._screenshot_already_sent(
                  CONTACT, TEXT, {"data": PHOTO_B, "source": "cache", "ref": SHOT_A})
              is True)

        _set_age(br, key, ttl - 5.0)
        check("TTL 边界内仍有效",
              br._screenshot_already_sent(CONTACT, TEXT, {"ref": SHOT_A}) is True)

        _set_age(br, key, ttl + 5.0)
        check("超过 TTL 后才失效（1800+120 秒口径）",
              br._screenshot_already_sent(CONTACT, TEXT, {"ref": SHOT_A}) is False)
        check("失效项会被顺手清掉", _table_len(br) == 0, f"len={_table_len(br)}")

        # 配置口径：TTL 取 max(内容护栏, 等待窗口 + 120)，不随内容护栏被压到 300
        br2, _ = make_bridge(root, {"forward": {"content_dedup_secs": 0},
                                    "emoji": {"wait_max_secs": 60}})
        check("等待窗口较小时 TTL = 60 + 120",
              br2._screenshot_guard_ttl() == 180.0,
              f"ttl={br2._screenshot_guard_ttl()}")
        check("小窗口容量仍有 200 条下限",
              br2._screenshot_guard_capacity() == 200,
              f"cap={br2._screenshot_guard_capacity()}")
        br3, _ = make_bridge(root, {"forward": {"content_dedup_secs": 7200}})
        check("内容护栏更长时取内容护栏",
              br3._screenshot_guard_ttl() == 7200.0,
              f"ttl={br3._screenshot_guard_ttl()}")
    finally:
        cleanup(root)


def test_m1_original_late_after_301s_still_sent_once() -> None:
    """M1 端到端：真实补发路径上，301 秒后落盘的原图不能再发一次。"""
    root = tmp_root()
    try:
        br, fwd, _xtc = make_backlog_bridge(root, [_photo_bubble()])
        br._catchup_max_age = 0
        # 第一轮：原图还没落盘 -> 只能发气泡截图
        br._capture_sticker = lambda *a, **k: {"data": SHOT_A, "kind": "png",
                                               "source": "screenshot"}
        calls = install_forward_spy(br, run_job=True)
        n1 = br._forward_backlog(ET.fromstring("<hierarchy/>"), CONTACT)
        check("原图未就绪时先按气泡截图发一次",
              n1 == 1 and len(fwd.images) == 1 and len(calls) == 1,
              f"n1={n1} images={len(fwd.images)}")

        # 过了 301 秒（旧 TTL 已过期）原图才落盘：同一气泡的 ref 与上次一致
        _shift_ages(br, 301.0)
        br._capture_sticker = lambda *a, **k: {"data": PHOTO_B, "kind": "jpg",
                                               "source": "cache", "ref": SHOT_A}
        calls.clear()
        n2 = br._forward_backlog(ET.fromstring("<hierarchy/>"), CONTACT)
        check("301 秒后落盘的原图不再发第二次（回归点）",
              n2 == 0 and len(calls) == 0 and len(fwd.images) == 1,
              f"n2={n2} calls={len(calls)} images={len(fwd.images)}")
        check("原图哈希被记进历史（后续轮次也不会再发）",
              br.history.seen("xtc", CONTACT, TEXT,
                              br._media_hash({"data": PHOTO_B})))

        n3 = br._forward_backlog(ET.fromstring("<hierarchy/>"), CONTACT)
        check("后续轮次仍不重复", n3 == 0 and len(fwd.images) == 1, f"n3={n3}")
    finally:
        cleanup(root)


def test_m1_capacity_evicts_oldest_keeps_recent() -> None:
    """M1 容量：超出上限淘汰最旧，最近记下的必须还在；重复记同一指纹算"最近"。"""
    root = tmp_root()
    try:
        br, _ = make_bridge(root)
        cap = br._screenshot_guard_capacity()
        total = cap + 10
        for i in range(total):
            br._remember_screenshot_forward(
                CONTACT, TEXT, {"data": ("shot-%d" % i).encode(),
                                "source": "screenshot"})
        check("容量不超过上限", _table_len(br) == cap, f"len={_table_len(br)} cap={cap}")
        check("最旧的指纹被淘汰",
              br._screenshot_already_sent(
                  CONTACT, TEXT, {"ref": b"shot-0"}) is False)
        check("最新的指纹被保留",
              br._screenshot_already_sent(
                  CONTACT, TEXT, {"ref": ("shot-%d" % (total - 1)).encode()}) is True)

        # 重复记录同一指纹必须挪到"最近"一端，修剪时不能把它当最旧淘汰
        br2, _ = make_bridge(root)
        br2._screenshot_guard_capacity = lambda: 2
        for name in (b"one", b"two"):
            br2._remember_screenshot_forward(CONTACT, TEXT,
                                             {"data": name, "source": "screenshot"})
        br2._remember_screenshot_forward(CONTACT, TEXT,
                                         {"data": b"one", "source": "screenshot"})
        br2._remember_screenshot_forward(CONTACT, TEXT,
                                         {"data": b"three", "source": "screenshot"})
        check("重复记录过的一/三条保留，中间那条被淘汰",
              br2._screenshot_already_sent(CONTACT, TEXT, {"ref": b"one"}) is True
              and br2._screenshot_already_sent(CONTACT, TEXT, {"ref": b"three"}) is True
              and br2._screenshot_already_sent(CONTACT, TEXT, {"ref": b"two"}) is False)
        check("小容量下条数仍不超上限", _table_len(br2) == 2, f"len={_table_len(br2)}")
    finally:
        cleanup(root)


# ------------------------------------------------------------------ M2
def test_m2_concurrent_remember_lookup() -> None:
    """M2：多线程同时 remember/lookup/修剪不抛异常，条数不超上限。"""
    root = tmp_root()
    try:
        br, _ = make_bridge(root)
        limit = 32
        br._screenshot_guard_capacity = lambda: limit
        errors: list[str] = []
        err_lock = threading.Lock()
        start = threading.Barrier(6)

        def worker(tid: int) -> None:
            try:
                start.wait(timeout=5)
                for i in range(250):
                    contact = CONTACT if i % 2 else "奶奶"
                    data = ("shot-%d-%d" % (tid, i)).encode()
                    br._remember_screenshot_forward(
                        contact, TEXT, {"data": data, "source": "screenshot"})
                    # 一半查刚写的、一半查可能已被淘汰的，覆盖命中与未命中两条路
                    ref = data if i % 2 else ("shot-%d-%d" % (tid, i - 1)).encode()
                    got = br._screenshot_already_sent(contact, TEXT, {"ref": ref})
                    if not isinstance(got, bool):
                        raise AssertionError(f"lookup 返回值不是 bool: {got!r}")
                    br._screenshot_already_sent(contact, TEXT,
                                                {"ref": b"", "source": "cache"})
            except BaseException as exc:  # noqa: BLE001 线程里的异常要带回主线程
                with err_lock:
                    errors.append(f"{tid}: {type(exc).__name__}: {exc}")

        threads = [threading.Thread(target=worker, args=(i,), daemon=True)
                   for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(20)
        stuck = [t.name for t in threads if t.is_alive()]
        check("并发线程全部结束（无死锁）", not stuck, f"未退出: {stuck}")
        check("并发 remember/lookup 不抛异常", not errors, "；".join(errors[:3]))

        # 线程都已 join：这里只做终态检查
        table = br._screenshot_fwd
        n = len(table)
        is_ordered = isinstance(table, collections.OrderedDict)
        check("并发下条数不超上限", n <= limit, f"len={n} limit={limit}")
        check("指纹表已换成 OrderedDict（最旧淘汰 O(1)）", is_ordered, f"type={type(table)}")
    finally:
        cleanup(root)


def test_m2_guard_does_not_touch_media_identity() -> None:
    """M2 反向保护：截图指纹表是独立护栏，不能污染内容哈希判重。"""
    root = tmp_root()
    try:
        br, _ = make_bridge(root)
        mhash = br._media_hash({"data": PHOTO_B})
        br._remember_screenshot_forward(CONTACT, TEXT,
                                        {"data": SHOT_A, "source": "screenshot"})
        check("截图指纹不会让原图被当成'已转发过'",
              br._media_identity_seen(CONTACT, TEXT, mhash) is False)
        br.history.mark("xtc", CONTACT, TEXT, mhash)
        check("历史内容哈希判重照旧生效",
              br._media_identity_seen(CONTACT, TEXT, mhash) is True)
        check("另一张照片仍不被误挡",
              br._media_identity_seen(CONTACT, TEXT, br._media_hash({"data": PHOTO_A}))
              is False)

        # 非截图来源 / 空数据不记指纹（原逻辑不变）
        br._remember_screenshot_forward(CONTACT, TEXT,
                                        {"data": PHOTO_A, "source": "cache"})
        br._remember_screenshot_forward(CONTACT, TEXT,
                                        {"data": b"", "source": "screenshot"})
        check("缓存原图与空数据不写入截图指纹表", _table_len(br) == 1,
              f"len={_table_len(br)}")
    finally:
        cleanup(root)


# ------------------------------------------------------------------ main
def main() -> int:
    tests = [
        test_m1_ttl_covers_media_wait_window,
        test_m1_original_late_after_301s_still_sent_once,
        test_m1_capacity_evicts_oldest_keeps_recent,
        test_m2_concurrent_remember_lookup,
        test_m2_guard_does_not_touch_media_identity,
    ]
    for fn in tests:
        print(f"--- {fn.__name__} ---")
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            check(f"{fn.__name__} 未抛异常", False,
                  f"{type(exc).__name__}: {exc}")

    if _fails:
        print(f"\n✗ rc4 媒体回归 {len(_fails)}/{_checks} 项失败：")
        for f in _fails:
            print(f"    - {f}")
        return 1
    print(f"\n✓ rc4 媒体回归 {_checks} 项检查全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
