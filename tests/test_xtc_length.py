# -*- coding: utf-8 -*-
"""发往手表的字数上限与自动分条（离线，不需要设备/AstrBot）。

覆盖四条链路，它们共用 `bridge.shared.split_xtc_text`：
* `split_xtc_text` 的边界（空串/恰好上限/换行优先/超长单行硬切/不产生空段）；
* 命令结果 `_reply_into_xtc`：同一次进入聊天后逐段发送、失败即停；
* 配置 `xiaotiancai.max_text_chars` 的读取与 50..4000 夹取；
* QQ→手表 `_do_send_job`：逐段发送并写回声/历史打点，超长按 limit*10 截断。

用法：python3 -B tests/test_xtc_length.py
"""
from __future__ import annotations

import queue
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
# 复用 rc4 桥接测试的轻量假桥接（FakeXtc / make_bridge），避免复制一份易腐的替身。
sys.path.insert(0, str(Path(__file__).resolve().parent))

try:  # Windows 控制台默认 GBK，中文用例名会整条丢失
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

from xtc_qq_bridge import runtime_paths  # noqa: E402
from xtc_qq_bridge.bridge.shared import split_xtc_text  # noqa: E402
from test_rc4_bridge import (  # noqa: E402
    FakeXtc, _Capture, _Silent, cleanup, make_bridge, tmp_root,
)

_checks = 0
_fails: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    global _checks
    _checks += 1
    print(f"[{'PASS' if ok else 'FAIL'}] {label}" + (f"  {detail}" if detail else ""))
    if not ok:
        _fails.append(label + (f" — {detail}" if detail else ""))


# 把桥接的数据文件挪到临时目录，避免测试往仓库 data/ 里写东西。
_DATA_DIR = Path(tempfile.mkdtemp(prefix=".xtclen_data_"))
_ORIG_DATA_PATH = runtime_paths.data_path
runtime_paths.data_path = lambda name: _DATA_DIR / name


def _msg_factory():
    """返回一个能做到"第 N 次发送失败"的 send_message 桩，同时记录收到的文本。"""
    state = {"n": 0, "fail_at": 0, "messages": []}

    def send(text):
        state["n"] += 1
        state["messages"].append(text)
        return state["fail_at"] != state["n"]

    return state, send


# ------------------------------------------------------------------ split_xtc_text
def test_split_basics() -> None:
    check("空串返回空列表", split_xtc_text("", 10) == [], str(split_xtc_text("", 10)))
    check("短文本原样返回", split_xtc_text("你好", 10) == ["你好"])
    check("恰好等于上限不拆", split_xtc_text("x" * 10, 10) == ["x" * 10])
    text = "a" * 30 + "\n" + "b" * 30
    chunks = split_xtc_text(text, 40)
    check("优先在换行处断开", len(chunks) == 2 and chunks[0].endswith("\n"),
          str([(len(c), c[-1:]) for c in chunks]))
    check("换行切分不丢字", "".join(chunks) == text)
    check("换行切分每段不超上限", all(len(c) <= 40 for c in chunks),
          str([len(c) for c in chunks]))

    long_line = "x" * 95
    chunks = split_xtc_text(long_line, 40)
    check("超长单行按上限硬切", [len(c) for c in chunks] == [40, 40, 15],
          str([len(c) for c in chunks]))
    check("硬切不丢字", "".join(chunks) == long_line)

    chunks = split_xtc_text("\n\n\n", 1)
    check("不产生空段", bool(chunks) and all(chunks) and "".join(chunks) == "\n\n\n",
          str(chunks))
    check("limit 非法时退化为 1", split_xtc_text("ab", 0) == ["a", "b"],
          str(split_xtc_text("ab", 0)))
    check("None 按空串处理", split_xtc_text(None, 10) == [])


# ------------------------------------------------------------------ 命令回复
def test_reply_into_xtc_splits() -> None:
    root = tmp_root()
    try:
        br, _ = make_bridge(root, {"xiaotiancai": {"max_text_chars": 50}})
        xtc = FakeXtc([], contact="小宝")
        xtc.open_chat = lambda c: xtc.open_chat_calls.append(c) or True
        br.xtc = xtc
        text = "第一行\n第二行\n" + "长" * 120
        check("长命令结果发送成功", br._reply_into_xtc(text) is True)
        msgs = list(xtc.messages)
        check("按上限拆成多条", [len(m) for m in msgs] == [8, 50, 50, 20],
              str([len(m) for m in msgs]))
        check("每段不超过上限", all(len(m) <= 50 for m in msgs),
              str([len(m) for m in msgs]))
        check("顺序拼接不丢字", "".join(msgs) == text)
        check("每段都记了回声", all(br.echo.is_echo(m) for m in msgs))
        check("只进入目标聊天一次", xtc.open_chat_calls == ["小宝"],
              str(xtc.open_chat_calls))
    finally:
        cleanup(root)

    # 单段行为不变
    root = tmp_root()
    try:
        br, _ = make_bridge(root, {"xiaotiancai": {"max_text_chars": 900}})
        xtc = FakeXtc([], contact="小宝")
        xtc.open_chat = lambda c: True
        br.xtc = xtc
        check("短文本走单条发送", br._reply_into_xtc("命令结果") is True)
        check("单段内容原样", xtc.messages == ["命令结果"], str(xtc.messages))
    finally:
        cleanup(root)

    # 首段失败：返回 False 且不再继续
    root = tmp_root()
    try:
        br, _ = make_bridge(root, {"xiaotiancai": {"max_text_chars": 50}})
        xtc = FakeXtc([], contact="小宝")
        xtc.open_chat = lambda c: True
        xtc.send_ok = False
        br.xtc = xtc
        check("首段失败返回 False", br._reply_into_xtc("甲" * 120) is False)
        check("首段失败后停止（只尝试 1 次）", len(xtc.messages) == 1,
              str(len(xtc.messages)))
    finally:
        cleanup(root)

    # 中间段失败：已发的段不重发，后续段不再尝试
    root = tmp_root()
    try:
        br, _ = make_bridge(root, {"xiaotiancai": {"max_text_chars": 50}})
        xtc = FakeXtc([], contact="小宝")
        xtc.open_chat = lambda c: True
        state, send = _msg_factory()
        state["fail_at"] = 2
        xtc.send_message = send
        br.xtc = xtc
        check("第 2 段失败返回 False", br._reply_into_xtc("乙" * 120) is False)
        check("第 2 段失败后不再发第 3 段", state["n"] == 2, str(state["n"]))
        check("失败前已发的段保留", len(state["messages"]) == 2,
              str(len(state["messages"])))
    finally:
        cleanup(root)


# ------------------------------------------------------------------ 配置夹取
def test_config_read() -> None:
    root = tmp_root()
    try:
        cases = [
            (None, 900),
            ({"max_text_chars": 100}, 100),
            ({"max_text_chars": 1}, 50),
            ({"max_text_chars": 99999}, 4000),
            ({"max_text_chars": "abc"}, 900),
        ]
        for extra, want in cases:
            br, _ = make_bridge(root, {"xiaotiancai": extra} if extra else None,
                                logger=_Silent())
            check(f"max_text_chars {extra or '默认'} -> {want}",
                  br._xtc_max_text_chars == want, str(br._xtc_max_text_chars))
    finally:
        cleanup(root)


# ------------------------------------------------------------------ QQ -> 手表
def test_qq_to_xtc_splits() -> None:
    root = tmp_root()
    try:
        cap = _Capture()
        br, _ = make_bridge(root, {"xiaotiancai": {"max_text_chars": 50}}, logger=cap)
        br._job_queue = queue.Queue()
        br._fast_queue = queue.Queue()
        br._send_pending = False
        br._confirm_delivery = lambda: False
        archived: list[str] = []
        br._archive_qq_send = lambda text, user_id="", group_id="": archived.append(text)
        pushed: list[str] = []
        br._push_text_to_xtc = lambda text, tag="QQ->小天才": pushed.append(text) or True

        text = "甲" * 60 + "\n" + "乙" * 60
        br._do_send_job(text, "12345", "", "")
        check("QQ->手表按上限分段", [len(x) for x in pushed] == [50, 11, 50, 10],
              str([len(x) for x in pushed]))
        check("分段顺序与原文一致", "".join(pushed) == text)
        check("每段不超过上限", all(len(x) <= 50 for x in pushed))
        check("全文仍记回声（兼容旧逻辑）", br.echo.is_echo(text))
        check("逐段记回声", all(br.echo.is_echo(x) for x in pushed))
        check("逐段写长期历史", all(br.history.seen("qq2xtc", x) for x in pushed))
        check("归档只做一次且用全文", archived == [text], str(archived))

        # 中途失败：整体失败、后续段不发、失败段不写历史
        pushed2: list[str] = []

        def flaky_push(t, tag="QQ->小天才"):
            pushed2.append(t)
            return len(pushed2) != 2

        br._push_text_to_xtc = flaky_push
        # 三段内容各不相同，才能用 history 判定"哪一段被记了"
        text2 = "丙" * 50 + "丁" * 50 + "戊" * 20
        br._do_send_job(text2, "", "", "")
        check("第 2 段失败后不再发第 3 段", len(pushed2) == 2, str(len(pushed2)))
        check("已成功段写历史", br.history.seen("qq2xtc", pushed2[0]))
        check("失败段不写历史", not br.history.seen("qq2xtc", pushed2[1]))
        check("整体失败不归档", archived == [text], str(archived))

        # 超过 limit*10：截断并以「（过长截断）」收尾
        pushed3: list[str] = []
        br._push_text_to_xtc = lambda t, tag="QQ->小天才": pushed3.append(t) or True
        text3 = "丁" * 600
        br._do_send_job(text3, "", "", "")
        check("超长 QQ 消息最多 10 段", len(pushed3) == 10, str(len(pushed3)))
        check("超长截断后每段仍不超上限", all(len(x) <= 50 for x in pushed3),
              str([len(x) for x in pushed3]))
        check("截断后总长 = limit*10", len("".join(pushed3)) == 500,
              str(len("".join(pushed3))))
        check("末尾带过长截断说明", pushed3[-1].endswith("（过长截断）"),
              pushed3[-1][-20:])
        check("超长时记录了 warning", any("过长" in w for w in cap.warnings),
              str(cap.warnings))
    finally:
        cleanup(root)


def main() -> int:
    print("===== 发往手表字数上限/分条测试 =====")
    try:
        test_split_basics()
        test_reply_into_xtc_splits()
        test_config_read()
        test_qq_to_xtc_splits()
    finally:
        runtime_paths.data_path = _ORIG_DATA_PATH
        shutil.rmtree(_DATA_DIR, ignore_errors=True)
    print(f"\n===== 结果：{_checks - len(_fails)} 通过 / {len(_fails)} 失败 =====")
    if _fails:
        print("失败项：")
        for f in _fails:
            print(" -", f)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
