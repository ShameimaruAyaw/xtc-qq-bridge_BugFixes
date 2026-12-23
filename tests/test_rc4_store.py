# -*- coding: utf-8 -*-
"""回归测试：1.0.0-rc.4 持久化/判重缺陷（D1–D6）。

每个用例都对应一条真实缺陷：修复前必然失败，修复后必须通过。
全部离线，不需要设备。

覆盖：
  D1  cap < shard_size 时分库轮换删掉仍在保留窗口内的整库
  D2  分库暂时读失败被当成内容损坏、改名移走；改名失败日志误导/覆盖原文件
  D3  时间标签比本机快几分钟就被当成“昨天”的旧消息
  D4  Echo/History 判重表损坏或读失败被当空表、下一次写盘直接覆盖
  D5  写满分库落盘失败后轮换，未落盘的那批记录永久丢失
  D6  root 探测失败被永久缓存，配置了 root 也可能整场失效

用法：python3 -B tests/test_rc4_store.py
"""
from __future__ import annotations

import builtins
import json
import os
import pathlib
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

_checks = 0
_fails: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    global _checks
    _checks += 1
    if not ok:
        _fails.append(label + (f" — {detail}" if detail else ""))


def _texts(entries) -> list[str]:
    return [e.get("text", "") for e in entries]


# ---------------------------------------------------------------- D1
def test_d1_cap_smaller_than_shard() -> None:
    """cap=1000、shard_size=2000：写满轮换后不能删掉仍含保留窗口的旧分库。

    修复前 keep = max(1, ceil(1000/2000)) = 1，`_shard_files()[:-1]` 把 0001 号
    分库整个删掉，磁盘只剩 1 条（0002），recent(50) 也只有 1 条。
    """
    from xtc_qq_bridge.msg_log import MessageLog

    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "m.json"
        ml = MessageLog(path=str(p), cap=1000, shard_size=2000)
        for i in range(2001):
            ml.append("xtc", "张三", f"m{i}")
        files = ml._shard_files()
        check("cap<shard：两个分库都保留", len(files) == 2, str([f.name for f in files]))
        check("cap<shard：recent(50) 有 50 条", len(ml.recent(50)) == 50,
              str(len(ml.recent(50))))
        got = _texts(ml.recent(50))
        check("cap<shard：最近 50 条正确", got == [f"m{i}" for i in range(1951, 2001)],
              str(got[:3]) + " ... " + str(got[-3:]))
        check("cap<shard：本进程 count 不丢条目", ml.count() == 2001, str(ml.count()))
        ml.flush()

        ml2 = MessageLog(path=str(p), cap=1000, shard_size=2000)
        check("cap<shard：重启后 count 恢复", ml2.count() == 2001, str(ml2.count()))
        check("cap<shard：重启后 recent(50) 正确",
              _texts(ml2.recent(50)) == [f"m{i}" for i in range(1951, 2001)],
              str(_texts(ml2.recent(3))))


def test_d1_cap_non_divisible() -> None:
    """cap 不能被 shard_size 整除时，窗口起点落在分库中间：那个分库必须整库保留。

    修复前按 ceil(cap/shard_size)=4 个分库删，cap=10、shard=3 时只留 12 条，
    同时内存 `_trim_memory` 也按整库丢，可能连最近 10 条都凑不齐。
    """
    from xtc_qq_bridge.msg_log import MessageLog

    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "m.json"
        ml = MessageLog(path=str(p), cap=10, shard_size=3)
        for i in range(20):
            ml.append("xtc", "张三", f"m{i}")
        ml.flush()
        disk_total = sum(len(json.loads(f.read_text(encoding="utf-8")))
                         for f in ml._shard_files())
        check("非整除：磁盘条数与内存 count 一致", disk_total == ml.count(),
              f"disk={disk_total} count={ml.count()}")
        check("非整除：至少保留最近 cap 条", ml.count() >= 10, str(ml.count()))
        check("非整除：允许略多但不超过 cap+一个分库", ml.count() <= 10 + 3 - 1,
              str(ml.count()))
        check("非整除：内存同样保留窗口内的整库",
              ml.memory_entries() >= 10 and ml.memory_entries() <= 10 + 3 - 1,
              str(ml.memory_entries()))
        check("非整除：最近 10 条正确",
              _texts(ml.recent(10)) == [f"m{i}" for i in range(10, 20)],
              str(_texts(ml.recent(3))))

        ml2 = MessageLog(path=str(p), cap=10, shard_size=3)
        check("非整除：重启后 count 与磁盘一致", ml2.count() == disk_total,
              f"count={ml2.count()} disk={disk_total}")
        check("非整除：重启后最近 10 条正确",
              _texts(ml2.recent(10)) == [f"m{i}" for i in range(10, 20)],
              str(_texts(ml2.recent(3))))


def test_d1_cap_zero_and_default() -> None:
    """cap=0 仍表示不限制；默认 cap=5000/shard=2000 不因改窗口算法而回退。"""
    from xtc_qq_bridge.msg_log import MessageLog

    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "unlimited.json"
        ml = MessageLog(path=str(p), cap=0, shard_size=3)
        for i in range(100):
            ml.append("xtc", "张三", f"u{i}")
        ml.flush()
        check("cap=0：不删任何分库", len(ml._shard_files()) == 34,
              str(len(ml._shard_files())))
        check("cap=0：全部保留", ml.count() == 100, str(ml.count()))
        ml2 = MessageLog(path=str(p), cap=0, shard_size=3)
        check("cap=0：重启后仍全部保留", ml2.count() == 100, str(ml2.count()))

        p2 = Path(d) / "default.json"
        big = MessageLog(path=str(p2), cap=5000, shard_size=2000)
        for i in range(8000):
            big.append("xtc", "张三", f"b{i}")
        big.flush()
        check("默认值：至少保留最近 5000 条", big.count() >= 5000, str(big.count()))
        check("默认值：最多多留一个分库", big.count() <= 5000 + 2000, str(big.count()))
        check("默认值：最近 5000 条完整",
              _texts(big.recent(5000)) == [f"b{i}" for i in range(3000, 8000)],
              str(_texts(big.recent(3))))
        big2 = MessageLog(path=str(p2), cap=5000, shard_size=2000)
        check("默认值：重启后窗口不变", big2.count() == big.count(),
              f"{big2.count()} vs {big.count()}")
        check("默认值：重启后最近 3 条正确",
              _texts(big2.recent(3)) == ["b7997", "b7998", "b7999"],
              str(_texts(big2.recent(3))))


# ---------------------------------------------------------------- D2
def test_d2_corrupt_is_isolated() -> None:
    """内容损坏的分库改名隔离，后续写入另起新文件、不覆盖原内容。"""
    from xtc_qq_bridge.msg_log import MessageLog

    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "m.json"
        bad = Path(d) / "m-0001.json"
        bad.write_text('[[{"t": 1},', encoding="utf-8")   # 截断的坏 JSON
        original = bad.read_bytes()

        ml = MessageLog(path=str(p), cap=0, shard_size=3)
        backups = list(Path(d).glob("m-0001.json.corrupt-*"))
        check("损坏：已改名隔离", len(backups) == 1, str([x.name for x in backups]))
        check("损坏：隔离副本内容原样保留",
              backups and backups[0].read_bytes() == original, "备份内容不一致")
        check("损坏：给出了告警", bool(ml.last_error) and "隔离" in ml.last_error,
              ml.last_error)

        ml.append("xtc", "张三", "新消息")
        check("损坏：写入不覆盖隔离副本",
              backups and backups[0].read_bytes() == original, "备份被改写")
        new_files = list(Path(d).glob("m-[0-9][0-9][0-9][0-9].json"))
        check("损坏：写入了新的正常分库", len(new_files) == 1, str([x.name for x in new_files]))
        check("损坏：新分库里是那条新消息",
              new_files and _texts(json.loads(new_files[0].read_text(encoding="utf-8")))
              == ["新消息"], str(new_files))


def test_d2_unreadable_is_not_isolated() -> None:
    """权限/IO 读失败不是内容损坏：不改名、不删除，本次跳过，写入换新分库。"""
    from xtc_qq_bridge.msg_log import MessageLog

    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "m.json"
        ml = MessageLog(path=str(p), cap=0, shard_size=3)
        for i in range(4):
            ml.append("xtc", "张三", f"a{i}")
        ml.flush()
        before = (Path(d) / "m-0002.json").read_bytes()

        real_read = pathlib.Path.read_bytes

        def fake_read(self):
            if self.name == "m-0002.json":
                raise PermissionError("permission denied")
            return real_read(self)

        pathlib.Path.read_bytes = fake_read
        try:
            ml2 = MessageLog(path=str(p), cap=0, shard_size=3)
            check("不可读：文件没有被改名/删除",
                  real_read(Path(d) / "m-0002.json") == before,
                  str([x.name for x in Path(d).iterdir()]))
            check("不可读：给出了明确告警",
                  "不可读" in ml2.last_error and "保留原样" in ml2.last_error,
                  ml2.last_error)
            ml2.append("xtc", "张三", "b0")
            check("不可读：本次写入不破坏原文件",
                  real_read(Path(d) / "m-0002.json") == before,
                  "原文件被改写")
            check("不可读：写入落到新分库（序号避开原文件）",
                  (Path(d) / "m-0003.json").exists(),
                  str([x.name for x in Path(d).iterdir()]))
        finally:
            pathlib.Path.read_bytes = real_read

        ml3 = MessageLog(path=str(p), cap=0, shard_size=3)
        check("不可读：恢复后重启仍能读到全部消息",
              _texts(ml3.recent(20)) == ["a0", "a1", "a2", "a3", "b0"],
              str(_texts(ml3.recent(20))))


def test_d2_unreadable_shard_is_retried() -> None:
    """启动时暂时读不了的分库必须进重试列表，后续查询/判重重新读到后并入。

    修复前“下次查询再试”只是注释：`_older` 缓存 + “只读 seq < first”的条件让
    read_shards>=2 时启动时被跳过的最新分库本进程永不重读 —— 判重/历史少一整库。
    """
    import xtc_qq_bridge.msg_log as msg_log_mod
    from xtc_qq_bridge.msg_log import MessageLog

    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "m.json"
        ml = MessageLog(path=str(p), cap=0, shard_size=3)
        for i in range(6):
            ml.append("xtc", "张三", f"r{i}")
        ml.flush()
        check("重试：前置条件（两个分库）", len(ml._shard_files()) == 2,
              str([f.name for f in ml._shard_files()]))

        real_read = pathlib.Path.read_bytes
        state = {"fail": True}

        def flaky_read(self):
            if self.name == "m-0002.json" and state["fail"]:
                raise PermissionError("locked by antivirus")
            return real_read(self)

        old_interval = msg_log_mod._RETRY_INTERVAL
        msg_log_mod._RETRY_INTERVAL = 0.0       # 测试里不要等节流窗口
        pathlib.Path.read_bytes = flaky_read
        try:
            ml2 = MessageLog(path=str(p), cap=0, shard_size=3, read_shards=2)
            check("重试：启动时只读到了老分库",
                  _texts(ml2.recent(20)) == [f"r{i}" for i in range(3)],
                  str(_texts(ml2.recent(20))))
            check("重试：暂时不可读的分库进了重试列表",
                  2 in ml2._retry_shards, str(sorted(ml2._retry_shards)))
            check("重试：读失败没有被当成空库永久缓存",
                  2 not in ml2._disk_cache, str(sorted(ml2._disk_cache)))

            state["fail"] = False               # 文件恢复可读
            # 先走判重路径：它必须自己触发重试，否则那一整库的消息会被当新消息重发
            check("重试：恢复后判重能看到最新分库里的消息", ml2.seen("r5") is True)
            got = _texts(ml2.recent(20))
            check("重试：后续查询重新读到整库、顺序正确",
                  got == [f"r{i}" for i in range(6)], str(got))
            check("重试：成功并入后移除重试标记", not ml2._retry_shards,
                  str(sorted(ml2._retry_shards)))
            check("重试：恢复后 count 完整", ml2.count() == 6, str(ml2.count()))
        finally:
            pathlib.Path.read_bytes = real_read
            msg_log_mod._RETRY_INTERVAL = old_interval


def test_d2_isolate_failure_does_not_overwrite() -> None:
    """损坏但改名隔离失败：日志必须如实说“保留原样”，且后续写入不覆盖它。"""
    from xtc_qq_bridge.msg_log import MessageLog

    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "m.json"
        bad = Path(d) / "m-0001.json"
        bad.write_text('[[{"t": 1},', encoding="utf-8")
        original = bad.read_bytes()

        real_rename = pathlib.Path.rename

        def fake_rename(self, target):
            if self.name == "m-0001.json":
                raise OSError(13, "rename denied")
            return real_rename(self, target)

        pathlib.Path.rename = fake_rename
        try:
            ml = MessageLog(path=str(p), cap=0, shard_size=3)
            check("隔离失败：日志说明保留原样",
                  "隔离失败" in ml.last_error and "保留原样" in ml.last_error,
                  ml.last_error)
            ml.append("xtc", "张三", "新消息")
            check("隔离失败：原文件内容未被覆盖",
                  bad.read_bytes() == original, "原文件被改写")
            check("隔离失败：写入换到新分库",
                  (Path(d) / "m-0002.json").exists(),
                  str([x.name for x in Path(d).iterdir()]))
        finally:
            pathlib.Path.rename = real_rename


# ---------------------------------------------------------------- D3
def test_d3_clock_ahead_is_today() -> None:
    """设备时钟比本机快几分钟/几十分钟时，裸 `HH:MM` 标签仍算今天。"""
    from xtc_qq_bridge.utils.timelabel import abs_label

    now = datetime(2026, 11, 30, 23, 10)
    check("快 3 分钟：算今天", abs_label("23:13", now) == "11-30 23:13",
          abs_label("23:13", now))
    check("快 50 分钟：算今天（容差 1 小时内）",
          abs_label("23:59", now) == "11-30 23:59", abs_label("23:59", now))
    check("慢 2 分钟：仍是今天", abs_label("23:08", now) == "11-30 23:08",
          abs_label("23:08", now))


def test_d3_suspicious_future_falls_back_one_day() -> None:
    """裸标签超前 >60 分钟：那是昨天的组标签，必须回退一天（D3 修正过头）。

    修复前（第一版 D3）把 15 分钟~12 小时也按今天：昨天下午的组标签 `16:23`
    在今天 13:00 被读成“今天 16:23”，身份翻转 -> 旧消息被当成新消息重发；
    `media._label_age` 的 `max(0.0, ...)` 又会把负年龄夹成 0 不判 stale，
    `forwarding._content_went_backwards` 也会因未来 `_fwd_clock` 丢弃之后的新消息。
    """
    from xtc_qq_bridge.utils.timelabel import abs_label

    afternoon = datetime(2026, 12, 1, 13, 0)
    check("13:00 读到 16:23 -> 昨天 16:23",
          abs_label("16:23", afternoon) == "11-30 16:23", abs_label("16:23", afternoon))
    check("00:05 读到 16:23 -> 昨天 16:23",
          abs_label("16:23", datetime(2026, 12, 1, 0, 5)) == "11-30 16:23",
          abs_label("16:23", datetime(2026, 12, 1, 0, 5)))
    check("00:01 读到 23:59 -> 昨天 23:59",
          abs_label("23:59", datetime(2026, 12, 1, 0, 1)) == "11-30 23:59",
          abs_label("23:59", datetime(2026, 12, 1, 0, 1)))
    check("+3 分钟：仍算今天（时钟漂移不触发回退）",
          abs_label("13:03", afternoon) == "12-01 13:03", abs_label("13:03", afternoon))
    check("+50 分钟：仍算今天（60 分钟容差内）",
          abs_label("13:50", afternoon) == "12-01 13:50", abs_label("13:50", afternoon))
    check("正常标签不变",
          abs_label("08:15", afternoon) == "12-01 08:15", abs_label("08:15", afternoon))
    check("显式「今天 16:23」不受回退影响",
          abs_label("今天 16:23", afternoon) == "12-01 16:23",
          abs_label("今天 16:23", afternoon))


def test_d3_cross_midnight_still_yesterday() -> None:
    """跨零点后 App 仍显示昨天的裸标签：接近一整天在未来 -> 回退一天。"""
    from xtc_qq_bridge.utils.timelabel import abs_label

    midnight = datetime(2026, 10, 16, 0, 0, 5)
    check("00:05 读到 16:23 -> 昨天", abs_label("16:23", midnight) == "10-15 16:23",
          abs_label("16:23", midnight))
    check("00:01 读到 23:59 -> 昨天",
          abs_label("23:59", datetime(2026, 12, 1, 0, 1)) == "11-30 23:59",
          abs_label("23:59", datetime(2026, 12, 1, 0, 1)))
    check("00:05 读到 00:00 -> 今天",
          abs_label("00:00", datetime(2026, 12, 1, 0, 5)) == "12-01 00:00",
          abs_label("00:00", datetime(2026, 12, 1, 0, 5)))
    check("显式的「今天 16:23」不因跨零点回退",
          abs_label("今天 16:23", midnight) == "10-16 16:23",
          abs_label("今天 16:23", midnight))
    check("白天的正常标签不变",
          abs_label("16:18", datetime(2026, 11, 30, 18, 0)) == "11-30 16:18",
          abs_label("16:18", datetime(2026, 11, 30, 18, 0)))


# ---------------------------------------------------------------- D4
def test_d4_corrupt_table_isolated() -> None:
    """判重表内容损坏：改名隔离（旧文件保留），从空表开始，下一次写盘不覆盖旧数据。"""
    from xtc_qq_bridge.utils.deduplicate import HistoryFilter

    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "history.json"
        now = time.time()
        raw = json.dumps([[f"key{i}", now] for i in range(50)]).encode("utf-8")
        truncated = raw[: len(raw) // 2]          # 模拟写到一半被截断
        p.write_bytes(truncated)

        hf = HistoryFilter(store_path=str(p))
        backups = list(Path(d).glob("history.json.corrupt-*"))
        check("判重表损坏：已改名隔离", len(backups) == 1,
              str([x.name for x in Path(d).iterdir()]))
        check("判重表损坏：隔离副本是截断前的原内容",
              backups and backups[0].read_bytes() == truncated, "备份内容不一致")
        check("判重表损坏：给出了告警", bool(hf.last_error) and "隔离" in hf.last_error,
              hf.last_error)
        check("判重表损坏：内存从空表开始", len(hf._data) == 0, str(len(hf._data)))

        hf.mark("新消息")
        hf.flush()
        check("判重表损坏：旧副本不被新写入覆盖",
              backups and backups[0].read_bytes() == truncated, "备份被改写")
        saved = json.loads(p.read_text(encoding="utf-8"))
        check("判重表损坏：新表只有新记录", len(saved) == 1, str(saved))

        hf2 = HistoryFilter(store_path=str(p))
        check("判重表损坏：重启后能读到新记录", hf2.seen("新消息") is True)


def test_d4_unreadable_table_not_overwritten() -> None:
    """读权限错误：按空表运行但绝不覆盖原文件；恢复后写入仍能合并旧记录。"""
    from xtc_qq_bridge.utils.deduplicate import EchoFilter

    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "echo.json"
        now = time.time()
        p.write_text(json.dumps([[f"old{i}", now] for i in range(50)]),
                     encoding="utf-8")
        before = p.read_bytes()

        real_open = builtins.open

        def fake_open(file, mode="r", *args, **kwargs):
            if os.fspath(file) == str(p) and "b" in mode:
                raise PermissionError("permission denied")
            return real_open(file, mode, *args, **kwargs)

        builtins.open = fake_open
        try:
            ef = EchoFilter(store_path=str(p), ttl=3600)
            check("判重表不可读：按空表运行", len(ef._data) == 0, str(len(ef._data)))
            check("判重表不可读：给出了明确告警",
                  "不可读" in ef.last_error, ef.last_error)
            ef.mark("新消息")
            check("判重表不可读：原文件未被覆盖", p.read_bytes() == before, "原文件被改写")
            check("判重表不可读：脏标记保留以便重试", ef._dirty is True, "dirty 被清掉")
        finally:
            builtins.open = real_open

        ef.flush()
        after = {k for k, _ in json.loads(p.read_text(encoding="utf-8"))}
        check("判重表恢复后：新记录写入", "新消息" in after, str(sorted(after))[:80])
        check("判重表恢复后：旧记录仍保留（50 条）",
              len([k for k in after if k.startswith("old")]) == 50,
              str(len(after)))
        ef2 = EchoFilter(store_path=str(p), ttl=3600)
        check("判重表恢复后：重启能读到旧键", "old0" in ef2._data)


def test_d4_missing_table_is_not_corruption() -> None:
    """文件不存在仍按空表处理，不报错、不产生隔离文件。"""
    from xtc_qq_bridge.utils.deduplicate import EchoFilter

    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "missing.json"
        ef = EchoFilter(store_path=str(p), ttl=60)
        check("文件不存在：不报错", ef.last_error == "", ef.last_error)
        check("文件不存在：不产生隔离文件",
              not list(Path(d).glob("*.corrupt-*")), str(list(Path(d).iterdir())))
        ef.mark("hello")
        ef.flush()
        check("文件不存在：正常落盘", p.exists() and ef.is_echo("hello"))


# ---------------------------------------------------------------- D5
def test_d5_rotation_save_failure_keeps_batch() -> None:
    """写满分库时落盘失败：不能丢掉脏标记后继续轮换，否则未落盘的那批永久丢失。

    修复前 `_save` 的 finally 无条件清 `_dirty`，`_rotate_if_needed` 随后无条件
    换新分库，旧分库里 m1/m2 再也不会被重写（磁盘只剩 m0、m3 之后的记录）。
    """
    from xtc_qq_bridge.msg_log import MessageLog

    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "m.json"
        ml = MessageLog(path=str(p), cap=0, shard_size=3)
        ml.append("xtc", "张三", "m0")
        ml.append("xtc", "张三", "m1")
        ml.append("xtc", "张三", "m2")        # shard1 写满，m1/m2 还在节流窗口里

        real_replace = os.replace
        state = {"fail": True}

        def fake_replace(src, dst):
            if state["fail"] and str(dst).endswith("m-0001.json"):
                raise OSError(28, "No space left on device")
            return real_replace(src, dst)

        os.replace = fake_replace
        try:
            ml.append("xtc", "张三", "m3")    # 触发轮换 -> 落盘失败
            check("落盘失败：保留脏标记", ml._dirty is True, "dirty 被清掉")
            check("落盘失败：不轮换（当前仍是写满的分库）",
                  ml._current.name == "m-0001.json", ml._current.name)
            ml.append("xtc", "张三", "m4")    # 仍失败
            state["fail"] = False
            ml.append("xtc", "张三", "m5")    # 恢复后先落盘再轮换
        finally:
            os.replace = real_replace
        ml.flush()

        ml2 = MessageLog(path=str(p), cap=0, shard_size=3)
        got = _texts(ml2.recent(20))
        check("恢复后：六条消息一条不少", got == [f"m{i}" for i in range(6)], str(got))
        check("恢复后：重启 count 完整", ml2.count() == 6, str(ml2.count()))


def test_d5_unverified_save_is_not_success() -> None:
    """写后复核 3 轮都确认不了自己的键：_save 返回 False、不轮换、保留 dirty/错误。

    修复前 3 轮复核都没命中时仍 `last_error=""` 且视为成功，`_rotate_if_needed`
    据此换新分库；被并发覆盖的那批记录既不在新分库、也不再被旧分库重写 —— 永久丢。
    """
    from xtc_qq_bridge.msg_log import MessageLog

    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "m.json"
        ml = MessageLog(path=str(p), cap=0, shard_size=3)
        ml.append("xtc", "张三", "m0")
        ml.flush()
        # 用磁盘上真实的 m0 当“旧快照”：签名必须一致，否则合并时会多出一条重复 m0
        stale = (Path(d) / "m-0001.json").read_bytes()

        real_read = pathlib.Path.read_bytes

        def stale_read(self):
            if self.name == "m-0001.json":
                return stale              # 复核永远读不到本次写入的新条目
            return real_read(self)

        pathlib.Path.read_bytes = stale_read
        try:
            ml.append("xtc", "张三", "m1")
            ml.append("xtc", "张三", "m2")
            ml.append("xtc", "张三", "m3")    # 写满 -> 落盘 + 复核 -> 轮换
            check("未确认：_save 返回 False", ml._save() is False, "被当成写成功")
            check("未确认：不轮换", ml._current.name == "m-0001.json", ml._current.name)
            check("未确认：保留脏标记以便下轮重试", ml._dirty is True, "dirty 被清掉")
            check("未确认：last_error 非空且可诊断",
                  bool(ml.last_error) and "复核" in ml.last_error, ml.last_error)
            check("未确认：没有建出新分库",
                  [f.name for f in ml._shard_files()] == ["m-0001.json"],
                  str([f.name for f in ml._shard_files()]))
        finally:
            pathlib.Path.read_bytes = real_read
        ml.append("xtc", "张三", "m4")        # 恢复后：先落盘再轮换
        ml.flush()
        # read_shards=2：恢复后的 append 可能按节流窗口决定是否先轮换，两种路径下
        # 分库分布不同，但都必须能读回全部五条。
        ml2 = MessageLog(path=str(p), cap=0, shard_size=3, read_shards=2)
        got = _texts(ml2.recent(20))
        check("未确认恢复后：五条消息一条不少", got == [f"m{i}" for i in range(5)], str(got))


# ---------------------------------------------------------------- D6
def test_d6_root_false_ttl_and_true_cache() -> None:
    """root 探测失败只短时缓存（TTL 后自动重探）；成功结果持续缓存。"""
    import xtc_qq_bridge.root_access as root_access

    class FakeAdb:
        def __init__(self) -> None:
            self.calls = 0
            self.ok = False

        def shell(self, cmd, timeout=None):
            self.calls += 1
            return "uid=0(root) gid=0(root)" if self.ok else "uid=2000(adb)"

    adb = FakeAdb()
    old_interval = root_access._FAIL_RETRY_INTERVAL
    root_access._FAIL_RETRY_INTERVAL = 0.05
    try:
        root = root_access.RootAccess(adb, {"enabled": True})
        check("第一次探测失败", root.available() is False, "应为 False")
        check("TTL 内不重复探测", adb.calls == 1, f"calls={adb.calls}")
        check("TTL 内直接返回缓存的 False", root.available() is False and adb.calls == 1,
              f"calls={adb.calls}")

        adb.ok = True
        time.sleep(0.08)                       # 让失败缓存过期
        check("TTL 过后自动重探并成功", root.available() is True, "应为 True")
        check("重探确实又跑了一次 su", adb.calls == 2, f"calls={adb.calls}")

        adb.ok = False
        check("成功结果持续缓存（不再探测）", root.available() is True and adb.calls == 2,
              f"calls={adb.calls}")
        check("refresh=True 强制重探", root.available(refresh=True) is False
              and adb.calls == 3, f"calls={adb.calls}")
    finally:
        root_access._FAIL_RETRY_INTERVAL = old_interval


def test_d6_disabled_root_never_probes() -> None:
    """未启用 root 时不执行 su（既有语义不变）。"""
    import xtc_qq_bridge.root_access as root_access

    class FakeAdb:
        def __init__(self) -> None:
            self.calls = 0

        def shell(self, cmd, timeout=None):
            self.calls += 1
            return "uid=0(root)"

    adb = FakeAdb()
    root = root_access.RootAccess(adb, {"enabled": False})
    check("未启用：available=False", root.available() is False)
    check("未启用：不跑 su", adb.calls == 0, f"calls={adb.calls}")


def main() -> int:
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
            except Exception as exc:  # noqa: BLE001
                _fails.append(f"{name} 抛异常：{type(exc).__name__}: {exc}")

    if _fails:
        print(f"✗ rc4 持久化/判重回归 {len(_fails)}/{_checks} 项失败：")
        for f in _fails:
            print(f"    - {f}")
        return 1
    print(f"✓ rc4 持久化/判重回归 {_checks} 项检查全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
