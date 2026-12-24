# -*- coding: utf-8 -*-
"""反向回调服务（纯标准库 http.server，无需 Flask）：
接收 AstrBot 插件转发的 QQ 消息（或 NapCat OneBot v11 上报），
触发 bridge.forward_to_xiaotiancai() 把消息发到小天才。

关键点：
- HTTP 立即返回（插件侧超时 5s），ADB 操作在后台线程执行，
  避免 ConnectionAbortedError；
- **每一次回调都在控制台留痕**（收到 / 放行 / 拒绝 / 动作），
  解决"收到 QQ 命令但控制台什么都无法看到"。

NapCat 直报配置（可选，与插件转发二选一）：
  NapCat 网络设置 -> 新建「HTTP 服务器（事件上报）」->
  上报地址 http://127.0.0.1:5000/qq_callback，方法 POST，
  access_token 填 config.yaml -> webhook.token。
"""
from __future__ import annotations

import hmac
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

# 请求体上限（字节）：转发一张 2 MB 的图，base64 后约 2.7 MB，16 MB 足够宽松。
_MAX_BODY = 16 * 1024 * 1024

# 单个连接的读/写超时（秒）。ThreadingHTTPServer 每个连接占一个线程，客户端
# 只建连不发数据（空闲连接）时，旧实现会一直把线程挂着；`StreamRequestHandler`
# 会把 `timeout` 设到 socket 上，`handle_one_request` 捕获 socket.timeout 后
# 关闭连接（超时不会变成异常风暴），线程随之释放。
_CONNECTION_TIMEOUT = 10.0

# 历史消息条数的夹取范围：JSON 里的 1e400 会被解析成 inf，`int(inf)` 抛 OverflowError；
# 即便成功转成 int，超大值也会让桥接去读/渲染几万条历史，直接卡死界面。这里统一夹取。
_HISTORY_COUNT_DEFAULT = 20
_HISTORY_COUNT_MIN = 1
_HISTORY_COUNT_MAX = 200


def _norm_route(path: str) -> str:
    """路由归一化：去掉尾部斜杠，根路径归成空串。

    路由侧（配置 `webhook.path`）与请求侧（`parsed.path`）必须用**同一个**函数
    归一，否则 `webhook.path: "/"` 时路由是 ""、请求是 "/"，所有回调都 404
    （旧实现只在路由侧 `rstrip("/") or "/"`，请求侧 `rstrip("/")`）。
    """
    return (path or "").rstrip("/")


def _token_ok(got: str, expected: str) -> bool:
    """常量时间比较 token（长度不同也走 compare_digest，不会因前缀相同而早退）。

    按 **UTF-8 字节**比较：`hmac.compare_digest` 对 str 只接受 ASCII，
    token 里带中文/emoji 时旧实现抛 TypeError，又被宽泛 except 吞成 False ——
    配置完全正确也恒返回 401，日志却只说"token 不匹配"，极难排查。
    """
    try:
        return hmac.compare_digest(str(got or "").encode("utf-8"),
                                   str(expected or "").encode("utf-8"))
    except Exception:  # noqa: BLE001 非常规类型（如 surrogate）一律当不通过
        return False


def _history_count(value) -> int:
    """把请求体里的 history_count 转成安全的整数（异常值夹取到合法范围）。"""
    try:
        n = int(value)
    except (TypeError, ValueError, OverflowError):
        return _HISTORY_COUNT_DEFAULT
    return max(_HISTORY_COUNT_MIN, min(_HISTORY_COUNT_MAX, n))


# 每个动作的中文名（日志用）
_ACTION_NAMES = {
    "login": "登录",
    "auto_login": "自动登录开关",
    "init": "初始化",
    "history": "历史消息",
    "history_media": "查看历史图片",
}


def _log(logger, level: str, msg: str) -> None:
    if logger is None:
        print(msg)
        return
    getattr(logger, level, logger.info)(msg)


def _where(user: str, group: str) -> str:
    if group:
        return f"群 {group}"
    if user:
        return f"私聊 {user}"
    return "未知会话"


def create_webhook_server(bridge, host: str = "127.0.0.1", port: int = 5000,
                          path: str = "/qq_callback", token: str = "",
                          logger=None) -> ThreadingHTTPServer:
    # 绑定参数在这里再归一一次：除了 CLI 读配置，测试与独立调试也会直接调用本
    # 函数。旧的 `ThreadingHTTPServer((host, port), Handler)` 在 host="" 时静默
    # 监听 0.0.0.0、host=None 时抛 TypeError、port=None 时抛 TypeError ——
    # 直接调用方拿不到任何可读提示。统一成 ValueError（CLI 已按配置校验，见
    # config.normalize_bind_host / normalize_bind_port）。
    from .config import normalize_bind_host, normalize_bind_port

    def _warn_bind(msg: str) -> None:
        _log(logger, "warning", f"[QQ回调] {msg}")

    try:
        host = normalize_bind_host(host, where="webhook.host", warn=_warn_bind)
        # port=0 是"让系统分配临时端口"，测试与内部诊断会用，不能当成越界。
        port = normalize_bind_port(port, where="webhook.port", allow_zero=True)
    except SystemExit as e:
        raise ValueError(str(e)) from None

    route = _norm_route(path)
    # 同时在跑的回调后台线程上限。旧实现是"每来一个回调就起一个 daemon 线程"，
    # 一次刷屏/被重试风暴打中就会起几百个线程抢 ADB，界面直接乱。
    # 超限时明确回 503（NapCat 会重投），而不是把任务悄悄丢掉。
    _slots = threading.BoundedSemaphore(8)

    def _spawn(target, args: tuple, name: str) -> bool:
        if not _slots.acquire(blocking=False):
            return False

        def run():
            try:
                target(*args)
            except Exception as e:  # noqa: BLE001 后台线程异常只记日志
                _log(logger, "warning", f"[QQ回调] {name} 执行异常: {e}")
            finally:
                _slots.release()

        threading.Thread(target=run, daemon=True, name=name).start()
        return True

    class Handler(BaseHTTPRequestHandler):
        # 连接超时：只建连不说话的空闲客户端最多占住线程 10 秒
        # （超时由 `handle_one_request` 捕获并关闭连接，见 _CONNECTION_TIMEOUT）。
        timeout = _CONNECTION_TIMEOUT

        def log_message(self, fmt, *args):  # 静默访问日志（我们有自己的业务日志）
            pass

        def _send(self, code: int, body: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                pass  # 客户端提前断开不影响处理结果

        def do_GET(self):
            if _norm_route(urlparse(self.path).path) == "/health":
                self._send(200, b"OK")
            else:
                self._send(404, b"not found")

        def do_POST(self):
            """请求入口：整体兜底，任何未预料的异常都回 500 而不是让工作线程裸退出。

            旧实现没有兜底：`allow_from: 10001`（YAML 标量）时构造集合抛 TypeError，
            `do_POST` 直接带着未发送的响应退出线程 —— 插件侧只看到"桥接未连接"，
            没有任何 HTTP 状态可排查。
            """
            try:
                self._handle_post()
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                pass  # 客户端自己断开：不是错误
            except Exception as e:  # noqa: BLE001 兜底：回 500 并留日志
                _log(logger, "error",
                     f"[QQ回调] 处理请求异常（已回 500）: {type(e).__name__}: {e}")
                try:
                    self._send(500, b"internal error")
                except Exception:  # noqa: BLE001 响应发不出去就只能算了
                    pass

        def _handle_post(self):
            parsed = urlparse(self.path)
            if _norm_route(parsed.path) != route:
                _log(logger, "warning", f"[QQ回调] 收到未知路径的请求: {self.path}（已忽略）")
                self._send(404, b"not found")
                return
            got = (self.headers.get("X-Bridge-Token", "")
                   or parse_qs(parsed.query).get("access_token", [""])[0])
            # token 一律用 compare_digest 比较：`!=` 在第一个不同字节就返回，
            # 是可以被测出长度的时序侧信道（本机回环风险低，但这是零成本的加固）。
            if token and not _token_ok(got, token):
                _log(logger, "warning", "[QQ回调] token 不匹配，已拒绝（检查 "
                                       "webhook.token 与插件 python_callback_token 是否一致）")
                self._send(401, b"unauthorized")
                return
            try:
                n = int(self.headers.get("Content-Length", 0) or 0)
            except (TypeError, ValueError):
                n = -1
            # 上限保护：旧实现按 Content-Length 无限制读入内存，一个畸形请求
            # （或者误配的大 body）就能把常驻进程的 RSS 顶上去。
            if n < 0 or n > _MAX_BODY:
                _log(logger, "warning", f"[QQ回调] 请求体过大或长度非法（{n} 字节），已拒绝")
                self._send(413, b"payload too large")
                return
            try:
                data = json.loads(self.rfile.read(n) or b"{}")
            except Exception:  # noqa: BLE001
                _log(logger, "warning", "[QQ回调] 请求体不是合法 JSON，已忽略")
                self._send(400, b"bad json")
                return
            if not isinstance(data, dict):
                _log(logger, "warning", "[QQ回调] 请求体不是 JSON 对象，已忽略")
                self._send(400, b"bad json")
                return

            user = str(data.get("user_id") or "")
            group = str(data.get("group_id") or "")
            action = str(data.get("action") or "")
            request_id = str(data.get("request_id") or "")
            raw_msg = str(data.get("message") or data.get("raw_message") or "").strip()
            images = extract_images(data)
            preview = raw_msg[:120]
            kind = (f"动作={_ACTION_NAMES.get(action, action)}" if action
                    else ("OneBot上报" if data.get("post_type") == "message" else "消息"))
            _log(logger, "info",
                 f"[QQ回调] 收到 {kind} 来源={_where(user, group)}"
                 + (f" 内容={preview!r}" if preview else "")
                 + (f" 图片={len(images)}张" if images else "")
                 + (f" request_id={request_id}" if request_id else ""))

            message = extract_message(data, bridge, logger)
            allowed_for_media = False
            if message is None and images and not action:
                if data.get("post_type") == "message" or data.get("source") == "astrbot":
                    allowed_for_media = bool(bridge.qq_sender_allowed(user, group))
            if message or (images and allowed_for_media):
                # 若 OneBot raw_message 含 [CQ:image,...] 且已提取出图片，剔除原始 CQ 码避免把代码发给手表
                clean_msg = _strip_cq_images(message or "") if images else (message or "")
                _log(logger, "info",
                     f"[QQ回调] 放行 -> 转发到小天才（来源={_where(user, group)}"
                     + (f"，含 {len(images)} 张图片" if images else "") + "）")
                if images:
                    def _run_fwd(t=clean_msg, u=user, g=group, r=request_id, imgs=images):
                        bridge.forward_to_xiaotiancai(t, u, g, r, images=imgs)
                    ok_spawn = _spawn(_run_fwd, (), "qq-to-xtc")
                else:
                    ok_spawn = _spawn(bridge.forward_to_xiaotiancai,
                                      (clean_msg, user, group, request_id), "qq-to-xtc")
                if not ok_spawn:
                    _log(logger, "warning",
                         "[QQ回调] 转发任务已满（同时最多 8 个），本次回 503 让上游重投")
                    self._send(503, b"busy")
                    return
                self._send(200, b"OK")
                return

            # 动作类请求（历史消息/登录/初始化/自动登录）**必须在"空消息"分支之前分派**：
            # 插件转发也带 action 且 message 为空，旧代码先撞上
            # `post_type == "message" or source == "astrbot"` 那个分支直接 return，
            # 于是 QQ 侧 /小天才 历史消息 永远不执行，日志还甩锅给白名单
            # （实机：收到 动作=历史消息 -> 未转发（空消息或来源不在白名单））。
            if action:
                if not bridge.qq_sender_allowed(user, group):
                    _log(logger, "warning",
                         f"[QQ回调] 已拒绝：来源={_where(user, group)} 不在白名单"
                         "（webhook.allow_from / allow_groups）")
                    self._send(200, b"IGNORED")
                    return
                if action == "login":
                    if not _spawn(bridge.login_xiaotiancai, (request_id,), "xtc-login"):
                        _log(logger, "warning", "[QQ回调] 登录任务已满（同时最多 8 个），回 503")
                        self._send(503, b"busy")
                        return
                    self._send(200, b"OK")
                elif action == "auto_login":
                    bridge.toggle_auto_login(request_id)
                    self._send(200, b"OK")
                elif action == "init":
                    if not _spawn(bridge.init_xiaotiancai, (request_id,), "xtc-init"):
                        _log(logger, "warning", "[QQ回调] 初始化任务已满（同时最多 8 个），回 503")
                        self._send(503, b"busy")
                        return
                    self._send(200, b"OK")
                elif action == "history":
                    # 夹取范围并吞掉 OverflowError：JSON 里的 1e400/Infinity 会解析成
                    # float('inf')，`int(inf)` 抛 OverflowError（旧实现只捕 TypeError/
                    # ValueError），线程带着未发送的响应退出。
                    count = _history_count(data.get("history_count"))
                    src = str(data.get("history_source") or "").strip()
                    if not _spawn(bridge.fetch_xtc_history,
                                  (count, request_id, False, src), "xtc-history"):
                        _log(logger, "warning", "[QQ回调] 历史消息任务已满（同时最多 8 个），回 503")
                        self._send(503, b"busy")
                        return
                    self._send(200, b"OK")
                elif action == "history_media":
                    # `/小天才 查看图片 <码>`：把历史里归档的那张图重新发到 QQ
                    code = str(data.get("media_code") or "").strip()
                    if not _spawn(bridge.fetch_xtc_media, (code, request_id),
                                  "xtc-history-media"):
                        _log(logger, "warning", "[QQ回调] 取图任务已满（同时最多 8 个），回 503")
                        self._send(503, b"busy")
                        return
                    self._send(200, b"OK")
                else:
                    _log(logger, "warning", f"[QQ回调] 未知动作: {action}（已忽略）")
                    self._send(200, b"IGNORED")
                return

            if data.get("post_type") == "message" or data.get("source") == "astrbot":
                # 走到这里有三种情况：空消息、仅含被过滤的特殊内容、或不在白名单。
                if raw_msg or images:
                    if not bridge.qq_sender_allowed(user, group):
                        _log(logger, "info",
                             f"[QQ回调] 未转发：来源={_where(user, group)} 不在白名单"
                             "（webhook.allow_from / allow_groups）")
                    else:
                        _log(logger, "info",
                             f"[QQ回调] 已忽略：来源={_where(user, group)} "
                             "仅包含非文字/图片的特殊消息（已按规则过滤）")
                else:
                    _log(logger, "info",
                         f"[QQ回调] 未转发：来源={_where(user, group)} 没有可转发的内容"
                         "（动作/命令已单独处理，或消息为空）")
                self._send(200, b"IGNORED")
                return

            _log(logger, "info", "[QQ回调] 事件不含要转发的消息（已忽略）")
            self._send(200, b"IGNORED")

    return ThreadingHTTPServer((host, port), Handler)


_MAX_IMAGES_PER_MSG = 5


def _strip_cq_images(text: str) -> str:
    """剔除 OneBot raw_message 里的 `[CQ:image,...]` 段，避免原始 CQ 码被当文本发出。"""
    import re
    if not text or "[CQ:image" not in text:
        return text
    cleaned = re.sub(r"\[CQ:image(?:,[^\]]*)?\]", "", text)
    return cleaned.strip()


def _format_at_mention(qq: str, name: str = "") -> str:
    """把 @ 提及统一转为可读文本：@all -> @全体成员，其余优先 @昵称，退回 @QQ号。"""
    q = str(qq or "").strip()
    n = str(name or "").strip().lstrip("@")
    if q.lower() == "all":
        return "@全体成员"
    if n:
        return f"@{n}"
    if q:
        return f"@{q}"
    return ""


def _is_qq_card_text(body: str) -> bool:
    """判断纯文本是否为被适配器扁平化的 QQ JSON/XML 卡片消息。"""
    s = (body or "").strip()
    if not s:
        return False
    low = s.lower()
    if low.startswith("<?xml") or (low.startswith("<msg") and ("</msg>" in low or "serviceid=" in low or "brief=" in low)):
        return True
    if s.startswith("{") and s.endswith("}") and len(s) >= 16:
        try:
            obj = json.loads(s)
        except Exception:  # noqa: BLE001 不是合法 JSON 就当普通文本
            return False
        if isinstance(obj, dict) and isinstance(obj.get("app"), str) and obj.get("app", "").strip():
            if any(k in obj for k in ("meta", "ver", "prompt", "view", "config")):
                return True
    return False


def filter_special_text(text: str) -> str:
    """过滤 QQ 消息文本中的特殊内容：保留纯文字与 @ 提及，剔除其余 CQ 码及 JSON/XML 卡片。

    若文本带有插件转发头 `[MM-DD HH:MM] [昵称] <正文>`，仅对正文过滤；
    正文过滤后为空时整条返回空串（不留下孤立的发送者头部）。
    """
    import html
    import re

    if not text or not isinstance(text, str):
        return ""

    prefix = ""
    body = text
    m_hdr = re.match(r"^(\[\d{2}-\d{2} \d{2}:\d{2}\] \[.+?\] )(.*)$", text, flags=re.DOTALL)
    if m_hdr:
        prefix, body = m_hdr.group(1), m_hdr.group(2)

    # 1) 处理 CQ 码：[CQ:at,...] 转为 @昵称/@QQ号/@全体成员，其余 [CQ:...] 一律剔除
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
            return _format_at_mention(qq, name)

        body = re.sub(r"\[CQ:([a-zA-Z0-9_-]+)(?:,([^\]]*))?\]", _replace_cq, body)

    body = body.strip()
    # 2) 过滤被扁平化成纯文本的 JSON/XML 卡片
    if _is_qq_card_text(body):
        return ""
    if not body:
        return ""
    return (prefix + body) if prefix else body


def _filter_special_enabled(bridge) -> bool:
    """读取 config.yaml -> webhook.filter_special_messages（默认 True）。"""
    cfg = getattr(bridge, "cfg", None)
    if not isinstance(cfg, dict):
        return True
    wh = cfg.get("webhook")
    if not isinstance(wh, dict) or "filter_special_messages" not in wh:
        return True
    val = wh.get("filter_special_messages")
    if isinstance(val, str):
        return val.strip().lower() not in ("0", "false", "no", "off")
    return bool(val)


def extract_images(data: dict, max_images: int = _MAX_IMAGES_PER_MSG) -> list[dict]:
    """从插件上报或 OneBot v11 事件里提取图片列表，每项为 `{url, image_b64, ext}`。

    做容错与数量上限（默认最多 5 张），畸形入参直接跳过，绝不抛异常击穿 HTTP 线程。
    """
    import html
    import re

    if not isinstance(data, dict):
        return []
    out: list[dict] = []
    limit = max(1, min(int(max_images or _MAX_IMAGES_PER_MSG), 20))

    def _add(url: str = "", image_b64: str = "", ext: str = "") -> None:
        if len(out) >= limit:
            return
        u = str(url or "").strip()
        b64 = str(image_b64 or "").strip()
        if not u and not b64:
            return
        item: dict[str, str] = {}
        if u:
            item["url"] = u
        if b64:
            item["image_b64"] = b64
        e = str(ext or "").strip().lstrip(".").lower()
        if e:
            item["ext"] = e
        out.append(item)

    # 1) AstrBot 插件上报格式：images: [{url?, image_b64?, ext?}] 或单个 image_b64/image_url
    raw_imgs = data.get("images")
    if isinstance(raw_imgs, list):
        for entry in raw_imgs:
            if len(out) >= limit:
                break
            if isinstance(entry, dict):
                _add(entry.get("url") or entry.get("image_url") or "",
                     entry.get("image_b64") or entry.get("base64") or "",
                     entry.get("ext") or "")
            elif isinstance(entry, str) and entry.strip():
                s = entry.strip()
                if s.startswith(("http://", "https://")):
                    _add(url=s)
                else:
                    _add(image_b64=s)
    if not out:
        if data.get("image_b64") or data.get("image_url"):
            _add(data.get("image_url") or "", data.get("image_b64") or "",
                 data.get("image_ext") or "")

    # 2) OneBot v11 数组消息段：message: [{"type": "image", "data": {"url": "..."}}]
    if not out and isinstance(data.get("message"), list):
        for seg in data["message"]:
            if len(out) >= limit:
                break
            if isinstance(seg, dict) and seg.get("type") == "image":
                sd = seg.get("data") if isinstance(seg.get("data"), dict) else {}
                u = str(sd.get("url") or sd.get("file") or "").strip()
                if u.startswith("base64://"):
                    _add(image_b64=u[len("base64://"):])
                elif u.startswith(("http://", "https://")):
                    _add(url=u)

    # 3) OneBot v11 CQ 码：[CQ:image,file=...,url=https://...]
    if not out:
        raw_text = str(data.get("raw_message") or "")
        if "[CQ:image" in raw_text:
            for m in re.finditer(r"\[CQ:image,([^\]]+)\]", raw_text):
                if len(out) >= limit:
                    break
                params = m.group(1)
                um = re.search(r"(?:^|,)url=([^,\]]+)", params)
                if um:
                    _add(url=html.unescape(um.group(1).strip()))
    return out


def extract_message(data: dict, bridge, logger=None):
    """解析 OneBot v11 事件或插件转发 JSON，做白名单校验；
    返回要发到小天才的文本，不通过返回 None。

    注意：动作类请求（login/init/...）返回 None，由调用方按 action 分派。
    开启 `webhook.filter_special_messages`（默认开启）时，仅保留纯文字与 @ 提及，
    剔除语音/视频/文件/卡片/合并转发/小黄脸/引用等特殊消息段。
    """
    filter_on = _filter_special_enabled(bridge)
    if data.get("post_type") == "message":
        # OneBot v11 HTTP 上报
        user = str(data.get("user_id") or "")
        group = str(data.get("group_id") or "")
        if not bridge.qq_sender_allowed(user, group):
            return None
        segs = data.get("message")
        if filter_on and isinstance(segs, list):
            parts: list[str] = []
            for seg in segs:
                if not isinstance(seg, dict):
                    continue
                stype = str(seg.get("type") or "").lower()
                sd = seg.get("data") if isinstance(seg.get("data"), dict) else {}
                if stype == "text":
                    t = str(sd.get("text") or "")
                    if t:
                        parts.append(t)
                elif stype == "at":
                    at_txt = _format_at_mention(sd.get("qq") or "", sd.get("name") or "")
                    if at_txt:
                        parts.append(at_txt)
            msg = filter_special_text("".join(parts))
        else:
            raw = str(data.get("raw_message") or "")
            msg = filter_special_text(raw) if filter_on else raw
        return msg or None
    if data.get("source") == "astrbot":
        # AstrBot 插件转发格式
        user = str(data.get("user_id") or "")
        group = str(data.get("group_id") or "")
        if not bridge.qq_sender_allowed(user, group):
            return None
        raw = str(data.get("message") or "")
        msg = filter_special_text(raw) if filter_on else raw
        return msg or None
    return None


if __name__ == "__main__":
    # 独立调试：python qq_webhook.py
    class _Fake:
        cfg = {"target": {"qq_private": "123"}, "webhook": {}}

        def qq_sender_allowed(self, qq, group=""):
            return True

        def forward_to_xiaotiancai(self, text, user="", group="", request_id=""):
            print(f"[假转发] {text}")
            return True

        # 动作类请求的桩：独立调试时不会因为缺方法把请求打成 500
        def login_xiaotiancai(self, request_id=""):
            print("[假登录]")

        def toggle_auto_login(self, request_id=""):
            print("[假自动登录开关]")

        def init_xiaotiancai(self, request_id=""):
            print("[假初始化]")

        def fetch_xtc_history(self, count=20, request_id="", into_chat=False, source=""):
            print(f"[假历史消息] {count} 条 {source}")

    srv = create_webhook_server(_Fake(), token="")
    print("测试服务运行中: http://127.0.0.1:5000/qq_callback （Ctrl+C 退出）")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
