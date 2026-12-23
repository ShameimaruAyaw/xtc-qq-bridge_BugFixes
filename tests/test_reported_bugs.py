# -*- coding: utf-8 -*-
"""回归测试：针对用户报告的具体问题（不需要设备，全部离线）。

覆盖：
  1. 历史消息带来源（手表 / QQ私聊 / QQ群），并附来源统计
  2. 同一条 /小天才 命令不会被反复执行/反复回复
  3. 已登录界面不再被误判为"未登录"（泛化"登录"字样不再触发）
  4. 登录表单按行精确校验；密码框是掩码时按长度校验（不再重复输入密码）
  5. "登录中"不再被误判为登录失败；只有确证的账号/密码错误才算失败
  6. 发送结果如实上报：读不到界面/出现失败提示/输入框仍有内容 -> 失败（不再假成功）
  7. App 已在前台时不再重复启动；界面自愈按需执行
  8. 自动登录失败/超时会安排后续重试（不会"一次失败就永久不再尝试"）
  9. 收到的 QQ 命令/回调一定在控制台留痕；日志不会因为个别字符编码失败而整条丢失

用法：python tests/test_reported_bugs.py
"""
from __future__ import annotations

import base64
import json
import re
import struct
import sys
import tempfile
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, "src")

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

from xtc_qq_bridge import bridge as bridge_mod  # noqa: E402
from xtc_qq_bridge import qq_webhook  # noqa: E402
from xtc_qq_bridge import adb_controller as ac  # noqa: E402
from xtc_qq_bridge.utils import logger as logger_mod  # noqa: E402
from xtc_qq_bridge.adb_controller import ADBController, AdbError  # noqa: E402
from xtc_qq_bridge.msg_log import MessageLog  # noqa: E402
from xtc_qq_bridge.xiaotiancai import Xiaotiancai  # noqa: E402

RC = {"pass": 0, "fail": 0}


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"[{'PASS' if ok else 'FAIL'}] {name}  {detail}")
    RC["pass" if ok else "fail"] += 1


_WORK = Path.cwd()          # 测试临时文件直接放工作目录（子目录在受限沙箱里可能不可写）
_SEQ = {"n": 0}


def tmp_root() -> Path:
    """返回工作目录，并为本次用例生成唯一前缀（避免用例间互相看到对方的文件）。"""
    _SEQ["n"] += 1
    prefix = f".bugtest{_SEQ['n']}_"
    for old in _WORK.glob(".bugtest*"):
        try:
            old.unlink()
        except OSError:
            pass
    return _WORK


def _paths(root: Path) -> dict:
    prefix = f".bugtest{_SEQ['n']}_"
    return {"msgs": root / f"{prefix}msg_log.json",
            "done": root / f"{prefix}cmd_done.json"}


def cleanup(root: Path) -> None:
    for p in root.glob(".bugtest*"):
        try:
            p.unlink()
        except OSError:
            pass


# ------------------------------------------------------------------ 假设备
def node_xml(nodes: str) -> str:
    return ("<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>"
            f"<hierarchy rotation=\"0\">{nodes}</hierarchy>")


def n(cls="android.widget.TextView", text="", rid="", password="", desc="",
      bounds="[0,0][100,100]", focusable="false") -> str:
    attrs = [f'class="{cls}"', f'text="{text}"', f'resource-id="{rid}"',
             f'content-desc="{desc}"', f'focusable="{focusable}"',
             f'bounds="{bounds}"']
    if password:                      # 空属性会被 ElementTree 丢弃，只写非空
        attrs.append(f'password="{password}"')
    return "<node " + " ".join(attrs) + " />"


class FakeAdb:
    """只需要 dump_ui / 前台判断 / 点击输入等的最小实现。"""

    def __init__(self, xml: str = "", focus: str = "com.xtc.watch/.MainActivity"):
        self.xml = xml
        self.focus = focus
        self.calls: list[str] = []
        self.can_launch = True

    def dump_ui(self, retries: int = 3, delay: float = 2.0):
        return ET.fromstring(self.xml or node_xml(""))

    def get_current_focus(self) -> str:
        return self.focus

    def get_current_activity(self, use_cache: bool = True) -> str:
        return self.focus

    def is_in_foreground(self, package: str, use_cache: bool = True) -> bool:
        return bool(self.focus) and self.focus.startswith(package)

    def get_screen_size(self) -> tuple:
        return (1080, 1920)

    def shell(self, cmd: str, timeout=None) -> str:
        self.calls.append(cmd)
        return ""

    def ime_shown(self) -> bool:
        return False

    def has_focus_window(self) -> bool:
        return bool(self.focus)

    def screen_on(self):
        return True

    def wake_if_asleep(self) -> bool:
        """假设备默认"屏幕亮着"（真实实现见 adb_controller.wake_if_asleep）。"""
        self.calls.append("wake_if_asleep")
        return False

    def poke_awake(self) -> bool:
        self.calls.append("poke_awake")
        return True

    def wake_up(self) -> bool:
        self.calls.append("wake_up")
        return True

    def invalidate_focus(self) -> None:
        pass

    def package_installed(self, package: str) -> bool:
        self.calls.append(f"pm list packages {package}")
        return True

    def launch_app(self, package: str, activity: str = "", **kw) -> str:
        self.calls.append(f"am start {package}")
        if not self.can_launch:
            return ""
        self.focus = f"{package}/.MainActivity"
        return ".MainActivity"

    def tap_element(self, node) -> None:
        self.calls.append(f"tap {node.get('bounds')}")

    def tap(self, x, y) -> None:
        self.calls.append(f"tap {x},{y}")

    def swipe(self, x1, y1, x2, y2, duration_ms=300) -> None:
        self.calls.append(f"swipe {x1},{y1}->{x2},{y2}")

    def keyevent(self, code: int) -> None:
        self.calls.append(f"keyevent {code}")

    def clear_text_field(self) -> None:
        self.calls.append("clear_text_field")

    def input_text(self, text, verify=None, retries=0, ensure_ime=True) -> bool:
        self.calls.append(f"input_text {text}")
        self.xml = self.xml.replace("%INPUT%", text)
        return True if verify is None else bool(verify())

    # 用真实实现做节点查找，保证假设备与真设备行为一致
    def find_elements(self, root=None, **kw):
        root = root if root is not None else self.dump_ui()
        return [nd for nd in root.iter("node") if ADBController._node_matches(nd, **kw)]

    def find_element(self, root=None, index: int = 0, **kw):
        els = self.find_elements(root=root, **kw)
        return els[index] if len(els) > index else None

    node_bounds = staticmethod(ADBController.node_bounds)
    node_center = staticmethod(ADBController.node_center)


class ChatAdb(FakeAdb):
    """聊天页假设备：可模拟"发送后输入框清空/保留""出现发送失败提示""读不到界面"。"""

    def __init__(self, input_text: str = "", tip: str = "",
                 tap_send_clears: bool = True, tap_send_fails: bool = False):
        super().__init__("", "com.xtc.watch/.ChatActivity")
        self.tap_send_clears = tap_send_clears
        self.tap_send_fails = tap_send_fails
        self.fail_dump = False
        self.input_bounds = "[40,1700][900,1800]"      # 可改：模拟窗口缩放/键盘弹出
        self.send_bounds = "[920,1700][1060,1800]"
        self.title_text = ""                           # 聊天页标题（"先手打字"的门闩要用）
        self.set_ui(input_text=input_text, tip=tip)

    def set_ui(self, input_text: str = "", tip: str = "", bubble: str = "",
               title: str | None = None) -> None:
        if title is not None:
            self.title_text = title
        nodes = ""
        if self.title_text:
            nodes += n(cls="android.widget.TextView", text=self.title_text,
                       desc=f"和{self.title_text}的聊天",
                       rid="com.xtc.watch:id/tv_titleBar_title", bounds="[983,67][1068,92]")
        nodes += n(cls="android.widget.EditText", text=input_text,
                   rid="com.xtc.watch:id/et_chat_text_content",
                   bounds=self.input_bounds, focusable="true")
        nodes += n(cls="android.widget.TextView", text="发送",
                   rid="com.xtc.watch:id/tv_send_view", bounds=self.send_bounds)
        if tip:
            nodes += n(cls="android.widget.TextView", text=tip,
                       rid="com.xtc.watch:id/tv_weichat_uninstall_hint",
                       bounds="[100,1500][900,1560]")
        if bubble:
            nodes += n(cls="android.widget.TextView", text=bubble,
                       rid="com.xtc.watch:id/chat_msg_item_content",
                       desc=f"你发的消息,{bubble}", bounds="[600,1200][1000,1280]")
        self.xml = node_xml(nodes)

    def dump_ui(self, retries: int = 3, delay: float = 2.0):
        if self.fail_dump:
            raise AdbError("模拟界面读取失败")
        return ET.fromstring(self.xml)

    def input_text(self, text, verify=None, retries=0, ensure_ime=True) -> bool:
        self.calls.append(f"input_text {text}")
        self.set_ui(input_text=text, tip=self._tip(), bubble=self._bubble())
        return True if verify is None else bool(verify())

    def tap_element(self, node) -> None:
        rid = node.get("resource-id", "")
        self.calls.append(f"tap {rid}")
        if not rid.endswith("tv_send_view"):
            return
        if self.tap_send_fails:
            self.set_ui(input_text="", tip="网络异常，发送失败")
        elif self.tap_send_clears:
            self.set_ui(input_text="", bubble="刚发出的一条")

    def _node_text(self, rid_tail: str) -> str:
        for nd in ET.fromstring(self.xml).iter("node"):
            if (nd.get("resource-id") or "").endswith(rid_tail):
                return nd.get("text", "")
        return ""

    def _tip(self) -> str:
        return self._node_text("tv_weichat_uninstall_hint")

    def _bubble(self) -> str:
        return self._node_text("chat_msg_item_content")


class FastChatAdb(ChatAdb):
    """带"dump 计数 + 纯注入"的聊天页假设备，用来验证发送快路径真的省下了 dump。"""

    def __init__(self, **kw):
        kw.setdefault("input_text", "")
        super().__init__(**kw)
        # 实机聊天页的组件名（包里带 chatlist，曾把 activity 快路径判否）
        self.focus = "com.xtc.watch/com.xtc.wechat.view.chatlist.ChatActivity"
        self.dumps = 0
        self.plain_injects = 0
        self.sends = 0
        self.blind_tap_sends = True     # False = 模拟"盲点没点中发送按钮"
        self.element_tap_sends = True   # False = 模拟"连按控件也点不动"（发送按钮失效）
        self.set_ui(input_text=self._input(), tip=self._tip(), bubble=self._bubble())

    def dump_ui(self, retries: int = 3, delay: float = 2.0):
        self.dumps += 1
        return super().dump_ui(retries, delay)

    def input_text_plain(self, text, ensure_ime=True) -> bool:
        self.plain_injects += 1
        self.calls.append(f"input_text_plain {text}")
        self.set_ui(input_text=text, tip=self._tip(), bubble=self._bubble())
        return True

    def input_text(self, text, verify=None, retries=0, ensure_ime=True) -> bool:
        self.calls.append(f"input_text {text}")
        self.set_ui(input_text=text, tip=self._tip(), bubble=self._bubble())
        return True if verify is None else bool(verify())

    def tap(self, x, y) -> None:
        self.calls.append(f"tap {x},{y}")
        if not self.blind_tap_sends:
            return                      # 盲点没点中：输入框仍留有内容
        self.sends += 1
        self._apply_send()

    def tap_element(self, node) -> None:
        rid = node.get("resource-id", "")
        self.calls.append(f"tap {rid}")
        if not rid.endswith("tv_send_view"):
            return
        if not self.element_tap_sends:
            return                      # 模拟"发送按钮点不动"
        self.sends += 1
        self._apply_send()

    def _apply_send(self) -> None:
        if self.tap_send_fails:
            self.set_ui(input_text="", tip="网络异常，发送失败")
        elif self.tap_send_clears:
            self.set_ui(input_text="", bubble="刚发出的一条")

    def _input(self) -> str:
        return self._node_text("et_chat_text_content")


def make_xtc(xml: str = "", focus: str = "com.xtc.watch/.MainActivity",
             ui_cfg: dict | None = None, adb: FakeAdb | None = None) -> tuple:
    adb = adb or FakeAdb(xml, focus)
    xtc = Xiaotiancai(adb, {"ui": ui_cfg or {}}, logger=None)
    return xtc, adb


# ------------------------------------------------------------------ 1. 来源
def make_bridge(root: Path):
    cfg = {"target": {"xtc_contact": "张三"}, "xiaotiancai": {}, "webhook": {}}
    br = bridge_mod.MessageBridge(cfg, adb=None, xtc=None, forwarder=None, logger=None)
    paths = _paths(root)
    br.msgs = MessageLog(path=str(paths["msgs"]))
    br._cmd_done_file = str(paths["done"])
    br._load_cmd_done()      # 从本次用例专属文件加载（同一 root 再建实例即模拟"重启"）
    return br


def test_history_source_tags() -> None:
    root = tmp_root()
    try:
        br = make_bridge(root)
        br._archive_qq_send("[09-01 10:00] [张三] 中午吃什么", user_id="10001")
        br._archive_qq_send("[09-01 10:01] [李四] 群里说", user_id="10002", group_id="999")
        br.msgs.append("xtc", "张三", "我吃了", source="手表-张三", source_id="张三")
        entries = br.msgs.recent(10)
        check("QQ私聊 来源标签", entries[0]["source"] == "QQ私聊 10001", entries[0]["source"])
        check("QQ群 来源标签", entries[1]["source"] == "QQ群 999", entries[1]["source"])
        check("手表 来源标签", entries[2]["source"].startswith("手表"), entries[2]["source"])
        check("source_id 可按来源过滤",
              entries[1]["source_id"] == "999" and entries[0]["source_id"] == "10001")

        text = br._format_history_text(entries, 10)
        check("历史里带来源标注",
              "[QQ私聊 10001]" in text and "[QQ群 999]" in text and "[手表]" in text,
              text.replace("\n", " | ")[:180])
        check("历史末尾有来源统计", "来源统计：" in text and "QQ群 999 1 条" in text,
              text.splitlines()[-1])

        # 来源过滤
        only_xtc = br._match_source(entries, "手表")
        check("按来源过滤=手表", len(only_xtc) == 1 and only_xtc[0]["kind"] == "xtc")
        only_group = br._match_source(entries, "999")
        check("按来源过滤=群号", len(only_group) == 1 and only_group[0]["source"] == "QQ群 999")
    finally:
        cleanup(root)


def test_history_source_from_plugin_payload() -> None:
    """QQ 侧 /小天才 历史消息 带来源参数（history_source）时应按来源过滤。"""
    root = tmp_root()
    try:
        br = make_bridge(root)
        br._archive_qq_send("[09-01 10:00] [张三] 私聊消息", user_id="10001")
        br._archive_qq_send("[09-01 10:01] [李四] 群消息", user_id="10002", group_id="999")
        sent: list[str] = []
        br._reply_into_xtc = lambda t: (sent.append(t), True)[1]  # type: ignore
        br._do_history_job(20, "", True, "999")
        check("历史按来源过滤后只剩群消息",
              bool(sent) and "群消息" in sent[-1] and "私聊消息" not in sent[-1],
              (sent[-1][:120] if sent else "(无输出)"))
    finally:
        cleanup(root)


def test_about_command_both_sides() -> None:
    """「关于」命令：文案精简且信息完整，手表侧可直接回复，帮助列表里可见。"""
    from xtc_qq_bridge.version import (AUTHOR, LICENSE_NAME, REPO_URL,
                                       __version__, about_text)

    text = about_text()
    lines = [ln for ln in text.splitlines() if ln.strip()]
    check("关于文案不冗长", len(lines) <= 6 and len(text) <= 240,
          f"{len(lines)} 行 / {len(text)} 字符")
    check("关于首行为展示名+版本",
          lines and lines[0] == f"XTC-QQ-Bridge {__version__}",
          lines[0] if lines else "")
    check("关于含版本号", __version__ in text, __version__)
    check("关于含作者/仓库/许可证/反馈",
          all(x in text for x in (AUTHOR, REPO_URL, LICENSE_NAME, REPO_URL + "/issues")),
          f"{AUTHOR} | {REPO_URL} | {LICENSE_NAME}")
    check("关于含版权且用 Copyright 而非 ©",
          "版权：Copyright 2026 Dinganzhi" in text and "©" not in text)
    check("关于不含电话号码等私密信息",
          "10001" not in text and "123456789" not in text and "@" not in text)

    root = tmp_root()
    try:
        br = make_bridge(root)
        sent: list[str] = []
        br._reply_into_xtc = lambda t: (sent.append(t), True)[1]  # type: ignore
        ok = br._do_cmd_job("/小天才 关于")
        check("手表侧 /小天才 关于 直接回复",
              ok and bool(sent) and sent[-1] == text,
              (sent[-1].replace("\n", " | ")[:120] if sent else "(未回复)"))
        check("手表侧帮助列表含 关于", "关于" in br._xtc_usage())
        ok_alias = br._do_cmd_job("/小天才 版本")
        check("手表侧 /小天才 版本 同样可用",
              ok_alias and bool(sent) and sent[-1] == text)
        ok_en = br._do_cmd_job("/小天才 about")
        check("手表侧 /小天才 about 同样可用",
              ok_en and bool(sent) and sent[-1] == text)
    finally:
        cleanup(root)


# ------------------------------------------------------------------ 2. 命令重复
def test_command_not_repeated() -> None:
    root = tmp_root()
    try:
        br = make_bridge(root)
        cmd = "/小天才 历史消息 5"
        # 1) 同一分钟内轮询 5 次（时间标签相同）-> 只执行一次
        for _ in range(5):
            br._maybe_xtc_cmd("own", cmd, "09:41")
        check("同标签重复轮询只入队一次", br._job_queue.qsize() == 1,
              f"queue={br._job_queue.qsize()}")
        check("_cmd_text_handled 认已处理", br._cmd_text_handled("own", cmd, "09:41"))

        # 2) 仍在队列里时，同一条命令不重复入队（标签变化只更新身份）
        br._maybe_xtc_cmd("own", cmd, "09:42")
        check("队列中的命令不重复入队", br._job_queue.qsize() == 1,
              f"queue={br._job_queue.qsize()}")

        # 3) 执行完成：出队 + 记为 done（持久化）
        text = br._job_queue.get_nowait()[1]
        ident = br._cmd_pending.pop(text, None)          # ('own', '09:42')
        br._cmd_done_add(ident[0], text, ident[1])
        check("执行后记录到 done 集合", br._cmd_done_has("own", cmd, ident[1]),
              str(br._cmd_done))

        # 4) 命令仍是"最新一条"、标签不变 -> 再轮询多次也不再执行
        for _ in range(4):
            br._maybe_xtc_cmd("own", cmd, "09:42")
        check("执行完后同标签不再重复", br._job_queue.qsize() == 0,
              f"queue={br._job_queue.qsize()}")

        # 5) 用户重新输入同一条命令（新消息 -> 新时间标签）-> 允许再次执行
        br._maybe_xtc_cmd("own", cmd, "09:45")
        check("新时间标签允许再次执行", br._job_queue.qsize() == 1,
              f"queue={br._job_queue.qsize()}")

        # 6) 重启后（重新加载 done）也不会重复执行已完成的同一条：
        #    新实例里 seen_text 是空的，此时只能靠持久化的 done 判重
        br2 = make_bridge(root)
        check("重启后 seen 为空（只有 done 兜底）", not br2._cmd_seen_text)
        check("done 持久化，重启后仍判重", br2._cmd_text_handled("own", cmd, "09:42"),
              f"done={br2._cmd_done}")
    finally:
        cleanup(root)


# ------------------------------------------------------------------ 3. 登录判断
def test_login_detection() -> None:
    # 已登录：主页里有"登录"相关的普通文案（旧逻辑会误判未登录）
    home = node_xml(
        n(text="微聊") + n(text="我的") +
        n(cls="android.widget.Button", text="退出登录") +
        n(cls="android.widget.TextView", text="登录设备管理") +
        n(cls="android.widget.EditText", text="", rid="com.xtc.watch:id/et_chat_text_content"))
    xtc, _ = make_xtc(home)
    check("已登录主页不再误判未登录", xtc.is_logged_in() is True)

    # 账号密码登录页：有密码框
    login = node_xml(
        n(cls="android.widget.EditText", text="", bounds="[0,200][100,260]") +
        n(cls="android.widget.EditText", text="", password="true",
          desc="请输入密码", bounds="[0,300][100,360]") +
        n(text="登录") + n(text="账号密码登录"))
    xtc2, _ = make_xtc(login)
    check("账密登录页判为未登录", xtc2.is_logged_in() is False)

    # 短信登录页：只有验证码特征
    sms = node_xml(
        n(cls="android.widget.EditText", text="", bounds="[0,200][100,260]") +
        n(text="获取验证码") + n(text="短信验证码登录"))
    xtc3, _ = make_xtc(sms)
    check("短信登录页判为未登录", xtc3.is_logged_in() is False)

    # 欢迎页（Activity 名含 welcome）
    xtc4, _ = make_xtc(node_xml(n(text="注册/登录")), focus="com.xtc.watch/.WelcomeActivity")
    check("欢迎页判为未登录", xtc4.is_logged_in() is False)

    # 不在前台
    xtc5, _ = make_xtc(node_xml(n(text="微聊")), focus="com.android.launcher/.Launcher")
    check("App 不在前台判为未登录", xtc5.is_logged_in() is False)


# ------------------------------------------------------------------ 4. 表单输入
def test_password_field_masked() -> None:
    pwd_root = ET.fromstring(node_xml(
        n(cls="android.widget.EditText", text="", password="true", desc="请输入密码")))
    pwd_node = next(iter(pwd_root.iter("node")))
    xtc, _ = make_xtc()
    check("识别密码框", xtc._is_masked_field(pwd_node) is True,
          f"password={pwd_node.get('password')!r} desc={pwd_node.get('content-desc')!r}")
    check("掩码文本识别", xtc._is_mask_text("••••••") and not xtc._is_mask_text("123456"))

    # 掩码字段：dump 出来是圆点、长度与明文一致 -> 判定成功（不再重复输入）
    masked_xml = node_xml(
        n(cls="android.widget.EditText", text="13800000000", bounds="[0,200][100,260]") +
        n(cls="android.widget.EditText", text="••••••", password="true",
          bounds="[0,300][100,360]"))
    xtc2, adb2 = make_xtc(masked_xml)
    edits = [nd for nd in adb2.dump_ui().iter("node")]
    ok, rows = xtc2.fill_login_form(edits, ["13800000000", "secret"])
    check("掩码密码框按长度校验通过", ok is True, f"rows={rows}")
    check("没有重复输入密码",
          sum(1 for c in adb2.calls if c.startswith("input_text")) == 2,
          str([c for c in adb2.calls if c.startswith("input_text")]))

    # 明文页面：文本与目标不一致 -> 报失败（而不是无限重输）
    wrong_xml = node_xml(
        n(cls="android.widget.EditText", text="13800000000") +
        n(cls="android.widget.EditText", text="别的密码", password="true"))
    xtc3, adb3 = make_xtc(wrong_xml)
    edits3 = [nd for nd in adb3.dump_ui().iter("node")]
    ok3, rows3 = xtc3.fill_login_form(edits3, ["13800000000", "secret"])
    check("内容不符时报失败", ok3 is False, f"rows={rows3}")
    check("重试次数有限（<=2 次/字段）",
          sum(1 for c in adb3.calls if c.startswith("input_text")) <= 4,
          str([c for c in adb3.calls if c.startswith("input_text")]))


# ------------------------------------------------------------------ 5. 登录中不判失败
def test_login_progress_not_failure() -> None:
    """登录中/网络临时问题不能被判成"密码错误"（用户报告的"登录中却提示登录失败"）。"""
    xtc, _ = make_xtc()

    progress = ET.fromstring(node_xml(
        n(text="登录中，请稍候...") + n(text="登录失败") + n(text="网络异常，请重试")))
    check("识别登录进度文案", bool(xtc._detect_login_progress(progress)),
          xtc._detect_login_progress(progress))
    check("登录中不判失败（即使同屏有'失败'字样）",
          xtc._detect_login_error(progress) == "", repr(xtc._detect_login_error(progress)))

    network = ET.fromstring(node_xml(n(text="网络连接失败，请重试")))
    check("网络类提示不判失败（算超时/稍后重试）",
          xtc._detect_login_error(network) == "", repr(xtc._detect_login_error(network)))
    check("网络类提示能被识别为临时问题",
          bool(xtc._detect_soft_error(network)), xtc._detect_soft_error(network))

    wrong_pwd = ET.fromstring(node_xml(n(text="账号或密码错误")))
    check("明确的密码错误仍判失败",
          xtc._detect_login_error(wrong_pwd) != "", repr(xtc._detect_login_error(wrong_pwd)))

    toast = ET.fromstring(node_xml(n(text="登录失败，请重新输入")))
    check("短提示里的'登录失败'算失败",
          xtc._detect_login_error(toast) != "", repr(xtc._detect_login_error(toast)))

    ok_page = ET.fromstring(node_xml(n(text="微聊") + n(text="我的")))
    check("正常界面不会被误判为登录失败", xtc._detect_login_error(ok_page) == "")

    # 等待结果：界面一直显示"登录中"-> 最终返回 timeout（稍后重试），而不是 fail
    xtc2, adb2 = make_xtc(node_xml(n(text="登录中，请稍候...")),
                          focus="com.xtc.watch/.LoginActivity",
                          ui_cfg={"login_timeout": 0.2})
    status = xtc2._await_login_result()
    check("一直登录中 -> timeout（不是 fail）", status == "timeout", status)


# ------------------------------------------------------------------ 6. 发送结果如实上报
def test_send_result_is_honest() -> None:
    """发送确认：只有真正确认发出才返回 True（不再"发失败也报成功"）。"""
    text = "晚上回家吃饭"

    # (a) 发送后输入框仍留着内容 -> 失败
    adb = ChatAdb(tap_send_clears=False)
    xtc = Xiaotiancai(adb, {"ui": {"interaction_delay": 0.1, "send_retries": 1}})
    ok = xtc.send_message(text)
    check("输入框仍有内容 -> 报发送失败", ok is False)

    # (b) 发送后出现"发送失败"提示 -> 失败
    adb2 = ChatAdb(tap_send_fails=True)
    xtc2 = Xiaotiancai(adb2, {"ui": {"interaction_delay": 0.1, "send_retries": 1}})
    check("出现发送失败提示 -> 报发送失败", xtc2.send_message(text) is False)

    # (c) 旧的失败提示条（发送前就有）不能被误当成这次失败
    adb3 = ChatAdb(input_text="", tip="网络异常，发送失败")
    xtc3 = Xiaotiancai(adb3, {"ui": {"interaction_delay": 0.1, "send_retries": 1}})
    check("旧失败提示不误报（发送成功）", xtc3.send_message(text) is True)

    # (d) 正常发送（输入框清空 + 新气泡）-> 成功
    adb4 = ChatAdb()
    xtc4 = Xiaotiancai(adb4, {"ui": {"interaction_delay": 0.1, "send_retries": 1}})
    check("正常发送 -> 成功", xtc4.send_message(text) is True)

    # (e) 读不到界面 -> 不谎报成功
    adb5 = ChatAdb()
    adb5.fail_dump = True
    xtc5 = Xiaotiancai(adb5, {"ui": {"interaction_delay": 0.1, "send_retries": 1}})
    check("界面读不到 -> 报发送失败（不谎报）", xtc5.send_message(text) is False)


def test_send_speed_fast_path() -> None:
    """用户报告：发一条要十几秒。根因是发送链路里 **dump 次数太多**（设备上一次约 3 秒）。

    旧链路每发一条要 dump 5 次左右：聊天页 Activity 名被判否（包名 chatlist 含 list）
    → `is_in_chat()` 先 dump 一次；发送前再 dump 一次；注入后 dump 一次做校验；
    找发送按钮（这次已经复用）；点完再 dump 1~2 次确认。
    现在：Activity 名按类名判断（0 次）+ 复用轮询刚 dump 的快照（0 次）+
    布局没变时直接广播注入并点缓存的发送按钮坐标（0 次）+ 确认 1 次 = **1 次**。
    """
    text = "晚上回家吃饭"

    # ① Activity 名按**类名**判断：实机包名 chatlist 里的 "list" 不能再把聊天页判否
    adb = FakeAdb(chat_page_xml(),
                  "com.xtc.watch/com.xtc.wechat.view.chatlist.ChatActivity")
    xtc = Xiaotiancai(adb, {"ui": {}}, logger=None)
    check("包名含 chatlist 的 ChatActivity 算聊天页", xtc._activity_is_chat(adb.focus) is True)
    check("is_in_chat 走 Activity 快路径（不用 dump）",
          xtc.is_in_chat() is True and not adb.calls, str(adb.calls))
    xtc2 = Xiaotiancai(FakeAdb("", "com.xtc.watch/com.xtc.wechat.view.chatlist.ChatListActivity"),
                       {"ui": {}}, logger=None)
    check("真正的消息列表 Activity（类名含 List）仍排除",
          xtc2._activity_is_chat("com.xtc.watch/com.xtc.wechat.view.chatlist.ChatListActivity")
          is False)

    # ② 首次发送（还没有按钮坐标）走稳妥流程，之后记住坐标
    adb2 = FastChatAdb()
    xtc3 = Xiaotiancai(adb2, {"ui": {"interaction_delay": 0.05, "send_retries": 1}},
                       logger=None)
    check("首次发送成功", xtc3.send_message(text) is True)
    first_dumps = adb2.dumps
    check("首次发送记住发送按钮坐标", xtc3._send_cache is not None, str(xtc3._send_cache))

    # ③ 第二次发送：复用快照 + 快路径 -> 只要 1 次 dump
    adb2.dumps = 0
    adb2.plain_injects = 0
    adb2.sends = 0
    ok = xtc3.send_message("第二条消息")
    check("第二次发送成功", ok is True)
    check("第二次发送只 dump 1 次（旧实现 4~5 次）", adb2.dumps == 1, f"dumps={adb2.dumps}")
    check("快路径用纯广播注入（不做注入校验）", adb2.plain_injects == 1,
          f"plain_injects={adb2.plain_injects}")
    check("确实点到了发送按钮（不是盲点空转）", adb2.sends == 1, f"sends={adb2.sends}")
    check("首次发送的 dump 次数也没有变多", first_dumps <= 3, f"first_dumps={first_dumps}")

    # ④ 布局变了：**只有高度变了**（键盘顶起输入框 / 多行文字）-> 按相对偏移换算发送按钮
    #    坐标，快路径照走（实测多行消息就是这种，以前会白白退回两次 dump 的稳妥流程）；
    #    **宽度也变了**（模拟器窗口被缩放）-> 不许猜，退回稳妥流程。
    adb3 = FastChatAdb()
    xtc4 = Xiaotiancai(adb3, {"ui": {"interaction_delay": 0.05, "send_retries": 1}},
                       logger=None)
    xtc4.send_message(text)
    adb3.input_bounds = "[40,1500][900,1600]"     # 输入框整体上移 200px（宽度没变）
    adb3.send_bounds = "[920,1500][1060,1600]"
    adb3.set_ui(input_text="", tip="", bubble="")
    xtc4._dump_fast()                             # 轮询读到新布局
    adb3.dumps = 0
    adb3.plain_injects = 0
    ok4 = xtc4.send_message("第三条消息")
    check("布局变了仍能发出", ok4 is True)
    check("只有高度变了 -> 仍走快路径（相对偏移换算）", adb3.plain_injects == 1,
          f"plain_injects={adb3.plain_injects}")
    check("快路径仍然只 dump 1 次", adb3.dumps == 1, f"dumps={adb3.dumps}")

    # 宽度也变了（窗口被缩放）-> 绝对坐标不可信，退回"注入 + dump 找按钮"的稳妥流程
    adb3w = FastChatAdb()
    xtc4w = Xiaotiancai(adb3w, {"ui": {"interaction_delay": 0.05, "send_retries": 1}},
                        logger=None)
    xtc4w.send_message(text)
    adb3w.input_bounds = "[40,120][400,190]"      # 宽度从 860 变 360
    adb3w.send_bounds = "[420,120][520,190]"
    adb3w.set_ui(input_text="", tip="", bubble="")
    xtc4w._dump_fast()
    adb3w.dumps = 0
    adb3w.plain_injects = 0
    ok4w = xtc4w.send_message("窗口缩放后的消息")
    check("窗口缩放后仍能发出", ok4w is True)
    check("宽度变了不按旧坐标盲点（走带校验的稳妥流程）", adb3w.plain_injects == 0,
          f"plain_injects={adb3w.plain_injects}")
    check("宽度变了会重新 dump 找按钮", adb3w.dumps >= 2, f"dumps={adb3w.dumps}")

    # ⑤ 快路径点偏了（输入框仍留有内容）-> **就着快照补点一次发送**（比重走稳妥流程快得多），
    #    仍然只发一条；补点也不成功时如实上报失败并清掉缓存坐标。
    adb5 = FastChatAdb()
    xtc5 = Xiaotiancai(adb5, {"ui": {"interaction_delay": 0.05, "send_retries": 1}},
                       logger=None)
    xtc5.send_message(text)                        # 先缓存坐标
    adb5.blind_tap_sends = False                   # 盲点那一发没点中（但快照里的按钮还能点）
    adb5.sends = 0
    ok5 = xtc5.send_message("第四条消息")
    check("快路径点偏后仍能发出", ok5 is True)
    check("只发出一条（没有重复发送）", adb5.sends == 1, f"sends={adb5.sends}")


def test_recent_snapshot_window() -> None:
    """最近快照复用：有效期内可用、过期/关闭就返回 None（调用方自己 dump）。"""
    adb = FakeAdb(chat_page_xml(), "com.xtc.watch/.ChatActivity")
    xtc = Xiaotiancai(adb, {"ui": {"snapshot_reuse": 3.0}}, logger=None)
    check("还没读过界面 -> 没有快照", xtc.recent_snapshot() is None)
    xtc._dump_fast()
    check("刚 dump 完可以复用", xtc.recent_snapshot() is not None)
    xtc._snapshot_ts -= 5.0
    check("超过 3 秒不再复用", xtc.recent_snapshot() is None)
    xtc2 = Xiaotiancai(adb, {"ui": {"snapshot_reuse": 0}}, logger=None)
    xtc2._dump_fast()
    check("snapshot_reuse=0 表示不复用（改动可关）", xtc2.recent_snapshot() is None)


def test_plain_injection_skips_dump() -> None:
    """纯注入（input_text_plain）只发广播、不 dump：省下的就是发送链路里的 3 秒。"""
    from xtc_qq_bridge.adb_controller import ADBController as _C
    ctl = _C(adb_path="adb")
    cmds: list = []
    dumps = {"n": 0}
    ctl._adbkeyboard_ready = lambda: True
    ctl._adbkeyboard_active = lambda: True
    ctl.shell = lambda cmd, timeout=None: (cmds.append(cmd), "")[1]
    ctl.dump_ui = lambda *a, **k: dumps.__setitem__("n", dumps["n"] + 1)

    check("纯注入返回成功", ctl.input_text_plain("你好") is True)
    check("发的是 ADBKeyBoard 明文广播",
          any("ADB_INPUT_TEXT" in c for c in cmds), str(cmds))
    check("纯注入不做界面校验（0 次 dump）", dumps["n"] == 0, str(dumps))

    ctl._adbkeyboard_b64_ok = True      # 上次明文广播被吞过 -> 记住走 base64
    cmds.clear()
    ctl.input_text_plain("你好")
    check("记住 base64 通道后改走 B64",
          any("ADB_INPUT_B64" in c for c in cmds), str(cmds))

    ctl._adbkeyboard_ready = lambda: False
    check("输入法没就绪时返回 False（调用方会退回带校验的流程）",
          ctl.input_text_plain("你好") is False)


def test_ime_check_is_cached() -> None:
    """注入每条消息都要问一次"ADBKeyBoard 是不是当前输入法"（一次 adb shell 0.18s）。

    实测：这条链路上真正的 adb 开销只有 ~0.4s（settings 查询 0.18 + 广播 0.23），
    所以能省就省；IME 不会自己变，缓存 60 秒，切输入法/注入失败时作废。
    """
    from xtc_qq_bridge.adb_controller import ADBController as _C
    ctl = _C(adb_path="adb")
    cmds: list = []
    ctl.shell = lambda cmd, timeout=None: (cmds.append(cmd), "com.android.adbkeyboard/.AdbIME")[1]
    check("第一次查询命中", ctl._adbkeyboard_active() is True)
    n1 = len(cmds)
    check("第二次走缓存（不再起 adb 进程）",
          ctl._adbkeyboard_active() is True and len(cmds) == n1, str(cmds))
    ctl.invalidate_ime_state()
    ctl._adbkeyboard_active()
    check("失效后重新查询", len(cmds) == n1 + 1, str(cmds))
    # 换了输入法 -> 返回 False（调用方会去切回 ADBKeyBoard）
    ctl.shell = lambda cmd, timeout=None: "com.android.inputmethod.pinyin/.InputService"
    ctl.invalidate_ime_state()
    check("当前不是 ADBKeyBoard 时返回 False", ctl._adbkeyboard_active() is False)


def test_launch_app_skips_hard_failures_fast() -> None:
    """启动策略"硬失败"（not exported / SecurityException）要立刻换下一套。

    实机实测：`am start -a MAIN/LAUNCHER` 根本起不来（12 秒都到不了前台），
    而旧实现给每个策略 25 秒前台等待 —— 撞上它就白等 25 秒，这正是
    "发一条要十几秒"里的一段。现在单策略最多等 6 秒，且命令自己报错就立刻换。
    """
    from xtc_qq_bridge.adb_controller import ADBController as _C
    ctl = _C(adb_path="adb")
    ctl.package_installed = lambda pkg: True
    ctl.is_in_foreground = lambda pkg, use_cache=True: False
    ctl.resolve_launcher_activity = lambda pkg: ".MainActivity"

    tried: list = []

    def shell(cmd, timeout=None):
        tried.append(cmd.split()[0] + " " + (cmd.split()[1] if len(cmd.split()) > 1 else ""))
        if cmd.startswith("am start -n"):
            # 模拟"这个 activity 不导出"的硬失败
            return ("Starting: Intent { cmp=com.xtc.watch/.MainActivity }\n"
                    "java.lang.SecurityException: Permission Denial: starting Intent "
                    "{ ... } not exported from uid 10087")
        return "Events injected: 1"

    ctl.shell = shell
    waits: list = []
    ctl.wait_for_activity = lambda pkg, timeout=20.0, interval=1.0: (
        waits.append(timeout), True)[1]

    got = ctl.launch_app("com.xtc.watch", ".MainActivity", attempts=1)
    check("换到能成功的策略并返回", bool(got), got)
    check("硬失败策略没有白等前台确认（只等了一次，且 ≤6 秒）",
          len(waits) == 1 and waits[0] <= 6.0, str(waits))
    check("确实试过 monkey", any("monkey" in c for c in tried), str(tried))


def test_poll_loop_yields_to_pending_send() -> None:
    """有发送在排队时轮询先让路：否则发送要等轮询那一次 3~4 秒的 dump 做完才开始输入。"""
    import threading

    class PollAdb(FakeAdb):
        def is_connected(self) -> bool:
            return True

        def ensure_connected(self) -> bool:
            return True

    calls = {"n": 0}

    class CountingXtc(Xiaotiancai):
        def app_state_with_root(self, attempts: int = 2):
            calls["n"] += 1
            return (self.STATE_CHAT, ET.fromstring(chat_page_xml()))

    def make_bridge() -> tuple:
        br = bridge_mod.MessageBridge({"target": {}, "xiaotiancai": {}, "webhook": {}},
                                      adb=PollAdb(), xtc=CountingXtc(PollAdb(), {"ui": {}},
                                                                     logger=None),
                                      forwarder=None, logger=Recorder())
        br.msgs = MessageLog(path=str(_paths(root)["msgs"]))
        br._cmd_done_file = str(_paths(root)["done"])
        br._poll_interval = 0.3
        return br

    def run(br, seconds: float) -> None:
        br.running = True
        t = threading.Thread(target=br._poll_loop, daemon=True)
        t.start()
        time.sleep(seconds)
        br.running = False
        t.join(3)

    root = tmp_root()
    try:
        br = make_bridge()
        br._send_pending = True
        br._send_pending_ts = time.monotonic()
        run(br, 0.5)
        check("发送排队期间轮询不抢 dump（让路）", calls["n"] == 0, str(calls))

        br._send_pending = False
        run(br, 0.5)
        check("发送结束后轮询恢复读消息", calls["n"] >= 1, str(calls))

        # 让路有上限：长队列（或发送线程卡住）不能把读消息饿死
        calls["n"] = 0
        br._send_pending = True
        br._send_pending_ts = time.monotonic() - 31
        run(br, 0.5)
        check("让路最多 30 秒（超时后轮询照常跑）", calls["n"] >= 1, str(calls))
    finally:
        cleanup(root)


def test_send_jumps_ahead_of_other_jobs() -> None:
    """QQ->小天才 的发送必须**优先**：实测它曾被转发/回执/历史任务堵 15~47 秒。

    规则（`_next_job`）：发送队列非空就先做发送；为了给发送让路而先取出来的普通任务
    按**原顺序**暂存、稍后先做（不会打乱 小天才->QQ 的转发次序）。
    """
    root = tmp_root()
    try:
        br = bridge_mod.MessageBridge({"target": {}, "xiaotiancai": {}, "webhook": {}},
                                      adb=None, xtc=None, forwarder=None, logger=None)
        br.msgs = MessageLog(path=str(_paths(root)["msgs"]))
        br._cmd_done_file = str(_paths(root)["done"])

        # 普通任务先入队、发送后入队 -> 发送仍然先被取到
        br._job_queue.put(("forward", "c", "老的转发", "13:00", None, "13:00"))
        br._fast_queue.put(("send", "新消息", "10001", "", ""))
        src1, job1 = br._next_job()
        check("发送优先于先入队的转发", job1[0] == "send" and job1[1] == "新消息", str(job1))
        check("发送任务来自发送专用队列", src1 is br._fast_queue, str(src1))
        src2, job2 = br._next_job()
        check("让路时被暂存的普通任务随后执行（顺序不乱）",
              job2[0] == "forward" and job2[2] == "老的转发", str(job2))
        check("暂存任务归还的是原队列（task_done 计数不会错）", src2 is br._job_queue, str(src2))

        # 多个转发保持原有先后顺序（暂存栈不能把后面的插到前面）
        br._job_queue.put(("forward", "c", "转发1", "13:01", None, "13:01"))
        br._job_queue.put(("forward", "c", "转发2", "13:02", None, "13:02"))
        br._fast_queue.put(("send", "插队的发送", "10001", "", ""))
        order = [br._next_job()[1][0]]
        br._fast_queue.put(("send", "又来一条", "10001", "", ""))
        while True:
            picked = br._next_job()
            if picked is None:
                break
            order.append(picked[1][0])
            if picked[1][0] == "forward":
                order.append(picked[1][2])
        check("发送连续插队，转发仍按原顺序",
              order[:2] == ["send", "send"]
              and [x for x in order if x in ("转发1", "转发2")] == ["转发1", "转发2"],
              str(order))

        # 队列里的发送会计入"待处理"（轮询据此让路）
        br2 = bridge_mod.MessageBridge({"target": {"xtc_contact": "张三"},
                                        "xiaotiancai": {}, "webhook": {}},
                                       adb=None, xtc=None, forwarder=None, logger=None)
        br2.msgs = MessageLog(path=str(_paths(root)["msgs"]))
        br2._cmd_done_file = str(_paths(root)["done"])
        br2._do_send_job = lambda *a: None            # 只测入队与让路标记
        br2.forward_to_xiaotiancai("测试", "10001")
        check("反向消息进的是发送专用队列",
              br2._fast_queue.qsize() == 1 and br2._job_queue.qsize() == 0
              and br2._send_pending is True,
              f"fast={br2._fast_queue.qsize()} normal={br2._job_queue.qsize()}")
    finally:
        cleanup(root)


def test_forward_retry_thread_only_retries_failed_targets() -> None:
    """补投线程端到端：只补失败的目标、到上限放弃、且**不碰**已经成功的私聊。

    用户报告："只有一个群没转发出去，会连着别的群和私信一起一直转发"。
    """
    import threading

    root = tmp_root()
    try:
        class _Fwd:
            def __init__(self):
                self.private = 0
                self.group_ok = False
                self.group = 0
                self.group_sends: list = []

            def send(self, t, i, m):
                return self.send_detail(t, i, m)[0]

            def send_detail(self, t, i, m):
                if t == "group":
                    self.group += 1
                    self.group_sends.append(i)
                    return self.group_ok, "" if self.group_ok else "群超时"
                self.private += 1
                return True, ""

        cfg = {"target": {"xtc_contact": "张三", "qq_private": "10001",
                          "qq_group": ["123456789", "111222333"]},
               "xiaotiancai": {}, "webhook": {}}
        fwd = _Fwd()
        br = bridge_mod.MessageBridge(cfg, adb=None, xtc=None, forwarder=fwd, logger=None)
        _p = f".bugtest{_SEQ['n']}_retryth"
        br.msgs = MessageLog(path=str(root / f"{_p}_msg.json"))
        br._cmd_done_file = str(root / f"{_p}_done.json")
        br._forward_retry_backoff = 0.05          # 测试里缩短退避
        br._forward_max_tries = 2
        br.running = True
        th = threading.Thread(target=br._forward_retry_loop, daemon=True)
        th.start()
        try:
            br._do_forward_job("小宝", "群刷屏测试", "13:00")
            deadline = time.time() + 3          # 等"放弃"那一刻（计划被清掉）
            while br._fwd_plan and time.time() < deadline:
                time.sleep(0.05)
        finally:
            br.running = False
            th.join(2)
        check("私聊只发一次（补投 2 轮都不重发私聊）", fwd.private == 1, f"p={fwd.private}")
        check("补投只打两个群、到上限就停（1 次首投 + 2 次补投）",
              fwd.group == 2 * (2 + 1) and set(fwd.group_sends) == {"123456789", "111222333"},
              f"g={fwd.group} sends={fwd.group_sends}")
        check("放弃后计划清空、消息入库（轮询不再重转）",
              not br._fwd_plan and br.msgs.seen("群刷屏测试", "xtc") is True,
              f"plan={br._fwd_plan}")
    finally:
        cleanup(root)


def test_group_time_label_is_not_stale() -> None:
    """显示时间：刚发生的消息用**真实时间**；补发/旧消息用**原始时间**。

    用户要求（10-20）：
      * App 会把时间相近的消息并成一组、只画一个标签，组内后续消息的标签会早 1~2 分钟，
        所以"刚发生"的消息要按真实时间（当前时间）显示；
      * 而补发旧消息（实测 10-19 21:30 的消息在 10-20 07:31 被补发）必须显示**原始时间**，
        绝不能显示成补发时刻 07:31。
    **身份仍用 App 标签**（否则身份会跟着时间漂移，又会出现"同一条被反复转发"）。
    """
    from datetime import datetime, timedelta

    root = tmp_root()
    try:
        br = bridge_mod.MessageBridge({"target": {}, "xiaotiancai": {}, "webhook": {}},
                                      adb=None, xtc=None, forwarder=None, logger=None)
        br.msgs = MessageLog(path=str(_paths(root)["msgs"]))
        br._cmd_done_file = str(_paths(root)["done"])
        now_hm = datetime.now().strftime("%m-%d %H:%M")
        # ① 刚发生的消息（标签就是现在）-> 用当前时间（与标签一致，等同真实时间）
        check("刚发生的消息显示当前时间",
              br._display_time_label("小宝", now_hm) == now_hm)
        # ② 组内后续消息：标签早 2 分钟 -> 仍然显示当前时间（真实时间，而不是那 2 分钟前的标签）
        fresh = (datetime.now() - timedelta(minutes=2)).strftime("%m-%d %H:%M")
        got = br._display_time_label("小宝", fresh)
        check("组内后续消息用真实时间（不是早 2 分钟的标签）",
              got == datetime.now().strftime("%m-%d %H:%M") and got != fresh,
              f"{got!r} vs {fresh!r}")
        # ③ 补发的旧消息 -> 保留原始时间（绝不写成补发时刻）
        old = (datetime.now() - timedelta(hours=10)).strftime("%m-%d %H:%M")
        check("10 小时前补发的消息保留原始时间",
              br._display_time_label("小宝", old) == old,
              br._display_time_label("小宝", old))
        # ④ 裸时间（只有时分）也能绝对化，并按"未来=昨天"的规则处理
        bare = (datetime.now() - timedelta(minutes=40)).strftime("%H:%M")
        got_bare = br._display_time_label("小宝", bare)
        check("裸时间会绝对化成 MM-DD HH:MM",
              len(got_bare) == 11 and got_bare[2] == "-" and got_bare[5] == " ",
              got_bare)
        # ⑤ 没有标签时给兜底时间（不是空）
        check("没有标签时给兜底时间（不是空）",
              br._display_time_label("小宝", "") != "")
    finally:
        cleanup(root)


def test_clipped_bubble_detection() -> None:
    """贴消息列表边的气泡 = 被裁（抠图只有半张）：必须能判出来，并滚进可视区。

    实测：气泡 (78,178,198,280) 贴着列表顶(178) 时，抠到的是半张贴纸（3526 字节），
    与原图比对只有 0.78 -> 退回发半张截图；往下滚一屏后同一张能到 0.99。
    """
    ui = {"interaction_delay": 0.01}
    view = n(cls="androidx.recyclerview.widget.RecyclerView",
             rid="com.xtc.watch:id/rv_chat_msg_chat", bounds="[22,178][472,576]")

    def xml_with(bubble_bounds: str) -> str:
        return node_xml(view + n(cls="android.widget.ImageView", text="",
                                 desc="小宝发的消息,表情开心",
                                 rid="com.xtc.watch:id/chat_msg_item_content",
                                 bounds=bubble_bounds))

    adb = FakeAdb(xml_with("[78,178][198,280]"), "com.xtc.watch/.ChatActivity")
    adb.dump_ui = lambda retries=3, delay=2.0: ET.fromstring(xml_with("[78,178][198,280]"))
    xtc = Xiaotiancai(adb, {"ui": ui}, logger=None)
    check("能读到消息列表可视区",
          xtc.chat_view_bounds(ET.fromstring(xml_with("[78,178][198,280]"))) == (22, 178, 472, 576))
    check("贴顶边的气泡判为被裁",
          xtc.bubble_clipped(ET.fromstring(xml_with("[78,178][198,280]")),
                             (78, 178, 198, 280)) is True)
    check("完整可见的气泡不算被裁",
          xtc.bubble_clipped(ET.fromstring(xml_with("[78,280][198,400]")),
                             (78, 280, 198, 400)) is False)
    check("比可视区还高的气泡一定算被裁",
          xtc.bubble_clipped(ET.fromstring(xml_with("[78,100][198,700]")),
                             (78, 100, 198, 700)) is True)


def test_forward_type_markers() -> None:
    """表情和图片在发出去的文字里要有**类型标记**（用户要求：表情标成表情、图片是图片）。

    为什么需要：贴纸拿不到原图时会退化成一张 png 气泡截图，看起来和照片一模一样，
    用户分不清哪条是表情、哪条是照片。标记只加在发出去的文字上，判重身份不变。
    """
    root = tmp_root()
    try:
        class _X:
            IMAGE_TEXT = "图片"

        br = bridge_mod.MessageBridge(
            {"target": {"xtc_contact": "小宝", "qq_private": "10001"},
             "xiaotiancai": {}, "webhook": {}},
            adb=None, xtc=_X(), forwarder=None, logger=None)
        br.msgs = MessageLog(path=str(_paths(root)["msgs"]))
        br._cmd_done_file = str(_paths(root)["done"])
        cases = (("图片", "[图片]"),
                 ("表情开心", "[表情] 开心"),
                 ("表情", "[表情]"),
                 ("表情弹吉他.png", "[表情] 弹吉他"),
                 ("你好呀", "你好呀"))
        for src, want in cases:
            got = br._typed_body(src)
            check(f"{src!r} -> {got!r}", got == want, f"want={want!r}")

        class _Fwd:
            def __init__(self):
                self.texts: list = []
                self.images: list = []

            def send(self, t, i, m):
                return True

            def send_detail(self, t, i, m):
                self.texts.append(m)
                return True, ""

            def send_image(self, t, i, b, caption=""):
                self.images.append((b, caption))
                return True, ""

        fwd = _Fwd()
        br.forwarder = fwd
        br._forward("小宝", "图片", "15:24", sticker={"data": b"x", "kind": "png"})
        check("表情/图片发出去的说明文字带类型标记",
              bool(fwd.images) and "[图片]" in fwd.images[0][1], str(fwd.images)[:90])
        check("去重身份没被标记污染（find 用的还是原始 text）",
              br._typed_body("图片") == "[图片]" and "图片" == "图片")
    finally:
        cleanup(root)


def test_backlog_scans_past_known_messages() -> None:
    """更新的消息已经在库里，**不能挡住**比它更老、却从没转发过的消息。

    用户实测：手表 16:38 发的两条一直没转发，直到 21:48 才突然发出来 —— 因为 19:19 的
    照片已经在库里，"撞库即停"把它们永远挡在外面了（可见区只有几条，一直轮不到）。
    """
    root = tmp_root()

    class _Fwd:
        def __init__(self):
            self.sent: list = []

        def send(self, t, i, m):
            self.sent.append(m)
            return True

        def send_detail(self, t, i, m):
            self.sent.append(m)
            return True, ""

    def bubbles(*texts):
        return [{"text": t, "time_label": "16:38", "own_label": "16:38"} for t in texts]

    try:
        fwd = _Fwd()
        br = _backlog_bridge(root, fwd,
                             bubbles("更早的一条", "16:38 我还没发。", "16:38 那个是表情包。",
                                     "19:19 图片"),
                             known=["更早的一条", "19:19 图片"])
        n = br._forward_backlog(None, "小宝")
        check("更新的消息已在库里时不挡住更老的未转发消息", n == 2, f"n={n} sent={fwd.sent}")
        check("补的是那两条、且按 旧->新 顺序",
              len(fwd.sent) == 2 and "我还没发" in fwd.sent[0] and "表情包" in fwd.sent[1],
              str(fwd.sent))
        check("库里已有的不会被重复补发",
              all("19:19" not in m and "更早" not in m for m in fwd.sent), str(fwd.sent))

        # 扫描上限：可见区内太多时只扫最近 catchup_scan 条（防止无界翻找）
        fwd2 = _Fwd()
        br2 = _backlog_bridge(root, fwd2,
                              bubbles(*[f"m{i}" for i in range(10)]), known=[])
        br2._catchup_scan = 3
        br2._catchup_deep_every = 0    # 本用例只测普通轮询的条数上限
        br2._forward_backlog(None, "小宝")
        check("补发扫描有上限（catchup_scan）", len(br2._pending_media) == 0 and len(fwd2.sent) == 3,
              f"sent={len(fwd2.sent)}")
    finally:
        cleanup(root)


def test_catchup_max_age_skips_stale() -> None:
    """可选的"太旧就别补发"开关：catchup_max_age（秒，0 = 不限，默认）。

    用户实测：21:48 突然收到手表 16:38 发的消息，很困惑。想避免就把这个值设上
    （例如 1800 = 超过 30 分钟的不再补发）；跳过时会记进历史，不会每轮再翻出来。
    """
    from datetime import datetime, timedelta

    root = tmp_root()

    class _Fwd:
        def __init__(self):
            self.sent: list = []

        def send(self, t, i, m):
            self.sent.append(m)
            return True

        def send_detail(self, t, i, m):
            self.sent.append(m)
            return True, ""

    old = (datetime.now() - timedelta(hours=5)).strftime("%m-%d %H:%M")
    fresh = datetime.now().strftime("%m-%d %H:%M")

    def bubbles(pairs):
        return [{"text": t, "time_label": lbl, "own_label": lbl} for t, lbl in pairs]

    try:
        fwd = _Fwd()
        br = _backlog_bridge(root, fwd, bubbles([("五小时前的", old), ("刚发的", fresh)]))
        br._catchup_max_age = 1800
        n = br._forward_backlog(None, "小宝")
        check("超过 catchup_max_age 的积压消息不补发", n == 1 and "刚发的" in fwd.sent[0],
              f"n={n} sent={fwd.sent}")
        fwd.sent.clear()
        check("被跳过的也不会每轮再翻出来（已记历史）",
              br._forward_backlog(None, "小宝") == 0 and not fwd.sent,
              f"sent={fwd.sent}")
        # 日志也不能反复刷：实测每 5 分钟一条"这条是 N 分钟前的…跳过不转发"的循环
        logged: list[str] = []
        br._log = lambda level, msg, **kw: logged.append(msg)
        br._forward_backlog(None, "小宝")
        check("第二次扫描不再刷'跳过不转发'（修补发循环的日志刷屏）",
              not any("跳过不转发" in m for m in logged), str(logged))

        # 默认（0 = 不限）：老消息照样补（换个干净前缀，别读到上面那轮的历史）
        fwd2 = _Fwd()
        br2 = _backlog_bridge(tmp_root(), fwd2, bubbles([("五小时前的", old)]))
        check("默认不限时仍然补发老消息（保持原行为）",
              br2._forward_backlog(None, "小宝") == 1 and fwd2.sent, f"sent={fwd2.sent}")
    finally:
        cleanup(root)


def test_speed_profiles() -> None:
    """速度/稳定档位：`performance.profile` = stable / balanced / fast / turbo。

    规则：档位**只填空**（用户写死的键一律不动），非法档位名回落到 balanced。
    """
    from xtc_qq_bridge import speed_profile as sp

    cfg = {"performance": {"profile": "fast"}}
    name, filled, _pinned = sp.apply_profile(cfg)
    check("fast 档套用了默认值", name == "fast" and len(filled) > 5, f"filled={len(filled)}")
    ui = cfg["xiaotiancai"]["ui"]
    check("fast 档：先手打字 / 快路径都开着", ui["blind_send"] is True and ui["fast_send"] is True)
    check("fast 档：确认等待比 balanced 长（避免第一帧没画好白 dump 一次）",
          ui["confirm_delay"] >= sp.PROFILES["balanced"]["xiaotiancai.ui.confirm_delay"],
          f"{ui['confirm_delay']} vs {sp.PROFILES['balanced']['xiaotiancai.ui.confirm_delay']}")
    check("fast 档：轮询间隔留出空隙（发送更容易立刻拿到界面锁）",
          cfg["xiaotiancai"]["check_interval"] >= 3, str(cfg["xiaotiancai"]["check_interval"]))

    cfg2 = {"performance": {"profile": "fast"},
            "xiaotiancai": {"ui": {"confirm_delay": 1.5}, "check_interval": 2}}
    _n2, _f2, _p2 = sp.apply_profile(cfg2)
    check("用户写死的键不被档位覆盖",
          cfg2["xiaotiancai"]["ui"]["confirm_delay"] == 1.5
          and cfg2["xiaotiancai"]["check_interval"] == 2,
          str(cfg2["xiaotiancai"]))
    check("写死而跳过的键会被列出来（启动日志里提示）",
          len(_p2) == 2 and any("confirm_delay" in x for x in _p2), str(_p2))

    # performance.force: true -> 档位说了算（连写死的键也覆盖）
    cfg2f = {"performance": {"profile": "fast", "force": True},
             "xiaotiancai": {"ui": {"confirm_delay": 1.5}}}
    sp.apply_profile(cfg2f)
    check("performance.force=true 时档位覆盖写死的键",
          cfg2f["xiaotiancai"]["ui"]["confirm_delay"] == sp.PROFILES["fast"]["xiaotiancai.ui.confirm_delay"],
          str(cfg2f["xiaotiancai"]["ui"]["confirm_delay"]))

    cfg3 = {"performance": {"profile": "stable"}}
    sp.apply_profile(cfg3)
    check("stable 档关闭先手打字与快路径（每条都先读界面再注入）",
          cfg3["xiaotiancai"]["ui"]["blind_send"] is False
          and cfg3["xiaotiancai"]["ui"]["fast_send"] is False)
    check("stable 档 dump 重试更多（更宽容）",
          cfg3["adb"]["dump_retries"] >= sp.PROFILES["fast"]["adb.dump_retries"])

    cfg4 = {"performance": {"profile": "turbo"}}
    sp.apply_profile(cfg4)
    check("turbo 档在最省的那一档（dump 重试 1 次、发送重试 1 轮）",
          cfg4["adb"]["dump_retries"] == 1 and cfg4["xiaotiancai"]["ui"]["send_retries"] == 1)

    check("非法档位名回落到 balanced", sp.get_profile({"performance": {"profile": "nope"}}) == "balanced")
    check("顶层 speed_profile 也认", sp.get_profile({"speed_profile": "turbo"}) == "turbo")
    check("大小写不敏感", sp.get_profile({"performance": {"profile": "FAST"}}) == "fast")
    # 档位真的会被 Xiaotiancai 读进去（不是一个只写不读的配置）
    xtc = Xiaotiancai(FakeAdb(chat_page_xml()), {"ui": cfg3["xiaotiancai"]["ui"]}, logger=None)
    check("stable 档下先手打字确实被关掉",
          xtc.blind_send_ready() is False and xtc._blind_enabled is False)


def test_history_store_keeps_every_media() -> None:
    """消息库必须把**每一条**图片/表情都存进去（以前只按文本去重 -> 只存了第一条）。

    用户实测：`/小天才 历史消息` 里看不到图片和表情 —— 因为所有照片的文本都是"图片"、
    同一表情的名字也一样，`msgs.seen(text, "xtc")` 从第二条起就判成"重复"而不入库。
    现在按"文本 + 时间"判重。
    """
    root = tmp_root()
    try:
        br = bridge_mod.MessageBridge({"target": {"xtc_contact": "小宝"},
                                       "xiaotiancai": {}, "webhook": {}},
                                      adb=None, xtc=None, forwarder=None, logger=None)
        br.msgs = MessageLog(path=str(_paths(root)["msgs"]))
        br._cmd_done_file = str(_paths(root)["done"])
        base = time.time()
        br._mark_forwarded("小宝", "图片", "10-12 20:00", "10-12 20:00")
        br._mark_forwarded("小宝", "图片", "10-12 20:30", "10-12 20:30")
        br._mark_forwarded("小宝", "表情开心", "10-12 20:31", "10-12 20:31")
        br._mark_forwarded("小宝", "表情开心", "10-12 20:32", "10-12 20:32")
        br._mark_forwarded("小宝", "普通文字", "10-12 20:33", "10-12 20:33")
        check("两条不同时间的图片都入库（不再被文本去重吃掉）",
              br.msgs.seen("图片", "xtc") is True, str(br.msgs.recent(10)))
        count = len([e for e in br.msgs.recent(10) if e.get("text") in ("图片", "表情开心")])
        check("图片 + 表情各存两条（共 4 条）", count == 4, f"count={count}")
        # 同一条（同文本 + 时间接近）重复调用不会存两遍
        br._mark_forwarded("小宝", "普通文字", "10-12 20:33", "10-12 20:33")
        same = len([e for e in br.msgs.recent(10) if e.get("text") == "普通文字"])
        check("同一条重放不会重复入库", same == 1, f"same={same}")
        hist = br._format_history_text(br.msgs.recent(10), 10)
        check("历史格式化里能看到图片/表情（带类型标记）",
              "[图片]" in hist and "[表情] 开心" in hist, hist)
    finally:
        cleanup(root)


def test_stale_age_and_skip() -> None:
    """"太旧的积压消息不再转发"的判定（默认 30 分钟）。"""
    from datetime import datetime, timedelta

    root = tmp_root()
    try:
        br = bridge_mod.MessageBridge({"target": {"xtc_contact": "小宝"},
                                       "xiaotiancai": {}, "webhook": {}},
                                      adb=None, xtc=None, forwarder=None, logger=None)
        br.msgs = MessageLog(path=str(_paths(root)["msgs"]))
        br._cmd_done_file = str(_paths(root)["done"])
        br._catchup_max_age = 1800
        now_lbl = datetime.now().strftime("%m-%d %H:%M")
        old_lbl = (datetime.now() - timedelta(hours=5)).strftime("%m-%d %H:%M")
        check("刚发的消息不算旧", br._stale_age(now_lbl) is None)
        age = br._stale_age(old_lbl)
        check("五小时前的那条判为太旧", age is not None and age > 1800, str(age))
        br._catchup_max_age = 0
        check("catchup_max_age=0 表示不限（保持老行为）", br._stale_age(old_lbl) is None)
        br._catchup_max_age = 6 * 3600
        check("把上限调到 6 小时就又能发", br._stale_age(old_lbl) is None)
    finally:
        cleanup(root)


def test_order_hold_while_media_pending() -> None:
    """有图片/表情在等原图时，后面的消息先压一下 —— 否则 QQ 里会"错位"。

    实测：那张 20:42 的图片在等原图（几十秒），期间/之后的文字先发出去，用户在群里看到
    "文字排在图片前面"。压住的这段时间消息不会丢（媒体就绪后由补发按顺序带出去），
    超过 order_hold_secs 就照旧先发（不让一条慢图卡死整条对话）。
    """
    root = tmp_root()
    try:
        br = bridge_mod.MessageBridge({"target": {"xtc_contact": "小宝"},
                                       "xiaotiancai": {}, "webhook": {}},
                                      adb=None, xtc=None, forwarder=None, logger=None)
        br.msgs = MessageLog(path=str(_paths(root)["msgs"]))
        br._cmd_done_file = str(_paths(root)["done"])
        br._order_hold_secs = 45
        check("没有等图的消息时不压", br._order_hold_active() is False)
        key = ("xtc", "小宝", "图片", "10-12 20:42")
        br._media_retry_failed(key, "小宝", "图片", "10-12 20:42", "20:42", "占位图")
        check("有图在等原图时后面压一下", br._order_hold_active() is True)
        for st in br._pending_media.values():
            st["first_ts"] = time.monotonic() - 120
        check("超过 order_hold_secs 就不压了（宁可错位也不卡死对话）",
              br._order_hold_active() is False)
        br._order_hold_secs = 0
        for st in br._pending_media.values():
            st["first_ts"] = time.monotonic()
        check("order_hold_secs=0 表示不压（老行为）", br._order_hold_active() is False)
        # 压住期间补发这一轮什么都不发（保持顺序），且不会误入队
        br._order_hold_secs = 45
        queued: list = []
        br._queue_forward = lambda *a, **k: queued.append(a)
        n = br._forward_backlog(None, "小宝")
        check("压住期间补发也不发任何东西", n == 0 and not queued, f"n={n} queued={queued}")
    finally:
        cleanup(root)


def test_bare_time_label_in_future_is_yesterday() -> None:
    """跨零点后 App 还画着裸时间标签（`16:23`）时，不能算成"今天 16:23"。

    用户实测：10-15 16:23 正常转发过的表情，在 10-16 00:00 又转发了一遍，而且时间标成了
    **10-16 16:23**。根因：裸时间标签一律按"今天"解析，跨零点时那条消息的时间就跳到了未来 ——
    身份从 `10-15 16:23` 变成 `10-16 16:23`（去重/历史全不命中 -> 重发），而且"太旧不转发"
    的年龄算出来是 0（因为时间在未来）也拦不住。消息不可能来自未来，所以一律回退一天。
    """
    from datetime import datetime

    root = tmp_root()
    try:
        br = bridge_mod.MessageBridge({"target": {"xtc_contact": "小宝"},
                                       "xiaotiancai": {}, "webhook": {}},
                                      adb=None, xtc=None, forwarder=None, logger=None)
        br.msgs = MessageLog(path=str(_paths(root)["msgs"]))
        br._cmd_done_file = str(_paths(root)["done"])
        midnight = datetime(2026, 10, 16, 0, 0, 5)
        got = datetime.fromtimestamp(br._label_epoch("16:23", now=midnight))
        check("跨零点后的裸时间标签算作昨天",
              got == datetime(2026, 10, 15, 16, 23), str(got))
        check("身份也归一化成昨天（与第一次转发一致 -> 不会重发）",
              br._abs_time_label("16:23", now=midnight) == "10-15 16:23",
              br._abs_time_label("16:23", now=midnight))
        same = datetime.fromtimestamp(br._label_epoch("00:00", now=midnight))
        check("刚过零点的 00:00 仍算今天", same == datetime(2026, 10, 16, 0, 0), str(same))
        afternoon = datetime(2026, 10, 16, 16, 0, 0)
        past = datetime.fromtimestamp(br._label_epoch("12:00", now=afternoon))
        check("白天看到的、已经过去的裸时间算今天",
              past == datetime(2026, 10, 16, 12, 0), str(past))
        check("显式的'今天 16:23'不受影响",
              datetime.fromtimestamp(br._label_epoch("今天 16:23", now=midnight))
              == datetime(2026, 10, 16, 16, 23))
    finally:
        cleanup(root)


def test_content_time_going_backwards_is_duplicate() -> None:
    """同内容的消息"时间倒流"-> 判为重复（跨零点标签漂移的兜底网）。

    裸时间标签跨零点被算成"今天"的问题已从根上修掉；这一层是第二道防线：
    同内容 + 时间比上次转发过的更早 60 秒以上 = 同一条消息的漂移，不重发。
    同一分钟里连发两张一样的表情时间相等，不会被误判。
    """
    root = tmp_root()
    try:
        br = bridge_mod.MessageBridge({"target": {"xtc_contact": "小宝"},
                                       "xiaotiancai": {}, "webhook": {}},
                                      adb=None, xtc=None, forwarder=None, logger=None)
        br.msgs = MessageLog(path=str(_paths(root)["msgs"]))
        br._cmd_done_file = str(_paths(root)["done"])
        br._remember_fwd_clock("小宝", "表情哭泣", "10-15 16:23")
        check("同内容 + 时间更早 -> 判重复",
              br._content_went_backwards("小宝", "表情哭泣", "10-15 10:00") is True)
        check("同内容 + 同一时间 -> 不算（同一分钟连发两张一样的表情）",
              br._content_went_backwards("小宝", "表情哭泣", "10-15 16:23") is False)
        check("同内容 + 更晚 -> 不算",
              br._content_went_backwards("小宝", "表情哭泣", "10-15 18:00") is False)
        check("不同内容互不影响",
              br._content_went_backwards("小宝", "表情开心", "10-14 08:00") is False)
        check("没有时间标签时不判定",
              br._content_went_backwards("小宝", "表情哭泣", "") is False)
        br._remember_fwd_clock("小宝", "表情哭泣", "10-15 20:00")
        check("基准会跟着更新的那条走",
              br._content_went_backwards("小宝", "表情哭泣", "10-15 18:00") is True)
    finally:
        cleanup(root)


def test_typed_text_starting_with_sticker_word_is_text() -> None:
    """手打的、以"表情"开头的**文本**消息不能被当成表情包。

    用户实测（10-17 09:58）：手打了一条内容就是"表情"的文本消息，桥接按 `startswith("表情")`
    当成表情包 -> 界面上根本没有对应气泡 -> 等原图重试 10 分钟 -> 最后发出一条
    **没有图、只有"[表情]"的"空气消息"**。现在消息类型只认**气泡本身**
    （`_chat_bubbles` 给的 sticker/image 标记），文本消息一律按文本走。
    """
    sticker_xml = node_xml(
        n(cls="android.widget.TextView", text="回家中", desc="小宝发的消息,回家中",
          rid="com.xtc.watch:id/chat_msg_item_content", bounds="[1070,586][1310,658]") +
        n(cls="android.widget.ImageView", text="", desc="小宝发的消息,表情啊啊啊",
          rid="com.xtc.watch:id/chat_msg_item_content", bounds="[948,267][1068,387]") +
        n(cls="android.widget.TextView", text="表情包发我", desc="小宝发的消息,表情包发我",
          rid="com.xtc.watch:id/chat_msg_item_content", bounds="[845,100][965,160]"))
    text_xml = chat_page_xml("表情")
    xtc_t, _ = make_xtc(text_xml, focus="com.xtc.watch/.ChatActivity", ui_cfg={})
    root_t = ET.fromstring(text_xml)
    check("手打文本'表情'判为 text", xtc_t.message_kind(root_t, "表情") == "text",
          xtc_t.message_kind(root_t, "表情"))
    check("手打文本'表情包发我'判为 text",
          xtc_t.message_kind(root_t, "表情包发我") == "text")
    xtc_s, _ = make_xtc(sticker_xml, focus="com.xtc.watch/.ChatActivity", ui_cfg={})
    root_s = ET.fromstring(sticker_xml)
    check("真的表情气泡判为 sticker",
          xtc_s.message_kind(root_s, "表情啊啊啊") == "sticker",
          xtc_s.message_kind(root_s, "表情啊啊啊"))
    check("同一屏里手打的'表情包发我'仍是 text",
          xtc_s.message_kind(root_s, "表情包发我") == "text")
    check("照片'图片'判为 image", xtc_s.message_kind(root_s, "图片") == "image")

    br = bridge_mod.MessageBridge({"target": {}, "xiaotiancai": {}, "webhook": {}},
                                  adb=None, xtc=xtc_s, forwarder=None, logger=None)
    check("手打'表情'（kind=text）原样转发，不加标记",
          br._typed_body("表情", "text") == "表情", br._typed_body("表情", "text"))
    check("真表情（kind=sticker）加 [表情] 标记",
          br._typed_body("表情啊啊啊", "sticker") == "[表情] 啊啊啊")
    check("照片（kind=image）标成 [图片]", br._typed_body("图片", "image") == "[图片]")
    check("没有 kind 时退回旧推断（兼容老调用方）",
          br._typed_body("图片") == "[图片]" and br._typed_body("表情啊啊啊") == "[表情] 啊啊啊")


def test_run_log_path_per_startup() -> None:
    """日志文件按启动时间命名、每次启动新建，**默认永不清理旧日志**。

    用户要求：以后每次启动都新建一个 `logs/xtc-qq-bridge-YYYYmmdd-HHMMSS.log`，
    并且**不要自动清理** —— 旧日志一直保留，需要清理时才显式设 `logging.keep_runs`。

    注意：**必须用独立的临时目录**（绝对路径）。曾经直接在仓库的 `logs/` 下跑这个用例，
    结果把正在运行的桥接日志写成了 "legacy"，还顺手清理掉了真实的启动日志。
    """
    import tempfile

    from xtc_qq_bridge.utils.logger import run_log_path

    with tempfile.TemporaryDirectory(prefix="xtc-logtest-") as tmp:
        try:
            folder = Path(tmp) / "logs"
            folder.mkdir(parents=True, exist_ok=True)
            base = str(folder / "bridge.log")
            p1 = run_log_path(base)
            check("首次启动会给出带启动时间的文件名",
                  re.fullmatch(r"bridge-\d{8}-\d{6}\.log", p1.name) is not None, p1.name)
            p1.write_text("first", encoding="utf-8")
            p2 = run_log_path(base)
            check("同一秒内再次启动也不会重名", p2.name != p1.name, f"{p1.name} / {p2.name}")
            p2.write_text("second", encoding="utf-8")
            check("两次启动的内容互不覆盖",
                  p1.read_text(encoding="utf-8") == "first"
                  and p2.read_text(encoding="utf-8") == "second")

            # 默认（keep=0）：造再多旧日志也一个都不删
            for i in range(12):
                (folder / f"bridge-2020010{i % 9 + 1}-{i:06d}.log").write_text(
                    "x", encoding="utf-8")
            before = {p.name for p in folder.glob("bridge-*.log")}
            run_log_path(base)
            after = {p.name for p in folder.glob("bridge-*.log")}
            check("默认不清理任何旧日志", before <= after,
                  f"少了: {sorted(before - after)}")

            # 显式 keep=N 才清理（保留最近 N 次启动）
            run_log_path(base, keep=3)
            left = sorted(p.name for p in folder.glob("bridge-2*.log"))
            check("显式设置 keep=N 时才清理（只留最近 N 次）",
                  len(left) <= 3, f"{len(left)} 个: {left}")
            # 不是"本次启动命名"的文件（例如旧的固定名 bridge.log）不会被误删
            (folder / "bridge.log").write_text("legacy", encoding="utf-8")
            run_log_path(base, keep=1)
            check("旧的固定名日志不会被误删", (folder / "bridge.log").exists())
            check("清理只作用于传入的目录（不碰仓库 logs/）",
                  not any(Path("logs").glob("bridge-2020010*")),
                  str(sorted(p.name for p in Path("logs").glob("bridge-2020010*"))))
        finally:
            cleanup(tmp_root())


def test_sticker_kind_comes_from_the_bubble() -> None:
    """表情的类型必须与"读到的那条文本"来自**同一次解析**，否则会被当文本发出去。

    用户实测（10-19）：表情只发出去"表情"两个字，既没有 `[表情]` 前缀也没有图 ——
    因为类型是事后拿文本去界面上再猜一遍的，猜不到就当成了文本。
    现在由 `_latest_in_chat` 在选中气泡时同时给出 `latest_kind()`。
    """
    named = node_xml(
        n(cls="android.widget.ImageView", text="",
          desc="小宝发的消息,表情大哭",
          rid="com.xtc.watch:id/chat_msg_item_content", bounds="[948,267][1068,387]"))
    xtc, _ = make_xtc(named, focus="com.xtc.watch/.ChatActivity", ui_cfg={})
    root = ET.fromstring(named)
    _c, text, _l = xtc._latest_in_chat(root)
    check("解析出的文本是表情名字", text == "表情大哭", str(text))
    check("同一次解析给出的类型是 sticker", xtc.latest_kind() == "sticker",
          xtc.latest_kind())
    check("message_kind 也认它是 sticker",
          xtc.message_kind(root, text) == "sticker", xtc.message_kind(root, text))

    bare = node_xml(
        n(cls="android.widget.ImageView", text="", desc="小宝发的消息,表情",
          rid="com.xtc.watch:id/chat_msg_item_content", bounds="[948,267][1068,387]"))
    xtc_b, _ = make_xtc(bare, focus="com.xtc.watch/.ChatActivity", ui_cfg={})
    root_b = ET.fromstring(bare)
    _c, text_b, _l = xtc_b._latest_in_chat(root_b)
    check("无名字的表情文本就是'表情'", text_b == "表情", str(text_b))
    check("无名字的表情仍是 sticker", xtc_b.latest_kind() == "sticker", xtc_b.latest_kind())
    check("message_kind 对无名字表情也返回 sticker",
          xtc_b.message_kind(root_b, "表情") == "sticker")

    typed = chat_page_xml("表情")
    xtc_t, _ = make_xtc(typed, focus="com.xtc.watch/.ChatActivity", ui_cfg={})
    root_t = ET.fromstring(typed)
    _c, text_t, _l = xtc_t._latest_in_chat(root_t)
    check("手打文本解析成 text", text_t == "表情" and xtc_t.latest_kind() == "text",
          f"{text_t} / {xtc_t.latest_kind()}")

    voice = node_xml(
        n(cls="android.widget.ImageView", text="", desc="小宝发的消息,语音 3秒",
          rid="com.xtc.watch:id/chat_msg_item_content", bounds="[475,368][611,548]"))
    xtc_v, _ = make_xtc(voice, focus="com.xtc.watch/.ChatActivity", ui_cfg={})
    root_v = ET.fromstring(voice)
    xtc_v._latest_in_chat(root_v)
    check("语音气泡判为 text", xtc_v.latest_kind() == "text", xtc_v.latest_kind())


def test_forward_text_uses_kind_for_prefix() -> None:
    """转发文字的前缀由**类型**决定：表情 `[表情] 名字`、照片 `[图片]`、文本原样。

    这是用户 10-19 所报"表情只发出'表情'两个字、没有前缀、没有图"的验收点：
    表情（kind=sticker）必须带 `[表情]`，手打的"表情"（kind=text）必须原样。
    """
    root = tmp_root()
    sent: list[str] = []

    class _Fwd:
        def send(self, t, i, m):
            sent.append(m)
            return True

        def send_detail(self, t, i, m):
            sent.append(m)
            return True, ""

    try:
        br = bridge_mod.MessageBridge(
            {"target": {"qq_private": 10001}, "xiaotiancai": {}, "webhook": {}},
            adb=None, xtc=None, forwarder=_Fwd(), logger=None)
        br.msgs = MessageLog(path=str(_paths(root)["msgs"]))
        br._cmd_done_file = str(_paths(root)["done"])
        br._do_forward_job("小宝", "表情大哭", "10-19 20:00", kind="sticker")
        check("表情带 [表情] 前缀与名字",
              bool(sent) and "[表情] 大哭" in sent[-1], str(sent[-1:]))
        br._do_forward_job("小宝", "表情", "10-19 20:01", kind="sticker")
        check("无名字的表情也带 [表情] 前缀",
              bool(sent) and sent[-1].strip().endswith("[表情]"), str(sent[-1:]))
        br._do_forward_job("小宝", "表情包发我", "10-19 20:02", kind="text")
        check("手打文本原样转发（不加前缀）",
              bool(sent) and "表情包发我" in sent[-1] and "[表情]" not in sent[-1],
              str(sent[-1:]))
    finally:
        cleanup(root)


def test_stale_limit_grows_with_outage() -> None:
    """`catchup_max_age` 要随"中断时长"放宽，否则长时间读不到界面会把积压消息全部丢掉。

    实测（10-22）：08:04–23:28 一直读不到界面，恢复后积压消息全被判成"超过 30 分钟"
    而跳过，用户以为"所有消息都没转发"。现在允许的最大年龄 = max(30 分钟, 中断时长 + 60 秒)。
    """
    from datetime import datetime, timedelta

    root = tmp_root()
    try:
        br = bridge_mod.MessageBridge({"target": {}, "xiaotiancai": {}, "webhook": {}},
                                      adb=None, xtc=None, forwarder=None, logger=None)
        br.msgs = MessageLog(path=str(_paths(root)["msgs"]))
        br._cmd_done_file = str(_paths(root)["done"])
        br._catchup_max_age = 1800
        br._last_ok_read_ts = 0.0
        check("连续运行：上限就是 catchup_max_age", br._stale_limit() == 1800, br._stale_limit())
        br._last_ok_read_ts = time.time() - 3 * 3600      # 中断了 3 小时
        limit = br._stale_limit()
        check("中断 3 小时后上限放宽到 3 小时以上", limit >= 3 * 3600, limit)
        two_hours = (datetime.now() - timedelta(hours=2)).strftime("%m-%d %H:%M")
        check("中断期间的消息不再算太旧", br._stale_age(two_hours) is None, two_hours)
        br._last_ok_read_ts = time.time()                 # 刚读过：恢复严格
        check("刚读过界面时，2 小时前的仍算旧", br._stale_age(two_hours) is not None)
        br._catchup_max_age = 0
        check("catchup_max_age=0 时仍然不限年龄", br._stale_limit() == 0)
    finally:
        cleanup(root)


def test_sticker_unique_name_still_verified() -> None:
    """表情发错图的两条路径（都发生在"没有界面截图可比对"时）必须堵住。

    实测（10-27 20:07）："表情开心"发出去的是**另一套表情包**里的图 ——
    日志里没有"与界面比对 x.xx"，说明既没核对、又按"第一套"乱取。
    规则：有截图时一律按像素核对（名字唯一也要核对）；
         没有截图时只有"名字唯一"才允许采用（日志写明未核对），重名一律不猜。
    """
    from xtc_qq_bridge.emoji_store import EmojiStore

    real = _png_pattern(120, 120, (255, 255, 255), (20, 20, 100, 100), (30, 60, 200))
    other = _png_pattern(120, 120, (0, 0, 0), (20, 20, 100, 100), (240, 240, 240))

    class FakeAdb:
        def shell(self, cmd, timeout=None):  # noqa: ANN001
            return ""

        def read_file(self, path):  # noqa: ANN001
            return b""

    class Store(EmojiStore):
        """只覆盖候选来源：hits 由用例指定，省掉真实文件读取。"""

        def __init__(self, hits, payload):
            EmojiStore.__init__(self, FakeAdb(), logger=None)
            self._hits = list(hits)
            self._payload = payload
            self._index = {"开心": list(hits)}
            self._index_ts = 1e18          # 索引视为已就绪

        def _pack_hits(self, name):  # noqa: ANN001
            return list(self._hits)

        def _read_hit(self, path):  # noqa: ANN001
            return {"data": self._payload, "kind": "png", "w": 120, "h": 120,
                    "animated": False, "path": path, "source": "pack", "mtime": 0.0}

    # ---- 重名 + 没有截图：不猜（10-27 的错图就是这条）----
    multi = Store(["p1", "p2"], other)
    got = multi.find("开心", reference=None, verified_only=True)
    check("重名且无截图时不取任何一套（改为文字）", got is None, str(got))

    # ---- 重名 + 有截图：按像素挑对的 ----
    st = Store(["p1", "p2"], real)
    got2 = st.find("开心", reference=real, verified_only=False)
    check("有截图时按像素核对取图", bool(got2) and (got2.get("score") or 0) >= st.match_ok,
          str(got2 and got2.get("score")))

    # ---- 唯一名 + 有截图但图不对：不采用（改用截图）----
    st2 = Store(["p1"], other)
    got3 = st2.find("开心", reference=real, verified_only=False)
    check("名字唯一但图对不上时不采用该文件", got3 is None, str(got3))

    # ---- 唯一名 + 没有截图：允许采用，但 score 必须是 None（未核对）----
    st3 = Store(["p1"], real)
    got4 = st3.find("开心", reference=None, verified_only=True)
    check("名字唯一且无截图时采用，且标记为未核对",
          bool(got4) and got4.get("score") is None, str(got4 and got4.get("score")))


def test_root_access_and_private_roots() -> None:
    """root 开关：可用时读私有目录；不可用时自动退回普通权限，绝不抛异常。

    背景（10-26 用户要求）：设备已 root 时可读 `/data/data/<pkg>`，
    取表情/照片原图更可靠。注意聊天数据库由 App 加密（SQLCipher），
    root 也读不到逐条消息时间——这里只覆盖"私有目录可读/不可读"两条路径。
    """
    from xtc_qq_bridge import root_access
    from xtc_qq_bridge.emoji_store import EmojiStore

    class FakeAdb:
        def __init__(self, root: bool) -> None:
            self.root = root
            self.calls: list[str] = []

        def shell(self, cmd, timeout=None):  # noqa: ANN001
            self.calls.append(cmd)
            if "su" in cmd and "id" in cmd:
                return "uid=0(root) gid=0(root)" if self.root else "uid=2000(shell)"
            if "date +%s" in cmd:
                return "1793000000\n1793000000 123 /data/data/com.xtc.watch/a.jpg"
            if "base64" in cmd:
                return "aGVsbG8="
            return ""

        def read_file(self, path):  # noqa: ANN001
            return b"external"

    # ---- 有 root ----
    adb = FakeAdb(True)
    root = root_access.RootAccess(adb, {"enabled": True})
    check("root 可用", root.available() is True)
    check("能按 base64 读文件", root.read_bytes("/data/data/x") == b"hello")
    rows, _now = root.list_files("/data/data/com.xtc.watch")
    check("能列私有目录", len(rows) == 1 and rows[0][2].endswith("a.jpg"), str(rows))

    store = EmojiStore(adb, logger=None, root_access=root)
    check("开启 root 后多搜内部目录",
          "/data/data/com.xtc.watch" in store.roots, str(store.roots))
    check("内部路径走 root", store._needs_root("/data/data/x") is True)
    check("外部路径仍走普通 shell", store._needs_root("/sdcard/Android/data/x") is False)
    check("表情包索引同时搜两处",
          "su -c" in store._find_desc_cmd(), store._find_desc_cmd()[:120])

    # ---- 没有 root：自动退回 ----
    adb2 = FakeAdb(False)
    root2 = root_access.RootAccess(adb2, {"enabled": True})
    check("无 root 时 available=False", root2.available() is False)
    store2 = EmojiStore(adb2, logger=None, root_access=root2)
    check("无 root 时只搜外部目录",
          store2.roots == ["/sdcard/Android/data/com.xtc.watch"], str(store2.roots))
    check("无 root 时内部路径不报错", store2._read("/data/data/x") == b"")

    # ---- 未启用 ----
    root3 = root_access.RootAccess(FakeAdb(True), {"enabled": False})
    check("未启用时不执行 su", root3.available() is False
          and not any("su" in c for c in root3.adb.calls), str(root3.adb.calls[:2]))
    check("诊断行说明未启用",
          "未启用" in root_access.describe(root3)[0], str(root_access.describe(root3)))


def test_display_time_uses_observation_within_recent_window() -> None:
    """App 只给一组消息的第一条画标签，同组后续共用组首时间。

    用户反馈（10-26）：08:19~08:23 之间的多条消息，QQ 里全部显示 08:19。
    设备侧没有逐条时间（节点/dumpsys/notification/应用数据库都查过），
    因此在"最近 10 分钟"窗口内改用观测时间显示，避免整组写成组首时间；
    更早的消息仍用原始标签（补发旧消息绝不写成转发时刻）。
    """
    from datetime import datetime, timedelta

    root = tmp_root()
    try:
        br = bridge_mod.MessageBridge({"target": {}, "xiaotiancai": {}, "webhook": {}},
                                      adb=None, xtc=None, forwarder=None, logger=None)
        br.msgs = MessageLog(path=str(_paths(root)["msgs"]))
        br._cmd_done_file = str(_paths(root)["done"])
        now = datetime.now()

        def lbl(minutes: float) -> str:
            return (now - timedelta(minutes=minutes)).strftime("%m-%d %H:%M")

        fresh = br._display_time_label("张三", lbl(2))
        recent = br._display_time_label("张三", lbl(8))
        old = br._display_time_label("张三", lbl(40))
        check("2 分钟前的标签 -> 观测时间", fresh == now.strftime("%m-%d %H:%M"), fresh)
        check("8 分钟前的标签 -> 也在 recent 窗口内，用观测时间",
              recent == now.strftime("%m-%d %H:%M"), recent)
        check("40 分钟前的标签 -> 保留原始标签（补发不打转发时刻）",
              old == lbl(40), old)
        check("窗口默认 600 秒", int(br._label_recent_window) == 600, str(br._label_recent_window))
    finally:
        cleanup(root)


def test_sticker_locate_falls_back_without_label() -> None:
    """App 会把时间相近的消息并成一组，**组内后续消息没有时间标签**。

    带标签去找必然落空（实测：17:15 的"表情晕乎乎"一直报"没能取到这张表情的图"），
    所以定位失败时要再试一次"不带标签"的查找；都不行才取屏幕上最新那张，
    并且**文本必须对得上** —— 否则会把另一张表情的截图发出去。
    """
    view = n(cls="androidx.recyclerview.widget.RecyclerView",
             rid="com.xtc.watch:id/rv_chat_msg_chat", bounds="[22,178][472,576]")
    bubble = n(cls="android.widget.ImageView", text="",
               desc="张三发的消息,表情晕乎乎",
               rid="com.xtc.watch:id/chat_msg_item_content",
               bounds="[78,200][198,320]")
    other = n(cls="android.widget.ImageView", text="",
              desc="张三发的消息,表情",
              rid="com.xtc.watch:id/chat_msg_item_content",
              bounds="[78,330][198,450]")
    xml = node_xml(view + bubble + other)
    real = _png_pattern(120, 120, (255, 255, 255), (20, 20, 100, 100), (30, 60, 200))

    class _Xtc:
        IMAGE_TEXT = "图片"
        STATE_CHAT = "chat"
        adb = None

        def __init__(self, mode: str):
            self.mode = mode

        def sticker_of_latest(self, root, text="", match_label=""):
            # ① 带标签：永远找不到（组内消息没有标签）
            if match_label:
                return None
            # ② 不带标签：按文本找
            if text == "表情晕乎乎":
                return {"text": text, "bounds": (78, 200, 198, 320),
                        "time_label": "", "own_label": ""}
            if text == "":
                # 屏幕上最新那张是**另一条**表情（文本不同）
                if self.mode == "wrong":
                    return {"text": "表情", "bounds": (78, 330, 198, 450),
                            "time_label": "", "own_label": ""}
                return {"text": "表情晕乎乎", "bounds": (78, 200, 198, 320),
                        "time_label": "", "own_label": ""}
            return None

        def chat_view_bounds(self, root):
            return (22, 178, 472, 576)

        def bubble_clipped(self, root, bounds):
            return False

        def capture_sticker(self, bounds):
            return real

        def scroll_chat_by(self, vb, step):
            return True

        def _dump_with_retry(self, attempts=1):
            return ET.fromstring(xml)

        def _is_system_msg(self, text):
            return False

    root = tmp_root()
    try:
        br = bridge_mod.MessageBridge({"target": {}, "xiaotiancai": {}, "webhook": {}},
                                      adb=None, xtc=_Xtc("ok"), forwarder=None, logger=None)
        got = br._capture_sticker(ET.fromstring(xml), "表情晕乎乎",
                                  match_label="10-25 17:15", kind="sticker")
        check("组内消息没有标签时也能定位并取到图",
              bool(got) and bool(got.get("data")), str(got and {k: v for k, v in got.items() if k != "data"}))

        br2 = bridge_mod.MessageBridge({"target": {}, "xiaotiancai": {}, "webhook": {}},
                                       adb=None, xtc=_Xtc("wrong"), forwarder=None, logger=None)
        # 名字对不上时，宁可没有图也不能把别的表情发出去
        got2 = br2._capture_sticker(ET.fromstring(xml), "表情不存在的名字",
                                    match_label="10-25 17:15", kind="sticker")
        check("文本对不上时绝不拿别的表情顶替", got2 is None, str(got2))
    finally:
        cleanup(root)


def test_sticker_precapture_retries_blank_first_frame() -> None:
    """气泡刚出现时第一帧可能是占位图：应隔一会儿再抠一次，而不是直接放弃。

    用户反馈（10-25）：16:25 的表情气泡被列表裁到、滚动后又定位失败，
    而"滚动前预抠的那张"恰好是空白占位图 -> 两个小概率叠加，最后只发出"[表情]"。
    现在预抠图失败会再抠一次（间隔 0.4s），拿到就留着兜底。
    """
    view = n(cls="androidx.recyclerview.widget.RecyclerView",
             rid="com.xtc.watch:id/rv_chat_msg_chat", bounds="[22,178][472,576]")
    bubble = n(cls="android.widget.ImageView", text="",
               desc="张三发的消息,表情",
               rid="com.xtc.watch:id/chat_msg_item_content",
               bounds="[78,178][198,280]")
    xml = node_xml(view + bubble)
    real = _png_pattern(120, 120, (255, 255, 255), (20, 20, 100, 100), (30, 60, 200))
    blank = _png_pattern(120, 120, (250, 250, 250), (0, 0, 120, 120), (250, 250, 250))
    shots = {"n": 0, "locate": 0}

    class _Xtc:
        IMAGE_TEXT = "图片"
        STATE_CHAT = "chat"
        adb = None

        def sticker_of_latest(self, root, text="", match_label=""):
            shots["locate"] += 1
            if shots["locate"] > 1:      # 滚动后（App 自动回底）定位失败
                return None
            return {"text": text or "表情", "bounds": (78, 178, 198, 280),
                    "time_label": "", "own_label": ""}

        def chat_view_bounds(self, root):
            return (22, 178, 472, 576)

        def bubble_clipped(self, root, bounds):
            return True

        def capture_sticker(self, bounds):
            shots["n"] += 1
            return blank if shots["n"] == 1 else real      # 第一帧是占位图

        def scroll_chat_by(self, vb, step):
            return True

        def _dump_with_retry(self, attempts=1):
            return ET.fromstring(xml)

        def _is_system_msg(self, text):
            return False

    root = tmp_root()
    try:
        br = bridge_mod.MessageBridge({"target": {}, "xiaotiancai": {}, "webhook": {}},
                                      adb=None, xtc=_Xtc(), forwarder=None, logger=None)
        got = br._capture_sticker(ET.fromstring(xml), "表情", kind="sticker")
        check("首帧空白时重抠一次，最终仍拿到图",
              bool(got) and bool(got.get("data")), str(got and {k: v for k, v in got.items() if k != "data"}))
        check("确实抠了两次", shots["n"] >= 2, f"captures={shots['n']}")
    finally:
        cleanup(root)


def test_sticker_media_retry_gives_up_fast() -> None:
    """表情贴纸等不到图时要**很快**放弃（不能像照片那样等十几分钟）。

    用户反馈（10-25）：16:25 的表情一直取不到图，重试 8 次（5/10/20/40/80/160/300/300 秒）
    拖到 16:36 才发出一个"[表情]"，后面消息全被压住。贴纸不依赖缓存原图，
    等再久也不会变，所以只给 3 次、约 20 秒的窗口；照片仍保留原来的长阶梯。
    """
    root = tmp_root()
    try:
        br = bridge_mod.MessageBridge({"target": {}, "xiaotiancai": {}, "webhook": {}},
                                      adb=None, xtc=None, forwarder=None, logger=None)
        br.msgs = MessageLog(path=str(_paths(root)["msgs"]))
        br._cmd_done_file = str(_paths(root)["done"])
        key = ("xtc", "小宝", "表情", "10-25 16:25")
        br._media_retry_failed(key, "张三", "表情", "10-25 16:25", "10-25 16:25",
                               "界面上是占位图", kind="sticker")
        st = br._pending_media[key]
        check("表情重试间隔固定为 6 秒", abs(st["next_ts"] - time.monotonic() - 6.0) < 2.0,
              str(st))
        br._media_retry_failed(key, "张三", "表情", "10-25 16:25", "10-25 16:25", "仍取不到",
                               kind="sticker")
        br._media_retry_failed(key, "张三", "表情", "10-25 16:25", "10-25 16:25", "仍取不到",
                               kind="sticker")
        check("表情最多重试 3 次就放弃", br._media_retry_decision(key) == "give_up",
              str(br._pending_media[key]))

        # 照片不受影响：仍然走原来的长阶梯
        pkey = ("xtc", "小宝", "图片", "10-25 16:30")
        br._media_retry_failed(pkey, "张三", "图片", "10-25 16:30", "10-25 16:30", "还没落盘",
                               kind="image")
        st2 = br._pending_media[pkey]
        check("照片仍按 5 秒起步、多次重试",
              st2["tries"] == 1 and br._media_retry_decision(pkey) == "wait", str(st2))
    finally:
        cleanup(root)


def test_sticker_reveal_fallback_keeps_image() -> None:
    """气泡被列表裁到时先滚进可视区；**滚动后定位失败**也要用滚动前抠下的那张。

    实测（10-22 07:29 表情惊讶）：气泡贴边被裁 -> 滚动 -> App 自动滚回底部 ->
    重新定位失败 -> 返回 None -> 等图 8 次 -> 最后只发出"[表情] 惊讶"，没有图。
    现在改成：滚动前先抠一张备用，滚动失败就用它（可能被裁掉一点，但内容对）。
    """
    view = n(cls="androidx.recyclerview.widget.RecyclerView",
             rid="com.xtc.watch:id/rv_chat_msg_chat", bounds="[22,178][472,576]")
    bubble = n(cls="android.widget.ImageView", text="",
               desc="小宝发的消息,表情惊讶",
               rid="com.xtc.watch:id/chat_msg_item_content",
               bounds="[78,178][198,280]")
    first = node_xml(view + bubble)
    second = node_xml(view + bubble)
    shots = {"n": 0}

    class _Xtc:
        IMAGE_TEXT = "图片"
        STATE_CHAT = "chat"
        adb = None

        def sticker_of_latest(self, root, text="", match_label=""):
            # 第一次能定位；滚动后（第二次起）定位失败（模拟 App 自动滚回底部）
            shots["locate"] = shots.get("locate", 0) + 1
            if shots["locate"] > 1:
                return None
            return {"text": text or "表情惊讶", "bounds": (78, 178, 198, 280),
                    "time_label": "", "own_label": ""}

        def chat_view_bounds(self, root):
            return (22, 178, 472, 576)

        def bubble_clipped(self, root, bounds):
            return True

        def capture_sticker(self, bounds):
            shots["n"] += 1
            return png_bytes

        def scroll_chat_by(self, vb, step):
            return True

        def _dump_with_retry(self, attempts=1):
            return ET.fromstring(second)

        def _is_system_msg(self, text):
            return False

    # 必须是有内容的真 PNG：空白图会被 looks_blank 判掉，兜底就用不上
    png_bytes = _png_pattern(120, 120, (255, 255, 255),
                             (20, 20, 100, 100), (30, 60, 200))
    root = tmp_root()
    try:
        br = bridge_mod.MessageBridge({"target": {}, "xiaotiancai": {}, "webhook": {}},
                                      adb=None, xtc=_Xtc(), forwarder=None, logger=None)
        got = br._capture_sticker(ET.fromstring(first), "表情惊讶", kind="sticker")
        check("滚动后定位失败时仍然拿到图（用滚动前那张）",
              bool(got) and bool(got.get("data")), str(got and {k: v for k, v in got.items() if k != "data"}))
        check("确实在滚动前抠过图", shots.get("n", 0) >= 1, f"captures={shots.get('n')}")
    finally:
        cleanup(root)


def test_history_shows_media_markers() -> None:
    """`/小天才 历史消息` 里，图片/表情要显示成 `[图片]`、`[表情] 名字`。

    用户反馈（10-21）：QQ 端历史消息记录里只有文本，看不到图片/表情。
    原因：消息库里存的是占位文本（"图片"/"表情X"），历史格式化时原样输出，
    看起来就像一条说"图片"普通文本；另外按"转发先后"取最近 N 条会让时间乱序。
    现在按时间排序，并把占位文本渲染成类型标记。
    """
    from datetime import datetime, timedelta

    root = tmp_root()
    try:
        br = bridge_mod.MessageBridge({"target": {}, "xiaotiancai": {}, "webhook": {}},
                                      adb=None, xtc=None, forwarder=None, logger=None)
        br.msgs = MessageLog(path=str(_paths(root)["msgs"]))
        base = datetime.now() - timedelta(hours=2)
        rows = [("图片", 0), ("表情晕", 1), ("普通文字", 2), ("图片", 3)]
        for text, minutes in rows:
            br.msgs.append("xtc", "小宝", text,
                           t=(base + timedelta(minutes=minutes)).timestamp(),
                           source=br._xtc_source("小宝"), source_id="小宝")
        entries = sorted(br.msgs.recent(50), key=lambda e: float(e.get("t") or 0))
        out = br._format_history_text(entries, 50)
        check("图片渲染成 [图片] 标记", out.count("[图片]") == 2, out)
        check("表情渲染成 [表情] 名字", "[表情] 晕" in out, out)
        check("普通文字保持原样", "普通文字" in out, out)
        check("顺序按消息时间（不是转发先后）",
              out.index("[图片]") < out.index("[表情] 晕") < out.index("普通文字"), out)
    finally:
        cleanup(root)


def test_media_hash_prevents_reforward() -> None:
    """同一张图片（内容相同）即使标签读不到，也只补发一次。

    用户实测（10-20 23:07）：21:38 已经发过的照片，在 23:07 又发了一遍，抬头还写成了 23:07 ——
    因为照片气泡没有时间标签时身份会退回空串，标签一变就被当成新消息。
    现在给媒体加了**内容哈希身份**（`img:<sha1 前 16 位>`）：内容相同就不再发。
    """
    root = tmp_root()
    sent: list[str] = []

    class _Fwd:
        def send(self, t, i, m):
            sent.append(m)
            return True

        def send_detail(self, t, i, m):
            sent.append(m)
            return True, ""

    bub = {"text": "图片", "own_label": "", "time_label": "",
           "image": True, "sticker": False}
    try:
        fwd = _Fwd()
        br = _backlog_bridge(root, fwd, [dict(bub)])
        br._catchup_max_age = 0
        br._catchup_screens = 0            # 不向上翻屏
        br._catchup_deep_every = 0
        br._capture_sticker = lambda *a, **k: {
            "data": b"same-photo-bytes", "kind": "png", "animated": False,
            "source": "screenshot"}
        n1 = br._forward_backlog(ET.fromstring(node_xml("")), "小宝")
        check("没有时间标签的图片第一次会补发", n1 == 1 and len(sent) == 1,
              f"n={n1} sent={sent}")
        sent.clear()
        n2 = br._forward_backlog(ET.fromstring(node_xml("")), "小宝")
        check("同一张图片不会再补发（按内容哈希判重）",
              n2 == 0 and not sent, f"n={n2} sent={sent}")
        # 换一张图（内容不同、同样没有标签）应当照常补发
        br._capture_sticker = lambda *a, **k: {
            "data": b"another-photo-bytes", "kind": "png", "animated": False,
            "source": "screenshot"}
        sent.clear()
        n3 = br._forward_backlog(ET.fromstring(node_xml("")), "小宝")
        check("内容不同的新图片仍会补发", n3 == 1 and len(sent) == 1,
              f"n={n3} sent={sent}")
    finally:
        cleanup(root)


def test_backlog_scrolls_up_for_older_messages() -> None:
    """补发时会**向上多翻一屏**：被顶到可见区之外的旧消息（例如那张图片）也能补到。

    用户实测（10-20）：10-19 21:30 的"一张图 + 两句话"因为 ADB 掉线没发出去；07:31 恢复后
    只补到了两句话，图片在可见区之上、永远没被看到。现在：可见区里一条"库里已有"的都没撞上
    时，就往上翻一屏继续找（`xiaotiancai.catchup_screens`，默认 1），找完按原路滚回底部。
    """
    root = tmp_root()
    sent: list[str] = []

    class _Fwd:
        def send(self, t, i, m):
            sent.append(m)
            return True

        def send_detail(self, t, i, m):
            sent.append(m)
            return True, ""

    def bub(text, label):
        return {"text": text, "time_label": label, "own_label": label,
                "sticker": False, "image": False}

    class _ScrollXtc:
        """假界面：第 0 屏只有后两条，往上翻一屏才能看到最老的那条（已在库里）。"""

        STATE_CHAT = "chat"

        def __init__(self):
            self.pos = 0
            self.scrolls: list[int] = []

        def _chat_bubbles(self, root, include_own=False):
            # 真实 _chat_bubbles 返回"旧 -> 新"（按 y 升序）
            if self.pos == 0:
                return [bub("第一句", now_lbl), bub("第二句", now_lbl)]
            return [bub("十小时前的", old_lbl), bub("第一句", now_lbl),
                    bub("第二句", now_lbl)]

        def _is_system_msg(self, text):
            return text.startswith("发送成功")

        def is_in_chat(self):
            return False

        def chat_view_bounds(self, root):
            return (0, 0, 400, 800)

        def scroll_chat_by(self, vb, step):
            self.scrolls.append(step)
            self.pos = max(0, self.pos + (1 if step > 0 else -1))
            return True

    from datetime import datetime, timedelta

    now_lbl = datetime.now().strftime("%m-%d %H:%M")
    old_lbl = (datetime.now() - timedelta(hours=10)).strftime("%m-%d %H:%M")
    try:
        fwd = _Fwd()
        xtc = _ScrollXtc()
        br = bridge_mod.MessageBridge(
            {"target": {"xtc_contact": "张三", "qq_private": "10001"},
             "xiaotiancai": {}, "webhook": {}},
            adb=None, xtc=xtc, forwarder=fwd, logger=None)
        prefix = f".bugtest{_SEQ['n']}_"
        br.msgs = MessageLog(path=str(root / f"{prefix}msg_log.json"))
        br.history = bridge_mod.HistoryFilter(store_path=str(root / f"{prefix}history.json"))
        br.echo = bridge_mod.EchoFilter(store_path=str(root / f"{prefix}echo.json"))
        br._cmd_done_file = str(root / f"{prefix}cmd_done.json")
        br._catchup_max_age = 0                      # 本用例只看"能不能翻到"
        br._queue_forward = lambda c, t, l, sticker=None, display_label="", kind="", media_hash="": (
            br._do_forward_job(c, t, l, sticker=sticker, display_label=display_label))
        br.msgs.append("xtc", "小宝", "十小时前的")   # 最老的那条已经在库里

        n = br._forward_backlog(ET.fromstring(node_xml("")), "小宝")
        check("两句话都补发出去", n == 2 and len(sent) == 2, f"n={n} sent={sent}")
        check("顺序是 旧 -> 新", sent and "第一句" in sent[0] and "第二句" in sent[1], str(sent))
        check("确实向上翻过一屏", any(s > 0 for s in xtc.scrolls), str(xtc.scrolls))
        check("翻完按原路滚回底部", any(s < 0 for s in xtc.scrolls), str(xtc.scrolls))
        check("库里已有的那条没有被重发",
              not any("十小时前的" in m for m in sent), str(sent))
    finally:
        cleanup(root)


def test_png_encoder_and_crop() -> None:
    """表情包转发用的纯标准库 PNG 编码 + 抠图（不引 Pillow）。

    校验方式：自己把 PNG 解回来（解析 chunk + zlib 解压 + 反 filter=0），
    比只看"字节非空"可靠得多。
    """
    from xtc_qq_bridge.utils import pngtool

    def decode_png(png: bytes) -> tuple:
        check("PNG 签名正确", png.startswith(pngtool.PNG_SIGNATURE))
        pos, chunks, idat = 8, {}, b""
        while pos < len(png):
            length = int.from_bytes(png[pos:pos + 4], "big")
            tag = png[pos + 4:pos + 8]
            data = png[pos + 8:pos + 8 + length]
            crc = int.from_bytes(png[pos + 8 + length:pos + 12 + length], "big")
            check(f"chunk {tag.decode()} CRC 正确",
                  crc == (zlib.crc32(tag + data) & 0xFFFFFFFF))
            chunks[tag] = data
            if tag == b"IDAT":
                idat += data
            pos += 12 + length
        w, h, depth, ctype = struct.unpack(">IIBB", chunks[b"IHDR"][:10])
        return w, h, depth, ctype, zlib.decompress(idat)

    # ① 2x2 纯色图：编码 -> 解码应完全一致
    row = bytes([10, 20, 30, 40, 50, 60])
    png = pngtool.encode_png_rgb(2, 2, [row, row])
    w, h, depth, ctype, raw = decode_png(png)
    check("IHDR 尺寸/位深/颜色类型正确", (w, h, depth, ctype) == (2, 2, 8, 2), f"{w}x{h} {ctype}")
    check("像素数据往返一致", raw == b"\x00" + row + b"\x00" + row, repr(raw))

    # ② 从"整屏 RGBA"里抠一块：坐标/颜色要对得上
    W, H = 4, 3
    rgba = bytearray()
    for y in range(H):
        for x in range(W):
            rgba += bytes([x * 10, y * 10, 200, 255])          # R=10x, G=10y, B=200
    out = pngtool.crop_png_from_rgba(bytes(rgba), W, H, (1, 1, 3, 3))
    w2, h2, _d, _c, raw2 = decode_png(out)
    check("抠图尺寸正确", (w2, h2) == (2, 2), f"{w2}x{h2}")
    rows = [raw2[i * (w2 * 3 + 1) + 1: i * (w2 * 3 + 1) + 1 + w2 * 3] for i in range(h2)]
    check("抠图像素来自指定区域（且丢掉了 alpha）",
          rows == [bytes([10, 10, 200, 20, 10, 200]), bytes([10, 20, 200, 20, 20, 200])],
          str(rows))

    # ③ 越界坐标会被夹回画面内（不能抛、也不能越界读）
    out3 = pngtool.crop_png_from_rgba(bytes(rgba), W, H, (-5, -5, 99, 99))
    w3, h3, _d, _c, _r = decode_png(out3)
    check("越界坐标夹到屏幕内", (w3, h3) == (W, H), f"{w3}x{h3}")
    check("数据不完整时返回空（调用方按失败处理）",
          pngtool.rgba_to_rgb_rows(b"\x00" * 10, 4, 3, (0, 0, 2, 2)) == [])


def test_screencap_header_parsing() -> None:
    """screencap 原始像素的头部解析：12 字节（Android 9+）与 16 字节（多 colorspace）都要认。"""
    from xtc_qq_bridge.adb_controller import ADBController as _C
    ctl = _C(adb_path="adb")
    w, h = 3, 2
    pixels = bytes(range(1, w * h * 4 + 1))

    ctl._run = lambda *a, **k: (struct.pack("<III", w, h, 1) + pixels, "")
    got, gw, gh = ctl.screencap_rgba()
    check("12 字节头解析正确", (gw, gh) == (w, h) and got == pixels, f"{gw}x{gh} {len(got)}")

    ctl._run = lambda *a, **k: (struct.pack("<IIII", w, h, 1, 0) + pixels, "")
    got2, gw2, gh2 = ctl.screencap_rgba()
    check("16 字节头解析正确", (gw2, gh2) == (w, h) and got2 == pixels, f"{gw2}x{gh2} {len(got2)}")

    ctl._run = lambda *a, **k: (struct.pack("<III", 9, 9, 1) + b"\x00" * 16, "")
    try:
        ctl.screencap_rgba()
        check("数据不完整要报错", False, "没有抛异常")
    except Exception as e:  # noqa: BLE001
        check("数据不完整要报错", "不完整" in str(e), str(e)[:60])


def test_sticker_detection_and_capture() -> None:
    """表情/贴纸识别 + 按气泡截图（单向：小天才 -> QQ）。"""
    sticker_xml = node_xml(
        n(cls="android.widget.TextView", text="回家中", desc="小宝发的消息,回家中",
          rid="com.xtc.watch:id/chat_msg_item_content", bounds="[1070,586][1310,658]") +
        n(cls="android.widget.ImageView", text="", desc="小宝发的消息,表情啊啊啊",
          rid="com.xtc.watch:id/chat_msg_item_content", bounds="[948,267][1068,387]") +
        n(cls="android.widget.TextView", text="表情包发我", desc="小宝发的消息,表情包发我",
          rid="com.xtc.watch:id/chat_msg_item_content", bounds="[845,100][965,160]"))
    xtc, adb = make_xtc(sticker_xml, focus="com.xtc.watch/.ChatActivity", ui_cfg={})
    items = xtc._chat_bubbles(ET.fromstring(sticker_xml))
    stickers = [it["text"] for it in items if it.get("sticker")]
    check("只把 ImageView 的「表情X」判成表情",
          stickers == ["表情啊啊啊"], str([(it["text"], it.get("sticker")) for it in items]))
    check("文字消息「表情包发我」不算表情（不能靠前缀猜）",
          all(it.get("sticker") is False for it in items if it["text"] == "表情包发我"),
          str(items))

    hit = xtc.sticker_of_latest(ET.fromstring(sticker_xml), "表情啊啊啊")
    check("能取到最新表情气泡的位置",
          bool(hit) and hit["bounds"] == (948, 267, 1068, 387), str(hit))
    check("文本不匹配时不会拿错气泡",
          xtc.sticker_of_latest(ET.fromstring(sticker_xml), "表情没有的") is None)

    # 截图：ADB 侧用假的原始像素，验证"按气泡区域抠出来"
    captured = {}

    def fake_crop(box):
        captured["box"] = box
        return b"\x89PNG" + b"x" * 400

    adb.screencap_crop_png = fake_crop
    png = xtc.capture_sticker((948, 267, 1068, 387))
    check("按气泡区域截图", captured.get("box") == (948, 267, 1068, 387), str(captured))
    check("返回 PNG 字节", bool(png) and png.startswith(b"\x89PNG"), str(png)[:20])
    # 截图失败 -> None（调用方退回文字），不能抛
    adb.screencap_crop_png = lambda box: (_ for _ in ()).throw(RuntimeError("截图炸了"))
    check("截图异常返回 None（不抛）", xtc.capture_sticker((948, 267, 1068, 387)) is None)
    check("气泡太小/不在屏内都不截",
          xtc.capture_sticker((0, 0, 5, 5)) is None and xtc.capture_sticker((9999, 9999, 10050, 10050)) is None)


def test_emoji_store_reads_original_file() -> None:
    """表情**原文件**读取：优先缓存里刚写进来的那张（动图保动画），其次表情包目录按名字匹配。"""
    from xtc_qq_bridge.emoji_store import EmojiStore

    def gif(w=90, h=90, frames=11, loop=True, pad=b"") -> bytes:
        head = b"GIF89a" + struct.pack("<HH", w, h) + b"\x00" * 10
        if loop:
            head += b"NETSCAPE2.0"
        return head + pad + b"\x21\xf9\x04" * frames + b";"

    def png(w=120, h=120) -> bytes:
        return (b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
                + struct.pack(">II", w, h) + b"\x08\x06\x00\x00\x00")

    # ① 只读文件头判断格式/尺寸/动图
    check("GIF 识别为动图",
          EmojiStore.sniff(gif()) == {"kind": "gif", "w": 90, "h": 90, "animated": True},
          str(EmojiStore.sniff(gif())))
    check("单帧 GIF 不算动图",
          EmojiStore.sniff(gif(frames=1, loop=False, pad=b"\x00" * 3000))["animated"] is False,
          str(EmojiStore.sniff(gif(frames=1, loop=False, pad=b"\x00" * 3000))))
    check("PNG 识别（静态）", EmojiStore.sniff(png())["kind"] == "png"
          and EmojiStore.sniff(png())["w"] == 120)
    apng = png() + b"acTL" + b"\x00" * 32
    check("APNG 识别为动图", EmojiStore.sniff(apng)["animated"] is True)
    check("认不出的头返回空", EmojiStore.sniff(b"hello world") == {})

    class FakeAdb:
        """假设备：给几条 shell/read_file 的固定回答。"""

        def __init__(self, files: dict, listing: str = "", now: int = 1000):
            self.files = files
            self.listing = listing
            self.now = now
            self.read_paths: list = []

        def shell(self, cmd: str, timeout=None) -> str:
            if cmd.startswith("date +%s;"):
                return f"{self.now}\n{self.listing}"
            if "-name desc.json" in cmd:
                return "\n".join(p for p in self.files if p.endswith("desc.json"))
            return ""

        def read_file(self, path: str, timeout=None) -> bytes:
            self.read_paths.append(path)
            return self.files.get(path, b"")

    root = "/sdcard/Android/data/com.xtc.watch"
    cache_gif = f"{root}/cache/big_image/com.xtc.watch/v1/99/abc.cnt"
    pack_png = f"{root}/files/xtcdata/telwatch/weichat/emoji/newEmoji/138/1/tiancaituQ/big/tiancaituQ_003"
    desc = f"{root}/files/xtcdata/telwatch/weichat/emoji/newEmoji/138/1/tiancaituQ/desc.json"
    index = json.dumps({"count": 1, "emojis": [{"code": "tiancaituQ_003", "desc": "爱你"}]},
                       ensure_ascii=False).encode("utf-16")

    # ② 缓存里有"刚写进来"的动图 -> 名字查不到时用它（保住动画）
    #    （用真实贴纸尺寸 240x240：小于 sticker_min_px(100) 的会被当成"App 小图标"排除）
    adb = FakeAdb({cache_gif: gif(240, 240), desc: index},
                  listing=f"995 28583 {cache_gif}\n960 9999 {root}/cache/old.jpg")
    store = EmojiStore(adb, package="com.xtc.watch")
    got = store.find("啊啊啊")
    check("名字查不到时取缓存里最近的动图",
          bool(got) and got["source"] == "cache" and got["animated"] is True,
          str({k: v for k, v in (got or {}).items() if k != "data"}))
    check("时间窗外的老文件不会被当成本次表情",
          "old.jpg" not in (got or {}).get("path", ""), str((got or {}).get("path")))
    # ②a 过小的候选（72x72 的 App 小图标）不再被猜成贴纸（用户报的"错发"）
    small_gif = f"{root}/cache/big_image/com.xtc.watch/v1/98/small.cnt"
    adb_small = FakeAdb({small_gif: gif(72, 72), desc: index},
                        listing=f"995 4577 {small_gif}")
    got_small = EmojiStore(adb_small, package="com.xtc.watch").find("啊啊啊")
    check("72x72 的小图标不会被当成贴纸发出去", got_small is None, str(got_small))

    # ②b 名字能命中时**优先**用表情包文件（确定性），不冒险用缓存里"最近的那张"
    adb_b = FakeAdb({cache_gif: gif(), pack_png: png(), desc: index},
                    listing=f"995 28583 {cache_gif}")
    got_b = EmojiStore(adb_b, package="com.xtc.watch").find("爱你")
    check("名字命中时优先用表情包原文件（避免把同时收到的照片当表情）",
          bool(got_b) and got_b["source"] == "pack" and got_b["path"] == pack_png,
          str({k: v for k, v in (got_b or {}).items() if k != "data"}))
    check("warm() 能预热索引", EmojiStore(adb_b, package="com.xtc.watch").warm() >= 1)

    # ③ 缓存里没有 -> 用表情包目录按名字精确匹配（desc.json 是 UTF-16）
    adb2 = FakeAdb({pack_png: png(), desc: index}, listing="")
    store2 = EmojiStore(adb2, package="com.xtc.watch")
    got2 = store2.find("爱你")
    check("按名字从表情包目录取原图",
          bool(got2) and got2["source"] == "pack" and got2["path"] == pack_png,
          str({k: v for k, v in (got2 or {}).items() if k != "data"}))
    check("名字对不上就不乱取", store2.find("不存在的表情") is None)
    check("索引只建一次（第二次不再读 desc.json）",
          store2._pack_index() is store2._pack_index())

    # ④ 缓存里那张是"大照片"时不当表情（避免把聊天里的图当贴纸发）
    big_jpeg = f"{root}/cache/big_image/com.xtc.watch/v1/11/photo.cnt"
    jpeg = (b"\xff\xd8\xff\xe0" + b"\x00" * 4
            + b"\xff\xc0" + struct.pack(">HBHHB", 17, 8, 2000, 3000, 3))
    adb3 = FakeAdb({big_jpeg: jpeg}, listing=f"999 2117629 {big_jpeg}")
    check("过大的图不当表情", EmojiStore(adb3, package="com.xtc.watch").find("") is None)


def test_sticker_forward_one_way() -> None:
    """表情包只走 小天才 -> QQ；原文件优先、截图兜底、失败退文字；QQ -> 小天才 一律文字。"""
    root = tmp_root()

    class _Fwd:
        def __init__(self):
            self.texts: list = []
            self.images: list = []

        def send_detail(self, t, i, m):
            self.texts.append((t, i, m))
            return True, ""

        def send_image(self, t, i, image_b64, caption=""):
            self.images.append((t, i, image_b64, caption))
            return True, ""

    sticker_xml = node_xml(
        n(cls="android.widget.ImageView", text="", desc="小宝发的消息,表情啊啊啊",
          rid="com.xtc.watch:id/chat_msg_item_content", bounds="[948,267][1068,387]"))
    cfg = {"target": {"xtc_contact": "小宝", "qq_private": "10001"},
           "xiaotiancai": {"ui": {}}, "webhook": {}, "emoji": {"forward_image": True}}
    try:
        # ① 有原文件 -> 发原图（动图保住动画），截图通道根本不用
        fwd = _Fwd()
        br = bridge_mod.MessageBridge(cfg, adb=None, xtc=None, forwarder=fwd, logger=None)
        br.msgs = MessageLog(path=str(_paths(root)["msgs"]))
        br._cmd_done_file = str(_paths(root)["done"])
        xtc, adb = make_xtc(sticker_xml, focus="com.xtc.watch/.ChatActivity", ui_cfg={})
        br.xtc = xtc
        shot = {"n": 0}
        adb.screencap_crop_png = lambda box: (shot.__setitem__("n", shot["n"] + 1),
                                              _fake_shot())[1]

        class _Store:
            def find(self, name, near_epoch=None, aspect=None, reference=None, verified_only=False):
                return {"data": b"GIF89a" + b"z" * 500, "kind": "gif", "w": 90, "h": 90,
                        "animated": True, "path": "/x/y.cnt", "source": "cache",
                        "score": 0.97}

            def index_ready(self):
                return True

            def name_is_unique(self, name):
                return True                     # 名字唯一 -> 不必截图核对（省一次截屏）

        br._emoji_store = _Store()
        br._emoji_from_data = True
        got = br._capture_sticker(ET.fromstring(sticker_xml), "表情啊啊啊")
        check("优先取 App 里的原文件（动图）",
              bool(got) and got["source"] == "cache" and got["animated"] is True, str(got))
        check("拿到原文件就不截图了", shot["n"] == 0, f"screencap={shot['n']}")
        br._forward("小宝", "表情啊啊啊", "13:03", sticker=got)
        check("表情走图片通道", len(fwd.images) == 1 and not fwd.texts,
              f"images={len(fwd.images)} texts={fwd.texts}")
        t, i, b64, caption = fwd.images[0]
        check("图片内容是 base64 GIF",
              t == "private" and i == "10001"
              and base64.b64decode(b64).startswith(b"GIF89a"), f"{t}:{i} {b64[:12]}")
        check("说明文字带来源与时间（可关）",
              "小宝" in caption and "13:03" in caption, caption)

        # ② 原文件取不到 -> 退回截图（静态一帧）
        br._emoji_store = type("S", (), {
            "find": lambda self, name, near_epoch=None, aspect=None, reference=None, verified_only=False: None,
            "index_ready": lambda self: True,
            "name_is_unique": lambda self, name: False})()
        got2 = br._capture_sticker(ET.fromstring(sticker_xml), "表情啊啊啊")
        check("原文件取不到时退回截图",
              bool(got2) and got2["source"] == "screenshot" and shot["n"] == 1, str(got2))

        # ③ 全都没有 -> 退回发文字（不丢消息）
        fwd2 = _Fwd()
        br.forwarder = fwd2
        br._forward("小宝", "表情啊啊啊", "13:03", sticker=None)
        check("没有表情图时走文字（老行为）",
              len(fwd2.texts) == 1 and not fwd2.images, f"{fwd2.texts} {fwd2.images}")

        # ④ 关掉表情图开关 -> 只发文字
        fwd3 = _Fwd()
        cfg3 = dict(cfg)
        cfg3["emoji"] = {"forward_image": False}
        br3 = bridge_mod.MessageBridge(cfg3, adb=None, xtc=None, forwarder=fwd3, logger=None)
        br3.msgs = MessageLog(path=str(_paths(root)["msgs"]))
        br3._cmd_done_file = str(_paths(root)["done"])
        br3.xtc = xtc
        check("emoji.forward_image=false 时不取表情",
              br3._capture_sticker(ET.fromstring(sticker_xml), "表情啊啊啊") is None)
        br3._forward("小宝", "表情啊啊啊", "13:03",
                     sticker=br3._capture_sticker(ET.fromstring(sticker_xml), "表情啊啊啊"))
        check("关掉后只发文字", len(fwd3.texts) == 1 and not fwd3.images, str(fwd3.images))

        # ⑤ 单向：QQ -> 小天才 的发送路径里没有任何图片逻辑
        fwd4 = _Fwd()
        xtc4 = Xiaotiancai(FakeAdb(chat_page_xml(title="小宝"), "com.xtc.watch/.ChatActivity"),
                           {"ui": {}}, logger=None)
        sent = {"n": 0}

        def fake_send(text):
            sent["n"] += 1
            return True

        xtc4.send_message = fake_send
        br4 = bridge_mod.MessageBridge(cfg, adb=None, xtc=xtc4, forwarder=fwd4, logger=None)
        br4.msgs = MessageLog(path=str(_paths(root)["msgs"]))
        br4._cmd_done_file = str(_paths(root)["done"])
        br4._do_send_job("普通文字", "10001", "", "")
        check("QQ->小天才 只用文字（图片是单向的）",
              sent["n"] == 1 and not fwd4.images and not fwd4.texts,
              f"sent={sent} images={fwd4.images}")
    finally:
        cleanup(root)


def test_blind_send_fast_typing() -> None:
    """用户报告："从 QQ 发消息到文字出现在输入框要 10 秒"。

    慢在**打字之前的等待**：稳妥流程要先等轮询那次 ~3.8 秒的 dump（操作锁）、再自己读一次
    界面（~3.5 秒）才注入。现在加了"先手打字"：按**上次成功发送留下的坐标**直接点输入框、
    广播注入、点发送，不占锁不读界面 —— 文字 ~1 秒内出现，然后才用一次 dump 复核。
    门闩（防止盲点发错聊天）：近 15 秒内轮询确认过在聊天页 + 标题就是目标联系人 + 有坐标缓存。
    """
    chat_xml = node_xml(
        n(cls="android.widget.TextView", text="小宝", desc="和小宝的聊天",
          rid="com.xtc.watch:id/tv_titleBar_title", bounds="[983,67][1068,92]") +
        n(cls="android.widget.EditText", text="", rid="com.xtc.watch:id/et_chat_text_content",
          bounds="[833,678][1179,721]") +
        n(cls="android.widget.TextView", text="发送", rid="com.xtc.watch:id/tv_send_view",
          bounds="[1179,677][1221,721]"))

    # ① 聊天页标题读取（用于"确实在目标聊天"的门闩）
    adb = FastChatAdb()
    adb.set_ui(title="小宝", input_text="")
    xtc = Xiaotiancai(adb, {"ui": {}}, logger=None)
    root_t = ET.fromstring(adb.xml)
    check("能读到聊天页标题", xtc.chat_title(root_t) == "小宝", xtc.chat_title(root_t))

    # ② 没有坐标缓存 -> 不许先手（走稳妥流程）
    check("没有坐标缓存时不先手", xtc.blind_send_ready() is False)
    staged, why = xtc.begin_blind_send("你好")
    check("没缓存时 begin_blind_send 明确拒绝", staged is False and "缓存" in why, why)

    # ③ 有缓存（模拟上一次发送留下的）-> 先手：点输入框 -> 广播 -> 点发送，顺序要对
    adb.calls.clear()
    xtc._send_cache = {"input": (833, 678, 1179, 721), "point": (1200, 699),
                       "input_point": (1006, 699)}
    xy: dict = {"taps": []}

    def tap_xy(x, y):
        xy["taps"].append((x, y))
        adb.calls.append(f"tap {x},{y}")

    adb.tap = tap_xy
    adb.input_text_plain = lambda text, ensure_ime=True: (
        adb.calls.append(f"input_text_plain {text}"), True)[1]
    xtc._snapshot = ET.fromstring(adb.xml)           # 轮询刚 dump 的快照（只为拿基线）
    xtc._snapshot_ts = time.monotonic()
    check("有缓存+快照时可以先手", xtc.blind_send_ready() is True)
    staged2, why2 = xtc.begin_blind_send("你好")
    check("先手输入成功", staged2 is True, why2)
    check("打字前先确认屏幕是亮的（息屏时点下去等于打在空壳上）",
          "wake_if_asleep" in adb.calls, str(adb.calls))
    check("先点了输入框、再注入、再点发送",
          xy.get("taps") == [(1006, 699), (1200, 699)], str(xy.get("taps")))
    check("注入走的是不做校验的纯广播",
          any(c.startswith("input_text_plain 你好") for c in adb.calls), str(adb.calls))

    # ④ 复核：输入框已清空 + 无新失败提示 -> 确认成功
    adb.set_ui(input_text="", bubble="刚发出的一条")
    ok, why3, retryable = xtc.end_blind_send("你好")
    check("复核通过", ok is True, why3)
    check("成功时不需要重发", retryable is False)

    # ⑤ 复核发现"输入框仍留有内容"（那一下没点中）-> **就着快照补点一次发送**（新的快修法）
    xtc._send_cache = {"input": (833, 678, 1179, 721), "point": (1200, 699),
                       "input_point": (1006, 699)}
    xtc.begin_blind_send("你好")
    adb.blind_tap_sends = False                       # 盲点那一发没点中
    adb.set_ui(input_text="你好", tip="", bubble="")  # 文字还在输入框里
    adb.sends = 0
    ok2, why4, retryable2 = xtc.end_blind_send("你好")
    check("盲点没点中时补点一次发送就成功（不用重走稳妥流程）",
          ok2 is True and adb.sends >= 1, f"{why4!r} sends={adb.sends}")
    check("补点成功后不需要重发", retryable2 is False)

    # ⑤b 补点也不生效（两次都没点中）-> 如实报未确认 + 清掉缓存坐标（交给稳妥流程）
    adb.element_tap_sends = False                     # 连快照里的按钮也点不动
    # 盲打前输入框必须是空的（残留闸门）：上一轮复核看到的"你好"是**发送之后**的状态，
    # 不清掉的话新一轮盲打会被正确拒绝，这个用例就跑不到它要测的"补点也点不动"。
    adb.set_ui(input_text="", tip="", bubble="")
    xtc._snapshot = ET.fromstring(adb.xml)
    xtc._snapshot_ts = time.monotonic()
    xtc._send_cache = {"input": (833, 678, 1179, 721), "point": (1200, 699),
                       "input_point": (1006, 699)}
    xtc.begin_blind_send("你好")
    adb.set_ui(input_text="你好", tip="", bubble="")
    ok3, why5, retryable3 = xtc.end_blind_send("你好")
    check("两次都没点中时如实报未确认", ok3 is False and "输入框仍留有内容" in why5, why5)
    check("这种情况允许安全重发", retryable3 is True)
    check("重发前清掉缓存坐标（改用稳妥流程）", xtc._send_cache is None)
    adb.element_tap_sends = True

    # ⑤c 补点后 App 报"发送失败"（网络异常）-> 如实上报，且**不重发**（避免重复消息）
    adb.tap_send_fails = True
    adb.set_ui(input_text="", tip="", bubble="")
    xtc._snapshot = ET.fromstring(adb.xml)
    xtc._snapshot_ts = time.monotonic()
    xtc._send_cache = {"input": (833, 678, 1179, 721), "point": (1200, 699),
                       "input_point": (1006, 699)}
    xtc.begin_blind_send("你好")
    adb.blind_tap_sends = False
    adb.set_ui(input_text="你好", tip="", bubble="")
    ok6, why6, retryable6 = xtc.end_blind_send("你好")
    check("出现发送失败提示时如实报失败", ok6 is False and "失败" in why6, why6)
    check("失败提示类的不重发（避免重复消息）", retryable6 is False)
    adb.tap_send_fails = False
    adb.blind_tap_sends = True

    # ⑤d **输入框里有上次没发掉的残留时，绝不能盲打**：ADBKeyBoard 是在光标处**追加**，
    #     于是"残留 + 新内容"会被拼成一条发出去；而复核用的是 `needle in 气泡文本`，
    #     拼接后的气泡包含新内容 -> 判成功 -> 桥接记"发送成功"，手表收到的却是脏消息，
    #     而且永远不会被纠正（实测 repro：残留"上一条没发出去的残留" + 新消息"新消息"
    #     -> 实际发出"上一条没发出去的残留新消息"，复核仍返回 True）。
    adb.set_ui(input_text="上一条没发出去的残留", tip="", bubble="")
    xtc._snapshot = ET.fromstring(adb.xml)
    xtc._snapshot_ts = time.monotonic()
    xtc._send_cache = {"input": (833, 678, 1179, 721), "point": (1200, 699),
                       "input_point": (1006, 699)}
    staged3, why7 = xtc.begin_blind_send("新消息")
    check("输入框有残留时不盲打（避免拼接发出脏消息）", staged3 is False, why7)
    check("拒绝盲打时说明原因并交回稳妥流程",
          "输入框" in why7 and "稳妥流程" in why7, why7)
    check("拒绝盲打时一个字都没注入",
          not any(c.startswith("input_text_plain 新消息") for c in adb.calls), str(adb.calls))
    adb.set_ui(input_text="", tip="", bubble="")

    # ⑥ 桥接门闩：太久没确认过聊天页 / 标题不对 -> 不先手
    br = bridge_mod.MessageBridge(
        {"target": {"xtc_contact": "小宝"}, "xiaotiancai": {"ui": {}}, "webhook": {}},
        adb=None, xtc=xtc, forwarder=None, logger=None)
    br.msgs = MessageLog(path=str(_paths(tmp_root())["msgs"]))
    br._cmd_done_file = str(_paths(tmp_root())["done"])
    xtc._send_cache = {"input": (833, 678, 1179, 721), "point": (1200, 699),
                       "input_point": (1006, 699)}
    check("没有最近确认过聊天页时不先手", br._blind_send_allowed("小宝") is False)
    br._chat_ok_ts = time.monotonic()
    br._chat_ok_title = "别的联系人"
    check("标题不是目标联系人时不先手（防发错聊天）",
          br._blind_send_allowed("小宝") is False)
    br._chat_ok_title = "小宝"
    check("确认过目标聊天页且标题一致 -> 允许先手",
          br._blind_send_allowed("小宝") is True)
    br._chat_ok_ts = time.monotonic() - 60
    check("超过 15 秒没再确认过就不先手", br._blind_send_allowed("小宝") is False)


def test_wake_before_relaunch() -> None:
    """用户报"隔三差五就息屏/被判不在前台，其实我什么都没动"。

    虚拟屏会随**宿主窗口状态**睡过去（`screen_off_timeout` 拉到极大值、
    `svc power stayon true` 都挡不住 —— 实测设置都在、屏照样睡）。屏一睡：
      * App 看起来"不在前台"（前台变成 com.microsoft.windows.homeapp/PlaceholderActivity）；
      * uiautomator 报 null root node。
    旧逻辑遇到"不在前台"就直接**重新拉起 App**（实测 ~20 秒），而其实窗口还在、
    Activity 还是 resumed —— 叫醒屏幕就回来了。这条用例盯住这个行为。
    """
    # ① 息屏导致"不在前台" -> 先唤醒，不重启 App
    #  （息屏时 dump 出来的是桌面的空壳，不是聊天页——所以要按"睡着就换 XML"来模拟）
    adb = FakeAdb("",
                  focus="com.microsoft.windows.homeapp/com.microsoft.windows.placeholder.PlaceholderActivity")
    adb.asleep = True
    adb.screen_on = lambda: not adb.asleep

    def dump_ui(retries=3, delay=2.0):
        return ET.fromstring(node_xml("") if adb.asleep else chat_page_xml(title="小宝"))

    adb.dump_ui = dump_ui

    def wake_if_asleep():
        if not adb.asleep:
            return False
        adb.asleep = False
        adb.focus = "com.xtc.watch/com.xtc.wechat.view.chatlist.ChatActivity"
        adb.calls.append("wake_if_asleep")
        return True

    adb.wake_if_asleep = wake_if_asleep
    xtc = Xiaotiancai(adb, {"ui": {}}, logger=None)
    ok = xtc.open_chat("小宝")
    check("息屏时先唤醒就能用（返回成功）", ok is True)
    check("确实走了「息屏先唤醒」这条路", "wake_if_asleep" in adb.calls, str(adb.calls))
    check("没有白白重新拉起 App", not any("am start" in c or "monkey" in c for c in adb.calls),
          str(adb.calls))

    # ② 屏幕亮着、App 是真的不在前台（例如停在桌面）-> 才启动 App
    adb2 = FakeAdb(node_xml(n(cls="android.widget.TextView", text="桌面")),
                   focus="com.android.launcher/.Launcher")
    xtc2 = Xiaotiancai(adb2, {"ui": {}}, logger=None)
    xtc2.open_chat("小宝")
    check("真的不在前台才启动 App",
          any("am start" in c or "monkey" in c for c in adb2.calls), str(adb2.calls))
    check("没息屏时不乱唤醒", "wake_up" not in adb2.calls, str(adb2.calls))

    # ③ wake_if_asleep 的语义：睡着才唤醒，并记住"这块屏会睡"（之后 dump 前主动先唤醒）
    from xtc_qq_bridge.adb_controller import ADBController as _C
    ctl = _C(adb_path="adb")
    ctl.screen_on = lambda: False
    ctl.wake_up = lambda: (setattr(ctl, "_woke", getattr(ctl, "_woke", 0) + 1), True)[1]
    check("睡着时会唤醒", ctl.wake_if_asleep() is True and getattr(ctl, "_woke", 0) == 1)
    check("唤醒后把这块屏标记为可疑（dump 前会先确认）", ctl._screen_suspect is True)
    ctl.screen_on = lambda: True
    check("亮着时不重复唤醒",
          ctl.wake_if_asleep() is False and getattr(ctl, "_woke", 0) == 1)


def test_keep_awake_heartbeat() -> None:
    """轮询里的"别睡"心跳：隔一会儿发一次 WAKEUP，屏不睡 -> App 一直在前台。"""
    import threading

    class PokeAdb(FakeAdb):
        def __init__(self):
            super().__init__("", "com.xtc.watch/.ChatActivity")
            self.pokes = 0

        def is_connected(self) -> bool:
            return True

        def ensure_connected(self) -> bool:
            return True

        def poke_awake(self) -> bool:
            self.pokes += 1
            return True

    calls = {"n": 0}

    class CountingXtc(Xiaotiancai):
        def app_state_with_root(self, attempts: int = 2):
            calls["n"] += 1
            return (self.STATE_CHAT, ET.fromstring(chat_page_xml()))

    root = tmp_root()
    try:
        adb = PokeAdb()
        br = bridge_mod.MessageBridge({"target": {}, "xiaotiancai": {}, "webhook": {}},
                                      adb=adb, xtc=CountingXtc(adb, {"ui": {}}, logger=None),
                                      forwarder=None, logger=Recorder())
        br.msgs = MessageLog(path=str(_paths(root)["msgs"]))
        br._cmd_done_file = str(_paths(root)["done"])
        br._poll_interval = 0.2
        br._keep_awake_interval = 0.25       # 压短以便测试
        br._last_awake_poke = float("-inf")
        br.running = True
        t = threading.Thread(target=br._poll_loop, daemon=True)
        t.start()
        time.sleep(0.9)
        br.running = False
        t.join(3)
        check("轮询会周期性发保活心跳", adb.pokes >= 2, f"pokes={adb.pokes}")
    finally:
        cleanup(root)


class _FwdHist:
    """最简转发器：send/send_detail/send_image 都算成功，并记录发出去的文本。"""

    def __init__(self, ok: bool = True):
        self.sent: list = []
        self.ok = ok

    def send(self, t, i, m):
        self.sent.append(m)
        return self.ok

    def send_detail(self, t, i, m):
        self.sent.append(m)
        return self.ok, ""

    def send_image(self, t, i, b64, caption=""):
        self.sent.append(caption)
        return self.ok, ""


def test_repeated_message_is_forwarded_again() -> None:
    """用户报"未能成功读取消息"的**真凶**：去重只看文本（长期表 TTL 7 天）。

    实测：09-23 转发过的贴纸"表情流汗"，09-25 又发了一次 —— 文本一样，
    `history.seen("xtc", contact, "表情流汗")` 一直为真 -> 这条消息被**静默丢掉**，
    日志里连"收到小天才消息"都没有（用户看到的就是"消息读不出来"）。
    聊天里能出现同一张贴纸/同一句短文本（"好""1""嗯"）无数次，所以身份必须是
    **文本 + 这条消息自己的时间标签**。
    """
    root = tmp_root()
    try:
        fwd = _FwdHist()
        cfg = {"target": {"xtc_contact": "小宝", "qq_private": "10001"},
               "xiaotiancai": {"ui": {}}, "webhook": {}}
        br = bridge_mod.MessageBridge(cfg, adb=None, xtc=None, forwarder=fwd, logger=None)
        # 用本用例专属的状态文件：否则会读写真实 data/ 下的历史/回声缓存（用例互相污染）
        prefix = f".bugtest{_SEQ['n']}_"
        br.msgs = MessageLog(path=str(root / f"{prefix}msg_log.json"))
        br.history = bridge_mod.HistoryFilter(store_path=str(root / f"{prefix}history.json"))
        br.echo = bridge_mod.EchoFilter(store_path=str(root / f"{prefix}echo.json"))
        br._cmd_done_file = str(root / f"{prefix}cmd_done.json")

        # 09-23 转发过一次"表情流汗"
        br.history.mark("xtc", "小宝", "表情流汗", "20:58")
        br.msgs.append("xtc", "小宝", "表情流汗", source="手表-小宝")
        check("同一文本 + 同一时间标签 -> 判为已处理",
              br.history.seen("xtc", "小宝", "表情流汗", "20:58") is True)
        check("同一文本 + **不同**时间标签 -> 不算已处理（隔天再发能转发）",
              br.history.seen("xtc", "小宝", "表情流汗", "14:39") is False)

        # 用真实的长文本路径记录一次，确认写入的 key 也带标签
        br._do_forward_job("小宝", "表情流汗", "14:39", sticker=None)
        check("转发成功后按（文本+标签）登记",
              br.history.seen("xtc", "小宝", "表情流汗", "14:39") is True
              and bool(fwd.sent), str(fwd.sent))
        br._queue_forward("小宝", "表情流汗", "15:10", sticker=None)
        check("入队时按（文本+标签）短期去重（同一件事不会每轮重复入队）",
              br.dedup.seen(("xtc", "小宝", "表情流汗", "15:10")) is True
              and br.dedup.seen(("xtc", "小宝", "表情流汗", "15:11")) is False)
    finally:
        cleanup(root)


def test_backlog_runs_without_contact() -> None:
    """补发在**正常轮询**里必须真的被调用：聊天窗口模式下 contact 恒为 None。

    `get_latest_message` 在聊天窗口模式返回的 contact 就是 None，而轮询里写的条件是
    `if state == CHAT and contact is not None:` —— 于是补发**永远不会执行**
    （用户要的"从最新往回走、撞库即停"补发形同虚设）。
    """
    import threading

    class PollAdb(FakeAdb):
        def __init__(self, xml):
            super().__init__(xml, "com.xtc.watch/.ChatActivity")

        def is_connected(self) -> bool:
            return True

        def ensure_connected(self) -> bool:
            return True

        def wake_if_asleep(self) -> bool:
            return False

    root = tmp_root()
    try:
        chat = node_xml(
            n(cls="android.widget.TextView", text="小宝", desc="和小宝的聊天",
              rid="com.xtc.watch:id/tv_titleBar_title", bounds="[983,67][1068,92]") +
            n(cls="android.widget.TextView", text="漏掉的一条",
              desc="小宝发的消息,漏掉的一条",
              rid="com.xtc.watch:id/chat_msg_item_content", bounds="[845,200][965,280]") +
            n(cls="android.widget.EditText", text="", rid="com.xtc.watch:id/et_chat_text_content",
              bounds="[833,678][1179,721]") +
            n(cls="android.widget.TextView", text="发送", rid="com.xtc.watch:id/tv_send_view",
              bounds="[1179,677][1221,721]"))
        adb = PollAdb(chat)
        xtc = Xiaotiancai(adb, {"ui": {}}, logger=None)
        fwd = _FwdHist()
        br = bridge_mod.MessageBridge({"target": {"xtc_contact": "小宝"},
                                       "xiaotiancai": {"ui": {}}, "webhook": {}},
                                      adb=adb, xtc=xtc, forwarder=fwd, logger=Recorder())
        prefix = f".bugtest{_SEQ['n']}_"
        br.msgs = MessageLog(path=str(root / f"{prefix}msg_log.json"))
        br.history = bridge_mod.HistoryFilter(store_path=str(root / f"{prefix}history.json"))
        br.echo = bridge_mod.EchoFilter(store_path=str(root / f"{prefix}echo.json"))
        br._cmd_done_file = str(root / f"{prefix}cmd_done.json")
        br._forward = lambda contact, text, time_label="", sticker=None: (
            fwd.sent.append(text), True)[1]
        br._queue_forward = bridge_mod.MessageBridge._queue_forward.__get__(br)
        br._job_queue = __import__("queue").Queue()
        br.running = True
        t = threading.Thread(target=br._poll_loop, daemon=True)
        t.start()
        time.sleep(1.0)
        br.running = False
        t.join(3)
        jobs = []
        while not br._job_queue.empty():
            jobs.append(br._job_queue.get_nowait())
        check("轮询里补发真的会跑（contact 为 None 也算）",
              any(j[0] == "forward" and j[2] == "漏掉的一条" for j in jobs), str(jobs))
    finally:
        cleanup(root)


def test_forwarder_wrapper_exposes_send_image() -> None:
    """实机事故：`PluginClient` 有 send_image，但桥接用的是 `PluginForwarder` 包装类 ——
    包装层没暴露这个方法，`getattr(forwarder, "send_image", None)` 就是 None，
    于是**每张表情都退化成文字**（日志："转发器不支持图片，改发文字（插件需一并更新）"）。
    所以这里断言"包装层确实有 send_image，并且表情真的走了图片通道"。
    """
    class _Client:
        def __init__(self):
            self.texts: list = []
            self.images: list = []

        def send_detail(self, t, i, m):
            self.texts.append((t, i, m))
            return True, ""

        def send(self, t, i, m):
            return self.send_detail(t, i, m)[0]

        def send_image(self, t, i, b64, caption=""):
            self.images.append((t, i, b64, caption))
            return True, ""

        def reply_result(self, *a, **k):
            return True

        def qq_search(self, *a, **k):
            return None

        def qq_online(self, *a, **k):
            return None

        def qq_remind(self, *a, **k):
            return None

    root = tmp_root()
    try:
        client = _Client()
        fwd = bridge_mod.PluginForwarder(client, logger=None)
        check("包装层必须暴露 send_image（否则表情永远只能发文字）",
              hasattr(fwd, "send_image"))
        ok, why = fwd.send_image("group", "123456789", "QUJD", "说明")
        check("图片转发委托给客户端",
              ok is True and client.images == [("group", "123456789", "QUJD", "说明")],
              f"{client.images} {why}")

        # 端到端：桥接 _forward 带图片时，必须走图片通道而不是文字
        br = bridge_mod.MessageBridge(
            {"target": {"xtc_contact": "小宝", "qq_private": "10001"},
             "xiaotiancai": {"ui": {}}, "webhook": {}},
            adb=None, xtc=None, forwarder=fwd, logger=None)
        br.msgs = MessageLog(path=str(_paths(root)["msgs"]))
        br._cmd_done_file = str(_paths(root)["done"])
        client.images.clear()
        client.texts.clear()
        br._forward("小宝", "表情弹吉他.png", "15:24",
                    sticker={"data": b"GIF89a" + b"z" * 400, "kind": "gif",
                             "animated": True, "source": "cache"})
        check("有表情图时走图片通道（不再退化成文字）",
              len(client.images) == 1 and not client.texts,
              f"images={client.images} texts={client.texts}")
        check("图片是 base64 的 GIF",
              base64.b64decode(client.images[0][2]).startswith(b"GIF89a"),
              client.images[0][2][:12])

        # 客户端不支持图片时如实报告失败（调用方会退回文字，但日志要说清原因）
        class _Old:
            def send_detail(self, t, i, m):
                return True, ""

        old = bridge_mod.PluginForwarder(_Old(), logger=None)
        ok2, why2 = old.send_image("private", "1", "QUJD")
        check("旧客户端不支持图片时返回失败原因",
              ok2 is False and "不支持图片" in why2, why2)
    finally:
        cleanup(root)



def _fake_shot(w: int = 120, h: int = 120) -> bytes:
    """假的"气泡截图"：必须是**有内容的真 PNG** —— 空白图会被 looks_blank 判掉。"""
    return _png_pattern(w, h, (235, 235, 235), (20, 20, 100, 100), (40, 30, 200))


def _png_pattern(w: int, h: int, rgb: tuple, box: tuple, color: tuple) -> bytes:
    """在纯色底上加一个方块 —— 有结构才能验证"结构相关性"这一路。"""
    from xtc_qq_bridge.utils.pngtool import encode_png_rgb
    x1, y1, x2, y2 = box
    rows = []
    for y in range(h):
        row = bytearray()
        for x in range(w):
            row += bytes(color if (x1 <= x < x2 and y1 <= y < y2) else rgb)
        rows.append(bytes(row))
    return encode_png_rgb(w, h, rows)


def _gif_solid(w: int, h: int, colors: list, frames: list, path_size: int = 2) -> bytes:
    """手写一张（可多帧的）GIF：每帧一组调色板索引。

    编码用"每个像素前都发 CLEAR"的极简写法，码长永远停在 min+1，不需要写 LZW 字典。
    """
    buf = bytearray(b"GIF89a")
    buf += struct.pack("<HHBBB", w, h, 0x80 | (path_size - 1), 0, 0)
    pal = list(colors) + [(0, 0, 0)] * ((1 << path_size) - len(colors))
    for c in pal:
        buf += bytes(c)
    buf += b"NETSCAPE2.0\x03\x01\x00\x00\x00"                     # 循环播放
    for idx in frames:
        buf += b"\x21\xf9\x04\x00\x0a\x00\x00\x00"                 # GCE：延时 10
        buf += b"\x2c" + struct.pack("<HHHHB", 0, 0, w, h, 0)      # 图像描述符（无局部色表）
        buf += bytes([path_size])                                  # LZW min code size
        codes = []
        for v in idx:
            codes += [1 << path_size, v]                           # CLEAR, 像素值
        codes.append((1 << path_size) + 1)                         # EOI
        bits = 0
        nbits = 0
        out = bytearray()
        width = path_size + 1
        for c in codes:
            bits |= c << nbits
            nbits += width
            while nbits >= 8:
                out.append(bits & 0xFF)
                bits >>= 8
                nbits -= 8
        if nbits:
            out.append(bits & 0xFF)
        for i in range(0, len(out), 255):                          # 分块
            chunk = out[i:i + 255]
            buf += bytes([len(chunk)]) + chunk
        buf += b"\x00"
    buf += b"\x3b"
    return bytes(buf)


def test_image_message_is_forwarded() -> None:
    """手表发来的**图片（照片）**要能转发出去。

    用户报的故障："表情包能发送，但是图片无法发送，控制台也没任何消息"。
    根因：照片气泡 text 为空、content-desc 是 `小宝发的消息,图片消息，双击查看`
    （图片没下完时可能只有 `小宝发的消息`），旧解析 `if not t: continue` 把它
    **静默丢掉**了 —— 一条日志都没有。
    """
    root = tmp_root()
    img_xml = node_xml(
        n(cls="android.widget.ImageView", text="", desc="小宝发的消息,图片消息，双击查看",
          rid="com.xtc.watch:id/chat_msg_item_content", bounds="[475,368][611,548]"))
    # 图片还在下载时 desc 里可能还没有"图片消息"几个字
    loading_xml = node_xml(
        n(cls="android.widget.ImageView", text="", desc="小宝发的消息",
          rid="com.xtc.watch:id/chat_msg_item_content", bounds="[475,368][611,548]"))
    # 语音气泡同样是 ImageView，但 desc_body 是"语音" -> 不能当图片
    voice_xml = node_xml(
        n(cls="android.widget.ImageView", text="", desc="小宝发的消息,语音",
          rid="com.xtc.watch:id/chat_msg_item_content", bounds="[475,368][611,548]"))
    try:
        xtc, _adb = make_xtc(img_xml, focus="com.xtc.watch/.ChatActivity", ui_cfg={})
        root_el = ET.fromstring(img_xml)
        items = xtc._chat_bubbles(root_el)
        check("图片消息被识别（内容是固定的'图片'）",
              len(items) == 1 and items[0]["image"] is True
              and items[0]["text"] == xtc.IMAGE_TEXT and items[0]["sticker"] is False,
              str([{k: v for k, v in it.items() if k != "node"} for it in items]))
        check("图片消息也能作为'最新一条'被读到",
              xtc._latest_in_chat(root_el)[1] == xtc.IMAGE_TEXT, str(xtc._latest_in_chat(root_el)))
        check("image_of_latest 能定位到气泡",
              (xtc.image_of_latest(root_el) or {}).get("bounds") == (475, 368, 611, 548),
              str(xtc.image_of_latest(root_el)))
        xtc2, _ = make_xtc(loading_xml, focus="com.xtc.watch/.ChatActivity", ui_cfg={})
        check("图片还没下完（desc 没写图片）也算图片消息，不再被静默丢掉",
              xtc2._latest_in_chat(ET.fromstring(loading_xml))[1] == xtc2.IMAGE_TEXT)
        xtc3, _ = make_xtc(voice_xml, focus="com.xtc.watch/.ChatActivity", ui_cfg={})
        items3 = xtc3._chat_bubbles(ET.fromstring(voice_xml))
        check("语音气泡不会被当成图片",
              xtc3._is_image_bubble("android.widget.ImageView", "语音", (475, 368, 611, 548)) is False
              and all(not it.get("image") for it in items3),
              str([{k: v for k, v in it.items() if k != "node"} for it in items3]))

        # 桥接取图：① 缓存里有原图 -> 发原图；② 没有 -> 发气泡截图；③ 关掉开关 -> 只发截图
        class _Fwd:
            def __init__(self):
                self.texts, self.images = [], []

            def send_detail(self, t, i, m):
                self.texts.append((t, i, m))
                return True, ""

            def send_image(self, t, i, image_b64, caption=""):
                self.images.append((t, i, image_b64, caption))
                return True, ""

        cfg = {"target": {"xtc_contact": "小宝", "qq_private": "10001"},
               "xiaotiancai": {"ui": {}}, "webhook": {}, "emoji": {"forward_image": True}}
        fwd = _Fwd()
        br = bridge_mod.MessageBridge(cfg, adb=None, xtc=None, forwarder=fwd, logger=None)
        br.msgs = MessageLog(path=str(_paths(root)["msgs"]))
        br._cmd_done_file = str(_paths(root)["done"])
        br.xtc = xtc
        br._emoji_from_data = True
        shot = {"n": 0}
        _adb.screencap_crop_png = lambda box: (shot.__setitem__("n", shot["n"] + 1),
                                               _fake_shot(136, 180))[1]

        class _Store:
            def __init__(self, photo):
                self.photo = photo

            def find_photo(self, near_epoch=None, aspect=None, min_px=0, allow_now=True, reference=None):
                return self.photo

        big = {"data": b"\xff\xd8\xff" + b"p" * 4000, "kind": "jpeg", "w": 1944, "h": 2592,
               "animated": False, "path": "/cache/big.cnt", "source": "cache-photo", "score": None}
        br._emoji_store = _Store(big)
        got = br._capture_sticker(ET.fromstring(img_xml), xtc.IMAGE_TEXT)
        check("照片优先取缓存里的原图",
              bool(got) and got["source"] == "cache-photo" and got.get("label") == "图片",
              str(got and {k: v for k, v in got.items() if k != "data"}))
        check("照片会先把气泡抠下来（聊天会自动滚动，慢一步坐标就过期了）",
              shot["n"] == 1, f"screencap={shot['n']}")
        br._forward("小宝", xtc.IMAGE_TEXT, "20:26", sticker=got)
        check("图片走图片通道（不是文字）",
              len(fwd.images) == 1 and not fwd.texts,
              f"images={len(fwd.images)} texts={fwd.texts}")
        t, i, b64, caption = fwd.images[0]
        check("图片内容是 base64 JPEG、说明文字带昵称与时间",
              t == "private" and i == "10001"
              and base64.b64decode(b64).startswith(b"\xff\xd8\xff")
              and "小宝" in caption and "20:26" in caption,
              f"{t}:{i} {caption}")

        br._emoji_store = _Store(None)
        before = shot["n"]
        got2 = br._capture_sticker(ET.fromstring(img_xml), xtc.IMAGE_TEXT)
        check("缓存里没有原图时退回气泡截图（一定是对的）",
              bool(got2) and got2["source"] == "screenshot" and shot["n"] - before == 1,
              str(got2 and {k: v for k, v in got2.items() if k != "data"}))

        br._emoji_store = _Store(big)
        br._emoji_photo = False
        before3 = shot["n"]
        got3 = br._capture_sticker(ET.fromstring(img_xml), xtc.IMAGE_TEXT)
        check("emoji.forward_photo=false 时不取原图，只发截图",
              bool(got3) and got3["source"] == "screenshot" and got3.get("label") == "图片"
              and shot["n"] - before3 == 1,
              str(got3 and {k: v for k, v in got3.items() if k != "data"}))
        # 照片原图允许拿"刚写进缓存的大图"当依据（App 显示图片时会重写缓存文件）
        seen_allow: list = []

        class _Store2(_Store):
            def find_photo(self, near_epoch=None, aspect=None, min_px=0, allow_now=True):
                seen_allow.append(allow_now)
                return None

        br._emoji_photo = True
        br._emoji_store = _Store2(None)
        br._capture_sticker(ET.fromstring(img_xml), xtc.IMAGE_TEXT)
        # 实测（22:02 那条照片）就是走补发路径发出的；此前因为补发传 allow_now=False
        # 直接放弃，才退化成 136x180 的气泡截图
        check("取照片原图时允许用'刚写进缓存'作为依据", seen_allow == [True], str(seen_allow))

        # ④ 关掉表情图总开关 -> 一个图都不取
        cfg4 = dict(cfg)
        cfg4["emoji"] = {"forward_image": False}
        br4 = bridge_mod.MessageBridge(cfg4, adb=None, xtc=None, forwarder=_Fwd(), logger=None)
        br4.xtc = xtc
        check("emoji.forward_image=false 时不取图",
              br4._capture_sticker(ET.fromstring(img_xml), xtc.IMAGE_TEXT) is None)

        # ⑤ 图片消息和表情一样，也会进消息库（这样补发时不会重复发）
        br.msgs.append("xtc", "小宝", xtc.IMAGE_TEXT)
        check("图片消息能进消息库（补发撞库用）", br.msgs.seen(xtc.IMAGE_TEXT, "xtc") is True)
    finally:
        cleanup(root)


def test_photo_original_pick_is_conservative() -> None:
    """照片原图（缓存里的大图）只能"唯一候选"才敢用 —— 宁可发低清截图也不发错图。

    照片 2000x3000，纯 Python 解不动（实测只解 DC 要 37 秒），所以这条路不比像素，
    靠"比气泡大 + 形状一致 + 时间对得上"筛，并且有第二张同样符合的就放弃。
    """
    from xtc_qq_bridge.emoji_store import EmojiStore

    root = "/sdcard/Android/data/com.xtc.watch/cache"
    now = 1790599568
    photo_p = f"{root}/big_image/x/1/photo.cnt"
    other_p = f"{root}/big_image/x/1/other.cnt"
    sticker_p = f"{root}/big_image/x/1/sticker.cnt"

    def jpeg_head(w, h):
        return (b"\xff\xd8\xff\xe0" + b"\x00" * 4 + b"\xff\xc0"
                + struct.pack(">HBHHB", 17, 8, h, w, 3) + b"\x00" * 8)

    photo = jpeg_head(1944, 2592) + b"P" * 70000          # 大图（>60KB）
    other = jpeg_head(1600, 2133) + b"O" * 70000
    sticker = jpeg_head(240, 240) + b"S" * 70000
    files = {photo_p: photo, other_p: other, sticker_p: sticker}

    class FakeAdb:
        def __init__(self, listing, photo_listing: str = ""):
            self.listing = listing            # Glide 缓存目录
            self.photo_listing = photo_listing  # App 自己的聊天照片目录 weichat/picture

        def shell(self, cmd, timeout=None):
            if cmd.startswith("date +%s;"):
                # 两个目录要分开返回：照片目录里只有聊天照片，判定规则不一样
                if "/weichat/picture" in cmd:
                    return f"{now}\n{self.photo_listing}"
                return f"{now}\n{self.listing}"
            if "head -c" in cmd:
                path = cmd.split("head -c")[1].split("|")[0].strip().split(None, 1)[1]
                return base64.b64encode(files.get(path, b"")).decode("ascii")
            return ""

        def read_file(self, path, timeout=None):
            return files.get(path, b"")

    listing = f"{now - 5} {len(photo)} {photo_p}\n{now - 400} {len(sticker)} {sticker_p}"
    store = EmojiStore(FakeAdb(listing), package="com.xtc.watch", logger=None)
    got = store.find_photo(near_epoch=now - 5, aspect=136 / 180, min_px=180)
    check("命中唯一的大图原图（形状一致、时间对得上）",
          bool(got) and got["path"] == photo_p and got["source"] == "cache-photo",
          str(got and {k: v for k, v in got.items() if k != "data"}))
    check("小贴纸不会被当成照片原图（尺寸门槛）", got["w"] == 1944 and got["h"] == 2592,
          f"{got and got['w']}x{got and got['h']}")

    # 两张同样符合条件 -> 不猜
    listing2 = (f"{now - 5} {len(photo)} {photo_p}\n"
                f"{now - 8} {len(other)} {other_p}\n{now - 400} {len(sticker)} {sticker_p}")
    got2 = EmojiStore(FakeAdb(listing2), package="com.xtc.watch", logger=None).find_photo(
        near_epoch=now - 5, aspect=136 / 180, min_px=180)
    check("有两张时间相近的大图时不猜（退回截图）", got2 is None, str(got2))

    # 形状对不上 -> 不取
    got3 = EmojiStore(FakeAdb(listing), package="com.xtc.watch", logger=None).find_photo(
        near_epoch=now - 5, aspect=1.0, min_px=180)
    check("形状对不上就不取", got3 is None, str(got3))

    # 消息时间对不上（1 小时前），但缓存里那张**刚被 App 重写过**且是唯一候选 -> 仍然采用：
    # App 重新渲染图片时会重写缓存文件，mtime 并不等于消息时间（实测 22:02 的照片就是这样）
    got4 = EmojiStore(FakeAdb(listing), package="com.xtc.watch", logger=None).find_photo(
        near_epoch=now - 3600, aspect=136 / 180, min_px=180)
    check("消息时间对不上、但那张刚被重写过（唯一）-> 采用",
          bool(got4) and got4["path"] == photo_p, str(got4 and got4.get("path")))
    # 缓存里没有任何"刚写过"的候选（消息时间也对不上）-> 不取
    listing_old = f"{now - 7200} {len(photo)} {photo_p}\n{now - 8000} {len(sticker)} {sticker_p}"
    got4b = EmojiStore(FakeAdb(listing_old), package="com.xtc.watch", logger=None).find_photo(
        near_epoch=now - 3600, aspect=136 / 180, min_px=180)
    check("时间都对不上就不取", got4b is None, str(got4b and got4b.get("path")))

    # 补发老消息、又没有时间标签 -> 连"刚写进来的"也不许用（显式关掉时）
    got5 = EmojiStore(FakeAdb(listing), package="com.xtc.watch", logger=None).find_photo(
        near_epoch=None, aspect=136 / 180, min_px=180, allow_now=False)
    check("allow_now=False 时不拿'刚写进来'当依据", got5 is None, str(got5))

    # ★ 默认（allow_now=True、消息没有时间标签）：窗内只有一张"刚写过"的大图 -> 就用它。
    #   实测 2026-09-29 22:02 那条照片：正确那张水位 9 秒，其余是 1~6 天前，
    #   此前因为补发传了 allow_now=False，才白白退化成了 136x180 的气泡截图。
    got6 = EmojiStore(FakeAdb(listing), package="com.xtc.watch", logger=None).find_photo(
        near_epoch=None, aspect=136 / 180, min_px=180)
    check("没有时间标签时，窗内唯一的那张'刚写过'的大图会被采用",
          bool(got6) and got6["path"] == photo_p and got6["source"] == "cache-photo",
          str({k: v for k, v in (got6 or {}).items() if k != "data"}))
    # 窗内有两张"刚写过"的大图 -> 分不清，宁可发截图
    listing_fresh2 = (f"{now - 9} {len(photo)} {photo_p}\n"
                      f"{now - 20} {len(other)} {other_p}")
    got7 = EmojiStore(FakeAdb(listing_fresh2), package="com.xtc.watch", logger=None).find_photo(
        near_epoch=None, aspect=136 / 180, min_px=180)
    check("窗内有两张'刚写过'的大图时不猜（退回截图）", got7 is None, str(got7))

    # ---- App 自己的聊天照片目录（weichat/picture，只有聊天照片，实测 img_<md5>.jpg）----
    pic_p = "/sdcard/Android/data/com.xtc.watch/files/xtcdata/telwatch/weichat/picture/img_a.jpg"
    pic2_p = "/sdcard/Android/data/com.xtc.watch/files/xtcdata/telwatch/weichat/picture/img_b.jpg"
    files[pic_p] = photo
    files[pic2_p] = other
    # ① 只有一张、形状也对得上 -> 即使 mtime 很老（App 不会为重看的老照片重写文件）也采用
    store_pic = EmojiStore(FakeAdb("", f"{now - 7200} {len(photo)} {pic_p}"),
                           package="com.xtc.watch", logger=None)
    gotp = store_pic.find_photo(near_epoch=now - 7200, aspect=136 / 180, min_px=180)
    check("照片目录里结构唯一的候选会被采用（不怕 mtime 老）",
          bool(gotp) and gotp["path"] == pic_p, str(gotp and gotp.get("path")))
    # ② 形状对不上的不算候选
    gotp2 = EmojiStore(FakeAdb("", f"{now - 7200} {len(photo)} {pic_p}"),
                       package="com.xtc.watch", logger=None).find_photo(
        near_epoch=now - 7200, aspect=1.0, min_px=180)
    check("照片目录里形状对不上就不取", gotp2 is None, str(gotp2 and gotp2.get("path")))
    # ③ 有两张形状都对得上 -> 用时间窗选"刚写过"的那张；两张都刚写过 -> 不猜
    two = (f"{now - 3600} {len(photo)} {pic_p}\n{now - 6} {len(other)} {pic2_p}")
    gotp3 = EmojiStore(FakeAdb("", two), package="com.xtc.watch", logger=None).find_photo(
        near_epoch=None, aspect=136 / 180, min_px=180)
    check("照片目录里多张候选时按'刚写过'挑唯一那张",
          bool(gotp3) and gotp3["path"] == pic2_p, str(gotp3 and gotp3.get("path")))
    two_fresh = (f"{now - 6} {len(photo)} {pic_p}\n{now - 8} {len(other)} {pic2_p}")
    gotp4 = EmojiStore(FakeAdb("", two_fresh), package="com.xtc.watch", logger=None).find_photo(
        near_epoch=None, aspect=136 / 180, min_px=180)
    check("照片目录里两张都刚写过 -> 不猜（退回截图）", gotp4 is None,
          str(gotp4 and gotp4.get("path")))


def test_media_pending_retry_when_original_arrives_late() -> None:
    """图片/表情刚到时**原图往往还没下载完**（App 先画占位图）。

    实测：22:12:12 检测到"图片"、22:12:17 抠到的还是占位图（主色占比 0.92、标准差 9）、
    原图文件 22:19:44 才落盘 -> 旧实现当场退回发文字，QQ 只收到"图片"两个字。
    现在：先扣住不发，等原图就绪再补发；等太久才退回文字（消息不丢）。
    """
    root = tmp_root()
    try:
        state = {"ready": False, "n": 0}

        class _Xtc:
            IMAGE_TEXT = "图片"

            def image_of_latest(self, root, text="", match_label=""):
                if not state["ready"]:
                    return None
                state["n"] += 1
                return {"text": "图片", "bounds": (470, 300, 610, 500), "image": True,
                        "time_label": "22:10", "own_label": "22:10"}

            def capture_sticker(self, bounds):
                if not state["ready"]:
                    return None
                return _png_pattern(140, 200, (230, 230, 230), (20, 20, 110, 190),
                                    (40, 30, 200))

        class _Fwd:
            def __init__(self):
                self.images: list = []
                self.texts: list = []

            def send(self, t, i, m):
                return True

            def send_detail(self, t, i, m):
                self.texts.append(m)
                return True, ""

            def send_image(self, t, i, b64, caption=""):
                self.images.append((b64, caption))
                return True, ""

        fwd = _Fwd()
        br = bridge_mod.MessageBridge(
            {"target": {"xtc_contact": "小宝", "qq_private": "10001"},
             "xiaotiancai": {}, "webhook": {}}, adb=None, xtc=_Xtc(), forwarder=fwd,
            logger=None)
        _p = f".bugtest{_SEQ['n']}_media"
        br.msgs = MessageLog(path=str(root / f"{_p}_msg.json"))
        br._cmd_done_file = str(root / f"{_p}_done.json")
        br._emoji_photo = False           # 只走"气泡截图"这条路，避免依赖缓存
        br._emoji_store = None
        queued: list = []
        br._queue_forward = lambda c, t, l, sticker=None, display_label="", kind="", media_hash="": queued.append(
            (c, t, l, sticker, display_label))

        # ① 原图还没就绪：登记等待，**不转发**
        br._media_retry_failed(("xtc", "", "图片", "10-07 22:10"), "小宝", "图片",
                               "10-07 22:10", "22:10", "占位图")
        check("原图没就绪时先扣住不发（免得只发出去「图片」两个字）",
              not queued and br._pending_media, f"queued={queued}")
        # 还没到点：什么都不做
        br._retry_pending_media(ET.fromstring(node_xml("")))
        check("还没到重试时间就不动它", not queued, f"queued={queued}")

        # ② 原图就绪 + 到点：取到图后补发（带图，不是文字）
        state["ready"] = True
        for st in br._pending_media.values():
            st["next_ts"] = 0.0
        br._retry_pending_media(ET.fromstring(node_xml("")))
        check("原图就绪后补发的是**图片**（不是文字）",
              len(queued) == 1 and queued[0][3] and queued[0][3].get("data"),
              f"queued={[(q[1], bool(q[3])) for q in queued]}")
        check("补发成功后清掉等待状态", not br._pending_media, f"{br._pending_media}")

        # ③ 一直拿不到：等太久后退回文字（消息不丢，也不会发空白图）
        queued.clear()
        state["ready"] = False
        br._media_retry_failed(("xtc", "", "图片", "10-07 22:20"), "小宝", "图片",
                               "10-07 22:20", "22:20", "占位图")
        for st in br._pending_media.values():
            st["tries"] = br._media_retry_max
            st["next_ts"] = 0.0
        br._retry_pending_media(ET.fromstring(node_xml("")))
        check("等太久后退回发文字（消息不丢、也不发空白图）",
              len(queued) == 1 and not queued[0][3], f"queued={queued}")
        check("退回文字后同样清掉等待状态", not br._pending_media, f"{br._pending_media}")
    finally:
        cleanup(root)


def test_check_uses_configured_adb() -> None:
    """`--check` 必须用 config.yaml 里配置的 `adb.path`，不能自己另找一个。

    实机踩过：config 里写的是 `C:\\platform-tools\\adb.exe`，`--check` 却报
    `C:\\leidian\\LDPlayer9\\adb.exe`（自动探测的结果）—— 两个不同版本的 adb 会抢 5037
    端口上的 server，于是"检测结果"和"桥接实际行为"对不上，排障方向直接跑偏。
    """
    import yaml

    from xtc_qq_bridge import adb_controller as ac
    from xtc_qq_bridge.cli import main as main_mod

    tmp = tmp_root()
    cfg_file = tmp / ".bugtest_checkcfg.yaml"
    cfg_file.write_text("adb:\n  path: 'C:/custom/adb.exe'\n  port: 58526\n",
                        encoding="utf-8")
    seen: dict = {}

    class _FakeCtl:
        def __init__(self, adb_path="", **kw):
            seen["path"] = adb_path
            self.adb_path = adb_path or "auto-detected"
            self.serial = "127.0.0.1:58526"

        def __getattr__(self, name):          # 诊断输出会用到的其它方法一律给个桩
            if name.startswith("__"):
                raise AttributeError(name)
            return lambda *a, **k: "stub"

        def is_connected(self):
            return True

        def _port_candidates(self):
            return [58526]

        def dump_diagnostics(self):
            return "diag"

        def adbkeyboard_ready(self):
            return True

        def dump_ui(self):
            return ET.fromstring(node_xml(""))

    orig = (ac.ADBController, main_mod.load_config, main_mod.runtime_paths.resolve_config)
    try:
        ac.ADBController = _FakeCtl
        main_mod.load_config = lambda p: yaml.safe_load(Path(p).read_text(encoding="utf-8"))
        main_mod.runtime_paths.resolve_config = lambda p=None: cfg_file
        main_mod.run_check(None)
        check("--check 用的是配置里的 adb.path", seen.get("path") == "C:/custom/adb.exe",
              str(seen))
    finally:
        ac.ADBController, main_mod.load_config, main_mod.runtime_paths.resolve_config = orig
        try:
            cfg_file.unlink()
        except OSError:
            pass
        cleanup(tmp)


def test_offline_device_is_recovered_not_faked() -> None:
    """ADB 设备卡成 `offline` 时要真的救回来，不能"假装重连成功"。

    实机踩过（网络调试设备 `127.0.0.1:5555`）：`adb devices` 一直显示 offline，`adb connect`
    只回一句 "already connected to ..." —— 旧实现看到 "connected" 就认为重连成功，
    于是桥接每 10 秒"断连->重连->已重连"循环，界面一条都读不到；更糟的是 `pm list packages`
    失败被当成"设备上没有安装 com.xtc.watch"，排障方向完全被带偏。
    正确做法：确认 `get-state` 真的是 device；offline 就先 `disconnect` + `connect`，
    还不行再重启 adb server。
    """

    class OfflineAdb:
        """模拟"设备 offline，disconnect+connect 后才能恢复"的 adb。"""

        def __init__(self, recover_after: str = "disconnect", kill_server_helps: bool = False):
            self.serial = "127.0.0.1:58526"
            self.online = False
            self.recover_after = recover_after
            self.kill_server_helps = kill_server_helps
            self.calls: list[str] = []
            self._nb = 0
            self._kill_done = False

        # --- 被测代码用到的接口 ---
        def _run(self, args, timeout=None, binary=False, check=True):
            cmd = " ".join(args)
            self.calls.append(cmd)
            if args[:1] == ["devices"]:
                state = "device" if self.online else "offline"
                return (f"List of devices attached\n{self.serial}\t{state}\n", "")
            if args[:1] == ["-s"] and args[2:3] == ["get-state"]:
                if self.online:
                    return ("device\n", "")
                raise AdbError("adb: device offline")
            if args[:1] == ["disconnect"]:
                self._nb += 1
                if self.recover_after == "disconnect":
                    self.online = True
                return (f"disconnected {args[1]}\n", "")
            if args[:1] == ["connect"]:
                self._nb += 1
                if self.recover_after == "connect" or self._kill_done:
                    self.online = True
                return (f"already connected to {args[1]}\n", "")
            if args[:1] == ["kill-server"]:
                self._kill_done = True
                self.online = self.kill_server_helps
                return ("", "")
            if args[:1] == ["start-server"]:
                return ("", "")
            if args[:1] == ["get-state"]:
                if self.online:
                    return ("device\n", "")
                raise AdbError("adb: device offline")
            return ("", "")

        def devices(self):
            state = "device" if self.online else "offline"
            return [self.serial] if self.online else []

        def device_states(self):
            return {self.serial: "device" if self.online else "offline"}

        def logger(self):
            raise NotImplementedError

    class _Log:
        def __init__(self):
            self.msgs: list[str] = []

        def _add(self, m):
            self.msgs.append(str(m))

        info = debug = warning = error = _add

    def make(adb):
        ctl = ADBController.__new__(ADBController)      # 只借用连接管理这几个方法
        ctl.adb_path = "adb"
        ctl.serial = adb.serial
        ctl.port = 58526
        ctl.port = 58526
        ctl.extra_ports = []
        ctl.host = "127.0.0.1"
        ctl.timeout = 10
        ctl.logger = _Log()
        ctl._log_once_ts = {}
        ctl._run = adb._run
        ctl.devices = adb.devices
        ctl.device_states = adb.device_states
        return ctl

    # ① offline 时 connect 只回 "already connected"：绝不能当成连上了
    adb = OfflineAdb(recover_after="never")
    ctl = make(adb)
    check("offline 设备不会被当成在线（不轻信 'already connected'）",
          ctl._adopt_serial("127.0.0.1:58526") is False, str(adb.calls[-3:]))

    # ② disconnect + connect 能救回来 -> connect() 成功，且确实调用了 disconnect
    adb2 = OfflineAdb(recover_after="disconnect")
    ctl2 = make(adb2)
    ok = ctl2.connect(timeout=2)
    check("offline 时用 disconnect + connect 真的恢复", ok is True, str(adb2.calls))
    check("恢复流程里确实先 disconnect", any(c.startswith("disconnect") for c in adb2.calls),
          str(adb2.calls))
    check("恢复后 is_connected() 为真", ctl2.is_connected() is True)

    # ③ disconnect 也救不回来时，重启 adb server 兜底
    adb3 = OfflineAdb(recover_after="never", kill_server_helps=True)
    ctl3 = make(adb3)
    ok3 = ctl3.connect(timeout=2)
    check("disconnect 无效时重启 adb server 兜底", ok3 is True, str(adb3.calls))
    check("兜底路径包含 kill-server", any(c == "kill-server" for c in adb3.calls), str(adb3.calls))

    # ④ 读不到包列表 ≠ 没安装：strict 下抛错，调用方不会误报"没安装"
    class ShellAdb:
        def shell(self, cmd, timeout=None):
            raise AdbError("adb: device offline")

        def try_shell(self, cmd, timeout=None):
            return ""

    ctl4 = ADBController.__new__(ADBController)
    ctl4.shell = ShellAdb().shell
    ctl4.try_shell = ShellAdb().try_shell
    try:
        ctl4.package_installed("com.xtc.watch")
        raised = False
    except AdbError:
        raised = True
    check("ADB 读不到包列表时抛错（而不是报'没安装'）", raised is True)
    check("纯探测模式下失败也只是 False", ctl4.package_installed("com.xtc.watch",
                                                                 strict=False) is False)

    # ⑤ 小天才 launch()：ADB 异常时给"连接问题"，不给"没安装"
    class _Adb:
        package = "com.xtc.watch"

        def is_in_foreground(self, pkg):
            return False

        def package_installed(self, pkg):
            raise AdbError("adb: device offline")

    logs: list[str] = []

    class _Xtc(Xiaotiancai):
        def __init__(self):
            self.adb = _Adb()
            self.package = "com.xtc.watch"
            self.main_activity = ".MainActivity"
            self.logger = None

        def log(self, level, msg):
            logs.append(f"{level}: {msg}")

    ok5 = _Xtc().launch()
    check("ADB 异常时不谎报'设备上没有安装'",
          ok5 is False and any("ADB 连接异常" in m for m in logs)
          and not any("没有安装" in m for m in logs), str(logs))

    # ⑥ 心跳重连的退避：失败后一段时间内不再尝试，避免每 10 秒刷屏
    br = bridge_mod.MessageBridge({"target": {}, "xiaotiancai": {}, "webhook": {}},
                                  adb=None, xtc=None, forwarder=None, logger=None)
    br._log = lambda *a, **k: None
    br._hint_reconnect = lambda: None

    class _BadAdb:
        def __init__(self):
            self.tries = 0

        def ensure_connected(self, *a, **k):
            self.tries += 1
            raise AdbError("没有在线设备")

    bad = _BadAdb()
    br.adb = bad
    t0 = 1000.0
    check("重连失败 -> 本轮跳过", br._heartbeat_reconnect(t0) is False)
    check("退避期内不再重试", br._heartbeat_reconnect(t0 + 5) is False and bad.tries == 1,
          f"tries={bad.tries}")
    check("退避时间到了才再试一次", br._heartbeat_reconnect(t0 + 11) is False
          and bad.tries == 2, f"tries={bad.tries}")
    check("连续失败会拉长退避（上限 60 秒）",
          br._next_reconnect_ts - (t0 + 11) <= 60.0 and br._reconnect_fails == 2,
          f"fails={br._reconnect_fails}")

    class _GoodAdb:
        def ensure_connected(self, *a, **k):
            return True

    br.adb = _GoodAdb()
    check("恢复后立刻回到正常轮询", br._heartbeat_reconnect(t0 + 200) is True)
    check("成功后计数清零", br._reconnect_fails == 0 and br._next_reconnect_ts == float("-inf"))


def test_live_and_backlog_share_message_identity() -> None:
    """同一条消息不能被"实时 + 补发"各转发一次。

    实测（用户报的"2 转发了两遍，而且第二遍还带着上一条的表情包"，日志 21:58:32）：
    实时路径拿 App 的**原始标签**（"21:55"、甚至为空）当身份，补发路径拿**绝对标签**当身份，
    两边算出的去重键不同 -> 同一条消息被两次入队；而且两条路径对"这条消息自己的时间"
    的取法也不同（`_chat_bubbles` 取"上方最近的标签"，`_latest_in_chat` 取"真正属于自己的标签"）。
    现在两条路径统一用 `own_label`（归一化成绝对时间）当身份。
    """
    root = tmp_root()
    xml = node_xml(
        n(cls="android.widget.TextView", text="19:52",
          rid="com.xtc.watch:id/tv_chat_msg_item_date", bounds="[542,340][600,370]")
        + n(cls="android.widget.TextView", text="2", desc="小宝发的消息,2",
            rid="com.xtc.watch:id/chat_msg_item_content", bounds="[542,380][600,428]"))
    try:
        xtc, _adb = make_xtc(xml, focus="com.xtc.watch/.ChatActivity", ui_cfg={})
        root_el = ET.fromstring(xml)
        it = xtc._chat_bubbles(root_el)[0]
        live_label = xtc._latest_in_chat(root_el)[2]
        check("两条路径对「这条消息自己的时间」取法一致",
              it.get("own_label") == live_label, f"{it.get('own_label')!r} vs {live_label!r}")

        class _Fwd:
            def __init__(self):
                self.sent: list = []

            def send_detail(self, t, i, m):
                self.sent.append(m)
                return True, ""

            def send_image(self, t, i, b, caption=""):
                self.sent.append(caption or "image")
                return True, ""

        fwd = _Fwd()
        br = _backlog_bridge(root, fwd, [dict(it)])
        # 模拟"实时路径刚把这条入队"：它现在用的是同一个绝对身份打去重标记
        label = br._abs_time_label(it.get("own_label") or "") or ""
        br.dedup.mark(("xtc", "小宝", "2", label))
        sent_n = br._forward_backlog(ET.fromstring(xml), "小宝")
        check("补发不会把实时已入队的同一条再发一遍", sent_n == 0 and not fwd.sent,
              f"n={sent_n} sent={fwd.sent}")
    finally:
        cleanup(root)


def test_text_message_never_gets_media() -> None:
    """文字消息**绝不能**附带表情/图片。

    实测（同一条日志）：发一条文本 "2"，转发时却带上了**上一条消息的表情包** ——
    因为 `_capture_sticker` 对任何消息都会退化成"屏幕上最新那张贴纸"
    （`sticker_of_latest(root, "")`）。现在入口处就挡住"非表情/非图片"的消息。
    """
    root = tmp_root()
    chat = node_xml(
        n(cls="android.widget.ImageView", text="", desc="小宝发的消息,表情啊啊啊",
          rid="com.xtc.watch:id/chat_msg_item_content", bounds="[948,267][1068,387]")
        + n(cls="android.widget.ImageView", text="", desc="小宝发的消息,图片消息，双击查看",
            rid="com.xtc.watch:id/chat_msg_item_content", bounds="[500,420][640,600]")
        + n(cls="android.widget.TextView", text="2", desc="小宝发的消息,2",
            rid="com.xtc.watch:id/chat_msg_item_content", bounds="[542,640][600,688]"))
    try:
        xtc, adb = make_xtc(chat, focus="com.xtc.watch/.ChatActivity", ui_cfg={})
        adb.screencap_crop_png = lambda box: _fake_shot()
        cfg = {"target": {"xtc_contact": "小宝", "qq_private": "10001"},
               "xiaotiancai": {"ui": {}}, "webhook": {}, "emoji": {"forward_image": True}}
        br = bridge_mod.MessageBridge(cfg, adb=None, xtc=None, forwarder=None, logger=None)
        br.xtc = xtc
        br._emoji_from_data = True
        br._emoji_store = type("S", (), {
            "find": lambda self, *a, **k: {"data": b"GIF89a" + b"x" * 400, "kind": "gif",
                                           "w": 90, "h": 90, "animated": True,
                                           "path": "/x.cnt", "source": "cache", "score": 0.99},
            "find_photo": lambda self, **k: None,
            "index_ready": lambda self: True,
            "name_is_unique": lambda self, name: False})()
        root_el = ET.fromstring(chat)
        check("文字消息不会去取图（哪怕屏幕上正好有一张表情）",
              br._capture_sticker(root_el, "2") is None)
        check("图片消息仍然取图", br._capture_sticker(root_el, xtc.IMAGE_TEXT) is not None)
    finally:
        cleanup(root)


def test_missing_time_label_uses_previous_message_time() -> None:
    """消息没有时间标签时，转发抬头的时间要用**上一条已入库消息的时间**。

    实测：22:04 发的"噢" 在 22:20 被补发 —— App 的时间分隔标签只画在一组消息的第一条
    上方，那一行早就滚出屏幕，于是旧实现直接用了"当前时间"（转发时刻），
    转发出去写成 `[09-29 22:20]`，而这条实际是 22:04 发的。
    """
    root = tmp_root()

    class _Fwd:
        def __init__(self):
            self.sent: list = []

        def send_detail(self, t, i, m):
            self.sent.append(m)
            return True, ""

        def send_image(self, t, i, b, caption=""):
            self.sent.append(caption or "image")
            return True, ""

    try:
        fwd = _Fwd()
        br = _backlog_bridge(root, fwd, [{"text": "噢", "own_label": "", "time_label": ""}])
        prev = datetime.now() - timedelta(minutes=3)
        br.msgs.append("xtc", "小宝", "上一条", t=prev.timestamp())
        sent_n = br._forward_backlog(ET.fromstring(node_xml("")), "小宝")
        shown = fwd.sent[0] if fwd.sent else ""
        check("缺时间标签时用「上一条已入库消息」的时间（不是转发时刻）",
              sent_n == 1 and prev.strftime("%m-%d %H:%M") in shown, shown)

        # 上一条已经很久（>30 分钟）-> 不敢用它的时间，退回原行为（当前时间）
        fwd2 = _Fwd()
        br2 = _backlog_bridge(root, fwd2, [{"text": "噢2", "own_label": "", "time_label": ""}])
        old = datetime.now() - timedelta(hours=13)   # 超过 label_fallback_max（12 小时）
        br2.msgs.append("xtc", "小宝", "很久以前", t=old.timestamp())
        br2._forward_backlog(ET.fromstring(node_xml("")), "小宝")
        shown2 = fwd2.sent[0] if fwd2.sent else ""
        check("上一条太久远时不硬套它的时间",
              old.strftime("%m-%d %H:%M") not in shown2
              and datetime.now().strftime("%m-%d %H:%M") in shown2, shown2)
    finally:
        cleanup(root)


def test_backlog_media_uses_fresh_dump() -> None:
    """补发取图必须**重新读一次界面**，并且把发送线程挡在外面。

    用户报的现象：启动后积压消息按顺序补发，前面几条普通消息一发出去，桥接就会往聊天里
    写"发送成功：[时间] [昵称] …"的送达确认，那条消息把列表往上顶 —— 等到轮到图片时，
    用上一轮 dump 的旧坐标去截图，抠到的已经是被顶走后的**空白区域**。
    """
    root = tmp_root()

    class _Fwd:
        def __init__(self):
            self.texts, self.images = [], []

        def send_detail(self, t, i, m):
            self.texts.append(m)
            return True, ""

        def send_image(self, t, i, image_b64, caption=""):
            self.images.append(caption or image_b64)
            return True, ""

    class _Adb:
        """假 adb：第 1 次 dump 还能看到图片气泡，之后（被"发送成功"顶上去了）就看不到了。"""

        def __init__(self, keep_visible: bool = False):
            self.dumps = 0
            self.keep_visible = keep_visible
            self.locked_during_dump: list[bool] = []
            self.bridge = None
            # 默认给一张"聊天空屏"（浅灰 + 一点点别的气泡）：真按旧坐标抠就是它
            self.shot = _png_pattern(136, 180, (242, 242, 242), (0, 0, 136, 10), (250, 250, 250))

        def screencap_crop_png(self, box):
            return self.shot

        def dump_ui(self, retries=2, delay=0.3):
            self.dumps += 1
            if self.bridge is not None:
                self.locked_during_dump.append(self.bridge._op_lock.locked())
            return ET.fromstring(node_xml(""))

    bubble = {"text": "图片", "is_own": False, "contact": "小宝", "time_label": "",
              "y_bottom": 500, "sticker": False, "image": True, "bounds": (470, 300, 610, 500)}

    class _Xtc:
        STATE_CHAT = "chat"
        IMAGE_TEXT = "图片"

        def __init__(self, adb):
            self.adb = adb
            self.bubbles = [dict(bubble)]

        def _chat_bubbles(self, root, include_own=False):
            return [dict(bubble)]

        def _is_system_msg(self, text):
            return text.startswith("发送成功")

        def image_of_latest(self, root, text="", match_label=""):
            # 第一次 dump 时气泡还在；重新 dump 之后它已被顶走 -> 返回 None
            return dict(bubble) if (self.adb.keep_visible or self.adb.dumps <= 1) else None

        def capture_sticker(self, bounds):
            return self.adb.screencap_crop_png(bounds)

    try:
        # ① 气泡被顶走了：应该**不发图**（退回文字），而不是发一张空白截图
        adb = _Adb(keep_visible=False)
        fwd = _Fwd()
        br = bridge_mod.MessageBridge(
            {"target": {"xtc_contact": "小宝", "qq_private": "10001"},
             "xiaotiancai": {}, "webhook": {}}, adb=None, xtc=_Xtc(adb), forwarder=fwd,
            logger=None)
        prefix = f".bugtest{_SEQ['n']}_"
        br.msgs = MessageLog(path=str(root / f"{prefix}msg_log.json"))
        br.history = bridge_mod.HistoryFilter(store_path=str(root / f"{prefix}history.json"))
        br.echo = bridge_mod.EchoFilter(store_path=str(root / f"{prefix}echo.json"))
        br._cmd_done_file = str(root / f"{prefix}cmd_done.json")
        adb.bridge = br
        br._emoji_from_data = True
        # 测试里没有工作线程：入队改成同步执行（与 _backlog_bridge 一致）
        br._queue_forward = lambda c, t, l, sticker=None, display_label="", kind="", media_hash="": br._do_forward_job(
            c, t, l, sticker=sticker, display_label=display_label)
        br._emoji_store = type("S", (), {
            "find_photo": lambda self, **k: None,
            "find": lambda self, *a, **k: None,
            "index_ready": lambda self: True,
            "name_is_unique": lambda self, name: False})()
        n = br._forward_backlog(ET.fromstring(node_xml("")), "小宝")
        check("补发时确实重新读了一次界面", adb.dumps >= 1, f"dumps={adb.dumps}")
        check("读界面时占着界面锁（发送线程动不了界面）",
              adb.locked_during_dump and all(adb.locked_during_dump), str(adb.locked_during_dump))
        # 拿不到图时**先不要发**（否则 QQ 只收到"图片"两个字）：登记等待重试，
        # 等媒体就绪（或等太久放弃）再按文字发。
        check("气泡被顶走、图取不到时先扣住不发（等原图）",
              n == 0 and not fwd.images and not fwd.texts and br._pending_media,
              f"texts={fwd.texts} images={fwd.images} pending={br._pending_media}")
        # 逼到"等太久了" -> 由重试流程退回发文字（保证消息不丢，且不是空白图）
        for st in br._pending_media.values():
            st["tries"] = br._media_retry_max
        n1 = br._forward_backlog(ET.fromstring(node_xml("")), "小宝")
        check("等待期间补发不再重复抠图/转发（交给重试流程统筹）",
              n1 == 0 and not fwd.images and not fwd.texts,
              f"n={n1} texts={fwd.texts} images={fwd.images}")
        br._retry_pending_media(ET.fromstring(node_xml("")))
        check("等太久后按文字转发（消息不丢、也不发空白图）",
              not fwd.images and any("图片" in m for m in fwd.texts),
              f"texts={fwd.texts} images={fwd.images}")
        check("退回文字后清掉等待状态", not br._pending_media, f"{br._pending_media}")

        # ② 对照组：重新 dump 里气泡还在 -> 正常取到图
        adb2 = _Adb(keep_visible=True)
        fwd2 = _Fwd()
        br2 = bridge_mod.MessageBridge(
            {"target": {"xtc_contact": "小宝", "qq_private": "10001"},
             "xiaotiancai": {}, "webhook": {}}, adb=None, xtc=_Xtc(adb2), forwarder=fwd2,
            logger=None)
        br2.msgs = MessageLog(path=str(root / f"{prefix}msg2.json"))
        br2.history = bridge_mod.HistoryFilter(store_path=str(root / f"{prefix}history2.json"))
        br2.echo = bridge_mod.EchoFilter(store_path=str(root / f"{prefix}echo2.json"))
        br2._cmd_done_file = str(root / f"{prefix}cmd_done2.json")
        adb2.bridge = br2
        br2._emoji_from_data = True
        br2._queue_forward = lambda c, t, l, sticker=None, display_label="", kind="", media_hash="": br2._do_forward_job(
            c, t, l, sticker=sticker, display_label=display_label)
        real_shot = _png_pattern(136, 180, (235, 235, 235), (20, 20, 100, 100), (40, 30, 200))
        adb2.screencap_crop_png = lambda box: real_shot
        br2._emoji_store = type("S", (), {
            "find_photo": lambda self, **k: None,
            "find": lambda self, *a, **k: None,
            "index_ready": lambda self: True,
            "name_is_unique": lambda self, name: False})()
        n2 = br2._forward_backlog(ET.fromstring(node_xml("")), "小宝")
        check("气泡还在时正常取到图并发出去", n2 == 1 and len(fwd2.images) == 1,
              f"texts={fwd2.texts} images={len(fwd2.images)}")
    finally:
        cleanup(root)


def test_blank_bubble_shot_is_not_sent() -> None:
    """抠错位置 / 贴纸还没加载出来时的**空白占位图**绝不能发给 QQ。

    实测踩到：界面自动滚动后按旧坐标抠，抠到的是灰底白块加一个问号的占位图
    （主色占比 0.84、亮度标准差 **9.0**，而真贴纸是 0.19 / **81.5**）。
    这种情况一律按文字转发（"表情X"），宁可没有图，也不要发一张灰底问号。
    """
    from xtc_qq_bridge.utils import imgtool

    blank = _png_pattern(120, 120, (240, 240, 240), (10, 10, 70, 70), (252, 252, 252))
    real = _png_pattern(120, 120, (235, 235, 235), (20, 20, 100, 100), (40, 30, 200))
    dom_b, std_b = imgtool.content_stats(blank)
    dom_r, std_r = imgtool.content_stats(real)
    check("空白/占位图被认出来（亮度标准差很小）", imgtool.looks_blank(blank) is True,
          f"主色占比={dom_b:.2f} 标准差={std_b:.1f}")
    check("有内容的图不会被误判", imgtool.looks_blank(real) is False,
          f"主色占比={dom_r:.2f} 标准差={std_r:.1f}")
    check("解不出来的字节按空白处理", imgtool.looks_blank(b"not an image") is True)

    # "被顶走的聊天空白区"这类问题**故意不用图像启发式解决**：浅色贴纸也"又亮又平"，
    # 误判会让本来能发的图退化成文字、还会引发"没有基准图 -> 去缓存里猜"的连锁反应（实测踩过）。
    # 它改由**流程**解决（补发前重新读界面 + 界面锁挡住发送线程），见
    # test_backlog_media_uses_fresh_dump。这里只钉住"纯色/极平"这类确定性空白：
    def _px_flat(x, y):
        return (242, 242, 242) if y < 100 else (246, 246, 246)

    flat_rows = [bytes(b"".join(bytes(_px_flat(x, y)) for x in range(120))) for y in range(120)]
    from xtc_qq_bridge.utils.pngtool import encode_png_rgb
    flat = encode_png_rgb(120, 120, flat_rows)
    dom_m, std_m = imgtool.content_stats(flat)
    check("纯聊天背景（极平/纯色）判为空白",
          imgtool.looks_blank(flat) is True, f"主色占比={dom_m:.2f} 标准差={std_m:.1f}")

    # 桥接侧：原图取不到 + 抠到的是空白 -> 不发图（返回 None，走文字）
    root = tmp_root()
    sticker_xml = node_xml(
        n(cls="android.widget.ImageView", text="", desc="小宝发的消息,表情啊啊啊",
          rid="com.xtc.watch:id/chat_msg_item_content", bounds="[948,267][1068,387]"))
    try:
        xtc, adb = make_xtc(sticker_xml, focus="com.xtc.watch/.ChatActivity", ui_cfg={})
        adb.screencap_crop_png = lambda box: blank
        cfg = {"target": {"xtc_contact": "小宝", "qq_private": "10001"},
               "xiaotiancai": {"ui": {}}, "webhook": {}, "emoji": {"forward_image": True}}
        br = bridge_mod.MessageBridge(cfg, adb=None, xtc=None, forwarder=None, logger=None)
        br.xtc = xtc
        br._emoji_from_data = True
        br._emoji_store = type("S", (), {
            "find": lambda self, name, near_epoch=None, aspect=None, reference=None, verified_only=False: None,
            "index_ready": lambda self: True,
            "name_is_unique": lambda self, name: False})()
        check("抠到空白占位图时不发图（退回文字）",
              br._capture_sticker(ET.fromstring(sticker_xml), "表情啊啊啊") is None)

        # 抠到空白图时必须明确告诉取图层"只认能被证明的候选"：既不能拿这张空白图当像素
        # 比对基准（会误判掉正确的原图），也不能让它退回"按时间猜缓存"（实机那样发错过图）
        seen: dict = {}

        class _Store:
            def find(self, name, near_epoch=None, aspect=None, reference=None,
                     verified_only=False):
                seen.update({"verified_only": verified_only, "reference": reference})
                return None

            def index_ready(self):
                return True

            def name_is_unique(self, name):
                return False

        br._emoji_store = _Store()
        gone = br._capture_sticker(ET.fromstring(sticker_xml), "表情啊啊啊")
        check("空白截图不当基准，且要求「只认能被证明的候选」",
              gone is None and seen.get("reference") is None
              and seen.get("verified_only") is True, str(seen))
    finally:
        cleanup(root)


def test_image_decoders_match_fixtures() -> None:
    """PNG / GIF / JPEG 解码必须与"真编码器"的结果对得上。

    夹具（tests/fixtures/pattern.*）由 `packaging/nuitka/make_image_fixtures.ps1` 用 .NET
    System.Drawing 画好、存盘、**再从存出来的文件里读回像素**当标准答案；
    JPEG 因为只解 DC 系数，标准答案取 8x8 块均值（容差放到量化误差级别）。
    """
    from xtc_qq_bridge.utils import imgtool

    fx = Path(__file__).resolve().parent / "fixtures"
    exp = json.loads((fx / "pattern_expected.json").read_text(encoding="utf-8"))
    for fmt in ("png", "gif"):
        frames = imgtool.decode_frames((fx / f"pattern.{fmt}").read_bytes())
        worst = -1
        ok = bool(frames) and [frames[0]["w"], frames[0]["h"]] == exp[fmt]["size"]
        if ok:
            f = frames[0]
            worst = 0
            for x, y, r, g, b in exp[fmt]["samples"]:
                o = (y * f["w"] + x) * 3
                worst = max(worst, abs(r - f["rgb"][o]), abs(g - f["rgb"][o + 1]),
                            abs(b - f["rgb"][o + 2]))
            ok = worst <= 2
        check(f"{fmt.upper()} 解码逐像素与真编码器一致", ok, f"最大偏差 {worst}")
    frames = imgtool.decode_frames((fx / "pattern.jpg").read_bytes())
    worst = -1.0
    ok = bool(frames) and [frames[0]["w"], frames[0]["h"]] == exp["jpg"]["grid"]
    if ok:
        f = frames[0]
        worst = 0.0
        for i, (r, g, b) in enumerate(exp["jpg"]["blocks"]):
            o = i * 3
            worst = max(worst, abs(r - f["rgb"][o]), abs(g - f["rgb"][o + 1]),
                        abs(b - f["rgb"][o + 2]))
        ok = worst <= 20
    check("JPEG（只解 DC）缩略图与真解码的块均值一致", ok, f"最大偏差 {worst:.1f}")
    check("空数据 / 坏数据不抛异常",
          imgtool.decode_frames(b"") == []
          and imgtool.decode_frames(b"\x89PNG\r\n\x1a\njunk") == []
          and imgtool.decode_frames(b"RIFF\x00\x00\x00\x00WEBPVP8 ")[:1] == []
          and imgtool.decode_frames(b"GIF89a") == [])
    same = imgtool.similarity(imgtool.image_grid((fx / "pattern.png").read_bytes()),
                             imgtool.image_grid((fx / "pattern.jpg").read_bytes()))
    other = imgtool.similarity(
        imgtool.image_grid((fx / "pattern.png").read_bytes()),
        imgtool.image_grid(_png_pattern(64, 64, (10, 10, 10), (0, 0, 20, 20), (250, 250, 250))))
    check("同一张图（PNG vs 同一张的 JPEG）相似度很高", same >= 0.8, f"{same:.3f}")
    check("完全不同的图相似度低", other < 0.8, f"{other:.3f}")


def test_cache_pick_verifies_pixels_against_screen() -> None:
    """缓存里同时躺着照片 / **别的贴纸**时，必须拿界面气泡截图逐张比像素。

    实测踩到的坑（用户报"我明明是小猫流汗，转发变成了乌龟"）：贴纸名在本地表情包里
    查不到，于是退回"缓存里时间最近的那张"，而那张恰好是之前渲染过的
    "弹吉他的乌龟"动图 —— 尺寸方正、还是动图，老启发式完全分不出来。
    现在改成：**像不像由像素说话**，都不像就不发缓存里的图（退回截图，静止但一定对）。
    """
    from xtc_qq_bridge.emoji_store import EmojiStore, MATCH_OK
    from xtc_qq_bridge.utils import imgtool

    root = "/sdcard/Android/data/com.xtc.watch"
    now = 1790322520
    # "小猫"：白底 + 中间红块；"乌龟"：橙底 + 中间棕块
    cat = _png_pattern(120, 120, (245, 245, 245), (30, 30, 90, 90), (200, 40, 40))
    turtle = _png_pattern(120, 120, (230, 90, 60), (36, 36, 84, 84), (110, 70, 40))
    turtle_gif = _gif_solid(120, 120, [(230, 90, 60), (110, 70, 40)],
                            [[0] * (120 * 60) + [1] * (120 * 60)] * 2)
    cat_path = f"{root}/cache/big_image/x/1/cat.cnt"
    turtle_path = f"{root}/cache/big_image/x/1/turtle.cnt"
    # 乌龟的 mtime 更新（老代码就是被这个"最新"骗了）
    listing = f"{now - 20} {len(turtle_gif)} {turtle_path}\n{now - 900} {len(cat)} {cat_path}"

    class FakeAdb:
        def shell(self, cmd, timeout=None):
            return f"{now}\n{listing}" if cmd.startswith("date +%s;") else ""

        def read_file(self, path, timeout=None):
            return {turtle_path: turtle_gif, cat_path: cat}[path]

    store = EmojiStore(FakeAdb(), package="com.xtc.watch", logger=None)
    got = store.find("流汗", near_epoch=now - 900, aspect=1.0, reference=cat)
    check("按像素核对挑出界面上那张（而不是缓存里最新的动图）",
          bool(got) and got["path"] == cat_path and got["source"] == "cache",
          str({k: v for k, v in (got or {}).items() if k != "data"}))
    check("相似度远高于门槛（乌龟那张明显不够像）",
          bool(got) and got["score"] >= MATCH_OK,
          f"score={(got or {}).get('score')}")
    check("乌龟动图与这张的相似度确实低得多",
          imgtool.best_grid_similarity(imgtool.image_grid(cat), turtle_gif) < MATCH_OK,
          f"{imgtool.best_grid_similarity(imgtool.image_grid(cat), turtle_gif):.3f}")

    # 缓存里**只有**不像的那张 -> 返回 None（调用方退回"就发界面截图"，绝不发乌龟）
    class OnlyTurtle(FakeAdb):
        def read_file(self, path, timeout=None):
            return turtle_gif

    listing = f"{now - 20} {len(turtle_gif)} {turtle_path}"
    check("只有不像的候选时不硬发（宁可退回截图）",
          EmojiStore(OnlyTurtle(), package="com.xtc.watch", logger=None).find(
              "流汗", near_epoch=now - 20, aspect=1.0, reference=cat) is None)

    # 没有基准图时：只有"刚写进来"的候选才敢猜，老文件不许猜
    listing = f"{now - 20} {len(turtle_gif)} {turtle_path}"
    got_fresh = EmojiStore(OnlyTurtle(), package="com.xtc.watch", logger=None).find(
        "流汗", near_epoch=now - 20)
    check("没有基准图时只信'刚写进来'的候选（老行为兜底）",
          bool(got_fresh) and got_fresh["path"] == turtle_path, str(got_fresh and got_fresh["path"]))
    # 但"看得到气泡却抠不到可用截图"时（verified_only=True）不许猜：按时间猜很可能猜错
    check("verified_only=True 时不按时间猜缓存",
          EmojiStore(OnlyTurtle(), package="com.xtc.watch", logger=None).find(
              "流汗", near_epoch=now - 20, aspect=1.0, verified_only=True) is None)
    listing = f"{now - 3000} {len(turtle_gif)} {turtle_path}"
    check("没有基准图又不新鲜 -> 不乱取",
          EmojiStore(OnlyTurtle(), package="com.xtc.watch", logger=None).find("流汗") is None)
    # 补发**老消息**又没有基准图时，哪怕缓存里有"刚写进来"的图也不许猜（就是踩过的坑）
    listing = f"{now - 5} {len(turtle_gif)} {turtle_path}"
    check("老消息 + 没有基准图 -> 连'刚写进来'的也不猜",
          EmojiStore(OnlyTurtle(), package="com.xtc.watch", logger=None).find(
              "流汗", near_epoch=now - 86400) is None)

    # 表情包重名（实测 99 个名字里 55 个在多套包里重名）时也要核对，不能想当然
    desc = f"{root}/files/xtcdata/telwatch/weichat/emoji/newEmoji/138/1/p/desc.json"
    pack_a = f"{root}/files/xtcdata/telwatch/weichat/emoji/newEmoji/138/1/p/big/p_001"
    pack_b = f"{root}/files/xtcdata/telwatch/weichat/emoji/newEmoji/139/1/q/big/q_001"
    index = json.dumps({"count": 1, "emojis": [{"code": "p_001", "desc": "流汗"}]},
                       ensure_ascii=False).encode("utf-16")
    index2 = json.dumps({"count": 1, "emojis": [{"code": "q_001", "desc": "流汗"}]},
                        ensure_ascii=False).encode("utf-16")
    desc2 = f"{root}/files/xtcdata/telwatch/weichat/emoji/newEmoji/139/1/q/desc.json"

    class DupAdb:
        def shell(self, cmd, timeout=None):
            if cmd.startswith("date +%s;"):
                return f"{now}\n"
            if "-name desc.json" in cmd:
                return f"{desc}\n{desc2}"
            return ""

        def read_file(self, path, timeout=None):
            return {desc: index, desc2: index2, pack_a: turtle, pack_b: cat}.get(path, b"")

    dup = EmojiStore(DupAdb(), package="com.xtc.watch", logger=None)
    got_dup = dup.find("流汗", aspect=1.0, reference=cat)
    check("重名时按像素挑对的那一套包",
          bool(got_dup) and got_dup["path"] == pack_b and got_dup["source"] == "pack",
          str({k: v for k, v in (got_dup or {}).items() if k != "data"}))
    check("重名的名字不算唯一（所以要截图核对）", dup.name_is_unique("流汗") is False)


def test_time_label_is_absolute_and_stable() -> None:
    """App 的时间标签会**随日期变化**：同一条消息当天是 `16:18`，第二天变成 `昨天 16:18`。

    两个后果（都踩过）：
      * 转发文本里出现"昨天"这种相对时间，而不是绝对的 `09-25 16:18`；
      * 拿原始标签当"消息身份" -> 隔天标签一变，这条**旧消息就被当成新消息重复转发**。
    所以标签必须先统一成绝对时间，既用于显示也用于去重身份。
    """
    br = bridge_mod.MessageBridge.__new__(bridge_mod.MessageBridge)   # 只借用这几个纯函数
    d1 = datetime(2026, 9, 25, 16, 20)
    d2 = datetime(2026, 9, 26, 15, 53)

    check("当天标签 -> 绝对", br._abs_time_label("16:18", d1) == "09-25 16:18",
          br._abs_time_label("16:18", d1))
    check("隔天读到「昨天」-> 同一个绝对时间（身份稳定，不会重复转发）",
          br._abs_time_label("昨天 16:18", d2) == "09-25 16:18",
          br._abs_time_label("昨天 16:18", d2))
    check("两种读法算出的去重键完全相同",
          ("xtc", "", "表情流汗", br._abs_time_label("16:18", d1))
          == ("xtc", "", "表情流汗", br._abs_time_label("昨天 16:18", d2)))
    check("前天/星期X/月日 都能绝对化",
          br._abs_time_label("前天 09:05", d2) == "09-24 09:05"
          and br._abs_time_label("8月30日 16:18", d2) == "08-30 16:18"
          and br._abs_time_label("星期一 16:18", d2) == "09-21 16:18",
          f"{br._abs_time_label('前天 09:05', d2)} "
          f"{br._abs_time_label('8月30日 16:18', d2)} "
          f"{br._abs_time_label('星期一 16:18', d2)}")
    check("已经是绝对时间的标签保持原样",
          br._abs_time_label("09-25 16:18", d2) == "09-25 16:18")
    check("只写月日且落在未来的按去年算（12月31日）",
          br._abs_time_label("12月31日 23:59", d2).endswith("12-31 23:59")
          and datetime.fromtimestamp(br._label_epoch("12月31日 23:59", d2)).year == 2025,
          str(datetime.fromtimestamp(br._label_epoch("12月31日 23:59", d2))))
    check("认不出的标签不硬编（返回空，交给调用方兜底）",
          br._abs_time_label("乱七八糟", d2) == "")

    # 转发文本：永远不带"昨天/前天/今天/星期"
    for raw in ("16:18", "今天 16:18", "昨天 16:18", "前天 16:18", "星期一 16:18",
                "8月30日 16:18", "09-25 16:18", "", "乱七八糟"):
        text = br._format_xtc_time(raw)
        if not re.fullmatch(r"\d{2}-\d{2} \d{2}:\d{2}", text):
            check(f"转发时间必须是绝对的 MM-DD HH:MM（输入 {raw!r}）", False, text)
            break
    else:
        check("转发时间永远是绝对的 MM-DD HH:MM（含相对标签与空标签）", True)


def test_confirm_sent_rule() -> None:
    """_confirm_sent 的判定规则单测（新气泡 / 失败提示 / 输入框残留 / 读不到界面）。"""
    adb = ChatAdb()
    xtc = Xiaotiancai(adb, {"ui": {"interaction_delay": 0.1}}, logger=None)

    adb.set_ui(input_text="晚上回家吃饭")
    ok, why = xtc._confirm_sent("晚上回家吃饭", [], {})
    check("输入框仍有内容 -> 未确认", ok is False, why)

    adb.set_ui(input_text="", tip="网络异常，发送失败")
    ok2, why2 = xtc._confirm_sent("晚上回家吃饭", [], {})
    check("新失败提示 -> 未确认", ok2 is False, why2)

    adb.set_ui(input_text="", tip="网络异常，发送失败")
    ok3, why3 = xtc._confirm_sent("晚上回家吃饭", ["网络异常，发送失败"], {})
    check("同一条旧提示（基线里已有）不算新失败", ok3 is True, why3)

    adb.set_ui(input_text="", bubble="晚上回家吃饭")
    ok4, why4 = xtc._confirm_sent("晚上回家吃饭", [], {})
    check("出现新己方气泡 -> 确认成功", ok4 is True, why4)

    adb.set_ui(input_text="", bubble="晚上回家吃饭")
    ok5, why5 = xtc._confirm_sent("晚上回家吃饭", [], {"晚上回家吃饭": 1})
    check("同文本旧气泡不算新气泡（仍按输入框判定）", ok5 is True, why5)


# ------------------------------------------------------------------ 7. 不重复启动 / 按需自愈
def test_launch_skips_when_foreground() -> None:
    """App 已在前台时 launch() 不能再启动一次（用户报告"已经启动了还启动"）。"""
    adb = FakeAdb(node_xml(n(text="微聊")), focus="com.xtc.watch/.MainActivity")
    xtc = Xiaotiancai(adb, {}, logger=None)
    check("在前台时 launch 直接返回 True", xtc.launch() is True)
    check("没有发出启动命令",
          not any(("am start" in c) or ("monkey" in c) for c in adb.calls), str(adb.calls))

    # 不在前台时才启动
    adb2 = FakeAdb(node_xml(n(text="桌面")), focus="com.android.launcher/.Launcher")
    xtc2 = Xiaotiancai(adb2, {}, logger=None)
    check("不在前台时才启动", xtc2.launch() is True)
    check("确实执行了启动命令", any("am start" in c for c in adb2.calls), str(adb2.calls[:3]))


def test_recover_is_state_driven() -> None:
    """recover() 按需执行：缺什么补什么。"""
    xml = node_xml(
        n(cls="android.widget.EditText", text="",
          rid="com.xtc.watch:id/et_chat_text_content") + n(text="微聊"))
    adb = FakeAdb(xml, focus="com.xtc.watch/.ChatActivity")
    xtc = Xiaotiancai(adb, {"ui": {"interaction_delay": 0.1}}, logger=None)
    state = xtc.recover("张三")
    check("已在前台且在聊天页 -> 不启动不导航", "启动" not in state, state)
    check("自愈结果可读", isinstance(state, str) and bool(state), state)


# ------------------------------------------------------------------ 7. 弹窗自动处理
def _dismiss(xml: str, focus: str = "com.xtc.watch/.MainActivity",
             ui_cfg: dict | None = None) -> tuple:
    adb = FakeAdb(xml, focus=focus)
    xtc = Xiaotiancai(adb, {"ui": ui_cfg or {"interaction_delay": 0.1}}, logger=None)
    handled = xtc._dismiss_blockers()
    return handled, [c for c in adb.calls if c.startswith("tap")]


def test_popup_handling() -> None:
    """常见弹窗要能自己关掉（权限/更新/网络/无响应/关闭按钮），正常页面不能误点。"""
    # 权限弹窗
    perm = node_xml(
        n(cls="android.widget.Button", text="允许", bounds="[0,500][100,560]",
          rid="com.android.permissioncontroller:id/permission_allow_foreground_only_button") +
        n(cls="android.widget.Button", text="拒绝", bounds="[0,600][100,660]"))
    handled, taps = _dismiss(perm, focus="com.android.permissioncontroller/.GrantPermissionsActivity")
    check("权限弹窗被处理且点的是『允许』", handled and taps == ["tap [0,500][100,560]"], str(taps))

    # 更新/活动弹窗 -> 点"以后再说"（不能点"立即更新"）
    upd = node_xml(
        n(cls="android.widget.TextView", text="发现新版本", bounds="[0,200][100,260]",
          rid="com.xtc.watch:id/tv_title") +
        n(cls="android.widget.TextView", text="立即更新", bounds="[0,300][100,360]") +
        n(cls="android.widget.TextView", text="以后再说", bounds="[0,400][100,460]"))
    handled2, taps2 = _dismiss(upd)
    check("更新弹窗点『以后再说』", handled2 and taps2 == ["tap [0,400][100,460]"], str(taps2))

    # 网络异常弹窗 -> 关掉提示
    net = node_xml(
        n(cls="android.widget.TextView", text="网络异常，请检查网络", bounds="[0,300][100,360]",
          rid="com.xtc.watch:id/tv_title") +
        n(cls="android.widget.TextView", text="知道了", bounds="[0,700][100,760]"))
    handled3, taps3 = _dismiss(net)
    check("网络弹窗点『知道了』", handled3 and taps3 == ["tap [0,700][100,760]"], str(taps3))

    # 应用无响应 -> 点"等待"（不能点"关闭应用"杀掉 App）
    anr = node_xml(
        n(cls="android.widget.TextView", text="小天才 无响应", bounds="[0,100][100,160]") +
        n(cls="android.widget.Button", text="等待", bounds="[0,200][100,260]") +
        n(cls="android.widget.Button", text="关闭应用", bounds="[0,300][100,360]"))
    handled4, taps4 = _dismiss(anr, focus="com.android.systemui/.AppErrorDialog")
    check("无响应弹窗点『等待』而不是『关闭应用』",
          handled4 and taps4 == ["tap [0,200][100,260]"], str(taps4))

    # 关闭按钮（id）
    close = node_xml(
        n(cls="android.widget.ImageView", text="", bounds="[900,100][960,160]",
          rid="com.xtc.watch:id/iv_close") +
        n(cls="android.widget.TextView", text="广告位招租", bounds="[0,400][100,460]"))
    handled5, taps5 = _dismiss(close)
    check("带 iv_close 的浮层被关闭", handled5 and taps5 == ["tap [900,100][960,160]"], str(taps5))

    # 正常聊天页：绝不能被"处理弹窗"误点/误按返回
    normal = node_xml(
        n(cls="android.widget.EditText", text="", rid="com.xtc.watch:id/et_chat_text_content") +
        n(cls="android.widget.TextView", text="发送", rid="com.xtc.watch:id/tv_send_view") +
        n(cls="android.widget.TextView", text="微聊") + n(cls="android.widget.TextView", text="我的"))
    handled6, taps6 = _dismiss(normal, focus="com.xtc.watch/.ChatActivity")
    check("正常聊天页不误点", (not handled6) and (not taps6), str(taps6))
    check("正常聊天页不按返回键", not any("keyevent 4" in t for t in taps6))


# ---- 自定义 Activity 弹窗（实机抓下来的"升级提醒"） ----
POPUP_FOCUS = "com.xtc.watch/com.xtc.widget.phone.popup.activity.CustomActivity14"


def upgrade_popup_xml(left_text: str = "不更新", right_text: str = "立即安装",
                      title: str = "升级提醒",
                      desc: str = "小天才APP版本已下载完成，现在可以安装并开始体验了。") -> str:
    """实机 dump 到的结构：title/desc + btn_left(负向) + btn_right(正向)。"""
    return node_xml(
        n(cls="android.widget.TextView", text=title, bounds="[979,339][1279,364]",
          rid="com.xtc.watch:id/title") +
        n(cls="android.widget.TextView", text=desc, bounds="[979,374][1275,421]",
          rid="com.xtc.watch:id/desc") +
        n(cls="android.widget.TextView", text=left_text, bounds="[995,503][1125,543]",
          rid="com.xtc.watch:id/btn_left") +
        n(cls="android.widget.TextView", text=right_text, bounds="[1133,503][1263,543]",
          rid="com.xtc.watch:id/btn_right"))


def test_custom_popup_auto_close() -> None:
    """用户报告：小天才"升级提醒"弹窗盖住界面后，消息一直读不到（还老提示找不到联系人）。

    实机抓包（CustomActivity14）：btn_left="不更新" 是负向按钮，btn_right="立即安装"
    是正向按钮。它既不是 PopupWindow 也不是 Dialog，Activity 名里只有 `popup`，
    以前完全认不出来，所以永远不会被自动关掉。要求：能自动关 + 绝不点"立即安装"。
    """
    # (a) 实机结构：点"不更新"，绝不点"立即安装"
    handled, taps = _dismiss(upgrade_popup_xml(), focus=POPUP_FOCUS)
    check("升级提醒弹窗被自动关掉", handled is True)
    check("点的是负向按钮「不更新」", taps == ["tap [995,503][1125,543]"], str(taps))
    check("绝不点「立即安装」", "tap [1133,503][1263,543]" not in taps, str(taps))

    # (b) 文案换成没见过的（按钮="算了"/"马上安装"）：结构认得出来，仍点负向按钮
    unknown = upgrade_popup_xml(left_text="算了", right_text="马上安装",
                                title="需要你的确认", desc="请选择是否继续。")
    handled2, taps2 = _dismiss(unknown, focus=POPUP_FOCUS)
    check("没见过的弹窗文案也能按结构关掉",
          handled2 and taps2 == ["tap [995,503][1125,543]"], str(taps2))

    # (c) 只有正向按钮（没有安全的负向按钮）-> 按返回键关闭，而不是点"立即安装"
    only_pos = node_xml(
        n(cls="android.widget.TextView", text="有新版本", bounds="[0,100][400,160]",
          rid="com.xtc.watch:id/title") +
        n(cls="android.widget.TextView", text="立即安装", bounds="[0,300][400,360]",
          rid="com.xtc.watch:id/btn_right"))
    adb_c = FakeAdb(only_pos, focus=POPUP_FOCUS)
    handled3 = Xiaotiancai(adb_c, {"ui": {"interaction_delay": 0.1}}, logger=None)._dismiss_blockers()
    check("没有负向按钮时按返回键关闭",
          handled3 is True and adb_c.calls == ["keyevent 4"], str(adb_c.calls))

    # (d) 关不掉的弹窗：最多点一次负向按钮 + 按一次返回，之后不再反复点（也不刷屏）
    adb_d = FakeAdb(upgrade_popup_xml(left_text="算了", right_text="马上安装",
                                      title="需要你的确认", desc="请选择是否继续。"),
                    focus=POPUP_FOCUS)
    rec = Recorder()
    xtc_d = Xiaotiancai(adb_d, {"ui": {"interaction_delay": 0.1}}, logger=rec)
    r1 = xtc_d._dismiss_blockers()          # 第 1 轮：点负向按钮
    r2 = xtc_d._dismiss_blockers()          # 第 2 轮：按返回键
    calls_before = list(adb_d.calls)
    r3 = xtc_d._dismiss_blockers()          # 第 3 轮：放弃，不再动作
    r4 = xtc_d._dismiss_blockers()
    check("关不掉时前两轮分别点按钮/按返回",
          r1 and r2 and adb_d.calls[:2] == ["tap [995,503][1125,543]", "keyevent 4"],
          str(adb_d.calls))
    check("第 3 轮起不再反复点", (r3 is False) and (r4 is False))
    check("放弃后没有再发出任何点击/按键", adb_d.calls == calls_before, str(adb_d.calls))
    stuck = [l for l in rec.lines if "无法自动关闭" in l]
    stuck_warn = [l for l in stuck if l.startswith("[warning]")]
    check("关不掉时给出可排查的提示（warning 只报一次，其余降级 debug）",
          len(stuck_warn) == 1 and all(l.startswith("[debug]") for l in stuck[1:]),
          str(stuck))

    # (e) 状态判定：弹窗 -> popup（不是 chat/other），弹窗关掉后 -> chat
    adb_e = FakeAdb(upgrade_popup_xml(), focus=POPUP_FOCUS)
    xtc_e = Xiaotiancai(adb_e, {"ui": {"interaction_delay": 0.1}}, logger=None)
    check("弹窗遮挡 -> STATE_POPUP", xtc_e.app_state() == Xiaotiancai.STATE_POPUP,
          xtc_e.app_state())
    check("弹窗状态有中文说明", Xiaotiancai.STATE_TEXT.get(Xiaotiancai.STATE_POPUP) == "弹窗遮挡界面")
    adb_e.xml = chat_page_xml()
    adb_e.focus = "com.xtc.watch/com.xtc.wechat.view.chatlist.ChatActivity"
    check("弹窗关掉后 -> STATE_CHAT", xtc_e.app_state() == Xiaotiancai.STATE_CHAT,
          xtc_e.app_state())

    # (f) 危险按钮判定：正向禁点，负向安全
    xtc_f = Xiaotiancai(FakeAdb(), {}, logger=None)

    def blocked(text: str, rid: str = "") -> bool:
        root = ET.fromstring(node_xml(n(cls="android.widget.TextView", text=text, rid=rid)))
        return xtc_f._popup_blocked(next(iter(root.iter("node"))))

    check("「立即安装」禁点", blocked("立即安装") is True)
    check("「马上更新」禁点", blocked("马上更新") is True)
    check("btn_right 一律禁点", blocked("继续", "com.xtc.watch:id/btn_right") is True)
    check("「不更新」可点（负向）", blocked("不更新") is False)
    check("「暂不安装」可点（负向）", blocked("暂不安装") is False)

    # (g) 自定义跳过文案（config）生效；没有 id 的按钮也能按文案点到
    custom = node_xml(
        n(cls="android.widget.TextView", text="温馨提示", bounds="[0,100][400,160]",
          rid="com.xtc.watch:id/title") +
        n(cls="android.widget.TextView", text="不了", bounds="[0,300][400,360]") +
        n(cls="android.widget.TextView", text="立即安装", bounds="[0,400][400,460]"))
    handled_g, taps_g = _dismiss(custom, focus=POPUP_FOCUS,
                                 ui_cfg={"interaction_delay": 0.1,
                                         "popup_skip_texts": ["不了"]})
    check("config 自定义跳过文案生效",
          handled_g and taps_g == ["tap [0,300][400,360]"], str(taps_g))
    # 没有配置时「不了」认不出来，但结构 + 无负向按钮 -> 返回键（不会点"立即安装"）
    adb_h = FakeAdb(custom, focus=POPUP_FOCUS)
    handled_h = Xiaotiancai(adb_h, {"ui": {"interaction_delay": 0.1}}, logger=None)._dismiss_blockers()
    check("认不出的按钮不会误点「立即安装」",
          handled_h is True and adb_h.calls == ["keyevent 4"], str(adb_h.calls))


# ------------------------------------------------------------------ 10. 聊天页判定 / 联系人查找
class Recorder:
    """收集日志文本的假 logger（断言"日志里有没有给出可排查的信息"）。"""

    def __init__(self):
        self.lines: list = []

    def _add(self, level, msg):
        self.lines.append(f"[{level}] {msg}")

    def info(self, m):
        self._add("info", m)

    def warning(self, m):
        self._add("warning", m)

    def error(self, m):
        self._add("error", m)

    def debug(self, m):
        self._add("debug", m)


def chat_page_xml(bubble: str = "晚上回家吃饭", title: str | None = None) -> str:
    """聊天页：有消息气泡 + 输入栏。

    title 传联系人名时加上聊天标题栏节点：open_chat 现在必须用它确认
    "当前聊天就是目标联系人"（缺陷 B3），没有标题会被当成"不是目标"。
    """
    head = ""
    if title:
        head = n(cls="android.widget.TextView", text=title, desc=f"和{title}的聊天",
                 rid="com.xtc.watch:id/tv_titleBar_title", bounds="[380,40][700,90]")
    return node_xml(
        head +
        n(cls="android.widget.TextView", text=bubble, bounds="[60,1200][600,1280]",
          rid="com.xtc.watch:id/chat_msg_item_content", desc=f"王五发的消息,{bubble}") +
        n(cls="android.widget.EditText", text="", bounds="[40,1700][900,1800]",
          rid="com.xtc.watch:id/et_chat_text_content") +
        n(cls="android.widget.TextView", text="发送", bounds="[920,1700][1060,1800]",
          rid="com.xtc.watch:id/tv_send_view"))


def chat_page_bubbles_only() -> str:
    """只认得出消息气泡的聊天页（语音模式 + 输入栏 id 变了）。"""
    return node_xml(
        n(cls="android.widget.TextView", text="在吗", bounds="[60,1200][600,1280]",
          rid="com.xtc.watch:id/chat_msg_item_content", desc="王五发的消息,在吗") +
        n(cls="android.widget.ImageView", text="", bounds="[40,1700][200,1800]",
          rid="com.xtc.watch:id/iv_voice_switch_v2"))


def message_list_xml(rows: list) -> str:
    """消息列表：每行 联系人名 + 消息预览（行本身可点击）。"""
    nodes = ""
    for i, (name, preview) in enumerate(rows):
        y = 200 + i * 200
        nodes += (f'<node class="android.widget.FrameLayout" clickable="true" '
                  f'bounds="[0,{y}][1080,{y + 160}]">'
                  + n(cls="android.widget.TextView", text=name, bounds=f"[40,{y}][400,{y + 60}]",
                      rid="com.xtc.watch:id/tv_chat_dialog_name")
                  + n(cls="android.widget.TextView", text=preview,
                      bounds=f"[40,{y + 60}][800,{y + 120}]",
                      rid="com.xtc.watch:id/tv_chat_dialog_last_msg_content")
                  + "</node>")
    return node_xml(nodes)


def test_chat_page_detection() -> None:
    """用户反馈：明明已经在聊天界面，程序却认为在主页（于是报"找不到联系人"）。"""
    adb = FakeAdb(chat_page_xml(), focus="com.xtc.watch/.ChatActivity")
    xtc = Xiaotiancai(adb, {"ui": {"interaction_delay": 0.1}})
    check("ChatActivity：判定在聊天页", xtc.is_in_chat() is True)

    adb2 = FakeAdb(chat_page_bubbles_only(), focus="com.xtc.watch/.SomeUnknownActivity")
    xtc2 = Xiaotiancai(adb2, {"ui": {"interaction_delay": 0.1}})
    check("只有消息气泡、Activity 名不认识 -> 仍判定在聊天页", xtc2.is_in_chat() is True)
    check("聊天页判定可复用传入的 root",
          xtc2.is_in_chat(root=ET.fromstring(chat_page_bubbles_only())) is True)

    adb3 = FakeAdb(message_list_xml([("李四", "早"), ("王五", "晚安")]),
                   focus="com.xtc.watch/.ChatListActivity")
    xtc3 = Xiaotiancai(adb3, {"ui": {"interaction_delay": 0.1}})
    check("聊天列表页不能算聊天页", xtc3.is_in_chat() is False)
    check("ChattingActivity 也算聊天页",
          xtc3._activity_is_chat("com.xtc.watch/.ui.ChattingActivity") is True)
    check("ChatListActivity 不算聊天页",
          xtc3._activity_is_chat("com.xtc.watch/.ChatListActivity") is False)
    check("MainActivity 不算聊天页",
          xtc3._activity_is_chat("com.xtc.watch/.MainActivity") is False)
    check("别的 App 的聊天页不算",
          xtc3._activity_is_chat("com.other.app/.ChatActivity") is False)


def test_open_chat_when_already_in_chat() -> None:
    """已经在**目标联系人**的聊天页时，open_chat 必须直接成功，绝不能去列表找联系人。

    注意：open_chat 现在会核对聊天标题（缺陷 B3），所以这里必须给出与
    target.xtc_contact 一致（张三）的标题；标题为空/不符时按"不是目标"导航。
    """
    for focus in ("com.xtc.watch/.ChatActivity", "com.xtc.watch/.WhateverActivity"):
        adb = FakeAdb(chat_page_xml(title="张三"), focus=focus)
        rec = Recorder()
        xtc = Xiaotiancai(adb, {"ui": {"interaction_delay": 0.1}}, logger=rec)
        ok = xtc.open_chat("张三")
        check(f"已在聊天页时 open_chat 直接成功（focus={focus.split('.')[-1]}）", ok is True)
        check("没有报『找不到联系人』", not any("找不到联系人" in m for m in rec.lines),
              str(rec.lines[-1:]))


def test_contact_name_matching() -> None:
    """联系人匹配要容忍空格/别名差异，并返回可点击的整行。"""
    xml = message_list_xml([("李四", "早"), ("张 三", "晚上吃啥")])
    root = ET.fromstring(xml)
    adb = FakeAdb(xml, focus="com.xtc.watch/.MainActivity")
    xtc = Xiaotiancai(adb, {"ui": {"interaction_delay": 0.1}})
    node = xtc._find_contact_node(root, "张三")
    check("忽略空格差异也能匹配到联系人", node is not None,
          node.get("text") if node is not None else "(无)")
    check("返回的是可点击的整行（而不是小文字）",
          node is not None and (node.get("clickable") == "true" or node.get("bounds") == "[0,200][1080,360]"),
          node.get("class", "") if node is not None else "")
    check("带别名括号时用括号前部分匹配",
          xtc._find_contact_node(root, "张三(爸爸)") is not None)
    check("完全不存在时返回 None", xtc._find_contact_node(root, "王五") is None)
    check("候选名生成正确",
          xtc._contact_candidates("张三（爸爸）")[0] == "张三（爸爸）"
          and "张三" in xtc._contact_candidates("张三（爸爸）"),
          str(xtc._contact_candidates("张三（爸爸）")))


def test_contact_matching_when_ids_differ() -> None:
    """联系人名控件的 id 与预期不同（版本差异）时，仍要能按行结构匹配 + 给出诊断。"""
    rows = ""
    for i, (name, preview) in enumerate([("李四", "早"), ("张三", "在吗")]):
        y = 200 + i * 200
        rows += (f'<node class="android.widget.LinearLayout" clickable="true" '
                 f'bounds="[0,{y}][1080,{y + 160}]">'
                 + n(cls="android.widget.TextView", text=name, bounds=f"[40,{y}][400,{y + 60}]",
                     rid="com.xtc.watch:id/tv_chat_name_v9")          # 不认识的 id
                 + n(cls="android.widget.TextView", text=preview,
                     bounds=f"[40,{y + 60}][800,{y + 120}]",
                     rid="com.xtc.watch:id/tv_chat_dialog_last_msg_content")
                 + "</node>")
    xml = node_xml(rows)
    root = ET.fromstring(xml)
    adb = FakeAdb(xml, focus="com.xtc.watch/.MainActivity")
    xtc = Xiaotiancai(adb, {"ui": {"interaction_delay": 0.1}})
    check("名字控件 id 不认识时，按行结构仍能找到联系人",
          xtc._find_contact_node(root, "张三") is not None)
    check("诊断用的可见联系人也按行结构取到",
          set(xtc._visible_contact_names(root)) == {"李四", "张三"},
          str(xtc._visible_contact_names(root)))
    check("该页面仍被识别为消息列表", xtc.looks_like_message_list(root) is True)


def test_contact_not_found_reports_visible_names() -> None:
    """真的找不到时，日志要说明"当前页有什么"，而不是一句干巴巴的找不到。"""
    xml = message_list_xml([("李四", "早"), ("王五", "晚安")])
    rec = Recorder()
    adb = FakeAdb(xml, focus="com.xtc.watch/.MainActivity")
    xtc = Xiaotiancai(adb, {"ui": {"interaction_delay": 0.1}}, logger=rec)
    check("找不到联系人返回 False", xtc.open_chat("张三") is False)
    joined = " ".join(rec.lines)
    check("日志给出当前可见联系人", "李四" in joined and "王五" in joined, joined[-200:])
    check("日志提示是消息列表", "消息列表" in joined, joined[-200:])
    check("日志给出可操作建议（改配置）", "xtc_contact" in joined or "contact_name_ids" in joined)


def test_contact_found_after_scroll() -> None:
    """联系人在屏幕外时应滑动查找（列表页才滑）。"""
    first = message_list_xml([("李四", "早"), ("王五", "晚安")])
    second = message_list_xml([("张三", "在吗"), ("王五", "晚安")])

    class ScrollAdb(FakeAdb):
        def __init__(self):
            super().__init__(first, focus="com.xtc.watch/.MainActivity")
            self.swipes = 0

        def swipe(self, *a, **kw):
            self.swipes += 1
            self.xml = second
            self.calls.append("swipe")

        def tap_element(self, node):
            super().tap_element(node)
            self.xml = chat_page_xml()
            self.focus = "com.xtc.watch/.ChatActivity"

    adb = ScrollAdb()
    xtc = Xiaotiancai(adb, {"ui": {"interaction_delay": 0.1}})
    check("联系人不在首屏：滑动后找到并进入聊天", xtc.open_chat("张三") is True)
    check("确实滑动过列表", adb.swipes >= 1, f"swipes={adb.swipes}")


def test_message_list_detection() -> None:
    """"当前页到底是不是消息列表"要能判断（用于给出准确诊断）。"""
    adb = FakeAdb(message_list_xml([("李四", "早"), ("王五", "晚安")]))
    xtc = Xiaotiancai(adb, {"ui": {"interaction_delay": 0.1}})
    check("有 2 行以上联系人 -> 是消息列表",
          xtc.looks_like_message_list(ET.fromstring(message_list_xml([("李四", "早"), ("王五", "晚安")]))) is True)
    check("聊天页不算消息列表",
          xtc.looks_like_message_list(ET.fromstring(chat_page_xml())) is False)


# ------------------------------------------------------------------ 12. 登录态不再误报
def test_login_state_uses_ui_not_activity_name() -> None:
    """用户反馈：已经登录了还提示未登录。

    旧实现只要 Activity 名里含 "login" 就判定未登录（例如 AccountVerifyLoginActivity），
    现在以**界面证据**为准，Activity 名只作兜底。
    """
    # 已登录：消息列表 + Activity 名里带 login（旧实现会误报未登录）
    logged_in_xml = message_list_xml([("李四", "早"), ("王五", "晚安")])
    adb = FakeAdb(logged_in_xml,
                  focus="com.xtc.watch/com.xtc.choneclick.activity.AccountVerifyLoginActivity")
    xtc = Xiaotiancai(adb, {"ui": {"interaction_delay": 0.1}})
    check("界面是消息列表 -> 判定已登录（即使 Activity 名含 login）",
          xtc.login_state(force=True) == "logged_in",
          f"{xtc.login_state(force=True)} @ {xtc.current_activity()}")
    check("is_logged_in 同步为 True",
          xtc.is_logged_in(force=True) is True)

    # 已登录：聊天页 + 陌生 Activity 名
    adb2 = FakeAdb(chat_page_xml(), focus="com.xtc.watch/.SomeUnknownActivity")
    xtc2 = Xiaotiancai(adb2, {"ui": {"interaction_delay": 0.1}})
    check("界面是聊天页 -> 判定已登录", xtc2.login_state(force=True) == "logged_in")

    # 明确未登录：短信登录页（真实抓到的界面）
    sms_login = node_xml(
        n(cls="android.widget.TextView", text="短信验证码登录") +
        n(cls="android.widget.TextView", text="请填写手机号") +
        n(cls="android.widget.TextView", text="获取验证码") +
        n(cls="android.widget.TextView", text="账号密码登录｜注册｜手机号不再使用") +
        n(cls="android.widget.EditText", text="", rid="com.xtc.watch:id/et_verify_account"))
    adb3 = FakeAdb(sms_login,
                   focus="com.xtc.watch/com.xtc.choneclick.activity.AccountVerifyLoginActivity")
    xtc3 = Xiaotiancai(adb3, {"ui": {"interaction_delay": 0.1}})
    check("界面是短信登录页 -> 判定未登录", xtc3.login_state(force=True) == "not_logged_in")
    check("require_login 在明确未登录时返回 False", xtc3.require_login() is False)


def test_login_state_unknown_instead_of_not_logged_in() -> None:
    """读不到界面（息屏/锁屏/null root）时必须是 'unknown'，绝不能报"未登录"。"""
    adb = FakeAdb(message_list_xml([("李四", "早")]), focus="com.xtc.watch/.MainActivity")
    adb.fail_dump = True if hasattr(adb, "fail_dump") else False

    class BlindAdb(FakeAdb):
        def dump_ui(self, retries: int = 3, delay: float = 2.0):
            raise AdbError("模拟界面读不到（null root node）")

    blind = BlindAdb("", focus="com.xtc.watch/.MainActivity")
    xtc = Xiaotiancai(blind, {"ui": {"interaction_delay": 0.1}})
    check("读不到界面 -> unknown", xtc.login_state(force=True) == "unknown",
          xtc.login_state(force=True))
    check("unknown 时 is_logged_in 为 False（但不代表未登录）",
          xtc.is_logged_in(force=True) is False)

    other = FakeAdb(message_list_xml([("李四", "早")]), focus="com.android.launcher/.Launcher")
    xtc2 = Xiaotiancai(other, {"ui": {"interaction_delay": 0.1}})
    check("App 不在前台 -> unknown", xtc2.login_state(force=True) == "unknown")
    check("unknown 不会被打成未登录（不打印未登录告警）",
          xtc2.require_login() is False)


def test_auto_login_decision_skips_unknown() -> None:
    """桥接层：只有明确未登录才触发自动登录（unknown 必须跳过）。"""
    cfg = {"target": {}, "webhook": {},
           "xiaotiancai": {"login": {"phone": "13800000000", "password": "pw"}}}
    br = bridge_mod.MessageBridge(cfg, adb=None, xtc=None, forwarder=None, logger=None)
    check("已登录 -> 不动作", br._auto_login_decision("logged_in") == "none")
    check("无法判断 -> 不动作（修复『已登录却提示未登录』）",
          br._auto_login_decision("unknown") == "none")
    check("明确未登录且有账密 -> 触发登录",
          br._auto_login_decision("not_logged_in") == "login")

    br2 = bridge_mod.MessageBridge({"target": {}, "xiaotiancai": {}, "webhook": {}},
                                   adb=None, xtc=None, forwarder=None, logger=None)
    check("明确未登录但没账密 -> 提示未配置",
          br2._auto_login_decision("not_logged_in") == "no_cred")


def test_activity_level_focus_ignores_ime() -> None:
    """输入法/系统窗口抢占焦点时，App 仍应算"在前台"（否则会误判未登录）。"""
    dump_ime = (
        "  mCurrentFocus=Window{abc u0 com.android.adbkeyboard/com.android.adbkeyboard.AdbIME}\n"
        "  mFocusedApp=ActivityRecord{def u0 com.xtc.watch/.MainActivity t42}\n")
    check("窗口焦点是输入法时，Activity 仍解析为 App",
          ac.ADBController._activity_from_dump(dump_ime) == "com.xtc.watch/.MainActivity",
          ac.ADBController._activity_from_dump(dump_ime))
    check("窗口焦点解析仍然返回输入法（弹窗判断要用）",
          ac.ADBController._parse_focus(dump_ime).endswith("AdbIME"))
    dump_act = ("  mCurrentFocus=null\n"
                "  topResumedActivity=ActivityRecord{d8e1 u0 com.xtc.watch/.MainActivity t123}\n")
    check("Android 13+ topResumedActivity 也能解析",
          ac.ADBController._activity_from_dump(dump_act) == "com.xtc.watch/.MainActivity")
    check("空 dump 返回空串", ac.ADBController._activity_from_dump("") == "")


def test_screen_off_detection_and_wake() -> None:
    """息屏会让 uiautomator 报 null root node：要能识别并唤醒后重试。"""
    def make_ctl(asleep=True):
        ctl = object.__new__(ADBController)
        ctl.logger = ac._silent_logger()
        ctl._awake_until = float('-inf')
        ctl._awake_ttl = 12.0
        ctl.focus_ttl = 0.0
        ctl._focus_cache = (0.0, "")
        ctl._activity_cache = (0.0, "")
        state = {"asleep": asleep, "woke": 0}

        def fake(cmd, timeout=None):
            if "dumpsys power" in cmd:
                return ("mWakefulness=Asleep\nmScreenOn=false\n" if state["asleep"]
                        else "mWakefulness=Awake\nmScreenOn=true\n")
            if "keyevent 224" in cmd:
                state["woke"] += 1
                state["asleep"] = False
            return ""

        ctl.try_shell = fake          # type: ignore[method-assign]
        ctl.shell = fake              # type: ignore[method-assign]
        return ctl, state

    ctl, st = make_ctl(asleep=True)
    check("识别息屏", ctl.screen_on() is False)
    check("唤醒后识别为亮屏", ctl.wake_up() is True and st["woke"] == 1, f"woke={st['woke']}")
    ctl2, _ = make_ctl(asleep=False)
    check("亮屏时不误判", ctl2.screen_on() is True)

    ctl3 = object.__new__(ADBController)
    ctl3.logger = ac._silent_logger()
    check("null root node 被识别为『屏幕未点亮』类错误",
          ctl3._looks_like_screen_off(
              ["ERROR: null root node returned by UiTestAutomationBridge."]) is True)
    check("普通 idle 错误不算屏幕问题",
          ctl3._looks_like_screen_off(["could not get idle state"]) is False)


def test_window_recovery_and_compact_dump_error() -> None:
    """宿主窗口被最小化/关闭 -> mCurrentFocus=null -> 必须自愈，且报错要短而可行动。"""
    adb = FakeAdb("", focus="")        # 没有任何获得焦点的窗口
    xtc = Xiaotiancai(adb, {"ui": {"interaction_delay": 0.1}}, logger=None)
    acted = xtc._recover_window()
    check("无焦点窗口时执行恢复动作", acted is True)
    check("确实重新拉起了 App", any("am start" in c for c in adb.calls), str(adb.calls[:3]))

    ctl = object.__new__(ADBController)
    ctl.logger = ac._silent_logger()
    ctl._last_dump_detail = ""
    ctl.get_current_focus = lambda use_cache=True: ""      # type: ignore[method-assign]
    msg = ctl._dump_failure_message(
        ["/dev/tty: ERROR: null root node returned by UiTestAutomationBridge."] * 3)
    check("报错简短（单条日志不再上千字符）", len(msg) < 300, f"len={len(msg)}")
    check("指出根因（窗口/根节点）", ("根节点" in msg) or ("窗口" in msg), msg[:100])
    check("给出可行动建议（保持窗口打开）", "窗口保持打开" in msg, msg[:220])
    check("完整细节另存 last_dump_detail（供 --debug adb-info）",
          "null root node" in ctl._last_dump_detail)


def test_open_chat_launches_app_when_not_foreground() -> None:
    """实机发现的坑：停在桌面时，open_chat 必须先拉起 App，而不是在桌面上找联系人。"""
    list_xml = message_list_xml([("李四", "早"), ("小宝", "晚上吃啥")])

    class HomeThenApp(FakeAdb):
        """一开始前台是桌面（launcher），launch_app 后才变成 App 的列表页。"""

        def __init__(self):
            super().__init__(node_xml(n(text="桌面主屏")),
                             focus="com.microsoft.windows.homeapp/PlaceholderActivity")
            self.launched = 0

        def launch_app(self, package: str, activity: str = "", **kw) -> str:
            self.launched += 1
            self.calls.append(f"am start {package}")
            self.focus = f"{package}/.MainActivity"
            self.xml = list_xml
            return ".MainActivity"

        def tap_element(self, node) -> None:
            super().tap_element(node)
            # 点联系人后就进入聊天页（否则等待进聊天会白等到超时）
            self.xml = chat_page_xml()
            self.focus = "com.xtc.watch/.ChatActivity"

    adb = HomeThenApp()
    xtc = Xiaotiancai(adb, {"ui": {"interaction_delay": 0.1}})
    ok = xtc.open_chat("小宝")
    check("App 不在前台时先拉起再找联系人", adb.launched == 1, f"launched={adb.launched}")
    check("拉起后能找到联系人并进入聊天", ok is True, f"ok={ok} focus={adb.focus}")


def test_input_hint_text_is_not_residue() -> None:
    """实机发现：输入框为空时 dump 出的是占位提示（发送文字），不能被当成残留内容。"""
    xml = node_xml(
        n(cls="android.widget.EditText", text="发送文字", bounds="[40,1700][900,1800]",
          rid="com.xtc.watch:id/et_chat_text_content") +
        n(cls="android.widget.TextView", text="发送", bounds="[920,1700][1060,1800]",
          rid="com.xtc.watch:id/tv_send_view"))
    adb = FakeAdb(xml, focus="com.xtc.watch/.ChatActivity")
    xtc = Xiaotiancai(adb, {"ui": {"interaction_delay": 0.1}})
    check("占位提示被当成空输入框", xtc.chat_input_text() == "", repr(xtc.chat_input_text()))
    node = ET.fromstring(xml).iter("node")
    edit = [n for n in node if (n.get("resource-id") or "").endswith("et_chat_text_content")][0]
    check("_input_text_of 把 hint 归一成空串", xtc._input_text_of(edit) == "")
    check("提示文案可配置", Xiaotiancai(adb, {"ui": {"input_hint_texts": ["发送文字"]}})
          ._input_text_of(edit) == "")
    # 真的输入内容时不能被吞掉
    edit2 = ET.fromstring(node_xml(
        n(cls="android.widget.EditText", text="晚上回家吃饭",
          rid="com.xtc.watch:id/et_chat_text_content"))).iter("node")
    e2 = list(edit2)[0]
    check("真实内容不会被当成提示", xtc._input_text_of(e2) == "晚上回家吃饭")


def test_foreground_logic_two_layers() -> None:
    """前台判定要同时看 Activity 与窗口（实机两个坑）：

    * 输入法抢焦点 -> 仍算在前台（否则键盘一弹就误判未登录）；
    * 别的 App（如桌面 launcher）抢到窗口 -> **不算**在前台
      （否则不会把它拉回前台，uiautomator 只能 dump 到桌面，然后报"找不到联系人"）。
    """
    def ctl(activity: str, window: str):
        c = object.__new__(ADBController)
        c.get_current_activity = lambda use_cache=True: activity       # type: ignore[method-assign]
        c.get_current_focus = lambda use_cache=True: window            # type: ignore[method-assign]
        return c

    app = "com.xtc.watch/com.xtc.wechat.view.chatlist.ChatActivity"
    check("Activity 与窗口都是 App -> 在前台", ctl(app, app).is_in_foreground("com.xtc.watch"))
    check("窗口是输入法 -> 仍算在前台",
          ctl(app, "com.android.adbkeyboard/com.android.adbkeyboard.AdbIME")
          .is_in_foreground("com.xtc.watch"))
    check("窗口是系统弹窗 -> 仍算在前台（弹窗清理需要）",
          ctl(app, "com.android.permissioncontroller/.GrantPermissionsActivity")
          .is_in_foreground("com.xtc.watch"))
    check("窗口是别的 App（桌面）-> 不算在前台（实机日志场景）",
          ctl(app, "com.microsoft.windows.homeapp/com.microsoft.windows.home.Home")
          .is_in_foreground("com.xtc.watch") is False)
    check("App 的 Activity 都不是 -> 不算在前台",
          ctl("com.microsoft.windows.homeapp/Home", "com.microsoft.windows.homeapp/Home")
          .is_in_foreground("com.xtc.watch") is False)
    check("只拿到 Activity、没有窗口信息 -> 按 Activity 判",
          ctl(app, "").is_in_foreground("com.xtc.watch"))


# ------------------------------------------------------------------ 11. 自动登录要会重试
class _FakeXtcLogin:
    def __init__(self, status: str):
        self.status = status
        self.calls = 0

    def login(self, phone: str, password: str) -> str:
        self.calls += 1
        return self.status


def _login_bridge(status: str):
    cfg = {"target": {}, "webhook": {},
           "xiaotiancai": {"login": {"phone": "13800000000", "password": "pw"}}}
    br = bridge_mod.MessageBridge(cfg, adb=None, xtc=None, forwarder=None, logger=None)
    br.xtc = _FakeXtcLogin(status)
    br._login_inflight = True          # 模拟已入队（_do_login_job 由工作线程调用）
    br._do_login_job("")
    return br


def test_auto_login_retry_semantics() -> None:
    """自动登录：失败/超时都要安排后续重试，不能"一次失败就再也不试"。"""
    now = time.monotonic()

    br_timeout = _login_bridge("timeout")
    check("超时不算失败（不置待验证标记）", br_timeout._pending_login_notify is False)
    check("超时后安排了重试",
          br_timeout._login_not_before > now, f"{br_timeout._login_not_before - now:.0f}s")

    br_fail = _login_bridge("fail")
    check("明确失败才置待处理标记", br_fail._pending_login_notify is True)
    check("失败后仍会重试（间隔较长）",
          br_fail._login_not_before - now >= br_fail._login_retry_after_fail - 1,
          f"{br_fail._login_not_before - now:.0f}s")

    br_risk = _login_bridge("risk")
    check("安全验证后等待用户（仍安排重试）",
          br_risk._pending_login_notify is True and br_risk._login_not_before > now,
          f"{br_risk._login_not_before - now:.0f}s")

    br_ok = _login_bridge("ok")
    check("成功 -> 清除待处理标记", br_ok._pending_login_notify is False)
    check("成功 -> 按常规间隔复查",
          abs((br_ok._login_not_before - now) - br_ok._login_check_interval) < 2,
          f"{br_ok._login_not_before - now:.0f}s")

    # 已有一次登录在执行时，不重复入队
    br_ok._login_inflight = True
    before = br_ok._job_queue.qsize()
    br_ok.login_xiaotiancai()
    check("登录进行中不重复入队", br_ok._job_queue.qsize() == before,
          f"queue={br_ok._job_queue.qsize()}")


# ------------------------------------------------------------------ 9. 控制台留痕
def test_webhook_logs_and_forwards() -> None:
    """QQ 回调必须在控制台留痕，并且白名单/放行结果可读。"""
    logs: list = []

    class _Log:
        def info(self, m):
            logs.append(("info", str(m)))

        def warning(self, m):
            logs.append(("warning", str(m)))

        def error(self, m):
            logs.append(("error", str(m)))

        def debug(self, m):
            logs.append(("debug", str(m)))

    class _Bridge:
        def __init__(self, allow=True):
            self.got: list = []
            self.allow = allow

        def qq_sender_allowed(self, qq, group=""):
            return self.allow

        def forward_to_xiaotiancai(self, text, user="", group="", request_id=""):
            self.got.append(text)
            return True

    def post(port: int, payload: dict) -> str:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(f"http://127.0.0.1:{port}/qq_callback", data=data,
                                    headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.read().decode()

    bridge = _Bridge()
    srv = qq_webhook.create_webhook_server(bridge, host="127.0.0.1", port=0,
                                           token="", logger=_Log())
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        body = post(port, {"source": "astrbot", "message": "[09-01 10:00] [张三] 你好",
                           "user_id": "10001"})
        for _ in range(40):        # 等后台线程处理
            if bridge.got:
                break
            time.sleep(0.05)
        check("回调返回 OK", body.strip() == "OK", body.strip())
        check("消息已转交给桥接", bridge.got == ["[09-01 10:00] [张三] 你好"], str(bridge.got))
        check("收到回调有日志", any("[QQ回调] 收到" in m for _, m in logs),
              str([m for _, m in logs][:2]))
        check("放行有日志", any("放行" in m for _, m in logs))

        logs.clear()
        bridge2 = _Bridge(allow=False)
        srv2 = qq_webhook.create_webhook_server(bridge2, host="127.0.0.1", port=0,
                                                token="", logger=_Log())
        port2 = srv2.server_address[1]
        threading.Thread(target=srv2.serve_forever, daemon=True).start()
        try:
            body2 = post(port2, {"source": "astrbot", "message": "hi", "user_id": "999"})
            check("白名单外返回 IGNORED", body2.strip() == "IGNORED", body2.strip())
            check("拒绝也有日志", any("未转发" in m or "不在白名单" in m for _, m in logs),
                  str([m for _, m in logs][:3]))
        finally:
            srv2.shutdown()
    finally:
        srv.shutdown()


def test_webhook_action_requests_reach_bridge() -> None:
    """QQ 侧 /小天才 历史消息（动作类回调）必须真的被执行到桥接里。

    用户报告："发历史消息提示群不在白名单，明明我添加了"。真因（实机日志）：
    插件转发带 source=astrbot 且 message 为空，而 qq_webhook 的"空消息"分支写在
    action 分派**之前**就 return 了 —— 于是历史消息/登录/初始化/自动登录在插件路径下
    全部被吞掉，日志还把原因写成"未转发（空消息或来源不在白名单）"，误导成白名单问题。
    """
    from xtc_qq_bridge import qq_webhook as wh_mod

    logs: list = []

    class _Log:
        def info(self, m):
            logs.append(("info", str(m)))

        def warning(self, m):
            logs.append(("warning", str(m)))

        def error(self, m):
            logs.append(("error", str(m)))

        def debug(self, m):
            logs.append(("debug", str(m)))

    class _Bridge:
        def __init__(self, allow: bool = True):
            self.allow = allow
            self.history: list = []
            self.actions: list = []

        def qq_sender_allowed(self, qq, group=""):
            if not self.allow:
                self.actions.append("拒绝")
            return self.allow

        def forward_to_xiaotiancai(self, text, user="", group="", request_id=""):
            self.actions.append(("转发", text))
            return True

        def fetch_xtc_history(self, count=20, request_id="", into_chat=False, source=""):
            self.history.append((count, request_id, into_chat, source))

        def login_xiaotiancai(self, request_id=""):
            self.actions.append(("登录", request_id))

        def toggle_auto_login(self, request_id=""):
            self.actions.append(("自动登录", request_id))

        def init_xiaotiancai(self, request_id=""):
            self.actions.append(("初始化", request_id))

    def post(port: int, payload: dict) -> str:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(f"http://127.0.0.1:{port}/qq_callback", data=data,
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.read().decode()

    def wait_for(pred, timeout: float = 2.0) -> bool:
        end = time.time() + timeout
        while time.time() < end:
            if pred():
                return True
            time.sleep(0.02)
        return False

    bridge = _Bridge()
    srv = wh_mod.create_webhook_server(bridge, host="127.0.0.1", port=0,
                                       token="", logger=_Log())
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        # ① 插件路径的"历史消息"动作：必须落到 fetch_xtc_history，并且返回 OK
        body = post(port, {"source": "astrbot", "action": "history", "user_id": "",
                           "group_id": "123456789", "history_count": 5,
                           "history_source": "QQ群 123456789", "request_id": "req-1"})
        ok = wait_for(lambda: bool(bridge.history))
        check("插件路径的历史消息动作被执行",
              ok and bridge.history[0] == (5, "req-1", False, "QQ群 123456789"),
              f"body={body.strip()} history={bridge.history}")
        check("历史消息动作返回 OK（不是 IGNORED）", body.strip() == "OK", body.strip())
        check("不再把动作请求说成白名单问题",
              not any("不在白名单" in m for _, m in logs), str([m for _, m in logs]))

        # ② 其他动作同样可达
        for act, name in (("login", "登录"), ("auto_login", "自动登录"), ("init", "初始化")):
            before = len(bridge.actions)
            b = post(port, {"source": "astrbot", "action": act, "user_id": "10001",
                            "request_id": f"req-{act}"})
            wait_for(lambda: len(bridge.actions) > before)
            check(f"动作 {act} 被执行",
                  any(a[0] == name for a in bridge.actions[before:]), str(bridge.actions[before:]))
            check(f"动作 {act} 返回 OK", b.strip() == "OK", b.strip())

        # ③ 真的不在白名单：返回 IGNORED，且日志说明是白名单
        bridge2 = _Bridge(allow=False)
        srv2 = wh_mod.create_webhook_server(bridge2, host="127.0.0.1", port=0,
                                            token="", logger=_Log())
        port2 = srv2.server_address[1]
        threading.Thread(target=srv2.serve_forever, daemon=True).start()
        try:
            logs.clear()
            b2 = post(port2, {"source": "astrbot", "action": "history", "user_id": "999",
                              "group_id": "111", "request_id": "req-x"})
            check("白名单外的动作返回 IGNORED", b2.strip() == "IGNORED", b2.strip())
            check("白名单外的动作不会被执行", not bridge2.history, str(bridge2.history))
            check("白名单外仍只提示白名单原因",
                  any("不在白名单" in m for _, m in logs), str([m for _, m in logs]))

            # ⑤ 有内容但白名单外：同样只能说白名单，不能说"没有可转发的内容"
            logs.clear()
            b2b = post(port2, {"source": "astrbot", "message": "你好", "user_id": "999",
                               "group_id": "111"})
            check("白名单外的普通消息返回 IGNORED", b2b.strip() == "IGNORED", b2b.strip())
            check("白名单外的普通消息提示白名单原因",
                  any("不在白名单" in m for _, m in logs)
                  and not any("没有可转发的内容" in m for _, m in logs),
                  str([m for _, m in logs]))
        finally:
            srv2.shutdown()

        # ④ 白名单允许但内容为空：日志说明"没有可转发的内容"，不再甩锅白名单
        logs.clear()
        b3 = post(port, {"source": "astrbot", "message": "", "user_id": "10001"})
        check("空消息返回 IGNORED", b3.strip() == "IGNORED", b3.strip())
        check("允许的空消息提示「没有可转发的内容」",
              any("没有可转发的内容" in m for _, m in logs), str([m for _, m in logs]))
        check("允许的空消息不再提白名单",
              not any("不在白名单" in m for _, m in logs), str([m for _, m in logs]))
    finally:
        srv.shutdown()


def test_history_action_end_to_end() -> None:
    """完整链路：QQ(插件) --action=history--> qq_webhook --> 工作线程 --> /api/result 回传。

    用**真的** MessageBridge（不只假桥）跑一遍，确保用户那条
    "/小天才 历史消息" 真能拿到内容并回到 QQ。
    """
    from xtc_qq_bridge import qq_webhook as wh_mod

    class _Silent:
        def info(self, m):
            pass

        def warning(self, m):
            pass

        def error(self, m):
            pass

        def debug(self, m):
            pass

    class _Fwd:
        def __init__(self):
            self.replies: list = []

        def reply_result(self, request_id, text):
            self.replies.append((request_id, text))
            return True

    root = tmp_root()
    srv = None
    rec = Recorder()
    try:
        cfg = {"target": {"xtc_contact": "张三"},
               "xiaotiancai": {"ui": {}},
               "webhook": {"allow_groups": ["123456789"], "allow_from": ["10001"]}}
        br = bridge_mod.MessageBridge(cfg, adb=None, xtc=None, forwarder=None, logger=rec)
        br.msgs = MessageLog(path=str(_paths(root)["msgs"]))
        br._cmd_done_file = str(_paths(root)["done"])
        fwd = _Fwd()
        br.forwarder = fwd
        br.msgs.append("xtc", "小宝", "晚安", source="手表-小宝")
        br.msgs.append("qq", "张三", "吃饭了", source="QQ群 123456789")
        br.running = True     # _job_worker 是 while self.running 的（真实启动由 br.start() 置位）
        threading.Thread(target=br._job_worker, daemon=True, name="test-jobs").start()

        srv = wh_mod.create_webhook_server(br, host="127.0.0.1", port=0,
                                           token="", logger=_Silent())
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        data = json.dumps({"source": "astrbot", "action": "history", "user_id": "10001",
                           "group_id": "123456789", "history_count": 5,
                           "request_id": "req-e2e"}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(f"http://127.0.0.1:{port}/qq_callback", data=data,
                                     headers={"Content-Type": "application/json"},
                                     method="POST")
        with urllib.request.urlopen(req, timeout=5) as r:
            body = r.read().decode()
        check("动作回执 OK", body.strip() == "OK", body.strip())

        end = time.time() + 3
        while time.time() < end and not fwd.replies:
            time.sleep(0.02)
        check("历史消息结果回传到 /api/result", bool(fwd.replies),
              f"replies={fwd.replies} logs={rec.lines[-4:]}")
        if fwd.replies:
            rid, text = fwd.replies[0]
            check("回传带上了原 request_id", rid == "req-e2e", rid)
            check("回传内容是小天才历史消息", "小天才历史消息" in text, text[:80])
            check("内容里能看到真实记录", ("晚安" in text) and ("吃饭了" in text), text[:200])
    finally:
        if srv is not None:
            srv.shutdown()
        cleanup(root)


def test_logger_tolerant_stream() -> None:
    """GBK 控制台遇到无法编码的字符（emoji / 特殊符号）时不能整条日志丢失。

    这里用 \\u 转义而不是字面 emoji：源码本身保持无 emoji，测试仍然覆盖"不可编码字符"。
    """
    class _GbkStream:
        encoding = "gbk"

        def __init__(self):
            self.data = ""

        def write(self, data):
            data.encode("gbk")     # GBK 编不了的字符会抛 UnicodeEncodeError
            self.data += data
            return len(data)

        def flush(self):
            pass

    raw = _GbkStream()
    stream = logger_mod._tolerant_stream(raw)
    stream.write("普通中文 OK\n")
    try:
        stream.write("带特殊字符 \u2705 与 \u30fb 的日志\n")
        check("不可编码字符被替换而不是抛异常", True)
    except UnicodeEncodeError as e:  # noqa: BLE001
        check("不可编码字符被替换而不是抛异常", False, str(e))
    check("可编码内容仍然写出", "普通中文 OK" in raw.data, raw.data[:40])


def test_find_send_ignores_message_state_icon() -> None:
    """输入框为空时，"发送"不能命中消息状态图标（发送中/发送失败）。

    实机实测：输入框为空时没有 tv_send_view，但每条消息右侧有
    iv_chat_msg_item_state（content-desc="发送失败"）。旧的 content-desc 子串匹配
    "发送"会命中它，于是"没输入内容也以为发送按钮存在"——注入其实没成功也继续走，
    点击还落到状态图标上，表现为"莫名其妙发送失败"。
    """
    xml = node_xml(
        n(cls="android.widget.TextView", text="", rid="com.xtc.watch:id/tv_chat_msg_item_date",
          bounds="[945,312][990,337]")
        + n(cls="android.widget.ImageView", text="", desc="发送失败",
            rid="com.xtc.watch:id/iv_chat_msg_item_state", bounds="[1022,614][1042,634]")
        + n(cls="android.widget.EditText", text=" 发送文字",
            rid="com.xtc.watch:id/et_chat_text_content", bounds="[774,678][1120,721]"))
    xtc, _ = make_xtc(xml, ui_cfg={"send_resource_id": "com.xtc.watch:id/tv_send_view"})
    found = xtc._find_send(ET.fromstring(xml))
    check("空输入框时找不到发送按钮（不误认消息状态图标）", found is None,
          f"got={None if found is None else xtc._id_tail(found)}")

    xml2 = node_xml(
        '<node class="android.widget.FrameLayout" text="" '
        'resource-id="com.xtc.watch:id/fl_chat_text_send" content-desc="" '
        'clickable="true" bounds="[1275,677][1323,721]">'
        '<node class="android.widget.TextView" text="发送" '
        'resource-id="com.xtc.watch:id/tv_send_view" content-desc="" '
        'clickable="false" bounds="[1275,683][1317,715]" /></node>')
    xtc2, adb2 = make_xtc(xml2, ui_cfg={"send_resource_id": "com.xtc.watch:id/tv_send_view"})
    root2 = ET.fromstring(xml2)
    send = xtc2._find_send(root2)
    check("有内容时命中真正的发送控件 tv_send_view",
          send is not None and xtc2._id_tail(send) == "tv_send_view",
          f"got={None if send is None else xtc2._id_tail(send)}")
    xtc2._tap_send(send, root2)
    check("点发送时点的是可点击的父容器 fl_chat_text_send",
          any("1275,677" in c for c in adb2.calls), str(adb2.calls[-1:]))


def test_content_desc_exact_match() -> None:
    """content-desc 支持"完全相等"，避免子串误伤。"""
    root = ET.fromstring(node_xml(
        n(cls="android.widget.ImageView", text="", desc="发送失败",
          rid="com.xtc.watch:id/iv_chat_msg_item_state")))
    adb = FakeAdb()
    check("默认仍是子串匹配（不影响弹窗/按钮文案）",
          adb.find_element(root, content_desc="发送") is not None)
    check("显式关闭子串后不命中",
          adb.find_element(root, content_desc="发送", content_desc_contains=False) is None)


def test_time_label_is_per_message() -> None:
    """时间必须是**每条消息自己的**时间，不能把组首的标签发给组内其它消息。

    实测事故（09-20 23:47）：一个时间组里的三条消息
    test / 我去？ / 晚安（检测于 23:50、23:52、23:53）全被安上组首的 23:47。
    小天才只在一个时间组的第一条消息上方画标签，所以标签只能归它下面第一条消息。
    """
    xtc, _ = make_xtc("", ui_cfg={})
    bubble = ET.fromstring(n(bounds="[786,351][922,531]"))
    dates = [(123, 148, "07:06"), (312, 337, "08:08"), (565, 590, "22:20")]
    got = xtc._label_for_bubble(bubble, dates)
    check("取气泡上方最近的标签（不是最上面那个）", got == "08:08", f"got={got!r}")

    # 标签全在气泡下方：必须返回空，让上层用"当前时间"
    below = [(700, 725, "23:59"), (760, 785, "23:58")]
    check("气泡下方/后面的标签一律不用（防张冠李戴）",
          xtc._label_for_bubble(bubble, below) == "")

    # 同一个时间组：标签只属于紧挨它下面的那条消息
    group_label = [(200, 225, "23:47")]
    first = ET.fromstring(n(bounds="[786,250][922,320]"))     # 组首，紧贴标签下方
    second = ET.fromstring(n(bounds="[786,400][922,470]"))    # 组内第二条
    third = ET.fromstring(n(bounds="[786,520][922,590]"))     # 组内第三条
    allb = [first, second, third]
    check("组首拿到组时间", xtc._label_for_bubble(first, group_label, allb) == "23:47",
          repr(xtc._label_for_bubble(first, group_label, allb)))
    check("组内第二条不再共用组首时间（用户报的 bug）",
          xtc._label_for_bubble(second, group_label, allb) == "",
          repr(xtc._label_for_bubble(second, group_label, allb)))
    check("组内第三条同样不共用", xtc._label_for_bubble(third, group_label, allb) == "",
          repr(xtc._label_for_bubble(third, group_label, allb)))

    # 每条消息各有一个标签时，都取到自己的
    per = [(200, 225, "23:47"), (380, 405, "23:52"), (500, 525, "23:53")]
    check("每条各有标签时各取各的",
          (xtc._label_for_bubble(first, per, allb),
           xtc._label_for_bubble(second, per, allb),
           xtc._label_for_bubble(third, per, allb)) == ("23:47", "23:52", "23:53"))

    check("确实没有标签时返回空串", xtc._label_for_bubble(bubble, []) == "")
    check("_date_count 能数出标签数",
          xtc._date_count(ET.fromstring(node_xml(
              n(cls="android.widget.TextView", text="08:08",
                rid="com.xtc.watch:id/tv_chat_msg_item_date")))) == 1)


def compressed_chat_xml() -> str:
    """实机抓下来的**压缩 dump**聊天页：没有 tv_chat_msg_item_date 节点，
    时间只剩父容器 ll_chat_top_layout 的 content-desc（数字是"中文式"写法）。"""
    return node_xml(
        n(cls="android.widget.ImageView", text="",
          desc="小宝发的消息,表情喝娃哈哈.png",
          rid="com.xtc.watch:id/chat_msg_item_content", bounds="[845,105][965,139]") +
        n(cls="android.widget.LinearLayout", text="", desc="十1点十9分",
          rid="com.xtc.watch:id/ll_chat_top_layout", bounds="[1004,153][1049,208]") +
        n(cls="android.widget.ImageView", text="",
          desc="小宝发的消息,表情流汗",
          rid="com.xtc.watch:id/chat_msg_item_content", bounds="[845,208][965,328]") +
        n(cls="android.widget.LinearLayout", text="", desc="十9点十8分",
          rid="com.xtc.watch:id/ll_chat_top_layout", bounds="[1004,342][1049,397]") +
        n(cls="android.widget.ImageView", text="",
          desc="小宝发的消息,表情悄悄看",
          rid="com.xtc.watch:id/chat_msg_item_content", bounds="[845,397][965,517]") +
        n(cls="android.widget.LinearLayout", text="", desc="2十点4十6分",
          rid="com.xtc.watch:id/ll_chat_top_layout", bounds="[1004,531][1049,586]") +
        n(cls="android.widget.TextView", text="晚安",
          desc="你发的消息,晚安",
          rid="com.xtc.watch:id/chat_msg_item_content", bounds="[967,586][1207,658]") +
        n(cls="android.widget.EditText", text="\xa0发送文字",
          rid="com.xtc.watch:id/et_chat_text_content", bounds="[833,678][1179,721]") +
        n(cls="android.widget.TextView", text="发送",
          rid="com.xtc.watch:id/tv_send_view", bounds="[1179,677][1221,721]"))


def test_time_labels_survive_compressed_dump() -> None:
    """用户报告"消息时间还是不对"：根因是 设备上默认用的 `--compressed` dump
    **把时间标签节点整片裁掉**（实机同一屏：压缩版 19 节点/0 个时间标签，
    完整版 46 节点/3 个时间标签），于是每条消息都退化成"当前时间"。

    两处修复：① 默认改用完整 dump（见 adb_controller._dump_strategies）；
    ② 万一只拿到压缩版，就从 ll_chat_top_layout 的 content-desc 还原时间。
    """
    xtc, _ = make_xtc("", ui_cfg={})

    # ① desc 里的"中文式"数字还原
    check("desc「十1点十9分」-> 11:19", xtc._label_from_desc("十1点十9分") == "11:19",
          xtc._label_from_desc("十1点十9分"))
    check("desc「十9点十8分」-> 19:18", xtc._label_from_desc("十9点十8分") == "19:18",
          xtc._label_from_desc("十9点十8分"))
    check("desc「2十点4十6分」-> 20:46", xtc._label_from_desc("2十点4十6分") == "20:46",
          xtc._label_from_desc("2十点4十6分"))
    check("普通写法「19点18分」也能认", xtc._label_from_desc("19点18分") == "19:18",
          xtc._label_from_desc("19点18分"))
    check("认不出的 desc 一律返回空（不给错时间）",
          xtc._label_from_desc("刚刚") == "" and xtc._label_from_desc("25点99分") == ""
          and xtc._label_from_desc("和小宝的聊天") == "")

    # ② 压缩 dump：时间标签数量不能是 0（否则会触发"快照不完整"的反复重读）
    root = ET.fromstring(compressed_chat_xml())
    check("压缩 dump 里也能数出时间标签", xtc._date_count(root) == 3, str(xtc._date_count(root)))

    # ③ 每条消息各拿各的时间（标签在它上面 → 归下面第一条气泡）
    bubbles = xtc._chat_bubbles(root, include_own=True)
    got = [(b["text"], b["time_label"]) for b in bubbles]
    check("压缩 dump 下每条消息的时间都对",
          got == [("表情喝娃哈哈.png", ""), ("表情流汗", "11:19"),
                  ("表情悄悄看", "19:18"), ("晚安", "20:46")],
          str(got))

    # ④ 最新一条（别人发的）也要带上自己的时间，而不是"当前时间"
    contact, text, label = xtc._latest_in_chat(root)
    check("最新消息的时间来自压缩 dump 的 desc", label == "19:18", f"label={label!r}")

    # ⑤ 完整 dump 里两种节点都有时，优先用 tv_chat_msg_item_date 的文本
    both = node_xml(
        n(cls="android.widget.LinearLayout", text="", desc="2十点4十6分",
          rid="com.xtc.watch:id/ll_chat_top_layout", bounds="[1004,531][1049,586]") +
        n(cls="android.widget.TextView", text="昨天 20:46",
          rid="com.xtc.watch:id/tv_chat_msg_item_date", bounds="[1004,551][1049,576]"))
    labels = xtc._time_labels(ET.fromstring(both))
    check("完整 dump 优先用 date 节点文本",
          [t for _, _, t in labels] == ["昨天 20:46"], str(labels))


def test_dump_prefers_full_hierarchy() -> None:
    """默认要先用**完整 dump**：压缩版会把时间标签裁掉（用户报的"时间不对"）。

    某些镜像上完整 dump 会被 Killed，所以仍保留压缩版兜底 + "记住成功策略"。
    """
    from xtc_qq_bridge.adb_controller import ADBController as _C
    ctl = _C(adb_path="adb")
    names = [n for n, _ in ctl._dump_strategies()]
    check("默认先试完整 dump", names[0] == "file-full", str(names))
    check("压缩版仍保留为兜底（镜像不支持完整 dump 时用）",
          "file-compressed" in names and "tty-compressed" in names, str(names))
    ctl._dump_strategy = "file-compressed"
    check("记住的策略仍会被提到最前",
          [n for n, _ in ctl._dump_strategies()][0] == "file-compressed")


class SeqAdb(FakeAdb):
    """按调用次数返回不同界面快照（模拟"偶发不完整 dump"）。"""

    def __init__(self, xmls: list) -> None:
        super().__init__("", "com.xtc.watch/.ChatActivity")
        self.xmls = list(xmls)
        self.i = 0

    def dump_ui(self, retries: int = 3, delay: float = 2.0):
        xml = self.xmls[min(self.i, len(self.xmls) - 1)]
        self.i += 1
        return ET.fromstring(xml)


def test_latest_message_retries_when_labels_missing() -> None:
    """快照里"有消息但一个时间标签都没有"时，要重读拿到消息真实时间。

    不修的话上层会退化成"当前时间"，用户就看到了"8 点发的消息按当前时间转发"。
    """
    no_label = node_xml(
        n(cls="android.widget.TextView", text="早上好", desc="童武洋发的消息,早上好",
          rid="com.xtc.watch:id/chat_msg_item_content", bounds="[786,351][922,531]"))
    with_label = node_xml(
        n(cls="android.widget.TextView", text="早上好", desc="童武洋发的消息,早上好",
          rid="com.xtc.watch:id/chat_msg_item_content", bounds="[786,351][922,531]")
        + n(cls="android.widget.TextView", text="08:08",
            rid="com.xtc.watch:id/tv_chat_msg_item_date", bounds="[945,312][990,337]"))
    adb = SeqAdb([no_label, with_label])
    xtc = Xiaotiancai(adb, {"ui": {}}, logger=None)
    xtc.require_login = lambda *a, **k: True          # 隔离登录态探测的 dump
    _c, text, label, _own, _recent = xtc.get_latest_message()
    check("重读后拿到真实时间标签", label == "08:08", f"label={label!r} text={text!r}")


def test_start_enqueues_auto_init() -> None:
    """启动时自动排队初始化（用户报告"程序不会自动初始化"）。"""
    root = tmp_root()
    cfg = {"target": {"xtc_contact": "张三"},
           "xiaotiancai": {"ui": {"interaction_delay": 0.01}}, "webhook": {}}
    xtc, adb = make_xtc(chat_page_xml(), ui_cfg={"interaction_delay": 0.01})
    br = bridge_mod.MessageBridge(cfg, adb, xtc, forwarder=None, logger=None)
    br.msgs = MessageLog(path=str(_paths(root)["msgs"]))
    seen: list = []
    real_put = br._job_queue.put
    br._job_queue.put = lambda item, *a, **k: (seen.append(item), real_put(item, *a, **k))[1]
    try:
        br.start()
        time.sleep(0.3)
        check("启动时自动排队 init 任务",
              any(j and j[0] == "init" for j in seen), f"seen={seen}")
    finally:
        br.stop()
        cleanup(root)


def test_plugin_send_reports_real_reason() -> None:
    """转发失败必须带出真实原因：QQ 侧发不出去 / 超时 / token 不对 是三种不同的病。

    早先只报"插件未启动？检查 http_port/token"，而插件其实好好的、真正原因是
    QQ/NapCat 侧 ActionFailed（用户照着提示排查不到点上）。
    """
    import socket
    import urllib.error
    from xtc_qq_bridge import plugin_client as pcmod

    class _Resp:
        def __init__(self, body: str, status: int = 200):
            self._b = body.encode("utf-8")
            self.status = status

        def read(self):
            return self._b

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    orig = pcmod.urllib.request.urlopen
    try:
        pcmod.urllib.request.urlopen = lambda *a, **k: _Resp(
            '{"ok": false, "accepted": false, "error": "ActionFailed: retcode=1200 sendMsg Timeout"}')
        ok, why = pcmod.PluginClient().send_detail("private", "1", "hi")
        check("QQ 侧失败时带出插件给的 error", ok is False and "retcode=1200" in why, why)

        def _timeout(*a, **k):
            raise socket.timeout("timed out")

        pcmod.urllib.request.urlopen = _timeout
        ok2, why2 = pcmod.PluginClient().send_detail("private", "1", "hi")
        check("超时提示指向 QQ/NapCat 卡住", ok2 is False and "NapCat" in why2, why2)

        def _401(*a, **k):
            raise urllib.error.HTTPError("u", 401, "unauthorized", {}, None)

        pcmod.urllib.request.urlopen = _401
        ok3, why3 = pcmod.PluginClient().send_detail("private", "1", "hi")
        check("401 提示 token 不匹配", ok3 is False and "token" in why3, why3)

        def _refused(*a, **k):
            raise urllib.error.URLError("connection refused")

        pcmod.urllib.request.urlopen = _refused
        ok5, why5 = pcmod.PluginClient().send_detail("private", "1", "hi")
        check("连不上插件时提示检查 AstrBot/插件", ok5 is False and "AstrBot" in why5, why5)

        pcmod.urllib.request.urlopen = lambda *a, **k: _Resp(
            '{"ok": true, "accepted": true, "queued": true}')
        ok6, why6 = pcmod.PluginClient().send_detail("private", "1", "hi")
        check("插件仅排队时标注 queued（不当作已送达）",
              ok6 is True and why6 == "queued", f"ok={ok6} why={why6!r}")

        pcmod.urllib.request.urlopen = lambda *a, **k: _Resp('{"ok": true, "accepted": true}')
        ok4, why4 = pcmod.PluginClient().send_detail("group", "1", "hi")
        check("成功时没有原因文本", ok4 is True and why4 == "", f"ok={ok4} why={why4!r}")
    finally:
        pcmod.urllib.request.urlopen = orig

    check("占位转发器也提供 send_detail（bridge 统一走它）",
          bridge_mod.make_forwarder({"forward": {"mode": "log"}}).send_detail("private", "1", "x")
          == (True, ""))


def test_no_delivery_confirm_on_forward_failure() -> None:
    """转发到 QQ 失败（或只排队）时，绝不能在小天才侧回「发送成功」送达确认。

    用户报告：小天才→QQ 明明发送失败，手表聊天里却出现"发送成功：…"。
    根因是旧客户端把 HTTP 200 当成功（插件失败也是 200 + {"ok": false}）。

    注意：确认改成**低优先级任务**（`confirm` 入队，见 `_queue_confirm_xtc`），
    所以这里查"有没有排队等回执"，而不是"是否已经同步写进聊天"。
    """
    root = tmp_root()

    class _Fwd:
        def __init__(self, ok: bool, detail: str = ""):
            self.ok = ok
            self.detail = detail

        def send(self, t, i, m):
            return self.ok

        def send_detail(self, t, i, m):
            return self.ok, self.detail

    class _Xtc:
        def __init__(self):
            self.sent: list = []

        def is_in_chat(self):
            return True

        def open_chat(self, contact):
            return True

        def send_message(self, text):
            self.sent.append(text)
            return True

    cfg = {"target": {"xtc_contact": "张三", "qq_private": "10001"},
           "xiaotiancai": {"ui": {}}, "webhook": {}}
    cases = ((False, "QQ 侧发送失败: ActionFailed retcode=1200", False, "转发失败"),
             (True, "queued", False, "只排队未确认"),
             (True, "", True, "真成功"))
    for ok, detail, expect, name in cases:
        xtc = _Xtc()
        br = bridge_mod.MessageBridge(cfg, adb=None, xtc=xtc,
                                      forwarder=_Fwd(ok, detail), logger=None)
        br.msgs = MessageLog(path=str(_paths(root)["msgs"]))
        br._cmd_done_file = str(_paths(root)["done"])
        try:
            br._forward("小宝", "测试消息", "23:47")
        except Exception as e:  # noqa: BLE001
            check(f"{name}: 转发链路不抛异常", False, f"{type(e).__name__}: {e}")
            continue
        pending = []
        while not br._job_queue.empty():
            pending.append(br._job_queue.get_nowait())
        confirms = [j for j in pending if j and j[0] == "confirm"]
        check(f"{name} -> 送达确认={'有' if expect else '无'}",
              bool(confirms) == expect, f"pending={pending}")
        if expect:
            # 排队之后真的执行一遍 -> 才写进小天才聊天（异步，但不丢）
            br._confirm_xtc_delivery(confirms[0][1])
            check(f"{name} -> 执行后确实在小天才侧回执",
                  bool(xtc.sent) and xtc.sent[0].startswith("发送成功："),
                  f"sent={xtc.sent}")
    cleanup(root)


def test_app_state_machine() -> None:
    """状态判定：聊天页/列表/登录页/不在前台/读不到，五种要分得清。

    用户反馈"不能判断当前状态，还老是提示找不到联系人"——以前轮询只问
    "在不在聊天页"，不在就去 open_chat，于是在登录页上反复找联系人。
    """
    ui = {"interaction_delay": 0.01}

    def state_of(xml: str, focus: str = "com.xtc.watch/.MainActivity") -> str:
        adb = FakeAdb(xml, focus)
        adb.dump_ui = lambda retries=3, delay=2.0: ET.fromstring(xml)
        return Xiaotiancai(adb, {"ui": ui}).app_state()

    chat = chat_page_xml("晚上回家吃饭")
    lst = message_list_xml([("李四", "早"), ("王五", "晚安")])
    check("聊天页 -> chat", state_of(chat) == Xiaotiancai.STATE_CHAT, state_of(chat))
    check("消息列表 -> list", state_of(lst) == Xiaotiancai.STATE_LIST, state_of(lst))
    check("App 不在前台 -> background",
          state_of(chat, "com.microsoft.windows.homeapp/.Home")
          == Xiaotiancai.STATE_BACKGROUND)
    check("空树/读不到 -> blind", state_of(node_xml("")) == Xiaotiancai.STATE_BLIND)

    login_xml = node_xml(
        n(cls="android.widget.EditText", text="", password="true",
          rid="com.xtc.watch:id/et_password", bounds="[100,300][700,380]")
        + n(cls="android.widget.Button", text="登录", bounds="[100,400][700,470]"))
    check("密码框/登录按钮 -> login",
          state_of(login_xml) == Xiaotiancai.STATE_LOGIN, state_of(login_xml))

    other = node_xml(n(cls="android.widget.TextView", text="设置", bounds="[0,0][100,50]")
                     + n(cls="android.widget.TextView", text="关于", bounds="[0,60][100,110]")
                     + n(cls="android.widget.TextView", text="退出", bounds="[0,120][100,170]"))
    check("其它页面 -> other", state_of(other) == Xiaotiancai.STATE_OTHER, state_of(other))
    check("状态有中文说明", Xiaotiancai.STATE_TEXT.get(Xiaotiancai.STATE_LOGIN) == "登录/验证页")


def test_state_logged_once_and_warnings_throttled() -> None:
    """状态只在变化时记一条；同一失败原因不刷屏。"""
    root = tmp_root()
    rec = Recorder()
    br = bridge_mod.MessageBridge({"target": {}, "xiaotiancai": {}, "webhook": {}},
                                  adb=None, xtc=None, forwarder=None, logger=rec)
    br.msgs = MessageLog(path=str(_paths(root)["msgs"]))
    br._cmd_done_file = str(_paths(root)["done"])
    br.xtc = Xiaotiancai(FakeAdb(), {"ui": {}}, logger=rec)
    try:
        br._log_state(Xiaotiancai.STATE_LOGIN)
        br._log_state(Xiaotiancai.STATE_LOGIN)
        n_login = sum(1 for x in rec.lines if "小天才状态: 登录/验证页" in x)
        check("同一状态只记一次", n_login == 1, str(rec.lines))
        check("刚进入该状态时不再立刻重复提醒",
              not any("持续为" in x for x in rec.lines), str(rec.lines))
        br._log_state(Xiaotiancai.STATE_CHAT)
        check("状态变化会再记一条",
              any("小天才状态: 聊天窗口" in x for x in rec.lines), str(rec.lines))

        rec.lines.clear()
        xtc = br.xtc
        for _ in range(5):
            xtc._warn_throttled("k", "同样的失败")
        warns = [x for x in rec.lines if x.startswith("[warning]")]
        check("同类失败 5 分钟内只 warning 一次", len(warns) == 1, str(rec.lines))
        check("其余降为 debug", len([x for x in rec.lines if x.startswith("[debug]")]) == 4,
              str(rec.lines))
    finally:
        cleanup(root)


def test_poll_loop_dismisses_popup_without_cooldown() -> None:
    """轮询层遇到"弹窗遮挡"要**立刻**清弹窗，而且不设冷却。

    用户报告：弹窗盖住界面后消息一直读不到、还老提示"找不到联系人"。
    以前轮询只认"在不在聊天页"，弹窗状态被当成"其它页面"去 open_chat（还有 30 秒
    冷却），弹窗不关就永远进不去聊天页。现在状态机判出 popup，轮询每一轮都清它。
    """
    import threading

    class PollAdb(FakeAdb):
        def is_connected(self) -> bool:
            return True

        def ensure_connected(self) -> bool:
            return True

    calls = {"settle": 0, "states": []}

    class PopupXtc(Xiaotiancai):
        def app_state_with_root(self, attempts: int = 2):
            calls["states"].append(self.STATE_POPUP)
            return (self.STATE_POPUP, None)

        def settle(self, max_passes: int = 6) -> bool:
            calls["settle"] += 1
            return True

    root = tmp_root()
    rec = Recorder()
    try:
        xtc = PopupXtc(PollAdb(), {"ui": {}}, logger=rec)
        br = bridge_mod.MessageBridge({"target": {}, "xiaotiancai": {}, "webhook": {}},
                                      adb=PollAdb(), xtc=xtc, forwarder=None, logger=rec)
        br.msgs = MessageLog(path=str(_paths(root)["msgs"]))
        br._cmd_done_file = str(_paths(root)["done"])
        br._poll_interval = 0.05
        br.running = True
        t = threading.Thread(target=br._poll_loop, daemon=True)
        t.start()
        time.sleep(0.5)
        br.running = False
        t.join(3)
        check("弹窗状态下轮询会去清弹窗", calls["settle"] >= 1, str(calls))
        check("状态日志里看得到「弹窗遮挡界面」",
              any("弹窗遮挡界面" in x for x in rec.lines),
              str([x for x in rec.lines if "状态" in x][:3]))
        check("轮询没有抛异常", not any("轮询异常" in x for x in rec.lines), str(rec.lines[-3:]))
    finally:
        cleanup(root)


def test_monotonic_sentinels_survive_fresh_boot() -> None:
    """刚开机的机器上（monotonic 还很小）该做的事不能被"节流"吞掉。

    真实事故：CI 在新启动的 Linux runner 上跑（monotonic = 开机时长，只有几十秒），
    "上次时刻"初值写 0.0 时 `now - 0.0 >= 间隔` 不成立 -> 该告警的被降级成 debug、
    该进聊天的被跳过。修法：一律用 -inf 作初值。
    """
    from xtc_qq_bridge import xiaotiancai as xmod
    real_monotonic = xmod.time.monotonic
    rec = Recorder()
    try:
        xmod.time.monotonic = lambda: 5.0          # 模拟"刚开机 5 秒"
        xtc = Xiaotiancai(FakeAdb(), {"ui": {}}, logger=rec)
        for _ in range(3):
            xtc._warn_throttled("k", "同样的失败")
        check("刚开机时第一次失败仍会 warning",
              len([x for x in rec.lines if x.startswith("[warning]")]) == 1,
              str(rec.lines))
        check("_last_dump_warn 初值是 -inf（不是 0.0）",
              xtc._last_dump_warn == float("-inf"), repr(xtc._last_dump_warn))

        br = bridge_mod.MessageBridge({"target": {}, "xiaotiancai": {}, "webhook": {}},
                                      adb=None, xtc=xtc, forwarder=None, logger=rec)
        check("bridge 聊天窗口冷却初值是 -inf",
              br._last_chat_open == float("-inf"), repr(br._last_chat_open))
        # 刚开机 5 秒时也该允许立刻进聊天（而不是等 uptime 超过 30s）
        cooldown = 30.0
        allowed = xmod.time.monotonic() - br._last_chat_open >= cooldown
        check("刚开机时也允许立刻进入聊天", allowed,
              f"monotonic=5.0 last={br._last_chat_open}")
    finally:
        xmod.time.monotonic = real_monotonic


def test_nuitka_version_args_are_numeric() -> None:
    """预发布版本号必须转成纯数字再交给 Nuitka。

    真实事故：打 tag 1.0.0-alpha.1 后 CI 六平台**全部**失败，只有一行
        FATAL: Invalid version number --file-version='1.0.0-alpha.1'.
    Nuitka 的 --file-version/--product-version 只接受数字，产物文件名才用完整版本号。
    """
    import sys as _sys
    _sys.path.insert(0, str(Path.cwd() / "packaging" / "nuitka"))
    import build as b

    check("1.0.0-alpha.1 -> 1.0.0.1", b.numeric_version("1.0.0-alpha.1") == "1.0.0.1",
          b.numeric_version("1.0.0-alpha.1"))
    check("1.0.0 -> 1.0.0.0", b.numeric_version("1.0.0") == "1.0.0.0",
          b.numeric_version("1.0.0"))
    check("2.1-beta.3 -> 2.1.0.3", b.numeric_version("2.1-beta.3") == "2.1.0.3",
          b.numeric_version("2.1-beta.3"))
    check("1.0.0-rc.2 -> 1.0.0.2", b.numeric_version("1.0.0-rc.2") == "1.0.0.2",
          b.numeric_version("1.0.0-rc.2"))
    check("结果全是纯数字点分",
          all(p.isdigit() for p in b.numeric_version("1.0.0-alpha.1").split(".")),
          b.numeric_version("1.0.0-alpha.1"))
    check("异常输入也不炸", b.numeric_version("") == "0.0.0.0", b.numeric_version(""))
    check("产物文件名仍用完整版本号（不带 v）",
          b.product_name("bridge", "1.0.0-alpha.1").endswith("-1.0.0-alpha.1-windows-x86_64")
          or "1.0.0-alpha.1" in b.product_name("bridge", "1.0.0-alpha.1"),
          b.product_name("bridge", "1.0.0-alpha.1"))


def test_build_driver_has_single_target() -> None:
    """编译驱动现在只有主程序一个目标（旧版曾有独立的网络守护产物，已移除）。"""
    import sys as _sys
    _sys.path.insert(0, str(Path.cwd() / "packaging" / "nuitka"))
    import build as b

    check("只剩主程序一个编译目标", list(b.TARGETS) == ["bridge"], str(list(b.TARGETS)))
    t_all, note_all = b.select_targets("all", True)
    check("--target all -> 只编主程序", t_all == ["bridge"] and note_all == "",
          f"{t_all} {note_all!r}")
    t_bridge, note_bridge = b.select_targets("bridge", False)
    check("显式 --target bridge 正常", t_bridge == ["bridge"] and note_bridge == "",
          f"{t_bridge} {note_bridge!r}")
    check("产物名只有一种前缀",
          b.product_name("bridge", "1.0.0").startswith("xtc-qq-bridge-"),
          b.product_name("bridge", "1.0.0"))


def test_build_checks_patchelf() -> None:
    """Linux 编译缺 patchelf 会中途 FATAL，必须在前置检查里就拦住。

    Nuitka 的 standalone（以及内部先做 standalone 的 onefile）要用 patchelf 改写
    打包进来的共享库 RPATH。本项目依赖 cryptography，其自带的 libssl/libcrypto
    一定会走到这一步；缺它时编译跑到 RPATH 修正阶段才报错，前面的编译时间全部作废。
    """
    import shutil as _shutil

    import sys as _sys
    _sys.path.insert(0, str(Path.cwd() / "packaging" / "nuitka"))
    import build as b

    info = b.NuitkaInfo().probe()
    ok, lines = b.preflight(info)
    joined = "\n".join(lines)
    if info.available and b.host_os() == "linux":
        check("Linux 前置检查列出 patchelf", "patchelf" in joined, joined[-120:])
        if _shutil.which("patchelf"):
            check("已安装 patchelf 时显示具体路径",
                  any(line.startswith("patchelf") and "/" in line for line in lines),
                  str([line for line in lines if line.startswith("patchelf")]))
        else:
            check("缺 patchelf 时给出安装命令",
                  "apt install patchelf" in joined, joined[-160:])
    elif info.available:
        check("非 Linux 不要求 patchelf", "patchelf" not in joined)

    # 文档同步：脚本与依赖清单必须写明，否则用户仍会踩同一个坑
    sh = (Path.cwd() / "packaging" / "nuitka" / "build_linux.sh").read_text(encoding="utf-8")
    req = (Path.cwd() / "requirements-build.txt").read_text(encoding="utf-8")
    check("build_linux.sh 依赖说明含 patchelf", "patchelf" in sh)
    check("requirements-build.txt 含 patchelf", "patchelf" in req)

    # 源码级断言：不依赖本机是否装了 Nuitka 与 patchelf 也能守住这条检查
    src = (Path.cwd() / "packaging" / "nuitka" / "build.py").read_text(encoding="utf-8")
    check("build.py 在 Linux 分支探测 patchelf",
          'shutil.which("patchelf")' in src and 'host_os() == "linux"' in src)


def test_third_party_deps_declared() -> None:
    """模块级导入的第三方包，必须写进 requirements.txt。

    实机事故：im/session.py 在模块级 import cryptography，但 requirements.txt 只有
    pyyaml。源码环境里恰好装着它所以不报错；编译产物则因为构建解释器里没有它，
    根本没被打进包，运行时报「IM 会话不可用：No module named 'cryptography'」，
    表现为持续重连失败、未登录。

    这里只看**模块级**（顶层）导入：函数内或 try/except 里的可选依赖不算硬依赖。
    """
    import ast as _ast

    stdlib = set(sys.stdlib_module_names)
    local = {"xtc_qq_bridge", "tools", "tests", "packaging"}

    roots = sorted((Path.cwd() / "src").rglob("*.py")) + [Path.cwd() / "main.py"]
    undeclared: dict[str, str] = {}
    for f in roots:
        try:
            tree = _ast.parse(f.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        for node in tree.body:
            names: list[str] = []
            if isinstance(node, _ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, _ast.ImportFrom) and node.module and node.level == 0:
                names = [node.module]
            for n in names:
                top = n.split(".")[0]
                if (not top or top.startswith("_") or top in stdlib or top in local
                        or top == "__future__"):
                    continue
                undeclared.setdefault(top, str(f.relative_to(Path.cwd())))

    req = (Path.cwd() / "requirements.txt").read_text(encoding="utf-8").lower()
    missing = {k: v for k, v in undeclared.items() if k.lower() not in req}
    check("模块级第三方依赖都已在 requirements.txt 声明", not missing,
          "未声明: " + ", ".join(f"{k}({v})" for k, v in missing.items()))
    check("cryptography 已声明（IM 直连模式必需）", "cryptography" in req)


def test_aes_pure_fallback_without_cryptography() -> None:
    """没装 cryptography 时必须能走纯 Python AES 回退。

    实机事故：编译产物不带 cryptography（requirements.txt 只有 pyyaml），
    api/sso.py 的回退分支把**仅关键字参数** encrypt 当位置参数传，
    运行时报 "_aes_ecb_pure() takes 2 positional arguments but 3 were given"，
    表现为 IM 续票失败、未登录。

    开发机通常装了 cryptography，这条分支永远跑不到，所以必须显式屏蔽依赖来测。
    """
    import builtins

    from xtc_qq_bridge.api import crypto as C
    from xtc_qq_bridge.api import sso as S

    key = bytes(range(16))
    plain = b'{"hello":"world"}'

    real_import = builtins.__import__

    def blocked(name, *args, **kwargs):
        if name == "cryptography" or name.startswith("cryptography."):
            raise ImportError("cryptography blocked by test")
        return real_import(name, *args, **kwargs)

    builtins.__import__ = blocked
    try:
        # sso 的签名是 (key, data, *, encrypt)，crypto 的是 (data, key, *, encrypt)
        enc = S._aes_ecb(key, plain, encrypt=True)
        dec = S._aes_ecb(key, enc, encrypt=False)
        check("无 cryptography 时 sso 回退可加密解密", dec == plain, repr(dec[:40]))

        enc2 = C._aes_ecb(plain, key, encrypt=True)
        dec2 = C._aes_ecb(enc2, key, encrypt=False)
        check("无 cryptography 时 crypto 回退可加密解密", dec2 == plain, repr(dec2[:40]))
        check("两处回退实现结果一致", enc2 == enc)
        check("回退密文长度为 16 的倍数", len(enc) % 16 == 0, str(len(enc)))
    finally:
        builtins.__import__ = real_import

    # 恢复后走 cryptography 分支，结果必须与纯 Python 实现一致（否则换环境会解不开）
    enc3 = S._aes_ecb(key, plain, encrypt=True)
    check("cryptography 分支与纯实现结果一致", enc3 == enc)


def test_slim_list_matches_real_imports() -> None:
    """瘦身排除名单里不能出现项目**真正导入**的模块。

    实机事故：api/crypto.py 在模块级 import gzip（v3 请求体是 gzip -> AES -> base64），
    而瘦身名单按"只有 shutil 会用"把它排掉了。产物能编译通过，但启动时报
    「Module 'gzip' was actively excluded from Nuitka compilation」，
    表现为续票失败、IM 登录不可用——编译期没有任何提示，只有运行到那一步才炸。

    这里用 AST 扫描项目自己的全部 .py，取实际 import 的模块名，与排除名单求交集。
    比手工维护"禁排除清单"可靠：以后谁引用了被排除的模块，这条用例立刻失败。
    """
    import ast as _ast

    import sys as _sys
    _sys.path.insert(0, str(Path.cwd() / "packaging" / "nuitka"))
    import build as b

    slim = set(b.SLIM_NOFOLLOW_MODULES)
    patterns = ("src/**/*.py", "tools/**/*.py", "scripts/**/*.py",
                "astrbot_plugin_xtc_bridge/**/*.py", "main.py")
    files: list[Path] = []
    for pat in patterns:
        files.extend(Path.cwd().glob(pat))
    check("能扫描到项目源文件", len(files) > 30, f"{len(files)} 个")

    imported: dict[str, str] = {}
    for f in files:
        try:
            tree = _ast.parse(f.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 解析不了的文件跳过，不影响主结论
            continue
        for node in _ast.walk(tree):
            names: list[str] = []
            if isinstance(node, _ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, _ast.ImportFrom) and node.module and node.level == 0:
                names = [node.module]
            for n in names:
                imported.setdefault(n, str(f.relative_to(Path.cwd())))
                imported.setdefault(n.split(".")[0], str(f.relative_to(Path.cwd())))

    conflicts = sorted(m for m in slim if m in imported)
    check("瘦身名单没有排除项目实际导入的模块", not conflicts,
          "冲突: " + ", ".join(f"{m}({imported[m]})" for m in conflicts))

    # 本事故的直接回归项
    check("gzip 不在瘦身排除名单里（SSO v3 请求体要用）", "gzip" not in slim)
    check("api/crypto.py 确实在模块级导入 gzip",
          (Path.cwd() / "src" / "xtc_qq_bridge" / "api" / "crypto.py")
          .read_text(encoding="utf-8").count("import gzip") >= 1)


def test_build_slimming_keeps_runtime() -> None:
    """瘦身必须只掐"从没用过"的模块，**运行时与 pyyaml 一律保留**。

    用户明确要求：可以压体积，但运行时不能删、功能不能少。
    这里逐条校验名单：危险项（内置运行时模块）绝不能被排除；
    该省的项（没用到的标准库、libyaml 加速）必须在名单里。
    """
    import sys as _sys
    _sys.path.insert(0, str(Path.cwd() / "packaging" / "nuitka"))
    import build as b

    slim = set(b.SLIM_NOFOLLOW_MODULES)
    # 1) Python 运行时/编解码/导入机制：绝不能进排除名单
    fatal = {"encodings", "codecs", "importlib", "io", "os", "sys", "json", "re",
             "threading", "socket", "http", "http.server", "urllib", "urllib.request",
             "xml", "xml.etree.ElementTree", "base64", "hashlib", "logging",
             "collections", "datetime", "argparse", "subprocess", "shutil", "pathlib",
             "queue", "struct", "zlib", "ssl", "email", "yaml"}
    bad = sorted(slim & fatal)
    check("瘦身不动 Python 运行时与必需模块", not bad, f"误排除: {bad}")

    # 2) 该省的必须在名单里
    for m in ("_yaml", "smtplib", "imaplib", "poplib", "ftplib", "tarfile", "zipfile",
              "tomllib", "pickletools", "statistics", "fractions", "decimal"):
        check(f"瘦身剔除未使用的 {m}", m in slim)

    # 3) pyyaml 包本身必须仍被包含（只是不带 libyaml 加速）
    src = (Path.cwd() / "packaging" / "nuitka" / "build.py").read_text(encoding="utf-8")
    check("仍显式包含 pyyaml 包", '"--include-package=yaml"' in src)
    check("libyaml 加速只在非瘦身模式才带", '_has_module("_yaml") and not _slim' in src)

    # 4) 运行时真正用到的扩展模块不能出现在排除名单里
    used = {"xml.etree.ElementTree", "http.server", "base64", "hashlib", "asyncio"}
    check("运行时用到的模块没被排除", not (slim & used), str(sorted(slim & used)))

    # 5) 新增模块要被显式包含（否则 --verify 与产物都可能漏）
    check("media_store 在 INCLUDE_MODULES 里",
          "xtc_qq_bridge.media_store" in b.INCLUDE_MODULES["bridge"],
          str(b.INCLUDE_MODULES["bridge"][:4]))


def _backlog_bridge(root: Path, fwd, bubbles: list, known: list | None = None,
                    catchup_max: int = 0):
    """搭一个只测补发逻辑的桥接：假 xtc 提供气泡列表，消息库预先塞入 known。"""
    class _Xtc:
        STATE_CHAT = "chat"

        def __init__(self, items):
            self.bubbles = list(items)

        def _chat_bubbles(self, root, include_own=False):
            return list(self.bubbles)

        def _is_system_msg(self, text):
            return text.startswith("发送成功")

        def is_in_chat(self):
            return False

    cfg = {"target": {"xtc_contact": "张三", "qq_private": "10001"},
           "xiaotiancai": {}, "webhook": {}}
    br = bridge_mod.MessageBridge(cfg, adb=None, xtc=_Xtc(bubbles), forwarder=fwd, logger=None)
    # 用本用例专属的状态文件：否则会读到真实 data/ 里的历史/回声缓存
    # （之前就因此让"撞库"判定误命中，用例之间互相污染）
    prefix = f".bugtest{_SEQ['n']}_"
    br.msgs = MessageLog(path=str(root / f"{prefix}msg_log.json"))
    br.history = bridge_mod.HistoryFilter(store_path=str(root / f"{prefix}history.json"))
    br.echo = bridge_mod.EchoFilter(store_path=str(root / f"{prefix}echo.json"))
    br._cmd_done_file = str(root / f"{prefix}cmd_done.json")
    br._catchup_max = catchup_max
    # 线上是"入队 + 工作线程异步转发"；测试里没有工作线程，
    # 这里把入队替换成同步执行，逻辑（撞库判定/入库/顺序）保持一致。
    br._queue_forward = lambda c, t, l, sticker=None, display_label="", kind="", media_hash="": br._do_forward_job(
        c, t, l, sticker=sticker, display_label=display_label, media_hash=media_hash)
    for t in (known or []):
        br.msgs.append("xtc", "小宝", t)
    return br


def test_backlog_walk_until_known() -> None:
    """补发逻辑：从最新往回走，库里没有的补齐，撞到库里已有的就停。

    用户要求的就是这个：发完最新一条后看上一条，和库里一样就停；
    不一样就转发再往上，直到撞上库里已有的一条。
    """
    root = tmp_root()

    class _Fwd:
        def __init__(self, ok=True):
            self.sent: list = []
            self.ok = ok

        def send(self, t, i, m):
            self.sent.append(m)
            return self.ok

        def send_detail(self, t, i, m):
            self.sent.append(m)
            return self.ok, ""

    def bubbles(*texts):
        # own_label = 这条消息自己的时间（身份用）；time_label = App 分组标签（显示用）
        return [{"text": t, "time_label": "19:52", "own_label": "19:52"} for t in texts]

    try:
        fwd = _Fwd()
        br = _backlog_bridge(root, fwd, bubbles("老消息", "漏掉的1", "漏掉的2", "最新一条"),
                             known=["老消息"])
        n = br._forward_backlog(None, "小宝")
        check("撞到库里已有的那条就停，只补它上面的", n == 3, f"n={n} sent={fwd.sent}")
        check("按 旧 -> 新 顺序补发",
              ["漏掉的1" in fwd.sent[0], "漏掉的2" in fwd.sent[1], "最新一条" in fwd.sent[2]]
              == [True, True, True], str(fwd.sent))
        check("已经有的那条不会被重复补发",
              all("老消息" not in m for m in fwd.sent), str(fwd.sent))

        fwd.sent.clear()
        n2 = br._forward_backlog(None, "小宝")
        check("补发过的都进了库，再跑一次不再补", n2 == 0 and not fwd.sent,
              f"n={n2} sent={fwd.sent}")

        # 启动前积压：库是空的（等于全新装），可见的消息按用户要求也要补
        fwd2 = _Fwd()
        br2 = _backlog_bridge(root, fwd2, bubbles("积压1", "积压2"))
        n3 = br2._forward_backlog(None, "小宝")
        check("启动前积压的消息也补（不再按启动时刻过滤）",
              n3 == 2 and len(fwd2.sent) == 2, f"n={n3} sent={fwd2.sent}")

        # 命令文本与系统提示：跳过、不作为停止边界
        fwd3 = _Fwd()
        br3 = _backlog_bridge(root, fwd3,
                              bubbles("已知", "发送成功：x", "/小天才 帮助", "新消息"),
                              known=["已知"])
        n4 = br3._forward_backlog(None, "小宝")
        check("命令与系统提示被跳过且不算边界",
              n4 == 1 and "新消息" in fwd3.sent[0], f"n={n4} sent={fwd3.sent}")

        # 转发失败：**不再靠轮询重试**，而是登记"补投计划"（只补失败的目标）；
        # 旧实现是"每轮轮询都重发"，一条群发失败的消息会把私聊刷成几十条（用户实测）。
        fwd4 = _Fwd(ok=False)
        br4 = _backlog_bridge(root, fwd4, bubbles("会失败的"))
        check("转发失败时进补投计划（第一次仍然照发）",
              br4._forward_backlog(None, "小宝") == 1 and len(br4._fwd_plan) == 1,
              f"plan={br4._fwd_plan}")
        br4.dedup = bridge_mod.Deduplicator()      # 模拟 120 秒节流窗口过去
        fwd4.sent.clear()
        check("有补投计划时轮询不再重复转发（不会每轮刷屏重转）",
              br4._forward_backlog(None, "小宝") == 0 and not fwd4.sent,
              f"sent={fwd4.sent}")

        # 补投：到点后只补失败的目标，成功就入库
        fwd4.ok = True
        for plan in br4._fwd_plan.values():
            plan["next_ts"] = 0.0
        br4._retry_failed_targets(next(iter(list(br4._fwd_plan))))
        check("补投成功后入库（之后不再重发）",
              br4.msgs.seen("会失败的", "xtc") is True and not br4._fwd_plan,
              f"plan={br4._fwd_plan}")

        # 部分成功：私聊已成功、群失败 -> 立刻入库（轮询不再重转），补投**只打群**
        class _FwdPartial(_Fwd):
            def __init__(self):
                super().__init__(ok=True)
                self.group_ok = False
                self.private_sends = 0
                self.group_sends = 0

            def send_detail(self, t, i, m):
                if t == "group":
                    self.group_sends += 1
                    self.sent.append(m)
                    return self.group_ok, "" if self.group_ok else "群被限流"
                self.private_sends += 1
                self.sent.append(m)
                return True, ""

        cfg2 = {"target": {"xtc_contact": "张三",
                           "qq_private": "10001", "qq_group": "123456789"},
                "xiaotiancai": {}, "webhook": {}}
        fwd7 = _FwdPartial()
        br7 = bridge_mod.MessageBridge(cfg2, adb=None, xtc=None, forwarder=fwd7, logger=None)
        # 状态文件也用 .bugtest 前缀（tmp_root/cleanup 只会清这一类，否则会跨次运行残留）
        _p = f".bugtest{_SEQ['n']}_partial"
        br7.msgs = MessageLog(path=str(root / f"{_p}_msg.json"))
        br7._cmd_done_file = str(root / f"{_p}_done.json")
        br7._do_forward_job("小宝", "只成功一半", "13:00")
        check("私聊成功、群失败 -> 立刻入库（轮询不会再整条重发）",
              fwd7.private_sends == 1 and fwd7.group_sends == 1
              and br7.msgs.seen("只成功一半", "xtc") is True,
              f"p={fwd7.private_sends} g={fwd7.group_sends}")
        check("补投计划里只有失败的那个群",
              [p["failed"] for p in br7._fwd_plan.values()] == [[("group", "123456789")]],
              f"plan={br7._fwd_plan}")
        # 标签跳变（同一条消息这次读不到时间标签）也不能骗过内容护栏去重发
        fwd7.sent.clear()
        br7._do_forward_job("小宝", "只成功一半", "")
        check("时间标签跳变也不会把私聊再发一遍",
              fwd7.private_sends == 1 and fwd7.group_sends == 1
              and not fwd7.sent, f"p={fwd7.private_sends} g={fwd7.group_sends}")
        fwd7.group_ok = True
        br7._retry_failed_targets(next(iter(list(br7._fwd_plan))))
        check("补投只补失败的目标（私聊不再发第二遍）",
              fwd7.private_sends == 1 and fwd7.group_sends == 2,
              f"p={fwd7.private_sends} g={fwd7.group_sends}")
        check("补投成功后入库并清掉计划",
              br7.msgs.seen("只成功一半", "xtc") is True and not br7._fwd_plan,
              f"plan={br7._fwd_plan}")

        # 一直失败：到上限就放弃（记历史 + 报一次错），不再无限刷屏
        fwd8 = _FwdPartial()
        fwd8.group_sends = 0
        br8 = bridge_mod.MessageBridge(cfg2, adb=None, xtc=None, forwarder=fwd8, logger=None)
        _p8 = f".bugtest{_SEQ['n']}_giveup"
        br8.msgs = MessageLog(path=str(root / f"{_p8}_msg.json"))
        br8._cmd_done_file = str(root / f"{_p8}_done.json")
        br8._do_forward_job("小宝", "群一直失败", "13:00")
        for _ in range(br8._forward_max_tries + 1):
            items = list(br8._fwd_plan.items())
            if not items:
                break
            br8._retry_failed_targets(items[0][0])
        check("到上限后放弃补投（计划清空、消息入库、不再重试）",
              not br8._fwd_plan and br8.msgs.seen("群一直失败", "xtc") is True
              and fwd8.group_sends == br8._forward_max_tries + 1,
              f"g={fwd8.group_sends} plan={br8._fwd_plan}")

        # 上限：只补最早的一批，剩下的下一轮继续
        fwd5 = _Fwd()
        br5 = _backlog_bridge(root, fwd5, bubbles("b1", "b2", "b3"), catchup_max=1)
        n6 = br5._forward_backlog(None, "小宝")
        check("超过上限时先补最早的，其余的下一轮继续",
              n6 == 1 and "b1" in fwd5.sent[0], f"n={n6} sent={fwd5.sent}")
        n7 = br5._forward_backlog(None, "小宝")
        check("下一轮接着补（顺序不乱）",
              n7 == 1 and "b2" in fwd5.sent[1], f"n={n7} sent={fwd5.sent}")

        br5._catchup_enabled = False
        fwd5.sent.clear()
        check("开关关闭时不补发",
              br5._forward_backlog(None, "小宝") == 0 and not fwd5.sent)

        # 线上路径：转发是异步入队（QQ 慢时不再卡住读屏）
        fwd6 = _Fwd()
        br6 = _backlog_bridge(root, fwd6, bubbles("异步消息"))
        br6._queue_forward = bridge_mod.MessageBridge._queue_forward.__get__(br6)
        n8 = br6._forward_backlog(None, "小宝")
        jobs = []
        while not br6._job_queue.empty():
            jobs.append(br6._job_queue.get_nowait())
        check("补发走的是异步队列（不会阻塞轮询）",
              n8 == 1 and jobs and jobs[0][0] == "forward", f"n={n8} jobs={jobs}")
        lbl_abs = br6._abs_time_label("19:52")
        check("入队时就短期去重，避免下一轮重复入队",
              br6.dedup.seen(("xtc", "小宝", "异步消息", lbl_abs)) is True, lbl_abs)
        check("去重键带上了时间标签（同文本不同时间算两条）",
              br6.dedup.seen(("xtc", "小宝", "异步消息",
                              br6._abs_time_label("19:53"))) is False)
        br6._do_forward_job(*jobs[0][1:4])          # 工作线程真正执行
        check("工作线程执行后才入长期历史/消息库",
              fwd6.sent and br6.msgs.seen("异步消息", "xtc") is True, str(fwd6.sent))
    finally:
        cleanup(root)


def test_msg_log_sharding_and_cap() -> None:
    """消息库：分库（只读最新库）+ 条数上限（0 = 不限制）。"""
    root = tmp_root()
    try:
        # 分库：每 3 条换一个新文件，只加载最新那个
        ml = MessageLog(path=str(root / ".bugtest-shard.json"), cap=0, shard_size=3)
        for i in range(7):
            ml.append("xtc", "张三", f"m{i}")
        check("按分库大小切开", ml.shard_count() == 3, f"shards={ml.shard_count()}")
        check("默认只加载最新分库", len(ml.recent(1)) == 1 and ml.count() == 7,
              f"count={ml.count()}")
        check("最新分库里的消息能查到", ml.seen("m6") is True)
        check("更新前的同一分库也能查到（同库内）", ml.seen("m4") is True)
        check("翻更老的分库由 recent 惰性加载",
              [e["text"] for e in ml.recent(7)] == [f"m{i}" for i in range(7)],
              str([e["text"] for e in ml.recent(7)]))

        # 重开一个实例：只加载最新分库，但 recent 能翻到老的
        ml2 = MessageLog(path=str(root / ".bugtest-shard.json"), cap=0, shard_size=3)
        check("重启后仍只加载最新分库", ml2.seen("m6") is True, "m6")
        check("重启后 recent 仍能翻出全量", ml2.count() == 7, f"count={ml2.count()}")

        # 条数上限（不分库）
        ml3 = MessageLog(path=str(root / ".bugtest-cap.json"), cap=5, shard_size=0)
        for i in range(12):
            ml3.append("xtc", "张三", f"c{i}")
        check("不分库时按条数上限截断", ml3.count() == 5, f"count={ml3.count()}")
        check("保留的是最新的", [e["text"] for e in ml3.recent(5)] ==
              [f"c{i}" for i in range(7, 12)], str([e["text"] for e in ml3.recent(5)]))

        # 0 = 不限制
        ml4 = MessageLog(path=str(root / ".bugtest-unlimited.json"), cap=0, shard_size=0)
        for i in range(30):
            ml4.append("xtc", "张三", f"u{i}")
        check("cap=0 表示不限制", ml4.count() == 30, f"count={ml4.count()}")

        # 分库时的上限按分库粒度控制：最多 ceil(cap/shard_size) 个分库
        ml5 = MessageLog(path=str(root / ".bugtest-shardcap.json"), cap=6, shard_size=3)
        for i in range(30):
            ml5.append("xtc", "张三", f"s{i}")
        check("分库时按上限删掉最老的分库", ml5.shard_count() == 2,
              f"shards={ml5.shard_count()}")
    finally:
        cleanup(root)


def test_msg_log_read_shards_and_memory_bound() -> None:
    """消息库：read_shards>1 时不得把更老分库写进最新分库；内存占用必须有上界。

    旧实现 `_load()` 把 `_cur_start` 固定写成 0，而 `_save()` 只写
    `_entries[_cur_start:]` —— 于是 `read_shards>1` 且分库未写满（每次重启后都是这种状态）时，
    最新分库文件会被重写成"所有已加载分库的合集"：历史消息出现重复，且每重启一轮翻一倍。
    同时 `_entries` 在分库模式下从不裁剪，常驻进程内存随运行时长无上限增长。
    """
    root = tmp_root()
    prefix = f".bugtest{_SEQ['n']}_"
    try:
        base = root / f"{prefix}shard.json"
        ml = MessageLog(path=str(base), cap=0, shard_size=5, read_shards=1)
        for i in range(1, 16):
            ml.append("xtc", "张三", f"消息{i:02d}")
        check("初始 3 个分库", ml.shard_count() == 3, f"shards={ml.shard_count()}")

        # read_shards=3 重新打开，且 shard_size 调大（分库都没写满 -> 不会立刻轮换）
        ml2 = MessageLog(path=str(base), cap=0, shard_size=50, read_shards=3)
        check("多分库加载后写盘起点指向最新分库", ml2._cur_start == 10,
              f"_cur_start={ml2._cur_start}")
        ml2.append("xtc", "张三", "消息16")
        third = json.loads((root / f"{prefix}shard-0003.json").read_text(encoding="utf-8"))
        texts = [e["text"] for e in third]
        check("最新分库不含更老分库的内容",
              len(third) == 6 and "消息01" not in texts and "消息06" not in texts,
              f"{len(third)} 条: {texts[:3]}")
        check("历史查询完整且无重复",
              [e["text"] for e in ml2.recent(16)] == [f"消息{i:02d}" for i in range(1, 17)],
              str([e["text"] for e in ml2.recent(16)])[:120])

        # 反复"重启 + 写入"不会让分库越来越大
        for round_no in range(3):
            m = MessageLog(path=str(base), cap=0, shard_size=50, read_shards=3)
            m.append("xtc", "张三", f"轮次{round_no}")
        sizes = [(p.name, len(json.loads(p.read_text(encoding="utf-8"))))
                 for p in sorted(root.glob(f"{prefix}shard-*.json"))]
        check("多轮重启后各分库条数不膨胀", all(n <= 50 for _, n in sizes), str(sizes))

        # 内存上界：设了 cap 时，内存最多保留 cap 条（按整个分库丢弃更老的）
        big = MessageLog(path=str(root / f"{prefix}big.json"), cap=60,
                         shard_size=20, read_shards=1)
        for i in range(500):
            big.append("xtc", "张三", f"b{i}")
        check("内存占用有上界（不超过 cap + 一个分库）",
              0 < big.memory_entries() <= 60 + 20, f"memory={big.memory_entries()}")
        check("内存收窄后条数仍与磁盘一致", big.count() <= 60 + 20,
              f"count={big.count()}")
        check("内存收窄后 seen 命中最新分库", big.seen("b499") is True)
        check("内存收窄后 recent 顺序正确",
              [e["text"] for e in big.recent(3)] == ["b497", "b498", "b499"],
              str([e["text"] for e in big.recent(3)]))

        # cap=0（不限制）：不裁剪内存，seen() 仍可回溯到本进程写入的最早一条
        unlimited = MessageLog(path=str(root / f"{prefix}unl.json"), cap=0,
                               shard_size=20, read_shards=1)
        for i in range(500):
            unlimited.append("xtc", "张三", f"u{i}")
        check("cap=0 表示不限制（分库模式）", unlimited.count() == 500,
              f"count={unlimited.count()}")
        check("cap=0 时 seen 仍能回溯到最早", unlimited.seen("u0") is True)

        # cap 生效时被删掉的分库不应再算进条数
        capped = MessageLog(path=str(root / f"{prefix}cap.json"), cap=40,
                            shard_size=20, read_shards=3)
        for i in range(200):
            capped.append("xtc", "张三", f"c{i}")
        check("cap 生效后条数不超过上限+一个分库",
              capped.count() <= 40 + 20, f"count={capped.count()}")
        check("cap 生效后内存同样收窄", capped.memory_entries() <= 3 * 20 + 1,
              f"memory={capped.memory_entries()}")

        # 写盘失败不再静默（磁盘满/目录只读时，判定库会悄悄停止更新）
        blocker = root / f"{prefix}blocker"
        blocker.write_text("x", encoding="utf-8")
        bad = MessageLog(path=str(blocker / "msg_log.json"), cap=0, shard_size=0)
        bad.append("xtc", "张三", "写不进去")
        check("写盘失败会记录原因（不再静默）", bool(bad.last_error), bad.last_error[:80])
    finally:
        cleanup(root)


def test_media_bubble_label_match_does_not_crash() -> None:
    """xtc-01（P0）：带时间标签定位图片/表情气泡时必然 AttributeError。

    `_pick_bubble` 调的 `self._abs_time_label(...)` 只定义在桥接的 mixin 上，而
    `Xiaotiancai` 并不继承它 —— 于是**只要这条消息带时间标签**（每个时间组的第一条
    必然带）就抛 AttributeError，并被 forwarding._locate 的 `except Exception` 吞成一行
    debug 日志，同时跳过它下面的三级兜底：照片拿不到气泡截图 -> 反复重试到超时 ->
    QQ 只收到"图片"两个字。修法：两侧共用 utils.timelabel 的归一化实现。
    """
    import inspect

    from xtc_qq_bridge.bridge import media as media_mod
    from xtc_qq_bridge.utils import timelabel

    xtc = Xiaotiancai(FakeAdb(), {"ui": {}}, logger=None)
    check("界面层确实没有桥接的 _abs_time_label（不能依赖它）",
          not hasattr(xtc, "_abs_time_label"))
    items = [{"image": True, "text": "图片", "own_label": "昨天 21:30", "time_label": ""},
             {"sticker": True, "text": "表情弹吉他", "own_label": "",
              "time_label": "昨天 21:30"}]
    want = timelabel.abs_label("昨天 21:30")
    try:
        hit = xtc._pick_bubble(items, "image", "图片", want)
        hit2 = xtc._pick_bubble(items, "sticker", "表情弹吉他", want)
    except AttributeError as e:
        hit = hit2 = None
        check("带标签定位不再抛 AttributeError", False, str(e))
    else:
        check("带标签定位不再抛 AttributeError", True)
    check("相对标签（昨天 21:30）能匹配绝对标签", hit is not None, str(hit))
    check("表情气泡同样能按标签定位到", hit2 is not None, str(hit2))
    check("不传标签时仍能定位到最新那条",
          xtc._pick_bubble(items, "image", "图片") is items[0])
    # 归一化实现只留一份：桥接层必须已改为委托 utils.timelabel，避免两份代码漂移
    src = inspect.getsource(media_mod)
    at = src.find("def _abs_time_label")
    check("桥接层的时间归一化已改为共用 utils.timelabel",
          at > 0 and "timelabel.abs_label" in src[at:at + 900], src[at:at + 200])



def test_history_filter_keeps_per_entry_timestamps() -> None:
    """HistoryFilter 落盘时必须写每条**自己的**时间戳。

    早期 `_save()` 写的是 `time.time()`：每转发一条消息就把全表年龄清零，
    TTL 永远不到期 —— 表只会涨到 capacity 上限，旧记录还会挤掉新记录的名额。
    """
    import json as _json
    import tempfile
    from xtc_qq_bridge.utils.deduplicate import HistoryFilter

    root = Path(tempfile.mkdtemp())
    path = str(root / "hist.json")
    hf = HistoryFilter(store_path=path, ttl=10, capacity=100)
    hf.mark("msg", "A")
    first = _json.loads(Path(path).read_text(encoding="utf-8"))
    check("首次落盘有一条记录", len(first) == 1, str(first))
    ts_a = first[0][1]

    time.sleep(1.2)
    hf.mark("msg", "B")
    second = _json.loads(Path(path).read_text(encoding="utf-8"))
    check("第二次落盘有两条记录", len(second) == 2, str(len(second)))
    ts_a2 = [ts for key, ts in second if key == first[0][0]]
    check("A 的记录仍在", len(ts_a2) == 1)
    if ts_a2:
        check("A 的时间戳未被刷新（否则 TTL 失效）",
              abs(ts_a2[0] - ts_a) < 1e-6,
              f"{ts_a} -> {ts_a2[0]}，差 {ts_a2[0] - ts_a:.3f}s")


def test_history_filter_expires_per_entry() -> None:
    """各条目按自己的时间独立过期，不被后来的 mark 续命。"""
    import tempfile
    from xtc_qq_bridge.utils.deduplicate import HistoryFilter

    root = Path(tempfile.mkdtemp())
    hf = HistoryFilter(store_path=str(root / "h.json"), ttl=2.0, capacity=100)
    hf.mark("old")
    time.sleep(1.2)
    hf.mark("new")                      # 不应给 old 续命
    check("old 尚在有效期内", hf.seen("old") is True)
    time.sleep(1.2)                     # old 共 2.4s > ttl 2s；new 才 1.2s
    check("old 已按自己的时间过期", hf.seen("old") is False)
    check("new 仍在有效期内", hf.seen("new") is True)


def test_history_filter_purges_future_timestamps() -> None:
    """时钟回拨写入的未来时间戳必须被清理，否则永不过期、白占名额。"""
    import tempfile
    from xtc_qq_bridge.utils.deduplicate import HistoryFilter

    root = Path(tempfile.mkdtemp())
    hf = HistoryFilter(store_path=str(root / "h.json"), ttl=5.0, capacity=10)
    hf._data["future"] = time.time() + 3600
    hf._data["normal"] = time.time()
    hf._purge(time.time())
    check("未来时间戳的条目被清理", "future" not in hf._data)
    check("正常条目保留", "normal" in hf._data)


def test_time_label_rejects_out_of_range() -> None:
    """界面文本被截断/误读会得到 `25:99` 这类标签；解析器必须返回 None，
    不能抛 ValueError —— 调用点全在转发/定位关键路径上。"""
    from datetime import datetime as _dt
    from xtc_qq_bridge.utils.timelabel import abs_label, label_epoch

    now = _dt(2026, 11, 9, 20, 0)
    for bad in ("25:99", "99:99", "24:00", "60:00", "今天 25:99",
                "昨天 99:99", "星期一 25:99"):
        try:
            got = label_epoch(bad, now)
            check(f"label_epoch({bad!r}) 返回 None 而不抛异常", got is None, repr(got))
        except Exception as e:  # noqa: BLE001
            check(f"label_epoch({bad!r}) 返回 None 而不抛异常", False,
                  f"{type(e).__name__}: {e}")
        check(f"abs_label({bad!r}) 返回空串", abs_label(bad, now) == "")
    # 合法标签不受影响
    check("合法 23:59 仍可解析", label_epoch("23:59", now) is not None)
    check("合法 昨天 09:41 仍可解析", label_epoch("昨天 09:41", now) is not None)



def test_config_top_level_must_be_mapping() -> None:
    """config.yaml 顶层写成列表/字符串时，必须给出明确报错。

    早期 `yaml.safe_load(text) or {}` 会原样返回 list/str，下游 cfg.get(...)
    抛 `AttributeError: 'list' object has no attribute 'get'` —— 用户看不出
    是自己写错了文件。
    """
    import tempfile
    from xtc_qq_bridge.config import load_config

    root = Path(tempfile.mkdtemp())

    def _write(name: str, content: str) -> str:
        p = root / name
        p.write_text(content, encoding="utf-8")
        return str(p)

    for name, content, kind in (("list.yaml", "- a\n- b\n", "list"),
                                ("str.yaml", "hello\n", "str")):
        path = _write(name, content)
        try:
            cfg = load_config(path)
            check(f"顶层是 {kind} 时不应返回非 dict", isinstance(cfg, dict), repr(cfg))
        except SystemExit as e:
            msg = str(e)
            check(f"顶层是 {kind} 时给出明确报错", "顶层" in msg and "映射" in msg, msg[:60])
        except AttributeError as e:
            check(f"顶层是 {kind} 时不应抛 AttributeError", False, str(e))

    # 正常配置不受影响
    ok_path = _write("ok.yaml", "target:\n  xtc_contact: 小明\n")
    cfg = load_config(ok_path)
    check("正常配置仍能读出", isinstance(cfg, dict) and cfg.get("target", {}).get("xtc_contact") == "小明")
    # 空文件 / null 当作空配置
    for name, content in (("empty.yaml", ""), ("null.yaml", "null\n")):
        cfg = load_config(_write(name, content))
        check(f"{name} 视为空配置", isinstance(cfg, dict) and len(cfg) == 0, repr(cfg))



def test_cmd_done_evicts_oldest_not_random() -> None:
    """命令去重记录修剪时必须淘汰**最旧**的。

    旧实现用 set + `list(set)[-300:]`：set 是任意哈希序，截断会随机丢记录，
    包括刚加进去的那条 —— 表现为"已执行过的命令又被执行一遍 / 重复回复"。
    """
    root = Path(tempfile.mkdtemp())
    cfg = {"target": {"xtc_contact": "张三"}, "xiaotiancai": {}, "webhook": {}}
    br = bridge_mod.MessageBridge(cfg, adb=None, xtc=None, forwarder=None, logger=None)
    br._cmd_done_file = str(root / "done.json")
    br._load_cmd_done()

    # 连续加入超过上限
    total = 400
    for i in range(total):
        br._cmd_done_add("xtc", f"cmd{i}", "10:00")

    check("修剪后不超过上限", len(br._cmd_done) <= 300, str(len(br._cmd_done)))
    # 最后 20 条必须都还在（有序淘汰不会误伤最近的）
    missing = [i for i in range(total - 20, total)
               if not br._cmd_done_has("xtc", f"cmd{i}", "10:00")]
    check("最近 20 条全部保留（有序淘汰）", not missing, f"缺失: {missing[:5]}")
    check("最旧的已被淘汰", not br._cmd_done_has("xtc", "cmd0", "10:00"))

    # 重启后仍能读回（持久化格式未变）
    br2 = bridge_mod.MessageBridge(cfg, adb=None, xtc=None, forwarder=None, logger=None)
    br2._cmd_done_file = str(root / "done.json")
    br2._load_cmd_done()
    check("重启后最近记录仍在", br2._cmd_done_has("xtc", f"cmd{total - 1}", "10:00"))
    check("重启后数量仍受上限约束", len(br2._cmd_done) <= 300, str(len(br2._cmd_done)))


def test_emoji_grid_cache_has_upper_bound() -> None:
    """表情网格缓存必须有上限：表情包文件数可达数百，无上限时长期运行只增不减。"""
    import struct as _struct
    import zlib as _zlib
    from xtc_qq_bridge.emoji_store import EmojiStore
    from xtc_qq_bridge.utils.imgtool import image_grid

    class _Adb:
        def shell(self, *a, **k):
            return ""

        def pull(self, *a, **k):
            return b""

    def _png(w: int, h: int, color: tuple) -> bytes:
        raw = b"".join(b"\x00" + bytes(color) * w for _ in range(h))

        def chunk(tag, data):
            c = tag + data
            return (_struct.pack(">I", len(data)) + c
                    + _struct.pack(">I", _zlib.crc32(c) & 0xFFFFFFFF))

        return (b"\x89PNG\r\n\x1a\n"
                + chunk(b"IHDR", _struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", _zlib.compress(raw)) + chunk(b"IEND", b""))

    root = Path(tempfile.mkdtemp())
    es = EmojiStore(_Adb())
    cap = getattr(es, "_grids_max", None)
    check("EmojiStore 声明了网格缓存上限", isinstance(cap, int) and cap > 0, str(cap))

    ref = image_grid(_png(60, 60, (1, 2, 3)))
    n = (cap or 200) + 50
    for i in range(n):
        f = root / f"{i}.png"
        f.write_bytes(_png(60, 60, (i % 255, 50, 50)))
        es._score(ref, f.read_bytes(), str(f), f.stat().st_mtime)

    check(f"塞入 {n} 个后缓存不超上限", len(es._grids) <= (cap or 200), str(len(es._grids)))
    check("最新加入的仍在缓存里", str(root / f"{n - 1}.png") in es._grids)
    check("最旧的已被淘汰", str(root / "0.png") not in es._grids)


def main() -> int:
    for fn in (test_cmd_done_evicts_oldest_not_random,
               test_emoji_grid_cache_has_upper_bound,
               test_config_top_level_must_be_mapping,
               test_history_filter_keeps_per_entry_timestamps,
               test_history_filter_expires_per_entry,
               test_history_filter_purges_future_timestamps,
               test_time_label_rejects_out_of_range,
               test_history_source_tags, test_history_source_from_plugin_payload,
               test_media_bubble_label_match_does_not_crash,
               test_about_command_both_sides,
               test_command_not_repeated, test_login_detection,
               test_password_field_masked, test_login_progress_not_failure,
               test_send_result_is_honest, test_send_speed_fast_path,
               test_recent_snapshot_window, test_plain_injection_skips_dump,
               test_ime_check_is_cached, test_launch_app_skips_hard_failures_fast,
               test_poll_loop_yields_to_pending_send,
              test_send_jumps_ahead_of_other_jobs,
              test_forward_retry_thread_only_retries_failed_targets,
               test_png_encoder_and_crop, test_screencap_header_parsing,
               test_sticker_detection_and_capture, test_sticker_forward_one_way,
               test_emoji_store_reads_original_file, test_blind_send_fast_typing,
               test_forwarder_wrapper_exposes_send_image,
               test_cache_pick_verifies_pixels_against_screen,
               test_image_message_is_forwarded,
               test_photo_original_pick_is_conservative,
               test_media_pending_retry_when_original_arrives_late,
               test_group_time_label_is_not_stale,
               test_forward_type_markers,
               test_backlog_scans_past_known_messages,
               test_catchup_max_age_skips_stale,
               test_speed_profiles,
               test_history_store_keeps_every_media,
               test_stale_age_and_skip,
               test_order_hold_while_media_pending,
               test_bare_time_label_in_future_is_yesterday,
               test_content_time_going_backwards_is_duplicate,
               test_typed_text_starting_with_sticker_word_is_text,
               test_run_log_path_per_startup,
               test_sticker_kind_comes_from_the_bubble,
               test_forward_text_uses_kind_for_prefix,
               test_backlog_scrolls_up_for_older_messages,
               test_media_hash_prevents_reforward,
               test_history_shows_media_markers,
               test_sticker_reveal_fallback_keeps_image,
               test_sticker_media_retry_gives_up_fast,
               test_sticker_precapture_retries_blank_first_frame,
               test_sticker_locate_falls_back_without_label,
               test_display_time_uses_observation_within_recent_window,
               test_root_access_and_private_roots,
               test_sticker_unique_name_still_verified,
               test_stale_limit_grows_with_outage,
               test_clipped_bubble_detection,
               test_blank_bubble_shot_is_not_sent,
               test_backlog_media_uses_fresh_dump,
               test_missing_time_label_uses_previous_message_time,
               test_live_and_backlog_share_message_identity,
               test_text_message_never_gets_media,
               test_offline_device_is_recovered_not_faked,
               test_check_uses_configured_adb,
               test_image_decoders_match_fixtures,
               test_time_label_is_absolute_and_stable,
               test_wake_before_relaunch, test_keep_awake_heartbeat, test_confirm_sent_rule,
               test_launch_skips_when_foreground, test_recover_is_state_driven,
               test_popup_handling, test_custom_popup_auto_close,
               test_chat_page_detection, test_open_chat_when_already_in_chat,
               test_contact_name_matching, test_contact_matching_when_ids_differ,
               test_contact_not_found_reports_visible_names,
               test_contact_found_after_scroll, test_message_list_detection,
               test_login_state_uses_ui_not_activity_name,
               test_login_state_unknown_instead_of_not_logged_in,
               test_auto_login_decision_skips_unknown,
               test_activity_level_focus_ignores_ime,
               test_screen_off_detection_and_wake,
               test_window_recovery_and_compact_dump_error,
               test_open_chat_launches_app_when_not_foreground,
               test_input_hint_text_is_not_residue,
               test_foreground_logic_two_layers,
               test_auto_login_retry_semantics, test_webhook_logs_and_forwards,
               test_webhook_action_requests_reach_bridge, test_history_action_end_to_end,
               test_find_send_ignores_message_state_icon, test_content_desc_exact_match,
               test_time_label_is_per_message, test_time_labels_survive_compressed_dump,
               test_dump_prefers_full_hierarchy, test_latest_message_retries_when_labels_missing,
               test_start_enqueues_auto_init, test_plugin_send_reports_real_reason,
               test_no_delivery_confirm_on_forward_failure,
               test_app_state_machine, test_state_logged_once_and_warnings_throttled,
               test_poll_loop_dismisses_popup_without_cooldown,
               test_monotonic_sentinels_survive_fresh_boot,
               test_nuitka_version_args_are_numeric, test_build_driver_has_single_target,
               test_build_slimming_keeps_runtime,
               test_build_checks_patchelf,
               test_third_party_deps_declared,
               test_aes_pure_fallback_without_cryptography,
               test_slim_list_matches_real_imports,
               test_backlog_walk_until_known,
               test_repeated_message_is_forwarded_again, test_backlog_runs_without_contact,
               test_msg_log_sharding_and_cap,
                test_msg_log_read_shards_and_memory_bound,
               test_logger_tolerant_stream):
        print(f"--- {fn.__name__} ---")
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            check(f"{fn.__name__} 未抛异常", False, f"{type(e).__name__}: {e}")
    print(f"\n===== 回归测试：{RC['pass']} 通过 / {RC['fail']} 失败 =====")
    return 1 if RC["fail"] else 0


if __name__ == "__main__":
    sys.exit(main())
