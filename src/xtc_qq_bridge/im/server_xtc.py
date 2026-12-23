"""IM 模式：不依赖 ADB，直接走小天才 IM 服务器收发消息。

`Xiaotiancai`（ADB + 界面自动化）的替代实现，对外暴露同名方法与状态常量，
让桥接层无需改动即可切换后端。

能力对照：

| 能力 | ADB 模式 | IM 模式 |
|---|---|---|
| 发文字 | 模拟点击输入框 | `cmd 40` 单聊消息 |
| 收消息 | 读界面气泡 | `cmd 12` 同步拉取 |
| 收图片/表情 | 截屏/缓存取图 | 解析 `msgNewContent`/`content` 并下载 |
| 发图片 | 暂不支持 | `media_upload` 上传/透传 + `cmd 40` 图片帧 |

配置项（`config.yaml`）：

```yaml
xiaotiancai:
  mode: "im"              # adb（默认）| im
  server:
    credentials: "~/.config/xtc-bridge/imoo-credentials.json"
    contacts: {}          # 联系人名 -> 对方 imAccountId
```

`contacts` 也可写在凭据文件的 `im_contacts` 字段里。
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import uuid
from pathlib import Path

# 状态常量与 ADB 模式保持一致
STATE_BACKGROUND = "background"
STATE_LOGIN = "login"
STATE_LIST = "list"
STATE_CHAT = "chat"
STATE_TEXT = "text"
STATE_POPUP = "popup"
STATE_OTHER = "other"
STATE_BLIND = "blind"
NOT_LOGGED_IN = "not_logged_in"
LOGGED_IN = "logged_in"


def _dv(buf: bytes, i: int):
    value = 0
    shift = 0
    while i < len(buf):
        b = buf[i]
        i += 1
        value |= (b & 0x7F) << shift
        if not b & 0x80:
            return value, i
        shift += 7
    return None, i


class _NullAdb:
    """IM 模式下桥接层仍会摸 ADB 的几个方法，这里给最小空壳。"""

    def is_connected(self) -> bool:
        return True

    def is_in_foreground(self, package: str = "") -> bool:
        return True

    def ensure_connected(self, **kwargs) -> bool:
        return True

    def device_summary(self) -> str:
        return "server-mode"

    def __getattr__(self, _name):
        # 其余调用一律返回一个“什么都不做”的可调用对象
        return lambda *a, **k: None


class ServerXiaotiancai:
    """用 IM 协议代替界面自动化的后端。"""

    # 与 Xiaotiancai 对齐的状态常量
    STATE_BACKGROUND = STATE_BACKGROUND
    STATE_LOGIN = STATE_LOGIN
    STATE_LIST = STATE_LIST
    STATE_CHAT = STATE_CHAT
    STATE_TEXT = STATE_TEXT
    STATE_POPUP = STATE_POPUP
    STATE_OTHER = STATE_OTHER
    STATE_BLIND = STATE_BLIND
    # 桥接层会按 state 取中文名，所以这里必须是 dict 而不是字符串
    STATE_TEXT = {
        STATE_CHAT: "聊天窗口",
        STATE_LIST: "消息列表",
        STATE_LOGIN: "登录/验证页",
        STATE_OTHER: "小天才其它页面",
        STATE_POPUP: "弹窗遮挡界面",
        STATE_BACKGROUND: "App 不在前台",
        STATE_BLIND: "无法读取界面",
    }
    NOT_LOGGED_IN = NOT_LOGGED_IN
    LOGGED_IN = LOGGED_IN

    def __init__(self, cfg: dict | None = None, logger=None, cache_path: str | None = None):
        self.cfg = cfg or {}
        if logger is None:
            self.log = lambda *_a, **_k: None
        elif callable(logger):
            self.log = logger
        else:
            # 传进来的是 logging.Logger：包一层，兼容 log(level, msg) 调用约定
            _lg = logger

            def _log(level: str, msg: str, _lg=_lg) -> None:
                fn = getattr(_lg, str(level).lower(), None) or _lg.info
                try:
                    fn(msg)
                except Exception:
                    pass

            self.log = _log
        self._lock = threading.RLock()
        self._session = None
        self._current_contact = ""
        self._current_peer = 0
        # 子键既支持 im（新名），也兼容 server（旧名）
        srv = self.cfg.get("im") or self.cfg.get("server") or {}
        self.credentials_path = Path(
            os.path.expanduser(srv.get("credentials") or "~/.config/xtc-bridge/imoo-credentials.json")
        )
        self.contacts = dict(srv.get("contacts") or {})
        # 收消息：轮询每轮调 get_latest_message，
        # 这里做节流 + 缓存，避免每 2 秒就打一次网络
        self._last_fetch = 0.0
        self._fetch_interval = float(srv.get("fetch_interval", 2.0) or 2.0)
        self._pending: list[dict] = []
        # 连接健康度：每次**成功**拉取（哪怕是空闲空包）都刷新；长时间没成功就重建会话。
        # 旧实现没有这组状态，连接悄悄坏掉后 fetch 返回空、桥接看起来"活着"却再也收不到消息。
        self._last_sync_ok = time.time()
        # 最近一次收到新消息的时间（0 = 本次启动后还没收到）；
        # 健康日志带上它能区分「连接正常但确实没消息」与「静默失聪」。
        self._last_msg_recv_ts = 0.0
        self._sync_fail = 0
        self._health_log_ts = 0.0
        self._health_timeout = max(180.0, self._fetch_interval * 90.0)
        # 重建退避：服务端持续不可用时，不要每次轮询都新建 TLS/登录（会打爆服务端）。
        self._next_health_try = 0.0
        # 当前这条消息的类型与媒体地址（latest_kind / latest_sticker 用）
        self._current_kind = ""
        self._media_kind = "sticker"
        self._media_url = ""
        # syncKey 落盘：不持久化的话进程一重启就归零，下次会用 syncKey=0
        # 把服务端缓冲区里的历史全部重拉一遍（去重表能挡住重复转发，但白拉一次很浪费）。
        self._sync_key = self._load_sync_key()
        self._target_contact = str((cfg or {}).get("target_contact") or "")
        self._load_credentials()

    # ---------------------------------------------------------- 凭据

    def _load_credentials(self) -> None:
        try:
            self.cred = json.loads(self.credentials_path.read_text("utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"读取 IM 凭据失败：{self.credentials_path}（{exc}）") from exc
        # 凭据文件里也可以带联系人表
        for name, peer in (self.cred.get("im_contacts") or {}).items():
            self.contacts.setdefault(name, peer)

    def _peer_of(self, contact: str) -> int:
        """联系人名 -> 对方 imAccountId。"""
        name = (contact or "").strip()
        if not name:
            return 0
        if name in self.contacts:
            return int(self.contacts[name])
        # 支持直接写数字
        if name.isdigit():
            return int(name)
        for key, peer in self.contacts.items():
            if key and (key in name or name in key):
                return int(peer)
        return 0

    # ---------------------------------------------------------- 会话

    def renew_ticket(self) -> str:
        """用 SSO 重新签发一张 IM 票据。

        关键：`deviceId` 必须用账号的**持久化 SSO 设备身份**（配置里的
        `im_sso_device_id`）。随机 deviceId 签出来的票 IM 侧会回 4200。
        """
        from ..api.sso import SsoClient

        dev = str(self.cred.get("im_sso_device_id") or "").strip()
        if not dev:
            raise RuntimeError("配置缺少 im_sso_device_id，无法自动续票")
        phone = str(self.cred.get("phone") or "").strip()
        password = str(self.cred.get("password") or "").strip()
        if not phone or not password:
            raise RuntimeError("凭据文件缺少 phone/password，无法自动续票")
        # nDeviceId 固定复用：每次换新值等于伪装成另一台设备，可能触发二次验证
        n_dev = str(self.cred.get("im_n_device_id") or "").strip()
        if not n_dev:
            import os as _os
            n_dev = self.cred["im_n_device_id"] = _os.urandom(16).hex()
        res = SsoClient().password_login(phone, password,
                                         device_id=dev, n_device_id=n_dev)
        self.cred["im_account_token"] = res.ticket
        try:
            self.credentials_path.write_text(
                __import__("json").dumps(self.cred, ensure_ascii=False, indent=2), "utf-8")
        except Exception:
            pass
        self.log("info", "[IM] 票据已自动续签")
        return res.ticket

    def _ensure_session(self):
        from ..im.session import ImSession

        with self._lock:
            session = self._session
            if session is not None and getattr(session, "alive", lambda: True)():
                return session
            if session is not None:
                # 会话已被标记为坏（对端关闭/心跳失败/TLS 错误）：关掉重建。
                # 这条日志是"长时间运行后收不到消息"问题的关键可观测点。
                self.log("warning", "[IM] 连接已失效，正在重建会话")
                try:
                    session.close()
                except Exception:
                    pass
                self._session = None
            session = self._open_session()
            self._session = session
            return session

    def _open_session(self):
        """新建一条已握手、已启动保活的心跳连接（调用方负责持锁）。"""
        from ..im.session import ImSession

        session = ImSession(log=lambda lvl, msg: self.log("info", f"[IM] {msg}"))
        code = session.login_from_config(self.cred)
        if code in (4200, 102400):
            # 票据过期：自动续签后重试一次
            self.log("warning", f"[IM] 登录被拒（code={code}），尝试自动续票")
            try:
                session.close()
            except Exception:
                pass
            self.renew_ticket()
            session = ImSession(log=lambda lvl, msg: self.log("info", f"[IM] {msg}"))
            code = session.login_from_config(self.cred)
        if code != 200:
            session.close()
            raise RuntimeError(f"IM 登录失败：code={code}")
        # 长连接保活：票据约 10 小时过期，但会话建立后不会因票据过期失效，
        # 心跳不断就不用重新登录，从而绕开"必须找客户端续票"的问题。
        session.start_keepalive(float(self._fetch_interval * 30) or 60.0)
        self._last_sync_ok = time.time()
        return session

    def _with_session(self, fn):
        with self._lock:
            try:
                return fn(self._ensure_session())
            except Exception as exc:
                # 连接可能已断，重建一次。旧实现这里静默重建，日志上看不出
                # "到底发生了什么"；现在记一条 warning，方便排查收不到消息的时段。
                self.log("warning", f"[IM] 请求失败（{type(exc).__name__}: {exc}），重建连接后重试")
                try:
                    if self._session:
                        self._session.close()
                except Exception:
                    pass
                self._session = None
                return fn(self._ensure_session())

    def _try_recover(self, reason: str) -> bool:
        """带退避的重建（内部健康路径用）：失败后 30 秒内不再重试。"""
        now = time.time()
        if now < self._next_health_try:
            return False
        self._next_health_try = now + 30.0
        self.log("warning", f"[IM] {reason}，重建会话")
        ok = self.recover()
        if not ok:
            self.log("warning", "[IM] 重建会话失败，30 秒后重试")
        return ok

    def ensure_healthy(self) -> bool:
        """连接健康看门狗（轮询空闲时调用）：坏连接/长期无成功同步就重建会话。

        为什么需要：`fetch_messages` 成功但服务端连接已半死时，上层看到的是
        "没有新消息"，不会触发任何恢复逻辑，于是桥接可以安静地聋掉好几个小时
        （实测最长约 19 小时）。这里用"最近一次成功同步的时间"兜底：
        超过 `_health_timeout`（默认 180 秒）就主动重建一次连接。
        """
        now = time.time()
        with self._lock:
            session = self._session
            alive = session is not None and getattr(session, "alive", lambda: True)()
            stale = (now - self._last_sync_ok) > self._health_timeout
            if alive and not stale:
                # 低频健康日志：有它才能从日志判断"桥接是活着还是聋了"。
                if now - self._health_log_ts >= 1800:
                    self._health_log_ts = now
                    last_msg_ts = getattr(self, "_last_msg_recv_ts", 0.0)
                    if last_msg_ts:
                        msg_age = f"最近收到消息 {int((now - last_msg_ts) // 60)} 分钟前"
                    else:
                        msg_age = "本次启动后尚未收到消息"
                    self.log("info", "[IM] 连接健康检查通过"
                                     f"（最近一次同步 {now - self._last_sync_ok:.0f} 秒前，"
                                     f"{msg_age}）")
                return True
            reason = "连接已失效" if not alive else \
                     f"已 {now - self._last_sync_ok:.0f} 秒没有成功同步"
        return self._try_recover(f"健康检查失败（{reason}）")

    # ---------------------------------------------------------- 兼容接口

    def launch(self) -> bool:
        """IM 模式无需启动 App。"""
        return True

    def login_state(self, force: bool = False) -> str:
        try:
            self._ensure_session()
            return LOGGED_IN
        except Exception as exc:  # noqa: BLE001
            self.log("warning", f"IM 会话不可用：{exc}")
            return NOT_LOGGED_IN

    def login(self, *args, **kwargs) -> str:
        """返回状态字符串（与 ADB 版一致）：already / ok / fail / error。

        注意**不能返回布尔值**：调用方会做 `"登录：" + _login_status_text(status)`，
        布尔会直接抛 `can only concatenate str (not "bool") to str`。
        """
        if self._session is not None:
            return "already"
        try:
            self._ensure_session()
            return "ok"
        except Exception as exc:  # noqa: BLE001
            self.log("warning", f"[IM] 登录失败：{exc}")
            return "fail"

    def recover(self, *args, **kwargs) -> bool:
        try:
            with self._lock:
                if self._session:
                    self._session.close()
                self._session = None
                self._ensure_session()
            return True
        except Exception as exc:  # noqa: BLE001 重建失败由调用方稍后重试
            self.log("warning", f"[IM] 重建连接失败：{exc}")
            return False

    def app_state(self, *args, **kwargs) -> str:
        return STATE_CHAT if self._current_peer else STATE_LIST

    def app_state_with_root(self, *args, **kwargs):
        # 报 CHAT，轮询才会去取 get_latest_message；界面为 None
        return STATE_CHAT, None

    def is_in_chat(self) -> bool:
        return bool(self._current_peer)

    def chat_title(self, *args, **kwargs) -> str:
        return self._current_contact

    # 本实现不读屏、不点击：初始化流程据此跳过"前台/启动/学按钮坐标"这些界面步骤
    uses_ui = False
    # 桥接反向发图能力开关：ADB 版不支持向手表发图，IM 版支持
    supports_send_image = True

    def chat_view_bounds(self, *args, **kwargs):
        return None

    def settle(self, *args, **kwargs) -> None:
        """界面稳定等待——IM 模式无界面，直接返回。"""
        return None

    def scroll_chat_by(self, *args, **kwargs) -> bool:
        return False

    def dismiss_blockers(self, *args, **kwargs) -> bool:
        return True

    def ensure_input_clean(self, *args, **kwargs) -> str:
        # 界面版返回的是给用户看的状态文字，不是布尔
        return "输入框无需清理"

    def learn_send_point(self, *args, **kwargs) -> bool:
        return True

    def blind_send_ready(self) -> bool:
        return True

    def begin_blind_send(self, text: str):
        return True, ""

    def end_blind_send(self, text: str):
        return True, "", False

    # 媒体类：IM 模式暂不支持
    def capture_sticker(self, *args, **kwargs):
        return None

    def sticker_of_latest(self, *args, **kwargs):
        return None

    def image_of_latest(self, *args, **kwargs):
        return None

    def bubble_clipped(self, *args, **kwargs) -> bool:
        return False

    # ---------------------------------------------------------- 收发

    def open_chat(self, contact: str) -> bool:
        peer = self._peer_of(contact)
        if not peer:
            self.log("warning", f"IM 模式找不到联系人「{contact}」的 imAccountId，"
                                f"请在 config.yaml -> xiaotiancai.server.contacts 里补上")
            return False
        self._current_contact = contact
        self._current_peer = peer
        return True

    def send_message(self, text: str) -> bool:
        if not self._current_peer:
            self.log("warning", "IM 模式未打开会话，无法发送")
            return False
        try:
            code = self._with_session(
                lambda s: s.send_text(self._current_peer, text, self.cred))
        except Exception as exc:  # noqa: BLE001 连接问题：重建后重试一次
            self.log("warning", f"[IM] 发送异常（{type(exc).__name__}: {exc}），重建连接后重试")
            code = None
        if code != 200:
            # 连接可能已经坏了（旧实现直接报失败，下一次拉取仍用坏连接）。
            # 重建一次再试；成功与否都只影响这一条，不会阻塞后续消息。
            self.log("warning", f"[IM] 发送失败 code={code}，重建连接后重试一次")
            try:
                if self.recover():
                    code = self._with_session(
                        lambda s: s.send_text(self._current_peer, text, self.cred))
            except Exception as exc:  # noqa: BLE001
                self.log("warning", f"[IM] 重试发送异常：{type(exc).__name__}: {exc}")
                code = None
        if code == 200:
            self.log("info", f"[IM] 已发送 -> {self._current_contact}（{len(text)} 字）")
            return True
        self.log("warning", f"[IM] 发送失败 code={code}")
        return False

    def _get_uploader(self):
        uploader = getattr(self, "_media_uploader", None)
        if uploader is not None:
            return uploader
        from .media_upload import ImMediaUploader

        srv = self.cfg.get("im") or self.cfg.get("server") or {}
        uploader = ImMediaUploader(
            mode=str(srv.get("upload_mode") or "auto"),
            space_type=str(srv.get("upload_space_type") or "im"),
            max_bytes=srv.get("max_send_image_bytes", 5 * 1024 * 1024),
            cred=self.cred,
            webhook_url=str(srv.get("upload_webhook_url") or ""),
            webhook_token=str(srv.get("upload_webhook_token") or ""),
            logger=self.log,
        )
        self._media_uploader = uploader
        return uploader

    def send_image(self, data: bytes = b"", *, url: str = "", ext: str = "",
                   caption: str = "") -> tuple[bool, str]:
        """向当前已打开的联系人发送一张图片，返回 `(是否成功, 失败原因)`。"""
        if not self._current_peer:
            why = "IM 模式未打开会话，无法发送图片"
            self.log("warning", why)
            return False, why
        uploader = self._get_uploader()
        media, err = uploader.prepare(data=data, url=url, ext=ext)
        if media is None:
            self.log("warning", f"[IM] 图片准备/上传失败：{err}")
            return False, err
        code = self._with_session(lambda s: s.send_image(
            self._current_peer,
            media.download_url,
            width=media.width,
            height=media.height,
            track_md5=media.md5,
            url_deadline=media.url_deadline,
            cfg=self.cred,
        ))
        if code == 200:
            dim = f"{media.width}x{media.height}" if media.width and media.height else "未知尺寸"
            self.log("info", f"[IM] 已发送图片 -> {self._current_contact}"
                             f"（{media.ext}, {dim}, source={media.source}）")
            return True, ""
        why = f"IM 服务端拒收图片帧（code={code}）"
        self.log("warning", f"[IM] {why}")
        return False, why

    def get_latest_message(self, *args, **kwargs):
        """界面版签名：(contact, text, time_label, own_text, own_recent)。

        IM 模式下由 `cmd 12` 同步拉取，返回一条待转发消息；没有新消息时返回空。
        """
        now = time.time()
        if now - self._last_fetch >= self._fetch_interval:
            self._last_fetch = now
            # 会话已坏就先重建，别拿坏连接去拉（fetch 也会抛，但这里能少一轮空转）。
            session = self._session
            if session is not None and not getattr(session, "alive", lambda: True)():
                self._try_recover("拉取前发现连接已失效")
            try:
                msgs, key = self.fetch_messages(sync_key=self._sync_key)
                self._sync_fail = 0
                self._last_sync_ok = time.time()
                if key and key != self._sync_key:
                    self._sync_key = key
                    self._save_sync_key(key)
                # 新消息追加到待处理队列（fetch_messages 只返回增量的文字消息）
                if msgs:
                    self._last_msg_recv_ts = time.time()
                for m in msgs:
                    if m not in self._pending:
                        self._pending.append(m)
            except Exception as exc:  # noqa: BLE001 网络抖动不致命，但要能自愈
                self._sync_fail += 1
                self.log("warning", f"[IM] 拉取消息失败（第 {self._sync_fail} 次）：{exc}")
                # 连续失败/连接已坏：重建一次；重建后仍失败就留给看门狗下一轮再试。
                if self._sync_fail >= 2 or not getattr(session, "alive", lambda: True)():
                    self._try_recover("连续拉取失败")
                    self._sync_fail = 0
        if not self._pending:
            self._current_kind = ""
            self._media_url = ""
            return (None, None, "", "", [])
        m = self._pending.pop(0)
        kind = str(m.get("kind") or "text")
        self._current_kind = kind
        self._media_kind = kind
        self._media_url = str(m.get("mediaUrl") or "")
        # 文字从消息体提取；图片/表情/语音用占位说明（媒体本体另走 latest_sticker）。
        # 未识别的二进制内容会被兜底成「不支持的消息」，绝不把 protobuf 裸包发给 QQ。
        text = self._display_text(kind, m.get("content", ""), m.get("mediaLabel", ""))
        label = self._label_of(m.get("timestamp", 0))
        contact = self._target_contact or self._current_contact
        return (contact, text, label, "", [])

    # 可能是消息时间的候选标签（按优先级）。App 给**表情包/图片**的帧偶尔不带
    # tag17，早先的实现会得到 0，然后 _label_of 返回空、_format_xtc_time 退回
    # "当前时间" —— 于是滞留消息的时间看起来就是拉取时刻。这里按候选依次找，
    # 只接受像毫秒时间戳的值（>= 1e12），找不到才返回 0（由调用方标注为未知）。
    _TS_TAGS = (17, 19, 21, 15)

    @classmethod
    def _pick_timestamp(cls, fields: dict) -> int:
        for tag in cls._TS_TAGS:
            raw = fields.get(tag)
            if not raw:
                continue
            v = int.from_bytes(raw, "big")
            if v >= 1_000_000_000_000:      # 毫秒时间戳
                return v
            if 1_000_000_000 <= v < 10_000_000_000:   # 秒级，补成毫秒
                return v * 1000
        return 0

    def _sync_key_file(self):
        from .. import runtime_paths
        return runtime_paths.data_path("im_sync_key.json")

    def _load_sync_key(self) -> int:
        try:
            return int(json.loads(self._sync_key_file().read_text("utf-8")).get("sync_key", 0))
        except Exception:
            return 0

    def _save_sync_key(self, key: int) -> None:
        try:
            self._sync_key_file().write_text(
                json.dumps({"sync_key": int(key)}), "utf-8")
        except Exception:
            pass

    # 表情包的媒体地址在这些键上（实测前两个有效）
    _MEDIA_KEYS = ("appPath", "wholeUrl", "watchPath", "url", "imgUrl", "picUrl",
                   "imageUrl", "stickerUrl")

    # 语音消息在 IM 协议里是「JSON 头 + protobuf 裸字节」的混合体（带 .opus 地址），
    # 不能按文本转发；这些特征用于把它识别成语音占位。
    _VOICE_HINTS = (".opus", ".amr", ".m4a", ".mp3", "voiceType", "voiceUrl",
                    "audioUrl", "voiceMsg")
    _UNSUPPORTED_TEXT = "[不支持的消息]"

    @staticmethod
    def _looks_binary(raw: str) -> bool:
        """内容里是否含控制字符（用来识别未解析的富媒体裸包）。

        正常聊天文本只会出现换行/制表符；语音等消息体是 protobuf 字节，
        直接转发会在 QQ 里变成一串乱码（用户实测）。
        """
        for ch in raw:
            code = ord(ch)
            if code in (9, 10, 13):
                continue
            if code < 0x20 or code == 0x7F:
                return True
        return False

    @classmethod
    def _looks_voice(cls, raw: str) -> bool:
        return any(hint in raw for hint in cls._VOICE_HINTS)

    @classmethod
    def _display_text(cls, kind: str, content: str, media_label: str = "") -> str:
        """把消息体转成给转发链路看的正文，保证不会把协议字节漏给 QQ。"""
        if kind in ("sticker", "image", "voice"):
            default = {"sticker": "表情", "image": "图片", "voice": "语音"}[kind]
            return str(media_label or default)
        return cls._extract_text(content)

    @classmethod
    def _classify(cls, raw: str) -> tuple[str, str, str]:
        """解析消息体，返回 `(kind, mediaUrl, label)`。

        聊天消息（`type=3`）有三种形态，媒体地址的位置**各不相同**：

        * 纯文字    `{"content":"文本", "textMsgType":0, ...}`
        * 表情包    `{"content":"{\"appPath\":\"http://…\",\"code\":…}", "textMsgType":0}`
                    —— 媒体在 `content` 这层 JSON 里
        * 照片/视频 `{"msgNewType":6, "textMsgType":2,
                     "msgNewContent":"{\"source\":{\"downloadUrl\":\"https://…\"}}"}`
                    —— 媒体在 `msgNewContent` 里，`content` 字段甚至不存在

        早期实现只看 `content`，因此照片类消息被当成文字转发（QQ 里只剩一句
        「给你发了一条图片消息」），这是图片收不到的真正原因。
        """
        try:
            obj = json.loads(raw)
        except Exception:
            if cls._looks_voice(raw):
                return "voice", "", "语音"
            if cls._looks_binary(raw):
                return "unsupported", "", cls._UNSUPPORTED_TEXT
            return "text", "", ""
        if not isinstance(obj, dict):
            return "text", "", ""

        # ① 照片 / 视频：媒体信息在 msgNewContent（新格式，优先判定）
        newc = obj.get("msgNewContent")
        if isinstance(newc, str) and newc.lstrip().startswith("{"):
            try:
                nb = json.loads(newc)
            except Exception:
                nb = None
            if isinstance(nb, dict):
                src = nb.get("source")
                if isinstance(src, dict):
                    url = str(src.get("downloadUrl") or src.get("url") or "")
                    if url.startswith("http"):
                        # 只有视频才带时长字段；这里统一按图片处理
                        return "image", url, ""
                for key in ("downloadUrl", "url", "imgUrl", "picUrl"):
                    url = str(nb.get(key) or "")
                    if url.startswith("http"):
                        return "image", url, ""

        # ② 表情包：媒体在 content 这层 JSON 里
        inner = obj.get("content")
        if isinstance(inner, str) and inner.lstrip().startswith("{"):
            try:
                body = json.loads(inner)
            except Exception:
                body = None
            if isinstance(body, dict):
                for key in cls._MEDIA_KEYS:
                    url = str(body.get(key) or "")
                    if not url.startswith("http"):
                        continue
                    emojiish = any(k in body for k in
                                   ("emojiType", "expressionType", "facecode",
                                    "packageName", "seriesId"))
                    kind = "sticker" if emojiish else "image"
                    label = str(body.get("code") or body.get("desc") or "") or "表情"
                    return kind, url, label

        if cls._looks_voice(raw):
            return "voice", "", "语音"
        if cls._looks_binary(raw):
            return "unsupported", "", cls._UNSUPPORTED_TEXT
        return "text", "", ""

    @staticmethod
    def _sniff_ext(data: bytes) -> str:
        """按**内容魔数**判定图片格式。

        不能信 URL 后缀：实测照片地址写的是 `.webp`，下载下来的字节却是 JPEG
        （`ff d8 ff`）。按后缀命名会让下游解码器选错分支。
        """
        if data[:3] == b"\xff\xd8\xff":
            return ".jpg"
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            return ".png"
        if data[:3] == b"GIF":
            return ".gif"
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return ".webp"
        return ".bin"

    def _fetch_media(self, url: str) -> tuple[bytes, str]:
        """下载媒体（带本地缓存）。失败返回 `(b"", "")`，由调用方走重试。"""
        import hashlib as _hashlib
        import urllib.request as _req

        from .. import runtime_paths as _rp

        # 缓存按 URL 哈希命名、不含扩展名：扩展名由内容决定，等下载完再补
        name = _hashlib.sha1(url.encode("utf-8")).hexdigest()[:16] + ".bin"
        cache = _rp.data_path("im_media") / name
        _t0 = time.monotonic()
        try:
            if cache.exists() and cache.stat().st_size > 0:
                data = cache.read_bytes()
                return data, self._sniff_ext(data)
        except OSError:
            pass
        cache.parent.mkdir(parents=True, exist_ok=True)
        req = _req.Request(url, headers={"User-Agent": "okhttp/3.12.0"})
        # 手表刚发出图片时，媒体可能还没上传完，URL 在前几秒会返回 404。
        # 这里先就地快速重试：命中则总延迟约 1~3 秒；若直接交给桥接的重试队列，
        # 要等 5/10/20/40 秒的指数退避，用户体感就是"慢了半分钟"。
        last_err = ""
        for attempt in range(3):
            try:
                with _req.urlopen(req, timeout=20) as resp:
                    data = resp.read()
                if not data:
                    last_err = "空响应"
                    continue
                tmp = cache.with_suffix(".part")
                tmp.write_bytes(data)
                tmp.replace(cache)
                extra = "" if attempt == 0 else f"（第 {attempt + 1} 次尝试）"
                self.log("info", f"[IM] 媒体下载 {len(data) / 1024:.0f}KB "
                                 f"耗时 {time.monotonic() - _t0:.2f}s{extra}")
                return data, self._sniff_ext(data)
            except Exception as exc:  # noqa: BLE001
                code = getattr(exc, "code", None)
                last_err = type(exc).__name__ + (f"/HTTP {code}" if code else "")
                if attempt < 2:
                    time.sleep(1.0)
        self.log("warning", f"[IM] 下载媒体失败（{last_err}），交给重试队列")
        return b"", ""

    def latest_sticker(self, *args, **kwargs):
        """把当前这条消息的媒体交给桥接（IM 模式不需要读屏取图）。"""
        url = getattr(self, "_media_url", "")
        if not url:
            return None
        data, ext = self._fetch_media(url)
        if not data:
            return None
        return {"data": data, "kind": getattr(self, "_media_kind", "sticker"),
                "animated": ext == ".gif", "source": url}

    @staticmethod
    def _extract_text(raw: str) -> str:
        """消息体是 JSON，取其中的 text/content 字段。

        解析失败且内容含控制字符时返回占位说明：未知富媒体的裸包（如语音）
        绝不能原样进入转发链路，否则 QQ 侧会收到一串乱码。
        """
        try:
            obj = json.loads(raw)
        except Exception:
            if ServerXiaotiancai._looks_binary(raw):
                return ServerXiaotiancai._UNSUPPORTED_TEXT
            return raw
        if isinstance(obj, dict):
            return str(obj.get("text") or obj.get("content") or raw)
        return raw

    @staticmethod
    def _label_of(ts_ms: int) -> str:
        """把毫秒时间戳格式化成 `MM-DD HH:MM`。

        **必须带日期**：桥接的 `_abs_time_label` 对只有 `HH:MM` 的标签会补"今天"，
        于是昨天的滞留消息会被显示成今天、还会被判成"新消息"重复转发。
        带上日期后 `_abs_time_label` 能直接解析成绝对时间，与 App 的分组标签同口径。
        """
        if not ts_ms:
            return ""
        try:
            return time.strftime("%m-%d %H:%M", time.localtime(ts_ms / 1000.0))
        except Exception:
            return ""

    def latest_kind(self, *args, **kwargs):
        """当前这条消息的类型：`text` / `sticker` / `image`。

        桥接据此决定走"文字"还是"图片"。必须和 `get_latest_message` 同源，
        否则媒体消息会被当成文字发出（QQ 只收到一段 JSON 或"图片"两个字）。
        """
        return getattr(self, "_current_kind", "") or ""

    def message_kind(self, *args, **kwargs):
        return getattr(self, "_current_kind", "") or "text"

    def _chat_bubbles(self, *args, **kwargs):
        return []

    def _is_system_msg(self, *args, **kwargs) -> bool:
        return False

    def last_open_reason(self) -> str:
        return "server"

    def _dump_with_retry(self, *args, **kwargs):
        return None

    # IM 模式下部分代码会摸 `xtc.adb`
    adb = _NullAdb()
    package = "com.xtc.watch"

    # ---------------------------------------------------------- 拉取

    def fetch_messages(self, limit: int = 30, sync_key: int = 0) -> tuple[list[dict], int]:
        """拉一批同步消息，返回 (消息列表, 新的 syncKey)。

        `syncKey` 是**增量游标**而不是历史页码：传 0 表示"从头再来一次"，
        之后用返回的新游标继续增量拉取。服务端只保留增量，**不是**完整聊天归档，
        所以这里拿不到很久以前的聊天记录。

        只保留 `type == 3`（文字聊天），其它类型是电量/健康/成员等系统数据。
        """
        from .session import build_frame, tlv_int

        rid = 100000 + int(time.time()) % 100000
        request = build_frame(
            12,
            tlv_int(1, rid)
            + tlv_int(11, int(self.cred["im_sender_account_id"]))
            + tlv_int(12, int(self.cred["im_regist_id"]))
            + tlv_int(13, int(sync_key))
            + tlv_int(14, int(limit)),
        )

        # 同步应答是**多帧**的：必须持续读到空闲，只读一帧会丢掉后续消息；
        # 收发统一走 `ImSession.sync_fetch`（持 IO 锁 + 区分空闲/断链），
        # 不再由这里直接碰 `_tls`（与心跳线程并发会把 OpenSSL 状态搞坏）。
        raw = self._with_session(lambda session: session.sync_fetch(request)) or b""
        key = b"0123456789abcdef"
        out: list[dict] = []
        next_key = sync_key
        i = 0
        while i < len(raw):
            if raw[i] != 0xA0:
                i += 1
                continue
            length, start = _dv(raw, i + 2)
            if length is None or start + length > len(raw):
                break
            payload = raw[start : start + length]
            i = start + length
            j = 0
            while j < len(payload):
                tag, j2 = _dv(payload, j)
                if tag is None:
                    break
                ln, j3 = _dv(payload, j2)
                if ln is None or j3 + ln > len(payload):
                    break
                if tag == 10:
                    plain = bytes(b ^ key[k % len(key)] for k, b in enumerate(payload[j3 : j3 + ln]))
                    # 解出来的载荷还有一层内层头：[命令号][长度][TLV…]
                    _ic, _ip = _dv(plain, 0)
                    _il, _is = _dv(plain, _ip)
                    if _il is not None and _is + _il <= len(plain):
                        plain = plain[_is : _is + _il]
                    fields = {}
                    k = 0
                    while k < len(plain):
                        t2, k2 = _dv(plain, k)
                        if t2 is None:
                            break
                        l2, k3 = _dv(plain, k2)
                        if l2 is None or k3 + l2 > len(plain):
                            break
                        fields[t2] = plain[k3 : k3 + l2]
                        k = k3 + l2
                    if 13 in fields and 14 not in fields:
                        next_key = int.from_bytes(fields[13], "big")
                    if 14 in fields:
                        mtype = int.from_bytes(fields.get(18, b"\x00"), "big")
                        if mtype == 3:
                            # 表情包/图片也走 type=3，必须分类，否则会被当文字转发
                            _raw = fields[14].decode("utf-8", "replace")
                            _kind, _media_url, _media_label = self._classify(_raw)
                            out.append(
                                {
                                    "content": fields[14].decode("utf-8", "replace"),
                                    "kind": _kind,
                                    "mediaUrl": _media_url,
                                    "mediaLabel": _media_label,
                                    "msgId": fields.get(16, b"").decode("utf-8", "replace"),
                                    "timestamp": self._pick_timestamp(fields),
                                    "type": mtype,
                                }
                            )
                j = j3 + ln
        return out, next_key


__all__ = ["ServerXiaotiancai", "STATE_CHAT", "STATE_LIST", "LOGGED_IN", "NOT_LOGGED_IN"]
