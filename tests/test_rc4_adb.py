# -*- coding: utf-8 -*-
"""回归测试：1.0.0-rc.4 ADB/UI 层 6 个缺陷（B1~B6）。

每个用例都对应一个真实缺陷：修复前失败、修复后必须通过。全部离线，不需要设备。

  B1  self.login 遮蔽 LoginMixin.login()，自动账密登录 100% 失效
  B2  聊天页里的「好的」「知道了」气泡被当成对话框按钮，误判为弹窗
  B3  open_chat 不校验当前聊天标题，读错/发错联系人
  B4  短信验证码登录页被当成账密页，密码填进「验证码」框
  B5  同组重复命令身份不稳定，会重跑/漏跑
  B6  照片「唯一候选」分支绕过时间校验，可能把旧图当新照片发出

用法：python3 -B tests/test_rc4_adb.py
"""
from __future__ import annotations

import base64
import inspect
import struct
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from xtc_qq_bridge.adb_controller import ADBController, AdbError  # noqa: E402
from xtc_qq_bridge.emoji_store import EmojiStore  # noqa: E402
from xtc_qq_bridge.xiaotiancai import Xiaotiancai  # noqa: E402
from xtc_qq_bridge.xiaotiancai.login import LoginMixin  # noqa: E402

_checks = 0
_fails: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    global _checks
    _checks += 1
    print(f"[{'PASS' if ok else 'FAIL'}] {label}" + (f"  {detail}" if detail and not ok else ""))
    if not ok:
        _fails.append(label + (f" — {detail}" if detail else ""))


# ------------------------------------------------------------------ 假设备
def node_xml(nodes: str) -> str:
    return ("<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>"
            f"<hierarchy rotation=\"0\">{nodes}</hierarchy>")


def n(cls="android.widget.TextView", text="", rid="", password="", desc="",
      hint="", clickable="false", focusable="false",
      bounds="[0,0][100,100]") -> str:
    attrs = [f'class="{cls}"', f'text="{text}"', f'resource-id="{rid}"',
             f'content-desc="{desc}"', f'hint="{hint}"',
             f'focusable="{focusable}"', f'clickable="{clickable}"',
             f'bounds="{bounds}"']
    if password:                      # 空属性会被 ElementTree 丢弃，只写非空
        attrs.append(f'password="{password}"')
    return "<node " + " ".join(a for a in attrs if not a.endswith('=""')) + " />"


class FakeAdb:
    """最小假设备：dump_ui / 前台判断 / 点击记录。"""

    def __init__(self, xml: str = "", focus: str = "com.xtc.watch/.MainActivity"):
        self.xml = xml
        self.focus = focus
        self.calls: list[str] = []

    def dump_ui(self, retries: int = 3, delay: float = 0.0):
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
        return False

    def wake_up(self) -> bool:
        return True

    def invalidate_focus(self) -> None:
        pass

    def package_installed(self, package: str) -> bool:
        return True

    def launch_app(self, package: str, activity: str = "", **kw) -> str:
        self.calls.append(f"am start {package}")
        self.focus = f"{package}/.MainActivity"
        return ".MainActivity"

    def tap_element(self, node) -> None:
        self.calls.append(f"tap {node.get('text')} {node.get('bounds')}")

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
        return True if verify is None else bool(verify())

    # 与真设备共用同一套节点查找/几何实现
    def find_elements(self, root=None, **kw):
        root = root if root is not None else self.dump_ui()
        return [nd for nd in root.iter("node") if ADBController._node_matches(nd, **kw)]

    def find_element(self, root=None, index: int = 0, **kw):
        els = self.find_elements(root=root, **kw)
        return els[index] if len(els) > index else None

    node_bounds = staticmethod(ADBController.node_bounds)
    node_center = staticmethod(ADBController.node_center)


def make_xtc(adb: FakeAdb, ui_cfg: dict | None = None) -> Xiaotiancai:
    return Xiaotiancai(adb, {"ui": ui_cfg or {}}, logger=None)


# ------------------------------------------------------------------ B1
def test_b1_login_method_not_shadowed() -> None:
    """配置段不能再叫 self.login，否则 LoginMixin.login() 被 dict 遮蔽。

    修复前 `self.xtc.login(phone, password)` 抛
    `TypeError: 'dict' object is not callable`，被桥接宽泛 except 吞掉后无限重试。
    """
    cfg = {"login": {"phone": "13800000000", "password": "secret",
                     "close_keyboard_before_tap": False},
           "ui": {}}
    xtc = Xiaotiancai(FakeAdb(), cfg, logger=None)

    check("xtc.login 仍可调用（callable）", callable(xtc.login))
    check("xtc.login 绑定的是 LoginMixin.login 方法",
          inspect.ismethod(xtc.login) and xtc.login.__func__ is LoginMixin.login,
          repr(xtc.login))
    check("登录配置改名为 login_cfg", xtc.login_cfg == cfg["login"],
          repr(getattr(xtc, "login_cfg", None)))
    check("实例属性里不再有 login", "login" not in xtc.__dict__, str(sorted(xtc.__dict__)))

    # 更一般的约束：实例属性名不能与 MRO 里的任何方法/属性重名（防止同类遮蔽再犯）
    mro_names = {name for klass in type(xtc).__mro__ for name in vars(klass)}
    shadow = sorted(k for k in xtc.__dict__ if k in mro_names)
    check("实例属性没有遮蔽任何 MRO 成员", not shadow, str(shadow))

    # 真正调用一次：空账密会立刻返回 'error'，不会走到 ADB；修复前这里是 TypeError
    try:
        got = xtc.login("", "")
    except Exception as e:  # noqa: BLE001 把异常变成可读的失败信息
        got = f"{type(e).__name__}: {e}"
    check("调用 xtc.login('', '') 返回 'error'（不再是 dict 调用异常）",
          got == "error", str(got))


# ------------------------------------------------------------------ B2
def chat_page_nodes(title: str = "童武洋", bubbles=("好的", "知道了")) -> str:
    """真实聊天页的节点串：聊天容器 + 两条气泡 + 输入栏（气泡文案恰好是按钮词）。"""
    nodes = n(cls="androidx.recyclerview.widget.RecyclerView", text="",
              rid="com.xtc.watch:id/rv_chat_msg_chat", bounds="[0,100][1080,1500]")
    if title:
        nodes += n(text=title, desc=f"和{title}的聊天",
                   rid="com.xtc.watch:id/tv_titleBar_title", bounds="[380,40][700,90]")
    y = 200
    for b in bubbles:
        nodes += n(text=b, desc=f"小宝发的消息,{b}",
                   rid="com.xtc.watch:id/chat_msg_item_content",
                   bounds=f"[60,{y}][500,{y + 60}]")
        y += 100
    nodes += n(cls="android.widget.EditText", text="\xa0发送文字",
               rid="com.xtc.watch:id/et_chat_text_content",
               bounds="[40,1700][900,1800]", focusable="true")
    nodes += n(text="发送", rid="com.xtc.watch:id/tv_send_view",
               bounds="[920,1700][1000,1800]")
    return nodes


def chat_page_xml(title: str = "童武洋", bubbles=("好的", "知道了")) -> str:
    return node_xml(chat_page_nodes(title, bubbles))


def system_dialog_nodes() -> str:
    """真系统对话框：parentPanel + alertTitle + button1/button2。"""
    return (n(cls="android.widget.FrameLayout", rid="android:id/parentPanel",
              bounds="[100,300][980,900]") +
            n(cls="android.widget.TextView", text="要退出吗？",
              rid="android:id/alertTitle", bounds="[200,400][880,460]") +
            n(cls="android.widget.Button", text="取消", rid="android:id/button2",
              bounds="[200,800][500,860]") +
            n(cls="android.widget.Button", text="确定", rid="android:id/button1",
              bounds="[560,800][880,860]"))


def test_b2_chat_bubbles_are_not_dialog() -> None:
    """聊天页里的「好的」「知道了」是气泡正文，不能当成两个对话框按钮。"""
    adb = FakeAdb(chat_page_xml(),
                  "com.xtc.watch/com.xtc.wechat.view.chatlist.ChatActivity")
    xtc = make_xtc(adb, {"interaction_delay": 0.1})
    root = ET.fromstring(adb.xml)

    check("聊天页没有被 _looks_like_dialog 判成对话框",
          xtc._looks_like_dialog(root, adb.focus) is False)
    check("聊天页状态是 STATE_CHAT（不是 STATE_POPUP）",
          xtc.app_state() == Xiaotiancai.STATE_CHAT, xtc.app_state())

    before = list(adb.calls)
    handled = xtc.settle()
    check("settle 不会把聊天页当弹窗处理", handled is False)
    check("settle 期间没有点气泡/按返回键", adb.calls == before, str(adb.calls))

    # 真的系统对话框（parentPanel + button1/button2）仍必须认出来
    dialog = node_xml(system_dialog_nodes())
    adb2 = FakeAdb(dialog, "com.xtc.watch/com.xtc.wechat.view.chatlist.ChatActivity")
    xtc2 = make_xtc(adb2, {"interaction_delay": 0.1})
    check("真系统对话框仍判为对话框",
          xtc2._looks_like_dialog(ET.fromstring(dialog), adb2.focus) is True)
    check("真系统对话框状态是 STATE_POPUP",
          xtc2.app_state() == Xiaotiancai.STATE_POPUP, xtc2.app_state())

    # 盖在聊天页上的对话框：聊天页特征还在，但强证据优先
    over_chat = node_xml(chat_page_nodes() + system_dialog_nodes())
    check("聊天页上盖着真对话框时仍判为弹窗",
          xtc2._looks_like_dialog(ET.fromstring(over_chat), adb2.focus) is True)

    # 消息列表页：会话预览恰好是「好的」「知道了」，同样不能当按钮文案
    list_xml = node_xml(
        n(text="小宝", rid="com.xtc.watch:id/tv_chat_dialog_name",
          bounds="[40,100][400,160]") +
        n(text="好的", rid="com.xtc.watch:id/tv_chat_dialog_last_msg_content",
          bounds="[420,100][800,160]") +
        n(text="奶奶", rid="com.xtc.watch:id/tv_chat_dialog_name",
          bounds="[40,300][400,360]") +
        n(text="知道了", rid="com.xtc.watch:id/tv_chat_dialog_last_msg_content",
          bounds="[420,300][800,360]"))
    adb4 = FakeAdb(list_xml, "com.xtc.watch/.MainActivity")
    xtc4 = make_xtc(adb4, {"interaction_delay": 0.1})
    check("消息列表页的预览文案（好的/知道了）也不会被判成弹窗",
          xtc4._looks_like_dialog(ET.fromstring(list_xml), adb4.focus) is False)
    check("消息列表页状态是 STATE_LIST（不是 STATE_POPUP）",
          xtc4.app_state() == Xiaotiancai.STATE_LIST, xtc4.app_state())

    # 普通页面（非聊天）上两个按钮文案仍按弱启发式识别（保持旧能力）
    weak = node_xml(
        n(cls="android.widget.TextView", text="系统提示", bounds="[100,300][900,360]") +
        n(cls="android.widget.TextView", text="取消", bounds="[200,700][500,760]") +
        n(cls="android.widget.TextView", text="确定", bounds="[600,700][900,760]"))
    check("普通页面上的两个按钮文案仍判为对话框",
          xtc2._looks_like_dialog(ET.fromstring(weak), "") is True)

    # 即使界面上另有对话框特征，也绝不能把气泡文案当按钮点
    mixed = node_xml(
        n(cls="androidx.recyclerview.widget.RecyclerView", text="",
          rid="com.xtc.watch:id/rv_chat_msg_chat", bounds="[0,100][1080,1500]") +
        n(text="好的", desc="小宝发的消息,好的",
          rid="com.xtc.watch:id/chat_msg_item_content", bounds="[60,200][500,260]") +
        n(text="知道了", desc="小宝发的消息,知道了",
          rid="com.xtc.watch:id/chat_msg_item_content", bounds="[60,300][500,360]") +
        n(text="取消", rid="com.xtc.watch:id/tv_cancel", bounds="[700,900][900,960]"))
    adb3 = FakeAdb(mixed, "com.xtc.watch/com.xtc.wechat.view.chatlist.ChatActivity")
    xtc3 = make_xtc(adb3, {"interaction_delay": 0.1})
    handled3 = xtc3._tap_any_dialog_button(ET.fromstring(mixed), adb3.focus)
    check("有对话框证据时也只会点真正的对话框按钮（不点气泡）",
          handled3 is True and adb3.calls == ["tap 取消 [700,900][900,960]"], str(adb3.calls))


# ------------------------------------------------------------------ B3
def chat_window_xml(title: str | None = "童武洋") -> str:
    nodes = ""
    if title:
        nodes += n(text=title, desc=f"和{title}的聊天",
                   rid="com.xtc.watch:id/tv_titleBar_title", bounds="[380,40][700,90]")
    nodes += n(text="晚上好", desc="童武洋发的消息,晚上好",
               rid="com.xtc.watch:id/chat_msg_item_content", bounds="[60,1200][500,1260]")
    nodes += n(cls="android.widget.EditText", text="\xa0发送文字",
               rid="com.xtc.watch:id/et_chat_text_content",
               bounds="[40,1700][900,1800]", focusable="true")
    nodes += n(text="发送", rid="com.xtc.watch:id/tv_send_view", bounds="[920,1700][1000,1800]")
    return node_xml(nodes)


def message_list_xml() -> str:
    return node_xml(
        n(text="童武洋", rid="com.xtc.watch:id/tv_chat_dialog_name",
          clickable="true", bounds="[40,100][400,160]") +
        n(text="晚上好", rid="com.xtc.watch:id/tv_chat_dialog_last_msg_content",
          bounds="[420,100][800,160]") +
        n(text="奶奶", rid="com.xtc.watch:id/tv_chat_dialog_name",
          clickable="true", bounds="[40,300][400,360]") +
        n(text="早点睡", rid="com.xtc.watch:id/tv_chat_dialog_last_msg_content",
          bounds="[420,300][800,360]"))


CHAT_FOCUS = "com.xtc.watch/com.xtc.wechat.view.chatlist.ChatActivity"


class NavAdb(FakeAdb):
    """模拟"停在某个聊天里 -> 按返回 -> 点联系人进入目标聊天"。"""

    def __init__(self, title: str | None):
        super().__init__(chat_window_xml(title), CHAT_FOCUS)
        self.nav_count = 0

    def keyevent(self, code: int) -> None:
        self.calls.append(f"keyevent {code}")
        if code == 4 and "ChatActivity" in self.focus:
            self.xml = message_list_xml()
            self.focus = "com.xtc.watch/.MainActivity"

    def tap_element(self, node) -> None:
        self.calls.append(f"tap {node.get('text')} {node.get('bounds')}")
        text = node.get("text", "")
        if text in ("童武洋", "奶奶"):
            self.xml = chat_window_xml(text)
            self.focus = CHAT_FOCUS
            self.nav_count += 1


def test_b3_open_chat_verifies_title() -> None:
    """open_chat 必须在已在聊天窗口时核对标题，不是目标就导航过去。"""
    # ① 当前是「奶奶」，目标是「童武洋」-> 必须返回消息列表并进入目标聊天
    adb = NavAdb("奶奶")
    xtc = make_xtc(adb, {"interaction_delay": 0.1})
    ok = xtc.open_chat("童武洋")
    check("错误聊天：open_chat 最终返回 True", ok is True)
    check("错误聊天：确实按了返回键做导航",
          "keyevent 4" in adb.calls, str(adb.calls))
    check("错误聊天：导航后标题是目标联系人",
          xtc.chat_title() == "童武洋", xtc.chat_title())
    check("错误聊天：最终停在聊天页", xtc.is_in_chat() is True)
    check("错误聊天：只导航一次", adb.nav_count == 1, str(adb.nav_count))

    # ② 当前已经是目标聊天 -> 不导航、不点任何东西
    adb2 = NavAdb("童武洋")
    xtc2 = make_xtc(adb2, {"interaction_delay": 0.1})
    ok2 = xtc2.open_chat("童武洋")
    check("正确聊天：open_chat 直接返回 True", ok2 is True)
    check("正确聊天：没有按返回键", "keyevent 4" not in adb2.calls, str(adb2.calls))
    check("正确聊天：没有多余点击/导航", adb2.nav_count == 0, str(adb2.calls))

    # ③ 标题带后缀也要认（容错：包含式匹配）
    adb3 = NavAdb("童武洋（家长）")
    xtc3 = make_xtc(adb3, {"interaction_delay": 0.1})
    check("标题带后缀时仍算目标聊天", xtc3.open_chat("童武洋") is True)
    check("标题带后缀时不导航", "keyevent 4" not in adb3.calls, str(adb3.calls))

    # ④ 标题读不到：按"不匹配"处理，宁可导航（导航后标题正常 -> True）
    adb4 = NavAdb(None)
    xtc4 = make_xtc(adb4, {"interaction_delay": 0.1})
    ok4 = xtc4.open_chat("童武洋")
    check("标题为空：按不匹配处理并导航", ok4 is True and "keyevent 4" in adb4.calls,
          str(adb4.calls))
    check("标题为空：导航后标题正确", xtc4.chat_title() == "童武洋", xtc4.chat_title())


# ---------------------------------------------------------------- B3（续）：严格标题匹配
def test_b3_2_chat_title_strict_match() -> None:
    """`_chat_matches_contact` 必须**严格相等**：不能再把「奶奶家」当成「奶奶」。

    旧实现用「长度≥2 且互相包含」：`奶奶`/`奶奶家`、`小宝`/`小宝的妈妈` 都会命中，
    于是停在别人的聊天里也会被当成目标聊天（B3 的隐私泄漏）。这里同时保护两点：
    * 角色括号后缀（（家长）/(家长)）允许剥掉再比；
    * 其它括号后缀（如（1班）/（2班））**不能**被剥掉，避免又变成"包含式"。
    """
    xtc = make_xtc(FakeAdb(), {"interaction_delay": 0.01})

    def matches(title: str, contact: str) -> bool:
        return xtc._chat_matches_contact(contact, ET.fromstring(chat_page_xml(title)))

    check("精确相同 -> True", matches("童武洋", "童武洋") is True)
    check("奶奶 vs 奶奶家 -> False", matches("奶奶家", "奶奶") is False)
    check("奶奶家 vs 奶奶（反过来） -> False", matches("奶奶", "奶奶家") is False)
    check("小宝 vs 小宝的妈妈 -> False", matches("小宝的妈妈", "小宝") is False)
    check("小宝的妈妈 vs 小宝（反过来） -> False", matches("小宝", "小宝的妈妈") is False)
    check("童武洋 vs 童武洋（家长） -> True", matches("童武洋（家长）", "童武洋") is True)
    check("童武洋 vs 童武洋(家长)（半角） -> True", matches("童武洋(家长)", "童武洋") is True)
    check("配置带（家长）、标题不带 -> True", matches("童武洋", "童武洋（家长）") is True)
    check("标题带首尾空白 -> True", matches("  童武洋  ", "童武洋") is True)
    check("同名不同班级不会被当成同一人",
          matches("小宝（2班）", "小宝（1班）") is False)
    check("配置与标题都是小宝（1班） -> True", matches("小宝（1班）", "小宝（1班）") is True)
    check("标题读不到 -> False", matches("", "童武洋") is False)

    # `_name_matches`（消息列表行匹配）保持原语义：行名写法差异仍按包含式容错
    check("_name_matches 保持原语义（行匹配不受影响）",
          xtc._name_matches("小宝的妈妈", ["小宝"]) is True)


# ---------------------------------------------------------------- B3（续）：不在聊天页点节点
def wrong_chat_with_mention_xml(title: str = "奶奶",
                                mention: str = "童武洋明天来") -> str:
    """别人的聊天页：气泡正文里恰好提到目标联系人名（text_contains 会误命中）。"""
    nodes = n(text=title, desc=f"和{title}的聊天",
              rid="com.xtc.watch:id/tv_titleBar_title", bounds="[380,40][700,90]")
    nodes += n(text=mention, desc=f"奶奶发的消息,{mention}",
               rid="com.xtc.watch:id/chat_msg_item_content",
               clickable="true", bounds="[60,1200][800,1260]")
    nodes += n(cls="android.widget.EditText", text="\xa0发送文字",
               rid="com.xtc.watch:id/et_chat_text_content",
               bounds="[40,1700][900,1800]", focusable="true")
    nodes += n(text="发送", rid="com.xtc.watch:id/tv_send_view",
               bounds="[920,1700][1000,1800]")
    return node_xml(nodes)


class StuckWrongChatAdb(FakeAdb):
    """点联系人后进了别人的聊天，且返回键被界面吞掉（一直停在聊天页）。

    复现 B3 的第二个口子：`open_chat` 的等待循环在"标题不符、仍在聊天页"时
    仍会去 `_find_contact_node`，而它的 `text_contains` 兜底会命中**气泡**
    （气泡正文里提到了目标联系人名），于是把气泡当联系人点了。
    """

    def __init__(self):
        super().__init__(message_list_xml(), "com.xtc.watch/.MainActivity")

    def tap_element(self, node) -> None:
        self.calls.append(f"tap {node.get('text')} {node.get('bounds')}")
        if node.get("text") == "童武洋":
            self.xml = wrong_chat_with_mention_xml()
            self.focus = CHAT_FOCUS

    def keyevent(self, code: int) -> None:
        self.calls.append(f"keyevent {code}")     # 返回键无效：界面一直是聊天页


def test_b3_3_open_chat_never_taps_bubbles() -> None:
    """聊天页上无法返回消息列表时，open_chat 不能点任何节点（尤其不能点气泡）。"""
    adb = StuckWrongChatAdb()
    xtc = make_xtc(adb, {"interaction_delay": 0.05})
    ok = xtc.open_chat("童武洋")

    check("误入别人聊天且退不回去 -> open_chat 返回 False", ok is False, str(ok))
    check("没有把气泡当成联系人点开",
          not any(c.startswith("tap 童武洋明天来") for c in adb.calls), str(adb.calls))
    check("尝试过返回消息列表（keyevent 4）", "keyevent 4" in adb.calls, str(adb.calls))
    check("界面仍停在原来的聊天（标题=奶奶）", xtc.chat_title() == "奶奶", xtc.chat_title())


# ------------------------------------------------------------------ B4
def sms_login_xml(with_extra: bool = False) -> str:
    nodes = n(cls="android.widget.EditText", hint="请输入手机号",
              rid="com.xtc.watch:id/et_login_phone", bounds="[0,300][600,360]")
    nodes += n(cls="android.widget.EditText", hint="请输入验证码",
               rid="com.xtc.watch:id/et_login_code", bounds="[0,400][600,460]")
    nodes += n(text="获取验证码", bounds="[620,400][820,460]")
    if with_extra:                    # 版本差异留下的隐藏/通用输入框
        nodes += n(cls="android.widget.EditText", bounds="[0,0][1,1]")
    nodes += n(text="账号密码登录", bounds="[0,600][300,660]")
    return node_xml(nodes)


def account_login_xml(order: str = "phone_first", extra_hidden: bool = False) -> str:
    phone = n(cls="android.widget.EditText", hint="请输入手机号",
              rid="com.xtc.watch:id/et_login_phone", bounds="[0,300][600,360]")
    pwd = n(cls="android.widget.EditText", hint="请输入密码",
            rid="com.xtc.watch:id/et_login_password", password="true",
            bounds="[0,400][600,460]")
    hidden = n(cls="android.widget.EditText", bounds="[0,0][1,1]") if extra_hidden else ""
    body = (pwd + phone) if order == "password_first" else (phone + pwd)
    return node_xml(hidden + body + n(text="登录", bounds="[0,600][300,660]"))


def test_b4_sms_page_not_account_page() -> None:
    """短信页（手机号 + 验证码）不能被账密页判定/填表逻辑吞掉。"""
    adb = FakeAdb(sms_login_xml())
    xtc = make_xtc(adb, {"interaction_delay": 0.1})
    root = ET.fromstring(adb.xml)

    code_nodes = [nd for nd in root.iter("node")
                  if (nd.get("resource-id") or "").endswith("et_login_code")]
    check("验证码框被识别为 'code' 角色",
          code_nodes and xtc._edit_field_role(code_nodes[0]) == "code",
          str(code_nodes and xtc._edit_field_role(code_nodes[0])))
    check("短信页 _pick_login_edits 不把验证码框补成密码框",
          xtc._pick_login_edits(root) == (None, None), str(xtc._pick_login_edits(root)))
    check("短信页 _is_account_login_page 为 False",
          xtc._is_account_login_page(root) is False)
    entry = xtc._find_account_login_entry(root)
    check("短信页能识别出「账号密码登录」入口", entry is not None,
          str(entry is not None))
    check("短信页带隐藏框时仍不误判",
          xtc._is_account_login_page(ET.fromstring(sms_login_xml(with_extra=True))) is False)

    # 账密页：能定位到账号 + 密码
    for order in ("phone_first", "password_first"):
        root2 = ET.fromstring(account_login_xml(order=order, extra_hidden=True))
        account, password = xtc._pick_login_edits(root2)
        check(f"账密页（{order} + 隐藏框）判为账密页",
              xtc._is_account_login_page(root2) is True)
        check(f"账密页（{order}）账号/密码定位正确",
              account is not None and password is not None
              and (account.get("hint") or "") == "请输入手机号"
              and (password.get("hint") or "") == "请输入密码",
              f"account={account is not None} password={password is not None}")

    # A4 兼容：只有一个语义角色、另一个是**无法识别的通用框**时仍按剩余控件补齐
    generic = node_xml(
        n(cls="android.widget.EditText", hint="请输入手机号",
          rid="com.xtc.watch:id/et_login_phone", bounds="[0,300][600,360]") +
        n(cls="android.widget.EditText", bounds="[0,400][600,460]"))
    account3, password3 = xtc._pick_login_edits(ET.fromstring(generic))
    check("A4 兼容：手机号 + 通用框仍能补齐成密码框",
          account3 is not None and password3 is not None
          and account3 is not password3)


# ------------------------------------------------------------------ B5
def command_group_xml(texts: list[str], label: str | None = "16:18") -> str:
    """一个时间组：组首上方一个日期标签，组内多条"自己发的"命令气泡。

    label=None 表示**日期节点整块消失**（滚出屏幕 / 压缩 dump 不含它）：
    这正是 B5 遗留的形状 —— 命令身份从 "16:18" 变成 ""，旧去重认不出、会重跑。
    """
    y = 200
    nodes = ""
    if label:
        nodes += n(text=label, rid="com.xtc.watch:id/tv_chat_msg_item_date",
                   bounds=f"[500,{y}][560,{y + 25}]")
        y += 40
    for t in texts:
        nodes += n(text=t, desc=f"你发的消息,{t}",
                   rid="com.xtc.watch:id/chat_msg_item_content",
                   bounds=f"[600,{y}][1000,{y + 60}]")
        y += 100
    nodes += n(cls="android.widget.EditText", text="\xa0发送文字",
               rid="com.xtc.watch:id/et_chat_text_content",
               bounds="[40,1700][900,1800]", focusable="true")
    nodes += n(text="发送", rid="com.xtc.watch:id/tv_send_view",
               bounds="[920,1700][1000,1800]")
    return node_xml(nodes)


def _run_command_poll(own: list[tuple[str, str]], seen: set) -> int:
    """复刻桥接侧的命令扫描：新->旧，遇到第一条没执行过的就执行并停止。"""
    for text, label in own:
        key = ((text or "").strip(), (label or "").strip())
        if key in seen:
            continue
        seen.add(key)
        return 1
    return 0


def test_b5_group_command_identity_stable() -> None:
    """同组重复命令的身份必须跨轮询稳定；同组相同命令只执行一次。"""
    xtc = make_xtc(FakeAdb(), {"interaction_delay": 0.1})
    cmd = "/小天才 帮助"
    group = command_group_xml([cmd, cmd, cmd])
    root = ET.fromstring(group)

    own = xtc._own_texts_in_chat(root)
    check("同组三条命令都在扫描结果里", len(own) == 3, str(own))
    check("同组三条命令的身份（组标签）完全一致",
          [lbl for _, lbl in own] == ["16:18", "16:18", "16:18"], str(own))

    # 气泡自己的 own_label 仍按"每条自己的时间"（补发/媒体身份依赖它，不能改）
    items = xtc._chat_bubbles(root, include_own=True)
    check("own_label 仍是每条自己的时间（媒体/补发身份不受影响）",
          [it["own_label"] for it in items if it["is_own"]] == ["16:18", "", ""],
          str([it["own_label"] for it in items if it["is_own"]]))

    seen: set = set()
    first = _run_command_poll(own, seen)
    second = _run_command_poll(own, seen)
    check("同一屏轮询两次：同组三条相同命令只执行一次",
          first == 1 and second == 0, f"first={first} second={second}")

    # 模拟列表滚动：
    # ② 组首（第一条）滚出视野，组内后两条还在（标签仍在组上方）；
    # ③ 只剩组首（较新的两条滚出视野）。两种情况的身份都应是同一个组标签，
    #   不能被当成"新命令"重跑（修复前 own_label 会在 "" 与 "16:18" 间跳变）。
    head_out = xtc._own_texts_in_chat(ET.fromstring(command_group_xml([cmd, cmd])))
    third = _run_command_poll(head_out, seen)
    check("组首滚出视野后，组内后两条不会被当成新命令重跑",
          third == 0, f"head_out={head_out} third={third}")

    head_only = xtc._own_texts_in_chat(ET.fromstring(command_group_xml([cmd])))
    fourth = _run_command_poll(head_only, seen)
    check("较新气泡滚出、只剩组首时，也不会被当成新命令重跑",
          fourth == 0, f"head_only={head_only} fourth={fourth}")

    # 新时间组（标签变化）仍必须允许再次执行，不能被过度去重
    new_group = xtc._own_texts_in_chat(
        ET.fromstring(command_group_xml([cmd], label="16:25")))
    fifth = _run_command_poll(new_group, seen)
    check("新时间组允许再次执行（不过度去重）", fifth == 1, str(new_group))

    # ④ 日期节点**整块消失**（滚出屏幕 / 压缩 dump 不含它）：标签变成空串。
    #    这一步在旧测试里缺失（"组首滚出仍带标签"是恒真的）。身份从 "16:18" 变成 ""
    #    就是 B5 遗留缺陷的根源；桥接侧靠 `_cmd_effective_label` 的会话缓存兜住
    #    （见 tests/test_rc4_bridge.py 的 test_b5_cmd_identity_uses_last_nonempty_label）。
    gone = xtc._own_texts_in_chat(
        ET.fromstring(command_group_xml([cmd, cmd], label=None)))
    check("日期节点消失时组标签为空（身份会跳变，需要有效标签缓存）",
          [lbl for _, lbl in gone] == ["", ""], str(gone))

    # ⑤ 整屏都没有日期节点：同一批命令的身份恒为空（稳定但"无标签"）
    seen2: set = set()
    g1 = _run_command_poll(gone, seen2)
    g2 = _run_command_poll(gone, seen2)
    check("标签恒空时同一批命令仍只执行一次（空身份也稳定）",
          g1 == 1 and g2 == 0, f"g1={g1} g2={g2}")


# ------------------------------------------------------------------ B6
def _jpeg_head(w: int, h: int) -> bytes:
    return (b"\xff\xd8\xff\xe0" + b"\x00" * 4 + b"\xff\xc0"
            + struct.pack(">HBHHB", 17, 8, h, w, 3) + b"\x00" * 8)


class PhotoAdb:
    """只服务 find_photo：照片目录里只有一个文件，mtime 可指定。"""

    def __init__(self, mtime: float, path: str, data: bytes, dev_now: float):
        self.mtime = mtime
        self.path = path
        self.data = data
        self.dev_now = dev_now

    def shell(self, cmd: str, timeout=None) -> str:
        if cmd.startswith("date +%s;"):
            if "/weichat/picture" in cmd:
                return f"{int(self.dev_now)}\n{int(self.mtime)} {len(self.data)} {self.path}"
            return f"{int(self.dev_now)}\n"        # Glide 缓存为空
        if "head -c" in cmd:
            p = cmd.split("head -c", 1)[1].split("|", 1)[0].strip().split(None, 1)[1]
            p = p.strip("'\"")
            data = self.data if p == self.path else b""
            return base64.b64encode(data).decode("ascii")
        return ""

    def read_file(self, path: str, timeout=None) -> bytes:
        return self.data if path == self.path else b""


def test_b6_photo_unique_candidate_needs_time_match() -> None:
    """照片目录"唯一候选"也必须过时间闸门：新消息不能被 30 天前的旧图顶替。"""
    now = 1790599568
    pic = ("/sdcard/Android/data/com.xtc.watch/files/xtcdata/telwatch/"
           "weichat/picture/img_a.jpg")
    photo = _jpeg_head(1944, 2592) + b"P" * 70000
    aspect = 136 / 180
    day = 86400
    kwargs = dict(package="com.xtc.watch", logger=None)

    # ① 新鲜消息 + 唯一的 30 天旧文件 -> 不得命中（应走气泡截图兜底）
    st_old = EmojiStore(PhotoAdb(now - 30 * day, pic, photo, now), **kwargs)
    got = st_old.find_photo(near_epoch=now - 5, aspect=aspect, min_px=180)
    check("新鲜消息 + 30 天旧唯一文件 -> None（走截图兜底）", got is None,
          str(got and got.get("path")))

    # ② 旧消息补发 + mtime 与消息时间吻合 -> 命中（保留"App 不重写老照片"场景）
    st_match = EmojiStore(PhotoAdb(now - 30 * day, pic, photo, now), **kwargs)
    got2 = st_match.find_photo(near_epoch=now - 30 * day + 3, aspect=aspect, min_px=180)
    check("旧消息 + mtime 与消息时间吻合 -> 命中",
          bool(got2) and got2["path"] == pic, str(got2 and got2.get("path")))

    # ③ 新鲜文件（App 刚重写缓存）-> 命中
    st_fresh = EmojiStore(PhotoAdb(now - 5, pic, photo, now), **kwargs)
    got3 = st_fresh.find_photo(near_epoch=now - 5, aspect=aspect, min_px=180)
    check("新鲜文件 + 新鲜消息 -> 命中",
          bool(got3) and got3["path"] == pic, str(got3 and got3.get("path")))

    # ④ 消息时间很旧、但文件是刚写的（App 重新渲染重写了缓存）-> 仍按设备时间命中
    got4 = st_fresh.find_photo(near_epoch=now - 30 * day, aspect=aspect, min_px=180)
    check("旧消息 + 刚写过的文件（设备时间吻合）-> 命中",
          bool(got4) and got4["path"] == pic, str(got4 and got4.get("path")))


# ------------------------------------------------------------------ 入口
def main() -> int:
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
            except Exception as exc:  # noqa: BLE001
                _fails.append(f"{name} 抛异常：{type(exc).__name__}: {exc}")

    if _fails:
        print(f"\n✗ rc4 ADB/UI 回归 {len(_fails)}/{_checks} 项失败：")
        for f in _fails:
            print(f"    - {f}")
        return 1
    print(f"\n✓ rc4 ADB/UI 回归 {_checks} 项检查全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
