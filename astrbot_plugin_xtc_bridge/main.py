# -*- coding: utf-8 -*-
"""小天才 <-> QQ 桥接插件（AstrBot v4.x，已对照 4.27.4 桌面版源码核对 API）

职责：
1. Python -> QQ：暴露本地 HTTP 端点（默认 http://127.0.0.1:11452/api/forward），
   接收 Python 桥脚本（main.py）的转发请求，经 context.send_message() 发送 QQ 消息。
   /api/forward 会等待实际发送结果再返回（避免"假成功"）。
2. QQ -> 小天才：子命令 `/小天才 发送|登录|自动登录|初始化|历史消息|关于|命令模式`；
   「命令模式」关闭时，群/私聊所有新消息都会转发到小天才。

关键 API（v4）：
- Star 基类：继承 star.Star，__init__(context, config)，async initialize()/terminate()
- 命令过滤：@filter.command("小天才")，剩余文本用 GreedyStr 接收
- 主动发送：await self.context.send_message("平台ID:消息类型:会话ID", MessageChain)
  其中 消息类型 = FriendMessage（私聊）/ GroupMessage（群聊），平台 ID 可用 /sid 查看
"""
from __future__ import annotations

import asyncio
import hmac
import inspect
import json
import logging
import math
import threading
import time
import urllib.parse
import urllib.request
from collections import deque
from concurrent.futures import CancelledError as FutureCancelledError, Future
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from astrbot.api import star
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.star.filter.command import GreedyStr

# AstrBot < 4.27 的 Star.__init__ 不注入 self.logger，这里做兜底
_FALLBACK_LOGGER = logging.getLogger("xtc_qq_bridge")

# 项目元信息：与 src/xtc_qq_bridge/version.py 保持一致（tests 会校验，避免两处漂移）。
# 插件作为独立目录安装到 AstrBot，无法 import 主程序包，因此这里保留一份。
_PLUGIN_VERSION = "1.1.0-alpha.1"
_PLUGIN_TITLE = "XTC-QQ-Bridge"
_PLUGIN_AUTHOR = "Dinganzhi"
_PLUGIN_REPO = "https://github.com/Dinganzhi/xtc-qq-bridge"
_PLUGIN_ISSUES = _PLUGIN_REPO + "/issues"
_PLUGIN_LICENSE = "Apache-2.0"
_PLUGIN_COPYRIGHT = "Copyright 2026 Dinganzhi"


def _about_text() -> str:
    """「关于」命令文案（精简，避免在 QQ/手表上刷屏）。"""
    return (f"{_PLUGIN_TITLE} {_PLUGIN_VERSION}\n"
            f"作者：{_PLUGIN_AUTHOR}\n"
            f"许可：{_PLUGIN_LICENSE}\n"
            f"仓库：{_PLUGIN_REPO}\n"
            f"反馈：{_PLUGIN_ISSUES}\n"
            f"版权：{_PLUGIN_COPYRIGHT}")


_USAGE = ("用法：\n"
          "/小天才 发送 <文本>    把消息（可附带图片，IM 模式支持）发到小天才手表\n"
          "/小天才 登录          手动登录小天才\n"
          "/小天才 自动登录      开启/关闭十分钟自动登录检测\n"
          "/小天才 初始化        检测并恢复界面状态（登录/聊天/输入框）\n"
          "/小天才 历史消息 [条数] [来源]  查看历史记录（默认20条，可只看 手表/QQ群/QQ私聊）\n"
          "/小天才 查看图片 <编码>  把历史里那张图重新发回来（编码见历史里的 #xxx）\n"
          "/小天才 关于          查看版本、作者、仓库、许可证信息\n"
          "/小天才 命令模式      切换命令模式（开=仅命令转发；关=所有新消息都转发）")

# 桥接没有回 /api/result（插件侧等待超时 / 桥接未确认送达）时的统一失败提示。
# 旧实现超时返回 None 后调用方直接 `return`，用户只看到"命令没反应"，
# 分不清是桥接没起来、白名单挡了、还是 QQ 侧发送失败。
_NO_RESULT_TEXT = ("桥接未返回结果（可能超时或未确认送达），请检查桥接日志"
                   "（webhook 端口/token 是否与插件一致、QQ 目标是否配置正确）")

# AI 对话端点（/api/ai_chat）的默认会话 ID、超时范围与等待余量。
# 余量是给"协程刚算出结果、HTTP 线程还差一步取回"留的调度时间；没有它，
# 模型在 timeout 边界返回时会被误判成超时。夹取范围是给模型调用兜底，
# 防止桥接传 0/99999 把 HTTP 线程挂死或瞬间超时。
_AI_DEFAULT_SESSION = "xtc-watch-ai"
_AI_TIMEOUT_MIN = 5
_AI_TIMEOUT_MAX = 120
_AI_TIMEOUT_MARGIN = 5
_AI_NOT_READY_ERROR = "插件尚未初始化或已停止"
# 单条问题长度上限（字符）。手表端输入很短，超长输入只会浪费 token、甚至把
# provider 的上下文撑爆；在 HTTP 线程里先拦下，返回业务失败而不是 500。
_AI_MAX_MESSAGE_CHARS = 4000
# "找不到人格"时最多列几个可用名称，避免错误信息在手表上刷屏。
_AI_PERSONA_LIST_LIMIT = 12
_AI_PERSONA_NOT_FOUND_PREFIX = "AstrBot 中找不到人格"


def _as_int(value, default: int) -> int:
    """把请求体里的值安全地转成 int。

    直接用 `int(body.get("limit") or 30)` 时，一个 `"limit": "abc"`（或 `[1,2]`）
    就会抛 ValueError/TypeError —— 那是在 HTTP 处理线程里，异常会直接变成
    连接被重置（桥接侧只看到"连不上插件"，很难查）。

    必须连 OverflowError 一起接住：JSON 里的 `1e400` 会被解析成 `inf`，
    而 `int(inf)` 抛的是 OverflowError，不是 ValueError —— 漏掉它等于这个防线有洞。
    """
    try:
        if value is None or value == "":
            return default
        # bool 是 int 的子类，但 True/False 当数字用没意义，按缺省处理
        if isinstance(value, bool):
            return default
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _clamp_ai_timeout(value) -> float:
    """把 AI 对话的 timeout 夹取到 5..120 秒（缺省 60）。

    与 `_as_int` 不同，这里必须接受小数：测试/调用方用 0.2 秒验证超时路径，
    若先 `int()` 会把 0.2 抹成 0 再被下限抬到 5 秒，测试反而要等 5 秒。
    JSON 里的 NaN/Infinity 会被 Python 解析成 nan/inf，也要回落缺省值，
    否则 `min/max` 之后 `future.result(timeout=nan)` 会抛 ValueError。
    """
    try:
        if value is None or value == "" or isinstance(value, bool):
            seconds = 60.0
        else:
            seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        seconds = 60.0
    if not math.isfinite(seconds):
        seconds = 60.0
    clamped = max(float(_AI_TIMEOUT_MIN), min(float(_AI_TIMEOUT_MAX), seconds))
    return int(clamped) if clamped.is_integer() else clamped


def _ai_text(value) -> str:
    """把请求/配置里的值安全转成 str（None/非字符串都不抛异常）。

    HTTP 请求体是外部可控的 JSON：`persona` 传数字或对象时若直接 `str()` 之外
    再调 `.strip()` 就会 AttributeError，异常跑在 HTTP 线程里会变成连接重置。
    """
    if value is None:
        return ""
    return value if isinstance(value, str) else str(value)


def _ai_message_length_error(message: str) -> str:
    """message 超长时返回给桥接的业务错误文本；未超长返回空串。

    在 HTTP 层和业务层各拦一次：HTTP 层保证调用方拿到 200 + 明确原因，
    业务层保证直接调 `ai_chat_request` / `_do_ai_chat` 的路径也不会漏。
    """
    if not isinstance(message, str):
        return ""
    if len(message) <= _AI_MAX_MESSAGE_CHARS:
        return ""
    return (f"问题太长（{len(message)} 字，上限 {_AI_MAX_MESSAGE_CHARS} 字），"
            "请精简后再发")


async def _ai_maybe_await(value):
    """兼容同步/异步两种宿主实现（人格查询在 4.29 是同步，未来可能改成协程）。"""
    return await value if inspect.isawaitable(value) else value


def _ai_persona_name(persona) -> str:
    """从 v3 人格（TypedDict 或对象）里取 name；缺失时返回空串。"""
    if isinstance(persona, dict):
        name = persona.get("name")
    else:
        name = getattr(persona, "name", "")
    return _ai_text(name).strip()


def _ai_persona_prompt(persona) -> str:
    """取人格的系统提示词；空/缺失时返回空串。"""
    if isinstance(persona, dict):
        prompt = persona.get("prompt")
    else:
        prompt = getattr(persona, "prompt", "")
    return _ai_text(prompt).strip()


def _ai_begin_dialogs(persona) -> list[dict]:
    """取人格的 v3 开场对话，只保留 `role` / `content`。

    `_begin_dialogs_processed` 里的 `_no_save` 是 AstrBot 内部标记，不能透传给
    provider 的 contexts —— 部分版本对字段校验很严，多一个键就会整轮调用失败。
    """
    if isinstance(persona, dict):
        raw = persona.get("_begin_dialogs_processed")
    else:
        raw = getattr(persona, "_begin_dialogs_processed", None)
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        role = item.get("role")
        content = item.get("content")
        if not role or content is None:
            continue
        out.append({
            "role": _ai_text(role),
            "content": content if isinstance(content, str) else _ai_text(content),
        })
    return out


def _ai_persona_names(persona_manager) -> list[str]:
    """可用人格名列表（去重、保持原顺序），用于"找不到人格"时的提示。"""
    raw = getattr(persona_manager, "personas_v3", None)
    if not isinstance(raw, (list, tuple)):
        return []
    seen = set()
    names = []
    for item in raw:
        # personas_v3 正常是 v3 dict 列表；兼容被替换成纯字符串列表的宿主实现。
        name = item.strip() if isinstance(item, str) else _ai_persona_name(item)
        if name and name not in seen:
            seen.add(name)
            names.append(name)
    return names


def _token_ok(got: str, expected: str) -> bool:
    """常量时间比较 token，按 **UTF-8 字节** 比较。

    `hmac.compare_digest` 对 str 只接受 ASCII：token 里带中文/emoji 时旧实现
    `compare_digest(str(got), str(expected))` 抛 TypeError，又被宽泛 except
    吞成 False —— 配置完全正确也恒返回 401。桥接侧 qq_webhook._token_ok 已按
    同样的方式修过，这里保持一致。
    """
    try:
        return hmac.compare_digest(str(got or "").encode("utf-8"),
                                   str(expected or "").encode("utf-8"))
    except Exception:  # noqa: BLE001 非常规类型（如 surrogate）一律当不通过
        return False


def _consume_future_exception(future: Future) -> None:
    """把不需要结果的 Future 的异常取走，避免 GC 时打印"exception was never retrieved"。"""
    try:
        future.exception()
    except Exception:  # noqa: BLE001 已取消/已失效的 Future 忽略
        pass


class Main(star.Star):
    def __init__(self, context: star.Context, config=None) -> None:
        super().__init__(context)
        self.config = config or {}
        if not getattr(self, "logger", None):
            try:
                self.logger = _FALLBACK_LOGGER
            except AttributeError:  # 只读属性时保持原样
                pass
        self._httpd: ThreadingHTTPServer | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._pending: list[tuple[str, str, str, str]] = []  # (target_type, target_id, text, image_b64)
        # 最近收到过消息的平台 ID。用 list 保存**到达顺序**并去重：
        # 旧实现是 set + next(iter(...))，多平台（如同时接了 aiocqhttp 与其它适配器）
        # 时取到哪个是**随机**的 —— 于是转发会随机落到错的平台、报"未找到平台"。
        self._platform_ids: list[str] = []
        # 待回传结果：request_id -> Future；/api/result 到达后由原事件引用+@ 回复发送人
        self._pending_replies: dict[str, asyncio.Future] = {}
        self._pending_posts: dict[str, asyncio.Task] = {}
        self._http_futures: set[Future] = set()
        self._http_lock = threading.Lock()
        self._stopping = False
        # QQ 活动记录（在线人数/搜索 的"最后消息时间"数据源）：(ts, kind, session_id, user_id, name)
        # 任何 QQ 消息事件都会记录（含命令模式开启时），查询时按白名单范围过滤。
        self._activity: deque = deque(maxlen=2000)

    def _lg(self):
        """跨版本安全的日志器访问。"""
        return getattr(self, "logger", None) or _FALLBACK_LOGGER

    # ------------------------------------------------------------------ 生命周期
    async def initialize(self) -> None:
        """插件激活时：捕获主事件循环并启动本地 HTTP 端点。"""
        with self._http_lock:
            self._loop = asyncio.get_running_loop()
            self._stopping = False
        try:
            self._start_http()
        except Exception:
            with self._http_lock:
                self._loop = None
                self._stopping = True
            raise
        self._flush_pending()
        self._lg().info(
            "[xtc_qq_bridge] 插件已启动。本地端点: http://%s:%s/api/forward",
            self.config.get("http_host", "127.0.0.1"),
            self.config.get("http_port", 11452),
        )

    async def terminate(self) -> None:
        with self._http_lock:
            self._stopping = True
            self._loop = None
            http_futures = list(self._http_futures)
            self._http_futures.clear()
            queued = len(self._pending)
            self._pending.clear()
        for future in http_futures:
            future.cancel()
        posts = list(self._pending_posts.values())
        self._pending_posts.clear()
        for post in posts:
            post.cancel()
        for future in self._pending_replies.values():
            future.cancel()
        self._pending_replies.clear()
        if posts:
            await asyncio.gather(*posts, return_exceptions=True)
        server, self._httpd = self._httpd, None
        if server is not None:
            # shutdown 等待 serve_forever 退出；交给线程以保持 AstrBot 主循环响应。
            try:
                await asyncio.to_thread(server.shutdown)
            finally:
                server.server_close()
        if queued:
            self._lg().warning("[xtc_qq_bridge] 插件停止，取消 %s 条尚未调度的转发", queued)
        self._lg().info("[xtc_qq_bridge] 插件已停止")

    # ------------------------------------------------------------------ 命令
    @filter.command("小天才")
    async def on_xtc_command(self, event: AstrMessageEvent, args: GreedyStr) -> None:
        """子命令：发送 / 登录 / 自动登录 / 初始化 / 命令模式。"""
        try:
            self._remember_platform(event)
            if not self._is_sender_allowed(event):
                event.set_result(event.plain_result("无权限执行此命令（不在白名单）"))
                return
            raw = (str(args) if args else "").strip()
            if not raw:
                event.set_result(event.plain_result(_USAGE))
                return
            sub, _, rest = raw.partition(" ")
            rest = rest.strip()
            if sub in ("发送", "send"):
                images = await self._extract_event_images(event)
                orig_rest = rest
                if self._filter_special_enabled():
                    rest = self._clean_special_text(rest)
                if not rest and not images:
                    if orig_rest:
                        event.set_result(event.plain_result(
                            "消息仅包含不支持转发的特殊内容（已过滤，仅支持纯文字、图片和 @ 提及）"))
                    else:
                        event.set_result(event.plain_result("用法：/小天才 发送 <文本>（可附带图片）"))
                    return
                await self._send_flow(event, rest, images=images)
            elif sub in ("登录", "login"):
                await self._login_flow(event)
            elif sub == "自动登录":
                await self._toggle_flow(event, "auto_login")
            elif sub == "初始化":
                await self._toggle_flow(event, "init")
            elif sub in ("历史消息", "history"):
                await self._history_flow(event, rest)
            elif sub in ("查看图片", "看图", "image"):
                await self._view_image_flow(event, rest)
            elif sub in ("关于", "about", "版本", "version"):
                event.set_result(event.plain_result(_about_text()))
            elif sub == "命令模式":
                self._toggle_command_mode(event)
            else:
                event.set_result(event.plain_result(_USAGE))
        except Exception as e:  # noqa: BLE001
            self._lg().exception(f"[xtc_qq_bridge] 命令处理异常: {e}")

    @filter.command("小天才登录")
    async def on_xtc_login_alias(self, event: AstrMessageEvent) -> None:
        """旧命令别名：/小天才登录 = /小天才 登录"""
        await self.on_xtc_command(event, GreedyStr("登录"))

    # ------------------------------------------------------------------ 命令模式关闭时：所有消息转发
    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_all_message(self, event: AstrMessageEvent) -> None:
        try:
            self._remember_platform(event)
            # 机器人自己发出去的消息（NapCat 可能回环）不处理：不转发、不记录活动
            if self._is_self_message(event):
                return
            # 无论命令模式开/关，都记录 QQ 活动（xtc 侧 搜索/在线人数 的数据源）
            self._record_activity(event)
            if self.config.get("command_mode", True):
                return  # 命令模式开启：只处理命令（活动记录不受影响）
            if not self._is_sender_allowed(event):
                return
            raw_text = (event.message_str or "").strip()
            if raw_text.startswith("/"):
                return  # 跳过命令本身（命令走 on_xtc_command）
            if raw_text and self._is_astrbot_command(event, raw_text):
                # AstrBot 唤醒阶段已把 "/help" 之类剥成 "help"（上面的 "/" 前缀因此
                # 拦不住），这里按 AstrBot 的真实语义识别命令，别把命令当聊天转发。
                return
            if raw_text and self._looks_like_cmd(raw_text):
                return  # @机器人/无斜杠形式的命令文本（如"小天才 命令模式"）不转发
            text = self._extract_event_text(event)
            images = await self._extract_event_images(event)
            if not text and not images:
                return
            sender_name = event.get_sender_name() or str(event.get_sender_id())
            now = datetime.now().strftime("%m-%d %H:%M")
            message = f"[{now}] [{sender_name}] {text}" if text else ""
            payload = self._base_payload(event, message=message)
            if images:
                payload["images"] = images
            await self._forward_to_python(payload)
        except Exception as e:  # noqa: BLE001
            self._lg().exception(f"[xtc_qq_bridge] 全量转发异常: {e}")

    def _filter_special_enabled(self) -> bool:
        """是否启用 QQ 特殊消息过滤（默认 True）。"""
        val = self.config.get("filter_special_messages", True)
        if isinstance(val, str):
            return val.strip().lower() not in ("0", "false", "no", "off")
        return bool(val)

    @staticmethod
    def _format_at(qq: str, name: str = "") -> str:
        """格式化 @ 提及：@all -> @全体成员，其余优先 @昵称，退回 @QQ号。"""
        q = str(qq or "").strip()
        n = str(name or "").strip().lstrip("@")
        if q.lower() == "all":
            return "@全体成员"
        if n:
            return f"@{n}"
        if q:
            return f"@{q}"
        return ""

    @classmethod
    def _clean_special_text(cls, text: str) -> str:
        """文本层兜底过滤：保留纯文字与 @ 提及，剔除其余 CQ 码与扁平化 JSON/XML 卡片。"""
        import html
        import re

        if not text or not isinstance(text, str):
            return ""
        body = text
        if "[CQ:" in body:
            def _replace_cq(m: re.Match) -> str:
                ctype = m.group(1).lower()
                params = m.group(2) or ""
                if ctype != "at":
                    return ""
                qm = re.search(r"(?:^|,)qq=([^,\]]+)", params)
                nm = re.search(r"(?:^|,)name=([^,\]]+)", params)
                qq = html.unescape(qm.group(1).strip()) if qm else ""
                name = html.unescape(nm.group(1).strip()) if nm else ""
                return cls._format_at(qq, name)

            body = re.sub(r"\[CQ:([a-zA-Z0-9_-]+)(?:,([^\]]*))?\]", _replace_cq, body)

        body = body.strip()
        if not body:
            return ""
        low = body.lower()
        if low.startswith("<?xml") or (
                low.startswith("<msg") and ("</msg>" in low or "serviceid=" in low or "brief=" in low)):
            return ""
        if body.startswith("{") and body.endswith("}") and len(body) >= 16:
            try:
                obj = json.loads(body)
            except Exception:  # noqa: BLE001
                obj = None
            if (isinstance(obj, dict) and isinstance(obj.get("app"), str)
                    and obj.get("app", "").strip()
                    and any(k in obj for k in ("meta", "ver", "prompt", "view", "config"))):
                return ""
        return body

    def _extract_event_text(self, event: AstrMessageEvent) -> str:
        """从 AstrBot 事件提取过滤后的纯文本（含 @ 提及）。

        开启 `filter_special_messages` 时，仅从消息链提取 Plain / At / AtAll 组件，
        剔除语音/视频/文件/卡片/合并转发/小黄脸/引用等特殊组件，并对文本做 CQ/卡片兜底。
        """
        raw_str = (event.message_str or "").strip()
        if not self._filter_special_enabled():
            return raw_str
        msg_obj = getattr(event, "message_obj", None)
        chain = getattr(msg_obj, "message", None) if msg_obj is not None else None
        if isinstance(chain, (list, tuple)) and len(chain) > 0:
            parts: list[str] = []
            for comp in chain:
                cname = type(comp).__name__.lower()
                if isinstance(comp, dict):
                    ctype = str(comp.get("type") or "").lower()
                    cd = comp.get("data") if isinstance(comp.get("data"), dict) else comp
                    if ctype in ("plain", "text"):
                        t = str(cd.get("text") or "")
                        if t:
                            parts.append(t)
                    elif ctype == "at":
                        at_txt = self._format_at(cd.get("qq") or "", cd.get("name") or "")
                        if at_txt:
                            parts.append(at_txt)
                    elif ctype == "atall":
                        parts.append("@全体成员")
                else:
                    ctype = str(getattr(comp, "type", "") or "").lower()
                    if cname == "plain" or ctype in ("plain", "text"):
                        t = str(getattr(comp, "text", "") or "")
                        if t:
                            parts.append(t)
                    elif cname == "atall" or ctype == "atall":
                        parts.append("@全体成员")
                    elif cname == "at" or ctype == "at":
                        qq = (getattr(comp, "qq", None)
                              or getattr(comp, "target", None)
                              or getattr(comp, "uid", None) or "")
                        name = (getattr(comp, "name", None)
                                or getattr(comp, "nickname", None) or "")
                        at_txt = self._format_at(str(qq), str(name))
                        if at_txt:
                            parts.append(at_txt)
            return self._clean_special_text("".join(parts))
        return self._clean_special_text(raw_str)

    async def _extract_event_images(self, event: AstrMessageEvent,
                                    max_images: int = 5) -> list[dict]:
        """从 AstrBot 消息链提取图片组件，返回 `[{url?, image_b64?, ext?}]`。

        按鸭子类型兼容不同版本 AstrBot 的 Image 组件，不依赖私有模块。
        """
        import inspect

        msg_obj = getattr(event, "message_obj", None)
        chain = getattr(msg_obj, "message", None) if msg_obj is not None else None
        if not isinstance(chain, (list, tuple)):
            return []
        out: list[dict] = []
        for comp in chain:
            if len(out) >= max_images:
                break
            is_img = (
                type(comp).__name__ == "Image"
                or str(getattr(comp, "type", "")).lower() == "image"
                or (isinstance(comp, dict) and str(comp.get("type", "")).lower() == "image")
            )
            if not is_img:
                continue
            item: dict[str, str] = {}
            if isinstance(comp, dict):
                raw_data = comp.get("data") if isinstance(comp.get("data"), dict) else comp
                u = str(raw_data.get("url") or raw_data.get("file") or "").strip()
                b64 = str(raw_data.get("image_b64") or raw_data.get("base64") or "").strip()
                if u.startswith("base64://"):
                    b64 = u[len("base64://"):]
                    u = ""
                if u.startswith(("http://", "https://")):
                    item["url"] = u
                if b64:
                    item["image_b64"] = b64
            else:
                u = str(getattr(comp, "url", "") or "").strip()
                f = str(getattr(comp, "file", "") or "").strip()
                if u.startswith(("http://", "https://")):
                    item["url"] = u
                elif f.startswith(("http://", "https://")):
                    item["url"] = f
                elif f.startswith("base64://"):
                    item["image_b64"] = f[len("base64://"):]
                # 无公网 URL 时尝试调用 convert_to_base64() 取字节
                if not item.get("url") and not item.get("image_b64"):
                    conv = getattr(comp, "convert_to_base64", None)
                    if callable(conv):
                        try:
                            res = conv()
                            if inspect.isawaitable(res):
                                res = await res
                            if isinstance(res, str) and res.strip():
                                s = res.strip()
                                if s.startswith("base64://"):
                                    s = s[len("base64://"):]
                                item["image_b64"] = s
                        except Exception:  # noqa: BLE001 单张转换失败不影响其它图片/文本
                            pass
            if item:
                out.append(item)
        return out

    def _remember_platform(self, event: AstrMessageEvent) -> None:
        """记下这条事件来自哪个平台，**最近用过的排最前**（作为未配置 platform_id 时的兜底）。"""
        try:
            pid = str(event.session.platform_id or "")
        except Exception:  # noqa: BLE001 取不到就跳过
            return
        if not pid:
            return
        if pid in self._platform_ids:
            self._platform_ids.remove(pid)
        self._platform_ids.insert(0, pid)
        del self._platform_ids[8:]          # 只留最近 8 个，避免无限增长

    def _is_self_message(self, event: AstrMessageEvent) -> bool:
        """消息是否机器人自己发出（部分平台会回环自己发过的消息）。"""
        try:
            self_id = event.get_self_id()
            return bool(self_id) and str(event.get_sender_id() or "") == str(self_id)
        except Exception:  # noqa: BLE001
            return False

    def _is_astrbot_command(self, event: AstrMessageEvent, text: str) -> bool:
        """判断这条 QQ 文本是否会被 AstrBot 当作**命令**处理（而不是普通聊天）。

        为什么需要它：AstrBot 的唤醒阶段（`astrbot/core/pipeline/waking_check/
        stage.py`）会把唤醒前缀从 `event.message_str` 里剥掉（"/help" -> "help"），
        所以 `text.startswith("/")` 对唤醒后的文本**恒为假**（死代码），而
        `_looks_like_cmd` 只认"小天才"开头的命令 —— 两者都不拦时，命令模式关闭
        后 `help` 会被当成普通聊天转发到孩子的智能手表（手表侧还会再执行一遍）。

        判定方式（不改 sys.path、不依赖 AstrBot 私有模块）：
        1. 平台原始消息 `event.message_obj.message_str` 若仍以 "/" 开头：唤醒阶段
           只改 `event.message_str`，`message_obj` 保留适配器收到的原文，这是最直接
           的证据（也是"命令文本 vs 普通聊天"误伤最小的一种）；
        2. 唤醒阶段会把**本次过滤器全部通过的 handler** 写进事件的 extras
           （`activated_handlers`）。其中只要有一个 handler 带指令过滤器
           （`CommandFilter`），就说明文本确实命中了某个命令 —— 内置命令
           （help/reset/...）、第三方插件命令、别名和命令组都能覆盖。

        注意不能把"以 / 开头"当成唯一判据：私聊默认无需唤醒词，直接发 `help`
        也会命中内置 help 命令（此时原文里根本没有 "/"）。
        """
        original = ""
        try:
            original = str(getattr(event.message_obj, "message_str", "") or "").strip()
        except Exception:  # noqa: BLE001 个别适配器/影子事件没有 message_obj
            original = ""
        if original.startswith("/"):
            return True
        woken = getattr(event, "is_at_or_wake_command", None)
        if woken is False:
            # 明确未被唤醒（群聊里没 @ 机器人、也没有唤醒词的普通消息）：标准指令
            # 过滤器（CommandFilter 要求 is_at_or_wake_command）不会命中，此时即使
            # 正文碰巧以命令词开头也只是普通聊天，必须照常转发。
            # 注意只有**明确的 False** 才提前放行：字段不存在（老版本/影子事件）时
            # 不能断定"没唤醒"，继续往下用命令名兜底。
            return False
        try:
            activated = event.get_extra("activated_handlers") or []
        except Exception:  # noqa: BLE001 老版本事件/测试影子事件没有 extras
            activated = []
        for handler in activated:
            for handler_filter in getattr(handler, "event_filters", None) or ():
                # CommandFilter 的可移植特征：带 command_name，或能给出完整命令名。
                if getattr(handler_filter, "command_name", None) or callable(
                        getattr(handler_filter, "get_complete_command_names", None)):
                    return True
        # 兜底：上述 extras 不可用时（老版本 AstrBot / 影子事件），退而枚举插件
        # 元数据里登记的命令名；拿不到任何命令名就返回 False（宁可放行聊天，
        # 也不武断拦截 —— 真正的命令文本还有上面的 "/" 原文与 _looks_like_cmd 兜着）。
        names = self._registered_command_names()
        if names:
            parts = (text or "").strip().split()
            if parts and parts[0] in names:
                return True
        return False

    def _registered_command_names(self) -> set[str]:
        """从 AstrBot 插件元数据里尽力收集已注册命令的**首词**（失败就返回空集）。

        StarMetadata 的命令名在不同 AstrBot 版本里字段不一样（4.27.x 只有
        star_handler_full_names，新版本可能提供 commands），所以这里按鸭子类型
        读取 `commands` / `command_names`，条目可能是字符串、dict 或对象。
        """
        names: set[str] = set()
        context = getattr(self, "context", None)
        getter = getattr(context, "get_all_stars", None)
        if not callable(getter):
            return names
        try:
            stars = getter() or []
        except Exception:  # noqa: BLE001 宿主未就绪时不要影响消息处理
            return names
        for star in stars:
            raw = getattr(star, "commands", None)
            if raw is None:
                raw = getattr(star, "command_names", None)
            for item in raw or ():
                if isinstance(item, str):
                    name = item
                elif isinstance(item, dict):
                    name = (item.get("name") or item.get("command_name")
                            or item.get("command") or "")
                else:
                    name = (getattr(item, "name", None)
                            or getattr(item, "command_name", None)
                            or getattr(item, "command", None) or "")
                name = str(name).strip().lstrip("/")
                if name:
                    names.add(name.split()[0])
        return names

    @staticmethod
    def _looks_like_cmd(text: str) -> bool:
        """判断 QQ 文本是否形如对小天才机器人的命令调用（含去斜杠 / @提及 形式），
        用于防止命令文本在命令模式关闭时被当作普通消息转发。

        **智能手表那一侧真的有命令**（`/小天才 历史消息`、`查看图片`、`搜索`、
        `在线人数`、`提醒`、`关于`，实现在 `bridge/commands.py`）：这些文本一旦被
        转发进手表聊天，桥接轮询时还会把它当命令再执行一遍。所以本方法必须继续
        拦住这 6 个子命令（以及插件自身的 `小天才` / `小天才登录`），不能因为
        命令模式关闭就放行 —— 这是与 `_is_astrbot_command`（AstrBot 命令）并列的
        另一类命令文本，两者职责不同，不能互相替代。"""
        t = text.strip()
        while t.startswith("/"):
            t = t[1:].lstrip()
        if t.startswith("@") and " " in t:  # 去掉开头的 @机器人
            t = t.split(" ", 1)[1].strip()
        parts = t.split()
        if not parts or parts[0] != "小天才":
            return False
        subs = {"发送", "登录", "自动登录", "初始化", "命令模式", "历史消息",
                "查看图片", "看图", "搜索", "在线人数", "提醒", "帮助", "关于", "版本",
                "小天才登录", "help", "about", "version", "发送登录"}
        if len(parts) == 1:
            return True  # 单独"小天才"= 帮助
        if parts[1] in subs:
            return True
        return False

    def _record_activity(self, event: AstrMessageEvent) -> None:
        """记录一条 QQ 消息活动：(时间, 私聊/群聊, 会话ID, 用户ID, 昵称)。"""
        try:
            uid = str(event.get_sender_id() or "")
            if not uid:
                return
            gid = str(event.get_group_id() or "")
            kind = "group" if gid else "private"
            sid = gid if gid else uid
            name = (event.get_sender_name() or "").strip() or uid
            self._activity.append((time.time(), kind, sid, uid, name))
        except Exception:  # noqa: BLE001 记录失败不影响主流程
            pass

    # ------------------------------------------------------------------ 各子命令实现
    async def _send_flow(self, event: AstrMessageEvent, content: str,
                         images: list[dict] | None = None) -> None:
        """/小天才 发送 <文本>（可附带图片）：发送并等待桥接结果，引用+@ 回复。"""
        sender_name = event.get_sender_name() or str(event.get_sender_id())
        now = datetime.now().strftime("%m-%d %H:%M")
        message = f"[{now}] [{sender_name}] {content}" if content else ""
        extra = {"images": images} if images else None
        result = await self._post_and_wait(event, message=message, timeout=90, extra=extra)
        if result:
            event.set_result(event.plain_result(result))
        else:
            self._fail_no_result(event)

    async def _login_flow(self, event: AstrMessageEvent) -> None:
        """/小天才 登录：先发"正在登录"，结果回来再引用+@ 回复。"""
        try:
            await event.send(MessageChain().message("正在登录小天才（手机号+密码）..."))
        except Exception:  # noqa: BLE001 部分平台不支持中途发送
            pass
        result = await self._post_and_wait(event, action="login", timeout=120)
        if result:
            event.set_result(event.plain_result(result))
        else:
            self._fail_no_result(event)

    async def _toggle_flow(self, event: AstrMessageEvent, action: str) -> None:
        """/小天才 自动登录 / 初始化：POST 给桥接，等待结果回复。"""
        result = await self._post_and_wait(event, action=action, timeout=120)
        if result:
            event.set_result(event.plain_result(result))
        else:
            self._fail_no_result(event)

    async def _history_flow(self, event: AstrMessageEvent, args: str) -> None:
        """/小天才 历史消息 [条数] [来源]：让桥接读取本地消息库并回传。

        来源可选：手表 / QQ群 [群号] / QQ私聊 [QQ号]，留空=全部（每条都带来源标注）。
        短内容（<=1300 字符）用引用+@ 回复；超长内容直接以纯文本发送到原会话——
        AstrBot 会把超过 forward_threshold(默认1500) 的纯文本回复包成"合并转发
        Node"（uin=机器人自己），NapCat 会报错或把内容"发给机器人自己"。"""
        count = 20
        source = ""
        parts = (args or "").split()
        if parts:
            if parts[0].isdigit():
                count = int(parts[0])
                parts = parts[1:]
            if parts:
                source = " ".join(parts).strip()
        if not 1 <= count <= 100:
            event.set_result(event.plain_result("条数需在 1-100 之间"))
            return
        result = await self._post_and_wait(
            event, action="history",
            extra={"history_count": count, "history_source": source}, timeout=150)
        if not result:
            # 桥接超时/未回传时不能直接 return：ProcessStage 会认为事件没被处理，
            # 把命令原文再交给 LLM（用户额外收到一条 AI 回复），这里必须给出反馈。
            self._fail_no_result(event)
            return
        if len(result) > 1200:
            # 超长**必须分片发**：AstrBot 会把"一条超长纯文本"包成合并转发 Node
            # （uin=机器人自己），NapCat 要么报错、要么**把内容发给机器人自己**
            # （用户实测："用这个命令机器人会给自己也发一个历史消息记录"）。
            # 分片后每片都在阈值内，就是普通群消息，收得到也不会发给自己。
            await self._send_plain_chunks(event, result)
        else:
            event.set_result(event.plain_result(result))

    async def _view_image_flow(self, event: AstrMessageEvent, args: str) -> None:
        """/小天才 查看图片 <编码>：让桥接把历史里归档的那张图重新发到 QQ。

        图片由桥接侧直接通过转发器发到配置的 QQ 目标（不经过插件回传），
        这里只负责把"成功/失败"告诉用户，避免用户不知道图到底发没发。
        """
        code = (args or "").strip().lstrip("#").strip()
        if not code:
            event.set_result(event.plain_result(
                "用法：/小天才 查看图片 <编码>\n"
                "编码在 /小天才 历史消息 的图片行尾（#xxxxxxxx），可直接复制。"))
            return
        result = await self._post_and_wait(
            event, action="history_media", extra={"media_code": code}, timeout=90)
        if result:
            event.set_result(event.plain_result(result))
        else:
            # 没有文本回传时**不能**说"已请求成功"：图片可能已经由桥接直接发到
            # QQ，也可能因为 target.xtc_contact 为空/未确认送达而根本没发。
            # 统一走带 event 的失败回复，让用户知道去查桥接日志。
            self._fail_no_result(
                event, f"历史图片 #{code} 是否已发出请以 QQ 实际收到的为准。")

    async def _send_plain_chunks(self, event: AstrMessageEvent, text: str,
                                 chunk: int = 1100) -> None:
        """把长文本按行切成若干片（每片 <= chunk 字符）逐条发到原会话。"""
        lines = text.splitlines() or [text]
        buf: list[str] = []
        size = 0
        parts: list[str] = []

        def flush() -> None:
            nonlocal buf, size
            if buf:
                parts.append("\n".join(buf))
                buf, size = [], 0

        for ln in lines:
            if len(ln) > chunk:                  # 单行就超长（极少见）：硬切
                flush()
                for i in range(0, len(ln), chunk):
                    parts.append(ln[i:i + chunk])
                continue
            if size + len(ln) + 1 > chunk:
                flush()
            buf.append(ln)
            size += len(ln) + 1
        flush()
        total = len(parts)
        for i, part in enumerate(parts, 1):
            head = f"（{i}/{total}）\n" if total > 1 else ""
            await self._send_plain_to_session(event, head + part)

    def _fail_no_result(self, event: AstrMessageEvent, extra: str = "") -> None:
        """桥接没回 /api/result 时给用户明确失败反馈（并标记事件已处理）。

        为什么必须走 `event.set_result` 而不是只打日志/直接 return：
        AstrBot 的 ProcessStage 只有在
        `not event._has_send_oper and event.is_at_or_wake_command and not event.call_llm`
        同时成立时才会把消息交给 LLM。`set_result` 会让 respond 阶段通过
        `event.send()` 真正发出回复并置 `_has_send_oper`，于是既给了用户反馈，
        又不会让命令原文再被 AI 答一遍。`extra` 用于补充命令相关的说明。
        """
        text = _NO_RESULT_TEXT + (f"\n{extra}" if extra else "")
        event.set_result(event.plain_result(text))
        self._mark_event_handled(event)

    @staticmethod
    def _mark_event_handled(event: AstrMessageEvent) -> None:
        """把事件标记成"已有发送动作"，阻止 AstrBot 再把命令文本交给 LLM。

        依据 AstrBot 4.27.4 源码（astrbot/core/pipeline/process_stage/stage.py）：
        LLM 分支的闸门是 `not event._has_send_oper`，而 `event.set_result()` 本身
        **不**置这个标志 —— handler 返回后 StarRequestSubStage 还会
        `event.clear_result()`，带外 `context.send_message()` 更不会。正常回复
        由 respond 阶段的 `event.send()` 置位；这里只用于"带外发送"或"已排好
        回包"的兜底，置位后不影响 respond 阶段继续发送 result。
        """
        if getattr(event, "_has_send_oper", False):
            return
        try:
            event._has_send_oper = True
        except Exception:  # noqa: BLE001 只读/影子事件置不了就放弃（不影响发送）
            pass

    async def _send_plain_to_session(self, event: AstrMessageEvent, text: str) -> None:
        """向事件所在会话发送纯文本（绕过 result_decorate 的合并转发转换）。

        **优先用 `event.send()`**：平台适配器会真正发出消息，AstrBot 基类同时把
        `event._has_send_oper` 置位；旧实现只用 `context.send_message()`，那是
        带外发送 —— 既不改事件标志、也不设置 result，ProcessStage 的 LLM 闸门
        依然成立，于是超长历史命令的原文又被交给 LLM（用户额外收到 AI 回复）。
        `event.send()` 不可用（影子事件）或抛错时才退回按会话直发，并显式补上
        "已处理"标志。
        """
        chain = MessageChain().message(text)
        send = getattr(event, "send", None)
        if callable(send):
            try:
                await send(chain)
            except Exception as e:  # noqa: BLE001 平台发送失败时退回带外发送
                self._lg().warning(
                    f"[xtc_qq_bridge] 会话内发送失败（改走带外发送）: {e}")
            else:
                # 正常平台 send 会自己置位；个别适配器可能没调用 super()，
                # 这里补一次，保证长历史分片后一定不会再触发 LLM。
                self._mark_event_handled(event)
                return
        platform = event.session.platform_id
        if event.get_group_id():
            session = f"{platform}:GroupMessage:{event.get_group_id()}"
        else:
            session = f"{platform}:FriendMessage:{event.get_sender_id()}"
        try:
            ok = await self.context.send_message(session, chain)
            if not ok:
                self._lg().error("[xtc_qq_bridge] 历史消息纯文本发送失败（会话/平台不可用）")
        except Exception as e:  # noqa: BLE001
            self._lg().exception(f"[xtc_qq_bridge] 历史消息纯文本发送异常: {e}")
        finally:
            # 带外发送不经过 event，必须显式置标志，否则等于什么都没发。
            self._mark_event_handled(event)

    def _toggle_command_mode(self, event: AstrMessageEvent) -> None:
        """/小天才 命令模式：本地切换（写回插件配置）。"""
        new_val = not bool(self.config.get("command_mode", True))
        self.config["command_mode"] = new_val
        try:
            self.config.save_config()
        except Exception:  # noqa: BLE001 持久化失败不影响运行
            pass
        state = "开启（仅命令转发）" if new_val else "关闭（所有新消息都转发）"
        self._lg().info(f"[xtc_qq_bridge] 命令模式已切换为 {state}")
        event.set_result(event.plain_result(f"命令模式已{state}"))

    async def _post_and_wait(self, event: AstrMessageEvent, message: str = "",
                             action: str = "", timeout: float = 90,
                             extra: dict | None = None) -> str | None:
        """POST 到桥接并挂起等待 /api/result 回传（引用+@ 回复用）。
        extra: 额外字段（如 history_count）合并进 payload。

        桥接的**立即响应**也会被检查：`OK` = 已受理（继续等结果），
        其它（IGNORED / unauthorized / 连不上）= 明确没受理，直接告诉用户，
        否则用户只会干等超时、还看不出是白名单还是桥接没起来。
        """
        if self._stopping:
            return "插件已停止，请等待插件重新加载后再试"
        req_id = self._new_request_id()
        payload = self._base_payload(event, message=message, action=action)
        payload["request_id"] = req_id
        if extra:
            payload.update(extra)
        fut = asyncio.get_running_loop().create_future()
        self._pending_replies[req_id] = fut
        # 先登记结果再发 POST；桥接可能在 POST 回包之前就把结果送回来。
        post = asyncio.create_task(self._forward_to_python(payload))
        self._pending_posts[req_id] = post
        try:
            resp = await post
            if resp.startswith("ERROR:"):
                return (f"桥接未连接：{resp[6:].strip()[:100]}"
                        "（确认 python main.py 正在运行，且插件 python_callback_url 端口一致）")
            if resp != "OK":
                return (f"桥接未受理（{resp[:40]}）：多为 config.yaml -> webhook 的"
                        "allow_from / allow_groups 不含当前会话，或 token 不一致；"
                        "详见桥接控制台日志")
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            return None
        finally:
            self._pending_replies.pop(req_id, None)
            self._pending_posts.pop(req_id, None)
            if not fut.done():
                fut.cancel()
            if not post.done():
                post.cancel()

    @staticmethod
    def _new_request_id() -> str:
        import uuid
        return uuid.uuid4().hex[:12]

    def _resolve_request(self, request_id: str, result: str) -> None:
        """HTTP 线程调用：把桥接结果交给挂起的命令处理器。"""
        def finish():
            # 查询和完成都在 Future 所属循环执行，重复/超时回传也重新检查状态。
            fut = self._pending_replies.get(request_id)
            if fut is not None and not fut.done():
                fut.set_result(result)

        loop = self._loop
        if loop is not None and loop.is_running():
            try:
                loop.call_soon_threadsafe(finish)
            except RuntimeError:
                pass  # 宿主可能在状态检查后关闭循环；迟到的回传不再处理。

    def _base_payload(self, event: AstrMessageEvent, message: str = "",
                      action: str = "") -> dict:
        payload = {
            "source": "astrbot",
            "user_id": str(event.get_sender_id()),
            "group_id": str(event.get_group_id() or ""),
        }
        if message:
            payload["message"] = message
        if action:
            payload["action"] = action
        return payload

    def _is_sender_allowed(self, event: AstrMessageEvent) -> bool:
        """群消息按群白名单（allow_groups）判断，私聊按用户白名单（allow_senders）判断；
        对应列表为空 = 不限制（最终闸门在桥侧 webhook 白名单）。"""
        gid = str(event.get_group_id() or "")
        uid = str(event.get_sender_id())
        if gid:
            allow_groups = self.config.get("allow_groups") or []
            if allow_groups and gid not in {str(g) for g in allow_groups}:
                return False
        else:
            allow_users = self.config.get("allow_senders") or []
            if allow_users and uid not in {str(u) for u in allow_users}:
                return False
        return True

    async def _forward_to_python(self, payload: dict) -> str:
        """转发到 Python 桥接，返回它的**响应体**（'OK'/'IGNORED'/... 失败时 'ERROR: ...'）。

        返回值给 _post_and_wait 用来判断"桥接到底受理了没有"：以前只看发送是否抛异常，
        桥接回 IGNORED（比如动作类请求被吞掉、白名单不含当前会话）时用户要干等超时。
        """
        url = self.config.get(
            "python_callback_url", "http://127.0.0.1:5000/qq_callback"
        )
        token = self.config.get("python_callback_token", "")
        try:
            return await asyncio.to_thread(self._http_post, url, payload, token)
        except Exception as e:  # noqa: BLE001
            self._lg().warning(f"[xtc_qq_bridge] 转发到 Python 桥失败: {e}")
            return f"ERROR: {e}"

    @staticmethod
    def _http_post(url: str, payload: dict, token: str) -> str:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        token = str(token or "")
        if token:
            try:
                token.encode("latin-1")
            except UnicodeEncodeError:
                # HTTP 头只能 latin-1：中文/emoji token 塞进头会抛
                # UnicodeEncodeError，被上层吞成"桥接未连接"。桥接的
                # qq_webhook 同时接受 access_token 查询参数（请求头优先），
                # 这里改走 query，两端约定一致。
                sep = "&" if "?" in url else "?"
                url = url + sep + "access_token=" + urllib.parse.quote(token, safe="")
            else:
                headers["X-Bridge-Token"] = token
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.read().decode("utf-8", "replace").strip()

    # ------------------------------------------------------------------ Python -> QQ
    def _normalize_http_host(self, value) -> str:
        """归一化插件 HTTP 监听地址（与桥接侧 webhook.host 同一规则）。

        `http_host:` 留空/null 时旧实现把空串直接交给 `ThreadingHTTPServer`，
        结果绑定到 0.0.0.0（所有网卡）；null 则抛
        `TypeError: str, bytes or bytearray expected, not NoneType`。
        空值一律回落 127.0.0.1 并告警，绝不静默监听 0.0.0.0；
        非字符串（类型写错）直接报清晰错误。
        """
        if value is None or (isinstance(value, str) and not value.strip()):
            self._lg().warning(
                "[xtc_qq_bridge] http_host 为空（或未填写），已回落到 127.0.0.1；"
                "不会监听 0.0.0.0（如需局域网访问请显式填写 0.0.0.0 或本机 IP）")
            return "127.0.0.1"
        if not isinstance(value, str):
            raise ValueError(
                "插件配置 http_host 必须是字符串（例如 \"127.0.0.1\"），"
                f"当前是 {type(value).__name__}（{value!r}）。")
        return value.strip()

    def _normalize_http_port(self, value) -> int:
        """归一化插件 HTTP 端口；空/非整数/越界给出明确报错。

        旧实现 `int(self.config.get("http_port", 11452))` 在 `http_port:`
        （null）或 `"abc"` 时抛 TypeError/ValueError，插件加载直接失败，
        日志里只有裸栈。这里换成能照着改的中文提示（0 允许，表示系统分配）。
        """
        if value is None or (isinstance(value, str) and not value.strip()):
            raise ValueError(
                "插件配置 http_port 为空，请填写 0-65535 的端口号（默认 11452），"
                "或删除该配置项使用默认值。")
        if isinstance(value, bool):
            raise ValueError(
                f"插件配置 http_port 必须是整数端口号，当前是布尔值（{value!r}）。")
        if isinstance(value, int):
            port = value
        elif isinstance(value, str) and value.strip().isdigit():
            port = int(value.strip())
        else:
            raise ValueError(
                "插件配置 http_port 必须是整数端口号（如 11452），"
                f"当前是 {type(value).__name__}（{value!r}）。")
        if not 0 <= port <= 65535:
            raise ValueError(
                f"插件配置 http_port={value!r} 超出端口范围（0-65535）。")
        return port

    def _start_http(self) -> None:
        host = self._normalize_http_host(self.config.get("http_host", "127.0.0.1"))
        port = self._normalize_http_port(self.config.get("http_port", 11452))
        handler = type("XtcBridgeHandler", (_HttpHandler,), {"plugin": self})
        self._httpd = ThreadingHTTPServer((host, port), handler)
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()

    def _on_forward_request(self, target_type: str, target_id: str, text: str,
                            image_b64: str = ""):
        """HTTP 线程调用：切到主事件循环发送，返回 Future 供等待实际结果。
        未初始化（无事件循环）时入队并返回 None。

        image_b64：可选，小天才 -> QQ 的**表情包**截图（base64 PNG）。
        """
        with self._http_lock:
            if not self._stopping and (self._loop is None or not self._loop.is_running()):
                self._pending.append((target_type, target_id, text, image_b64))
                return None
        return self._submit_http_task(self._do_send(target_type, target_id, text, image_b64))

    def _submit_http_task(self, coroutine) -> Future:
        """统一追踪 HTTP 发起的任务，插件停止时取消；拒绝时关闭未调度协程。"""
        with self._http_lock:
            loop = self._loop
            if self._stopping or loop is None or not loop.is_running():
                coroutine.close()
                rejected = Future()
                rejected.set_exception(RuntimeError("插件尚未初始化或已停止"))
                return rejected
            try:
                future = asyncio.run_coroutine_threadsafe(coroutine, loop)
            except RuntimeError as exc:
                coroutine.close()
                rejected = Future()
                rejected.set_exception(exc)
                return rejected
            self._http_futures.add(future)
        # 已完成的 Future 会同步调用 callback，故须在释放锁后注册。
        future.add_done_callback(self._forget_http_task)
        return future

    def _forget_http_task(self, future: Future) -> None:
        with self._http_lock:
            self._http_futures.discard(future)

    def _flush_pending(self) -> None:
        with self._http_lock:
            if self._loop is None or self._stopping:
                return
            pending, self._pending = self._pending, []
        for item in pending:
            future = self._submit_http_task(self._do_send(*item))
            # 这里没人 await 结果：显式取一次异常，避免 GC 时刷
            # "Future exception was never retrieved" 警告。
            future.add_done_callback(_consume_future_exception)

    async def _do_send(self, target_type: str, target_id: str, text: str,
                       image_b64: str = ""):
        """把消息发到 QQ。返回 (是否成功, 失败原因)。

        带出原因很重要：桥接侧只看到 ok=false 时无法区分"QQ/NapCat 没连上"
        和"目标不存在"，日志会误导排查方向。
        image_b64 非空时带上图片（表情包转发）。
        """
        platform = self.config.get("platform_id") or ""
        if not platform and self._platform_ids:
            platform = self._platform_ids[0]      # 最近活跃的平台（不再是 set 的随机项）
        if not platform:
            err = ("无法确定平台 ID：请先让 QQ 给机器人发一条消息，"
                   "或在插件配置里填写 platform_id（可让机器人执行 /sid 查看）")
            self._lg().error(f"[xtc_qq_bridge] {err}")
            return False, err
        msg_type = "GroupMessage" if target_type == "group" else "FriendMessage"
        session = f"{platform}:{msg_type}:{target_id}"
        chain = MessageChain()
        if text:
            chain.message(text)
        if image_b64:
            try:
                chain.base64_image(image_b64)
            except Exception as e:  # noqa: BLE001 图片坏了就只发文字，别整条丢掉
                self._lg().warning(f"[xtc_qq_bridge] 表情包图片解析失败，只发文字: {e}")
        try:
            ok = await self.context.send_message(session, chain)
            if not ok:
                err = f"未找到平台 {platform}（AstrBot 的 QQ 适配器可能不在线）"
                self._lg().error(f"[xtc_qq_bridge] 发送失败：{err}")
                return False, err
            return True, ""
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {e}"[:300]
            self._lg().exception(f"[xtc_qq_bridge] 发送异常: {e}")
            return False, err

    # ------------------------------------------------------------------ QQ 数据服务（xtc 侧命令用）
    # 说明：通过 aiocqhttp 适配器实例的 .bot（CQHttp）调 OneBot v11 API。
    # 插件在事件里记录活动日志；桥接在小天才聊天里执行 搜索/在线人数/提醒 时
    # 通过本地 HTTP 端点访问这些数据。所有调用在主事件循环执行并限时。

    def _pick_platform_id(self) -> str:
        pid = (self.config.get("platform_id") or "").strip()
        if not pid and self._platform_ids:
            pid = self._platform_ids[0]           # 最近活跃的平台（不再是 set 的随机项）
        return pid

    def _get_bot(self):
        """取 aiocqhttp 适配器实例上的 CQHttp bot（None = 未就绪）。"""
        pid = self._pick_platform_id()
        if not pid:
            return None
        try:
            inst = self.context.get_platform_inst(pid)
        except Exception:  # noqa: BLE001
            return None
        if inst is None:
            return None
        return getattr(inst, "bot", None)

    def _run_qq_query(self, coro_factory, timeout: float = 30.0) -> dict:
        """HTTP 线程调用：把异步查询投递到主事件循环并等待结果。"""
        fut = self._submit_http_task(coro_factory())
        try:
            result = fut.result(timeout=timeout)
            return result if isinstance(result, dict) else {"ok": False, "error": "返回类型错误"}
        except (TimeoutError, asyncio.TimeoutError):
            # fut 是 concurrent.futures.Future：它的超时异常在 3.10 上就是内置
            # TimeoutError（与 asyncio.TimeoutError 是同一个类只在 3.11+ 成立），
            # 所以两个都接住，避免 3.10 上被当成"查询异常"。
            fut.cancel()
            return {"ok": False, "error": "QQ 查询超时"}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"QQ 查询异常: {e}"}

    def qq_search_request(self, keyword: str, allow_from: list, allow_groups: list,
                          limit: int) -> dict:
        return self._run_qq_query(
            lambda: self._qq_search_async(keyword, allow_from, allow_groups, limit))

    def qq_online_request(self, minutes: int, allow_from: list, allow_groups: list) -> dict:
        return self._run_qq_query(
            lambda: self._qq_online_async(minutes, allow_from, allow_groups))

    def qq_remind_request(self, group_id: str, qq_id: str, text: str) -> dict:
        return self._run_qq_query(
            lambda: self._qq_remind_async(group_id, qq_id, text), timeout=20.0)

    def _last_ts(self, kind: str, session_id: str, user_id: str) -> float | None:
        """活动日志里某用户在某会话的最后发言时间（秒）。"""
        for ts, k, sid, uid, _name in reversed(self._activity):
            if k == kind and sid == session_id and uid == user_id:
                return ts
        return None

    async def _qq_search_async(self, keyword: str, allow_from: list, allow_groups: list,
                               limit: int) -> dict:
        bot = self._get_bot()
        if bot is None:
            return {"ok": False, "error": "未获取到 QQ 平台（请先让 QQ 给机器人发一条消息）"}
        kw = (keyword or "").strip().lower()
        if not kw:
            return {"ok": False, "error": "缺少昵称关键词"}
        people: list[dict] = []

        async def call(action: str, **params) -> list | dict:
            try:
                return await asyncio.wait_for(
                    bot.call_action(action, **params), timeout=15)
            except Exception:  # noqa: BLE001
                return []

        # 私聊范围 = 白名单好友
        if allow_from:
            friends = await call("get_friend_list")
            for f in friends or []:
                uid = str((f or {}).get("user_id") or "")
                if not uid or uid not in set(allow_from):
                    continue
                name = ((f or {}).get("remark") or (f or {}).get("nickname") or "").strip()
                if not name or kw not in name.lower():
                    continue
                ts = self._last_ts("private", uid, uid)
                people.append({"scope": "private", "session_id": uid, "session_name": "",
                               "qq": uid, "name": name, "last_ts": ts})
                if len(people) >= limit:
                    break
        # 群聊范围 = 白名单群的成员
        for gid in allow_groups:
            if len(people) >= limit:
                break
            gname = ""
            info = await call("get_group_info", group_id=int(gid))
            if isinstance(info, dict):
                gname = (info.get("group_name") or "").strip()
            members = await call("get_group_member_list", group_id=int(gid))
            for m in members or []:
                if len(people) >= limit:
                    break
                uid = str((m or {}).get("user_id") or "")
                if not uid:
                    continue
                name = ((m or {}).get("card") or (m or {}).get("nickname") or "").strip()
                if not name or kw not in name.lower():
                    continue
                ts = self._last_ts("group", str(gid), uid)
                people.append({"scope": "group", "session_id": str(gid),
                               "session_name": gname, "qq": uid, "name": name, "last_ts": ts})
        return {"ok": True, "people": people, "limit": limit}

    async def _qq_online_async(self, minutes: int, allow_from: list,
                               allow_groups: list) -> dict:
        bot = self._get_bot()
        window = time.time() - max(1, min(int(minutes), 60)) * 60
        allow_from_set = set(allow_from)
        allow_groups_set = set(allow_groups)
        active_uids: set[str] = set()
        private_uids: set[str] = set()
        group_uids: dict[str, set[str]] = {g: set() for g in allow_groups_set}
        for ts, kind, sid, uid, _name in self._activity:
            if ts < window:
                continue
            if kind == "private":
                if uid in allow_from_set:
                    active_uids.add(uid)
                    private_uids.add(uid)
            elif kind == "group" and sid in allow_groups_set:
                active_uids.add(uid)
                group_uids.setdefault(sid, set()).add(uid)
        sessions: list[dict] = []
        if private_uids:
            sessions.append({"kind": "private", "session_id": "", "session_name": "",
                             "count": len(private_uids)})
        for gid in allow_groups:
            uids = group_uids.get(gid) or set()
            if not uids:
                continue
            gname = str(gid)
            if bot is not None:
                try:
                    info = await asyncio.wait_for(
                        bot.call_action("get_group_info", group_id=int(gid)), timeout=8)
                    if isinstance(info, dict) and info.get("group_name"):
                        gname = str(info["group_name"])
                except Exception:  # noqa: BLE001 拿不到群名就用群号
                    pass
            sessions.append({"kind": "group", "session_id": str(gid),
                             "session_name": gname, "count": len(uids)})
        return {"ok": True, "total": len(active_uids), "sessions": sessions}

    async def _qq_remind_async(self, group_id: str, qq_id: str, text: str) -> dict:
        """在群内 @ 提醒（不校验成员身份，交由 NapCat 返回错误）。"""
        if not (str(group_id).isdigit() and str(qq_id).isdigit()):
            return {"ok": False, "error": "群号与QQID必须为数字"}
        platform = self._pick_platform_id()
        if not platform:
            return {"ok": False, "error": "未获取到 QQ 平台（请先让 QQ 给机器人发一条消息）"}
        session = f"{platform}:GroupMessage:{group_id}"
        try:
            chain = MessageChain().at("", qq_id)
            if (text or "").strip():
                chain.message(text)
            ok = await self.context.send_message(session, chain)
            if ok:
                return {"ok": True}
            return {"ok": False, "error": "发送失败（群号错误或机器人不在该群？）"}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"发送异常: {e}"}

    # ------------------------------------------------------------------ AI 对话（/api/ai_chat）
    def _ai_config_text(self, key: str) -> str:
        """读字符串型插件配置：兼容非 dict 配置对象，并统一去掉首尾空白。"""
        try:
            raw = self.config.get(key, "") or ""
        except AttributeError:  # 自定义配置对象（非 dict）时按未配置处理
            return ""
        return _ai_text(raw).strip()

    async def _ai_persona_by_name(self, pm, wanted: str):
        """按名称查 v3 人格；查不到/宿主实现不同都返回 None（不抛给调用方）。"""
        getter = getattr(pm, "get_persona_v3_by_id", None)
        if not callable(getter):
            return None
        try:
            persona = await _ai_maybe_await(getter(wanted))
        except Exception:  # noqa: BLE001 查不到时 AstrBot 可能抛错，按未命中处理
            return None
        # 空 dict/空对象视为未命中：否则会"成功"使用一个没有提示词、没有名字的人格。
        return persona if persona else None

    async def _ai_persona_by_db_id(self, pm, wanted: str):
        """按数据库 ID 查人格，再转成 v3 形态；不存在返回 None。"""
        getter = getattr(pm, "get_persona", None)
        if not callable(getter):
            return None
        try:
            obj = await _ai_maybe_await(getter(wanted))
        except Exception:  # noqa: BLE001 4.29 的实现不存在时抛 ValueError
            return None
        if obj is None:
            return None
        persona_id = _ai_text(getattr(obj, "persona_id", "")).strip()
        if persona_id:
            # 数据库对象转 v3 最可靠的方式仍是回查 v3 列表（拿得到就用它）。
            v3 = await self._ai_persona_by_name(pm, persona_id)
            if isinstance(v3, dict) and v3:
                return v3
        # 回查失败时按 Persona 字段手工拼一个 v3 形态：至少保证 prompt 可用。
        raw_begin = getattr(obj, "begin_dialogs", None)
        begin = list(raw_begin) if isinstance(raw_begin, (list, tuple)) else []
        return {
            "name": persona_id or wanted,
            "prompt": _ai_text(getattr(obj, "system_prompt", "")),
            "begin_dialogs": begin,
            "_begin_dialogs_processed": [],
        }

    async def _resolve_ai_persona(self, wanted: str):
        """解析本轮要使用的人格，返回 `(persona_v3 | None, 错误文本)`。

        兼容策略：
        1. 宿主没有 `persona_manager`（老 AstrBot / 测试假宿主）→ 当无人格，不报错；
        2. `wanted` 为空 → 取 AstrBot 当前默认人格，取不到也当无人格；
        3. `wanted` 非空 → 先按名称、再按数据库 ID 查；都查不到时**报错而不是
           静默回退默认人格** —— 用户在配置/请求里写错名字必须能立刻发现。
        """
        pm = getattr(self.context, "persona_manager", None)
        if pm is None:
            return None, ""
        wanted = (wanted or "").strip()
        if not wanted:
            getter = getattr(pm, "get_default_persona_v3", None)
            if not callable(getter):
                return None, ""
            try:
                return await _ai_maybe_await(getter(None)), ""
            except Exception:  # noqa: BLE001 默认人格取不到时按无人格
                return None, ""
        persona = await self._ai_persona_by_name(pm, wanted)
        if persona is None:
            persona = await self._ai_persona_by_db_id(pm, wanted)
        if persona is None:
            names = _ai_persona_names(pm)[:_AI_PERSONA_LIST_LIMIT]
            hint = f"；可用：{'、'.join(names)}" if names else ""
            return None, f"{_AI_PERSONA_NOT_FOUND_PREFIX}「{wanted}」{hint}"
        return persona, ""

    def ai_chat_request(self, message: str, session_id: str = _AI_DEFAULT_SESSION,
                        contexts: list | None = None, timeout=60,
                        persona: str = "", channel_context: str = "") -> dict:
        """HTTP 线程调用：用 AstrBot 当前对话模型生成回复，并同步等结果。

        为什么不在 HTTP 线程里直接跑：provider 是异步的且活在 AstrBot 主事件
        循环里。这里复用 `_submit_http_task` 投递，插件 terminate() 才能把仍在
        等待的对话 future 一并取消 —— 否则重载后会留下访问已关闭循环的野协程。

        `persona` 为空时回落到插件配置 `ai_persona`，再为空则用 AstrBot 默认人格；
        `channel_context` 由桥接生成（当前渠道说明），会拼进系统提示。
        """
        started = time.monotonic()
        question = message if isinstance(message, str) else str(message)
        session_id = str(session_id or _AI_DEFAULT_SESSION)
        if not isinstance(contexts, list):
            contexts = []
        timeout = _clamp_ai_timeout(timeout)
        persona = _ai_text(persona).strip()
        channel_context = _ai_text(channel_context).strip()
        too_long = _ai_message_length_error(question)
        if too_long:
            self._lg().warning("[xtc_qq_bridge] AI 对话失败：%s", too_long)
            return {"ok": False, "error": too_long}
        wanted = persona or self._ai_config_text("ai_persona")
        self._lg().info(
            "[xtc_qq_bridge] 收到 AI 对话请求（session=%s，persona=%s，问题：%s）",
            session_id, wanted or "默认", question.strip()[:80])

        future = self._submit_http_task(
            self._do_ai_chat(question, session_id, contexts,
                             persona=persona, channel_context=channel_context))
        try:
            # + 余量：给协程调度/取回结果留时间，避免卡在边界上的回复被判超时。
            result = future.result(timeout=timeout + _AI_TIMEOUT_MARGIN)
        except (TimeoutError, asyncio.TimeoutError):
            # 取消底层协程：否则模型仍在生成，白占用主循环和 provider 并发额度。
            future.cancel()
            error = f"AI 回复超时（{timeout:g} 秒）"
            self._lg().warning("[xtc_qq_bridge] AI 对话失败：%s", error)
            return {"ok": False, "error": error}
        except RuntimeError:
            # _submit_http_task 用 RuntimeError 表达"插件未初始化/已停止"。
            self._lg().warning("[xtc_qq_bridge] AI 对话失败：%s", _AI_NOT_READY_ERROR)
            return {"ok": False, "error": _AI_NOT_READY_ERROR}
        except FutureCancelledError:
            # terminate() 取消 _http_futures 时，HTTP 线程看到的是 CancelledError；
            # 对调用方而言和"未就绪"同类（插件重载后重试即可）。
            self._lg().warning("[xtc_qq_bridge] AI 对话失败：%s", _AI_NOT_READY_ERROR)
            return {"ok": False, "error": _AI_NOT_READY_ERROR}
        except Exception as e:  # noqa: BLE001
            error = f"AI 调用异常：{type(e).__name__}: {e}"[:300]
            self._lg().warning("[xtc_qq_bridge] AI 对话失败：%s", error[:240])
            return {"ok": False, "error": error}

        if not isinstance(result, dict):
            error = "AI 调用返回类型错误"
            self._lg().warning("[xtc_qq_bridge] AI 对话失败：%s", error)
            return {"ok": False, "error": error}
        if not result.get("ok"):
            reason = str(result.get("error") or "未知原因")
            # _do_ai_chat 已为异常/人格缺失记过 warning，这里不再重复刷屏。
            if not reason.startswith(("AI 调用异常：", _AI_PERSONA_NOT_FOUND_PREFIX)):
                self._lg().warning("[xtc_qq_bridge] AI 对话失败：%s", reason[:240])
        else:
            self._lg().info(
                "[xtc_qq_bridge] AI 对话成功（用时 %.2fs，回复 %d 字，persona=%s）",
                time.monotonic() - started,
                len(str(result.get("reply") or "")),
                result.get("persona") or "无")
        return result

    async def _do_ai_chat(self, message: str, session_id: str = _AI_DEFAULT_SESSION,
                          contexts: list | None = None,
                          persona: str = "", channel_context: str = "") -> dict:
        """在主事件循环里调 AstrBot 当前对话模型，返回契约结构。

        兼容策略（4.27.4 为基线，同时向前兼容）：
        1. 4.x 旧接口 `context.get_using_provider()` + `provider.text_chat(...)`；
        2. provider 不接受 `system_prompt` 时（TypeError）去掉该参数重试一次；
        3. provider 路径失败时退到 `context.llm_generate(...)`；不同版本对
           `chat_provider_id` 的要求不同，先不带、TypeError 再补 None 试一次；
        4. 人格解析走 PersonaManager，宿主没有该 API 时安静跳过（无人格）。

        系统提示组合顺序：人格 prompt → 插件 `ai_system_prompt` → `channel_context`。
        人格的 `_begin_dialogs_processed` 去掉内部键后前插到 contexts 最前面，
        与 AstrBot 原版应用人格的方式保持一致。
        """
        if not isinstance(contexts, list):
            contexts = []
        too_long = _ai_message_length_error(message)
        if too_long:
            return {"ok": False, "error": too_long}
        try:
            provider = None
            getter = getattr(self.context, "get_using_provider", None)
            if callable(getter):
                provider = getter()
                # 4.x 是同步返回；若未来版本改成 async，这里也能正确等待。
                if inspect.isawaitable(provider):
                    provider = await provider
            if provider is None:
                return {"ok": False,
                        "error": "AstrBot 未配置可用的对话模型，请先在 WebUI 配置 Provider"}
            wanted = _ai_text(persona).strip() or self._ai_config_text("ai_persona")
            persona_v3, persona_error = await self._resolve_ai_persona(wanted)
            if persona_error:
                self._lg().warning("[xtc_qq_bridge] AI 对话失败：%s", persona_error)
                return {"ok": False, "error": persona_error}
            persona_name = _ai_persona_name(persona_v3)
            # 按固定顺序拼系统提示；任何一段为空就跳过，全空则不传该参数。
            prompt_parts = []
            persona_prompt = _ai_persona_prompt(persona_v3)
            if persona_prompt:
                prompt_parts.append(persona_prompt)
            configured_prompt = self._ai_config_text("ai_system_prompt")
            if configured_prompt:
                prompt_parts.append(configured_prompt)
            channel_text = _ai_text(channel_context).strip()
            if channel_text:
                prompt_parts.append(channel_text)
            system_prompt = "\n\n".join(prompt_parts)
            begin_dialogs = _ai_begin_dialogs(persona_v3)
            if begin_dialogs:
                # 复制一份再前插，避免修改调用方传入的 list（HTTP 层可能复用）。
                contexts = begin_dialogs + list(contexts)
            try:
                kwargs = {"prompt": message, "session_id": session_id,
                          "contexts": contexts}
                chat = getattr(provider, "text_chat", None)
                if not callable(chat):
                    raise TypeError("provider 没有可调用的 text_chat")
                if system_prompt:
                    kwargs["system_prompt"] = system_prompt
                try:
                    resp = await chat(**kwargs)
                except TypeError:
                    # 不同版本签名差异：不接受 system_prompt 就去掉再试一次。
                    kwargs.pop("system_prompt", None)
                    resp = await chat(**kwargs)
            except Exception as provider_exc:  # noqa: BLE001
                generator = getattr(self.context, "llm_generate", None)
                if not callable(generator):
                    raise provider_exc
                try:
                    resp = await generator(prompt=message, contexts=contexts)
                except TypeError:
                    resp = await generator(
                        prompt=message, contexts=contexts, chat_provider_id=None)
            text = getattr(resp, "completion_text", "")
            if text is None:
                text = ""
            text = str(text).strip()
            if not text:
                # 部分版本返回纯字符串/自定义对象：str(resp) 有内容也算回复。
                text = "" if resp is None else str(resp).strip()
            if not text:
                return {"ok": False, "error": "模型没有返回内容"}
            result = {"ok": True, "reply": text}
            # 无人格时省略 persona 字段，保持旧响应结构不变（老桥接不受影响）。
            if persona_name:
                result["persona"] = persona_name
            return result
        except asyncio.CancelledError:
            # 插件停止/HTTP 超时会取消本协程：必须原样抛出，不能转成业务错误，
            # 否则 terminate() 的 gather 等不到真正的取消，超时语义也会被吞掉。
            raise
        except Exception as e:  # noqa: BLE001
            detail = f"{type(e).__name__}: {e}"[:300]
            self._lg().warning("[xtc_qq_bridge] AI 调用异常：%s", detail[:240])
            return {"ok": False, "error": f"AI 调用异常：{detail}"}


class _HttpHandler(BaseHTTPRequestHandler):
    """本地端点：
    GET  /api/ping                -> 健康检查
    POST /api/forward             -> 转发消息 {target_type, target_id, message[, image_b64]}
                                     （等待实际结果；image_b64 = 表情包截图，可选）
    POST /api/result              -> 桥接结果回传 {request_id, message}（引用+@ 回复发送人）
    POST /api/qq_search           -> xtc 侧「搜索」：白名单私聊/群聊按昵称搜人
    POST /api/qq_online           -> xtc 侧「在线人数」：最近N分钟白名单会话发言人数
    POST /api/qq_remind           -> xtc 侧「提醒」：在群内 @ 某 QQ 用户
    POST /api/ai_chat             -> 用 AstrBot 当前对话模型生成回复
                                     {message, session_id[, contexts], timeout,
                                      persona[, channel_context]}
                                     persona 为空用 AstrBot 默认人格；
                                     channel_context 由桥接生成并拼进系统提示；
                                     message 上限 4000 字（超长返回 200 业务失败）
    """

    plugin: Main | None = None

    def log_message(self, fmt, *args):  # 静默访问日志
        pass

    def _json(self, obj: dict, code: int = 200) -> None:
        data = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        if urllib.parse.urlparse(self.path).path.rstrip("/") == "/api/ping":
            self._json({"ok": True, "plugin": "xtc_qq_bridge"})
        else:
            self._json({"ok": False, "error": "not found"}, 404)

    def _auth(self) -> bool:
        """校验共享 token（请求头优先，其次 access_token 查询参数）。

        比较走 `_token_ok`（UTF-8 字节的常量时间比较）：`compare_digest` 对
        非 ASCII str 会抛 TypeError，旧实现把它吞成 False，于是 token 配了
        中文就恒 401。查询参数是给"HTTP 头放不下"的 token 准备的 —— HTTP 头
        只能 latin-1，桥接侧 PluginClient 遇到中文/emoji token 会改走
        `?access_token=<percent-encoded>`（与 qq_webhook.py 的既有约定一致）。
        未配置 token 时保持旧行为（不校验），只是在日志里提示一次。"""
        expected = self.plugin.config.get("token", "") if self.plugin else ""
        if not expected:
            if self.plugin is not None and not getattr(self.plugin, "_token_warned", False):
                self.plugin._token_warned = True
                self.plugin._lg().warning(
                    "[xtc_qq_bridge] 插件未配置 token：本地 HTTP 端点不做鉴权"
                    "（建议把桥接 forward.plugin.token 与插件 token 配成同一个随机串）")
            return True
        got = self.headers.get("X-Bridge-Token", "") or ""
        if not got:
            # 只有拿不到请求头时才看查询参数：保持"请求头优先"的既有语义，
            # 避免两个来源不一致时被查询参数悄悄放行。
            try:
                query = urllib.parse.parse_qs(
                    urllib.parse.urlparse(self.path).query)
                got = (query.get("access_token") or [""])[0]
            except Exception:  # noqa: BLE001 畸形 URL 当没带 token
                got = ""
        return _token_ok(got, expected)

    # 允许的最大请求体（字节）。转发图片是 base64，2 MB 图约 2.7 MB，给到 16 MB 足够；
    # 旧实现直接按 Content-Length 读入内存，一个畸形/恶意请求就能把插件内存吃光。
    _MAX_BODY = 16 * 1024 * 1024

    def _read_json(self) -> dict | None:
        try:
            n = int(self.headers.get("Content-Length", 0) or 0)
        except (TypeError, ValueError):
            return None
        if n < 0 or n > self._MAX_BODY:
            return None
        try:
            raw = self.rfile.read(n) if n else b"{}"
            obj = json.loads(raw or b"{}")
            return obj if isinstance(obj, dict) else None
        except Exception:  # noqa: BLE001
            return None

    def do_POST(self) -> None:
        path = urllib.parse.urlparse(self.path).path.rstrip("/")
        if path == "/api/result":
            if not self._auth():
                self._json({"ok": False, "error": "unauthorized"}, 401)
                return
            body = self._read_json()
            if body is None:
                self._json({"ok": False, "error": "bad json"}, 400)
                return
            request_id = body.get("request_id", "")
            message = body.get("message", "")
            if self.plugin is not None and request_id:
                self.plugin._resolve_request(str(request_id), str(message))
            self._json({"ok": True})
            return
        if path != "/api/forward" and path not in (
                "/api/qq_search", "/api/qq_online", "/api/qq_remind",
                "/api/ai_chat"):
            self._json({"ok": False, "error": "not found"}, 404)
            return
        if not self._auth():
            self._json({"ok": False, "error": "unauthorized"}, 401)
            return
        body = self._read_json()
        if body is None:
            self._json({"ok": False, "error": "bad json"}, 400)
            return
        if path == "/api/ai_chat":
            if self.plugin is None:
                self._json({"ok": False, "error": "plugin not ready"}, 503)
                return
            message = body.get("message", "")
            if not isinstance(message, str) or not message.strip():
                self._json({"ok": False, "error": "missing message"}, 400)
                return
            # 超长问题按**业务失败**返回 200：桥接侧据此直接展示明确提示，
            # 不把它当成 500/连接异常去重试；也避免把注定失败的长请求投递进主循环。
            too_long = _ai_message_length_error(message)
            if too_long:
                self._json({"ok": False, "error": too_long}, 200)
                return
            session_id = str(body.get("session_id") or _AI_DEFAULT_SESSION)
            contexts = body.get("contexts")
            if not isinstance(contexts, list):
                contexts = []
            # persona/channel_context 都是可选字段：老桥接不带它们时行为不变。
            persona = _ai_text(body.get("persona")).strip()
            channel_context = _ai_text(body.get("channel_context")).strip()
            try:
                result = self.plugin.ai_chat_request(
                    message, session_id, contexts, body.get("timeout", 60),
                    persona=persona, channel_context=channel_context)
            except Exception as e:  # noqa: BLE001 HTTP 线程抛错会变成连接重置
                result = {"ok": False,
                          "error": f"AI 调用异常：{type(e).__name__}: {e}"[:300]}
            if not isinstance(result, dict):
                result = {"ok": False, "error": "AI 调用返回类型错误"}
            # 事件循环未就绪/插件正在停止：契约要求 503（区别于业务失败的 200）。
            code = 503 if result.get("error") == _AI_NOT_READY_ERROR else 200
            self._json(result, code)
            return
        if self.plugin is None:
            self._json({"ok": False, "error": "plugin not ready"}, 500)
            return
        if path == "/api/qq_search":
            result = self.plugin.qq_search_request(
                str(body.get("keyword", "")),
                body.get("allow_from") or [],
                body.get("allow_groups") or [],
                _as_int(body.get("limit"), 30))
            self._json(result)
            return
        if path == "/api/qq_online":
            result = self.plugin.qq_online_request(
                _as_int(body.get("minutes"), 10),
                body.get("allow_from") or [],
                body.get("allow_groups") or [])
            self._json(result)
            return
        if path == "/api/qq_remind":
            result = self.plugin.qq_remind_request(
                str(body.get("group_id", "")),
                str(body.get("qq_id", "")),
                str(body.get("text", "")))
            self._json(result)
            return
        target_type = body.get("target_type", "private")
        target_id = str(body.get("target_id", ""))
        text = body.get("message", "")
        image_b64 = str(body.get("image_b64") or "")
        if not target_id or not (text or image_b64):
            self._json({"ok": False, "error": "missing target_id/message"}, 400)
            return
        if self.plugin is not None:
            # 等待实际发送结果再返回，避免"假成功"（发送失败时桥侧会重试）
            future = self.plugin._on_forward_request(target_type, target_id, text, image_b64)
            if future is not None:
                try:
                    res = future.result(timeout=30)
                except Exception as e:  # noqa: BLE001 超时/异常视为失败
                    future.cancel()
                    res = (False, f"等待发送结果超时或异常: {type(e).__name__}")
                if isinstance(res, tuple):        # 新版：(ok, error)
                    ok, err = bool(res[0]), str(res[1] if len(res) > 1 else "")
                else:                             # 兼容旧版返回 bool
                    ok, err = bool(res), ""
                self._json({"ok": ok, "accepted": ok, "error": err})
                return
        # 走到这里说明事件循环还没起来，消息只是**排队**（不是已发送）。
        # 必须如实标注 queued：桥接据此不发"发送成功"送达确认，避免误报。
        self._json({"ok": True, "accepted": True, "queued": True})
