# -*- coding: utf-8 -*-
"""反向链路：QQ → 小天才 的命令执行与送达确认（原 bridge.py 的一部分，逻辑未改动）。"""
from __future__ import annotations

from .shared import *  # noqa: F401,F403


def _allow_values(value, field: str, warn) -> set[str]:
    """把 webhook 白名单配置归一成字符串集合（容错，绝不因配置写法差异崩溃）。

    为什么必须归一：旧实现是 `{str(u) for u in (wh.get("allow_from") or [])}`，
    它假设配置一定是列表，但 YAML/JSON 里很容易写成：
      * 标量数字 `allow_from: 10001` -> 对 int 做迭代直接 TypeError，
        而 `do_POST` 当时没有兜底，处理线程不返回任何 HTTP 状态就退出，
        插件侧表现为"桥接未连接"；
      * 带引号的字符串 `allow_from: "10001"` -> 被当成可迭代对象逐个字符拆成
        {'1','0'}，配置里的号码被静默拒绝。
    归一规则：str 视为**单个值**（不拆字符）；int/float 视为单个号码
    （YAML 里 `allow_from: 10001` 不带引号就是数字，这是最常见的正确写法）；
    list/tuple 逐项转 str；其它类型（bool/dict/...）忽略并告警。

    命名以单下划线开头是历史原因；**命令侧 `_qq_scope` 也 import 它** ——
    两条链路必须用同一份归一语义，否则 `/小天才 提醒` 按字符拆群号永远匹配不上。
    """
    if value is None:
        return set()
    if isinstance(value, str):
        v = value.strip()
        return {v} if v else set()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        # bool 是 int 的子类，必须显式排除（`allow_from: true` 是配置错误，不是号码 True）
        return {str(value)}
    if isinstance(value, (list, tuple)):
        return {str(x).strip() for x in value
                if x is not None and str(x).strip()}
    warn(field, value)
    return set()


class ReverseMixin:
    """反向链路：QQ → 小天才 的命令执行与送达确认"""

    def _warn_allow_field_once(self, field: str, value) -> None:
        """白名单写法有问题时只告警一次（每条消息都刷屏反而看不到重点）。"""
        warned = getattr(self, "_allow_field_warned", None)
        if warned is None:
            warned = set()
            try:
                self._allow_field_warned = warned
            except Exception:  # noqa: BLE001 极端只读对象：退化成每次记
                warned = set()
        if field in warned:
            return
        warned.add(field)
        self._log("warning",
                  f"config.yaml -> webhook.{field} 的类型是 {type(value).__name__}，"
                  "已按空白名单处理；请写成列表（如 [10001]）或给号码加引号")

    def qq_sender_allowed(self, qq: str, group: str = "") -> bool:
        """QQ->小天才 接收白名单（config.yaml -> webhook）：
        - 私聊消息：QQ 号必须在 webhook.allow_from 列表里；
        - 群聊消息：群号必须在 webhook.allow_groups 列表里；
        - 对应列表为空 = 该类消息全部拒绝（严格白名单）。
        """
        wh = self.cfg.get("webhook") or {}
        if not isinstance(wh, dict):
            self._warn_allow_field_once("webhook", wh)
            wh = {}
        if group:
            allow = _allow_values(wh.get("allow_groups"), "allow_groups",
                                  self._warn_allow_field_once)
            ok = str(group) in allow
            if not ok:
                self._log("info", f"群聊 {group} 不在白名单（webhook.allow_groups），已忽略")
            return ok
        allow = _allow_values(wh.get("allow_from"), "allow_from",
                              self._warn_allow_field_once)
        ok = str(qq) in allow
        if not ok:
            self._log("info", f"私聊 {qq} 不在白名单（webhook.allow_from），已忽略")
        return ok

    def forward_to_xiaotiancai(self, text: str, user_id: str = "",
                               group_id: str = "", request_id: str = "",
                               images: list[dict] | None = None) -> bool:
        """QQ -> 小天才：入队（FIFO 保证多消息按顺序处理），由单工作线程串行执行。"""
        img_list = [x for x in (images or []) if isinstance(x, dict)] if isinstance(images, list) else []
        if not text and not img_list:
            return False
        where = f"群 {group_id}" if group_id else (f"私聊 {user_id}" if user_id else "未知会话")
        # 收到就打印：便于在控制台确认 QQ 命令/消息真的到达了桥接（用户报告"无法看到"）
        self._log("info", f"[收到QQ命令] 来源={where}"
                          + (f" 内容={text!r}" if text else "")
                          + (f" 图片={len(img_list)}张" if img_list else "")
                          + (f" request_id={request_id}" if request_id else "")
                          + f"（队列中 {self._job_queue.qsize() + self._fast_queue.qsize()}"
                            " 条待处理）")
        # 让轮询先停一轮 dump，把 adb/操作锁让给发送（见 _poll_loop 开头的让路逻辑）
        if not self._send_pending:
            self._send_pending_ts = time.monotonic()
        self._send_pending = True
        # 走**发送专用队列**：工作线程优先处理它，不排在转发/历史/回执后面（见 _next_job）
        if img_list:
            self._fast_queue.put(("send", text or "", user_id, group_id, request_id, img_list))
        else:
            self._fast_queue.put(("send", text, user_id, group_id, request_id))
        return True

    def _blind_send_allowed(self, contact: str) -> bool:
        """能不能走"预输入"：最近一次轮询确认过**就是目标聊天页**（含标题校验）。

        为什么要这个门闩：预输入是按**缓存坐标**盲点输入框/发送按钮，
        只有"确实在目标聊天页"时才安全。条件：
          * 近 30 秒内轮询判过 STATE_CHAT；
          * 那次读到的聊天标题就是目标联系人（防止盲点把消息发到别的聊天里）；
          * 上次成功发送留下了坐标缓存（`blind_send_ready`）。
        """
        if time.monotonic() - self._chat_ok_ts > 30.0:
            return False
        title = (self._chat_ok_title or "").strip()
        want = (self._display_name(contact) or contact or "").strip()
        if not title or not want:
            return False
        if want != title and want not in title and title not in want:
            return False
        try:
            if not self.xtc.blind_send_ready():
                return False
        except Exception:  # noqa: BLE001 判断失败就走稳妥流程
            return False
        return True

    def _push_text_to_xtc(self, text: str, tag: str = "QQ->小天才") -> bool:
        """把一段文字送进小天才聊天窗口（能用"预输入"就用，失败退回稳妥流程）。

        tag 只用于日志前缀（QQ->小天才 / 送达确认），两条路径共用同一套发送逻辑，
        所以"回执"也能享受预输入的 ~1 秒速度，而不是每次都走 2~3 次 dump 的稳妥流程。
        """
        contact = (self.cfg.get("target") or {}).get("xtc_contact", "")
        if not contact:
            self._log("error", "反向转发需要 config.yaml -> target.xtc_contact")
            return False
        ok = False
        skip_safe = False
        # ① "预输入"：直接按缓存坐标点输入框 + 广播注入 + 点发送，
        #    **不等轮询那次 dump、也不抢操作锁** —— 文字 ~1 秒内就出现在输入框里。
        #    复核放在后面（要 dump），失败再退回稳妥流程。
        if self._blind_send_allowed(contact):
            t0 = time.monotonic()
            staged, why = self.xtc.begin_blind_send(text)
            if staged:
                self._log("info", f"[{tag}] 已预输入（{time.monotonic() - t0:.1f}s），"
                                  "正在复核…")
                with self._op_lock:
                    ok, why, retryable = self.xtc.end_blind_send(text)
                if ok:
                    self._log("info", f"[{tag}] 预输入后发送已复核通过"
                                      f"（总 {time.monotonic() - t0:.1f}s）")
                else:
                    skip_safe = not retryable
                    self._log("warning" if skip_safe else "info",
                              f"[{tag}] 预输入发送未确认（{why}）"
                              + ("，且不宜重发，按失败上报" if skip_safe else "，改用稳妥流程"))
            else:
                self._log("debug", f"[{tag}] 预输入未启用（{why}），走稳妥流程")
        # ② 稳妥流程（未走预输入 / 预输入未送达且可安全重发时）
        if not ok and not skip_safe:
            with self._op_lock:
                in_chat = self.xtc.open_chat(contact)
                ok = in_chat and self.xtc.send_message(text)
            if not in_chat:
                self._log("error", f"[{tag}] 未能进入小天才聊天窗口，未发送")
        return ok

    def _push_image_to_xtc(self, img: dict, tag: str = "QQ->小天才") -> tuple[bool, str, bytes, str]:
        """向小天才发送单张图片，返回 `(成功, 失败原因, 图片字节, 扩展名)`。"""
        contact = (self.cfg.get("target") or {}).get("xtc_contact", "")
        if not contact:
            return False, "反向转发需要 config.yaml -> target.xtc_contact", b"", ""
        if not getattr(self.xtc, "supports_send_image", False):
            return False, "当前为 ADB 模式，仅 IM 直连模式支持向手表发送图片", b"", ""

        raw_bytes = b""
        b64 = str(img.get("image_b64") or "").strip()
        url = str(img.get("url") or "").strip()
        ext = str(img.get("ext") or "").strip().lstrip(".").lower()
        if b64:
            import base64
            try:
                raw_bytes = base64.b64decode(b64)
            except Exception as e:  # noqa: BLE001
                return False, f"图片 base64 解码失败: {e}", b"", ""
        if not raw_bytes and not url:
            return False, "图片条目既无 base64 数据也无 URL", b"", ""

        with self._op_lock:
            in_chat = self.xtc.open_chat(contact)
            if not in_chat:
                return False, "未能打开小天才目标会话，未发送图片", raw_bytes, ext
            res = self.xtc.send_image(raw_bytes, url=url, ext=ext)
        if isinstance(res, tuple):
            ok, why = bool(res[0]), str(res[1] or "")
        else:
            ok, why = bool(res), ""
        return ok, why, raw_bytes, ext

    def _do_send_job(self, text: str, user_id: str, group_id: str, request_id: str,
                     images: list[dict] | None = None) -> None:
        """实际执行 QQ->小天才 发送 + 送达确认（工作线程内，按入队顺序）。"""
        text = text or ""
        img_list = [x for x in (images or []) if isinstance(x, dict)]
        # 媒体占位文本（"图片"/"表情X"）不能记：所有照片的文本都是"图片"，
        # 一旦记进回声表，后续每张照片都会被当成"自己发的"而跳过。
        if text and not self._is_media_placeholder(text):
            self.echo.mark(text)
        contact = (self.cfg.get("target") or {}).get("xtc_contact", "")
        if not contact:
            self._log("error", "反向转发需要 config.yaml -> target.xtc_contact")
            return
        self._log("info", f"[QQ->小天才] 开始发送"
                          + (f": {text[:80]!r}" if text else "")
                          + (f"（含 {len(img_list)} 张图片）" if img_list else ""))
        t_all = time.monotonic()

        text_ok = True
        sent = 0
        chunks: list[str] = []
        multi = False
        if text:
            # QQ→手表过去完全没有长度上限：超长消息可能发送失败、或被手表端截断。
            # 现在与命令/AI 回复共用同一个单条上限并自动分条；但一条 QQ 消息最多只发
            # limit*10 字（约 10 条），否则一条长文会刷屏几十条，且失败重试代价过高。
            try:
                chunk_limit = int(getattr(self, "_xtc_max_text_chars", 900) or 900)
            except (TypeError, ValueError):
                chunk_limit = 900
            budget = chunk_limit * 10
            send_text = text
            if len(text) > budget:
                marker = "（过长截断）"
                send_text = text[:max(0, budget - len(marker))] + marker
                self._log("warning", f"[QQ->小天才] 消息过长（{len(text)} 字），"
                                     f"仅发送前 {budget} 字（约 {budget // chunk_limit} 条），"
                                     "余下内容已截断（避免一条消息刷屏几十条）")
            chunks = split_xtc_text(send_text, chunk_limit)
            multi = len(chunks) > 1

        img_sent = 0
        img_errors: list[str] = []
        img_ok = True
        try:
            for idx, chunk in enumerate(chunks, 1):
                # 每段发送前都记回声：手表轮询读回时每一段都不会被当成新消息/命令。
                # 媒体占位文本除外 —— 所有照片的文本都是"图片"，记进回声表会让后续
                # 真实照片被当成"自己发的"而跳过（见函数开头注释）。
                if not self._is_media_placeholder(chunk):
                    self.echo.mark(chunk)
                try:
                    chunk_ok = self._push_text_to_xtc(chunk, tag="QQ->小天才")
                except Exception as e:  # noqa: BLE001 单段发送异常不能让工作线程退出
                    self._log("warning", f"[QQ->小天才] 发送异常"
                                         + (f"（第 {idx}/{len(chunks)} 段）" if multi else "")
                                         + f": {e}")
                    chunk_ok = False
                if not chunk_ok:
                    text_ok = False
                    if multi:
                        self._log("error", f"[QQ->小天才] 第 {idx}/{len(chunks)} 段发送失败，"
                                           f"已成功发送 {sent} 段；剩余段不再发送"
                                           "（避免整条重发造成前文重复）")
                    break
                sent += 1
                # 逐段写长期历史：重启后读回也不会把已发的段当新消息。
                # 单段时与下面的全文 mark 等价（重复 mark 无害）。
                self.history.mark("qq2xtc", chunk)

            if img_list:
                if not getattr(self.xtc, "supports_send_image", False):
                    img_ok = False
                    reason = "当前为 ADB 模式，仅 IM 直连模式支持向手表发送图片"
                    img_errors.append(reason)
                    self._log("warning", f"[QQ->小天才] 已跳过 {len(img_list)} 张图片：{reason}")
                else:
                    import hashlib
                    for idx, img in enumerate(img_list, 1):
                        try:
                            one_ok, why, raw_bytes, ext = self._push_image_to_xtc(img)
                        except Exception as e:  # noqa: BLE001
                            one_ok, why, raw_bytes, ext = False, str(e), b"", ""
                        if one_ok:
                            img_sent += 1
                            # 用内容/URL 哈希写入长期历史防回传，绝不把"图片"写进 echo 表
                            h_seed = raw_bytes or str(img.get("url") or "").encode("utf-8")
                            if h_seed:
                                h = hashlib.sha256(h_seed).hexdigest()[:16]
                                self.history.mark("qq2xtc", "图片", h)
                            self._archive_qq_image(
                                raw_bytes, ext=ext,
                                user_id=user_id, group_id=group_id,
                                text_header=text,
                            )
                        else:
                            img_ok = False
                            if why:
                                img_errors.append(why)
                            self._log("error", f"[QQ->小天才] 第 {idx}/{len(img_list)} 张图片发送失败：{why}")
        finally:
            # 队列里还有待发的就继续让路（_send_pending_ts 不刷新，最长 30 秒兜底）
            self._send_pending = not (self._job_queue.empty() and self._fast_queue.empty())

        ok = text_ok and img_ok
        # 带上总耗时：以后"到底慢在哪一步"看这一行就够了（输入阶段/复核阶段也各有日志）
        self._log("info" if ok else "error",
                  f"[QQ->小天才] {'发送成功' if ok else '发送失败'}"
                  + (f"（共 {sent}/{len(chunks)} 段）" if multi else "")
                  + (f"（图片 {img_sent}/{len(img_list)} 张）" if img_list else "")
                  + f"（总 {time.monotonic() - t_all:.1f}s）"
                  + (f": {text[:80]!r}" if text else ""))
        if text and text_ok:
            # 记录到长期历史：即使重启，这条消息也不会被当作"新消息"转发回 QQ
            self.history.mark("qq2xtc", text)
            self._archive_qq_send(text, user_id=user_id, group_id=group_id)
        # 命令类文本（/小天才 …）的"结果"由命令任务自己写回小天才聊天，
        # 不再向 QQ 发"发送成功"确认，避免误导。
        is_cmd_text = bool(text and self._xtc_cmd_prefix
                           and text.startswith(self._xtc_cmd_prefix))
        if self._confirm_delivery() and (user_id or group_id) and not is_cmd_text:
            summary = text if text else f"[图片 x{len(img_list)}]" if len(img_list) > 1 else "[图片]"
            if img_list and text:
                summary = f"{text} [图片 x{len(img_list)}]" if len(img_list) > 1 else f"{text} [图片]"
            if ok:
                result_msg = "发送成功：" + summary
            elif text and text_ok and img_list and not img_ok:
                err_tip = f"（{img_errors[0]}）" if img_errors else ""
                result_msg = f"文字已发送，图片发送失败{err_tip}：{summary}"
            else:
                err_tip = f"（{img_errors[0]}）" if img_errors else ""
                result_msg = f"发送失败{err_tip}：" + summary
            if request_id:
                try:
                    ok_r = self.forwarder.reply_result(request_id, result_msg)
                    self._log("info" if ok_r else "error",
                              f"[送达确认] {result_msg}（引用+@ 回传{'成功' if ok_r else '失败'}）")
                except Exception as e:  # noqa: BLE001
                    self._log("warning", f"送达确认回传异常: {e}")
            else:
                self._send_confirm(user_id, group_id, result_msg)

    def _archive_qq_image(self, data: bytes, *, ext: str = "jpg",
                          user_id: str = "", group_id: str = "",
                          text_header: str = "") -> None:
        """QQ -> 小天才 图片发送成功后归档到 media_store 与 msg_log。"""
        sender = "QQ"
        m = re.match(r"^\[(\d{2}-\d{2} \d{2}:\d{2})\] \[(.+?)\] ", text_header or "")
        if m:
            sender = m.group(2)
        media_ref = ""
        if data and getattr(self, "media_store", None) is not None:
            try:
                media_ref = self.media_store.save(data, ext or "jpg", kind="image") or ""
            except Exception:  # noqa: BLE001 归档失败不影响主流程
                media_ref = ""
        self.msgs.append("qq", sender, "[图片]",
                         source=self._qq_source(user_id, group_id),
                         source_id=str(group_id or user_id or ""),
                         media=media_ref)

    def _xtc_source(self, contact: str = "") -> str:
        """小天才（手表）侧来源：手表/家长侧在 App 内说的都归这里。

        注意：标签里不要出现 GBK 无法表示的符号（某些 emoji / 特殊符号）——中文 Windows 控制台
        会因此整条日志丢失（utils/logger.py 已做兜底，这里也不主动引入）。
        """
        who = self._display_name(contact) if contact else ""
        return "手表" + (f"-{who}" if who else "")

    @staticmethod
    def _qq_source(user_id: str = "", group_id: str = "") -> str:
        """QQ 侧来源：QQ群 <群号> / QQ私聊 <QQ号>。"""
        if group_id:
            return f"QQ群 {group_id}"
        if user_id:
            return f"QQ私聊 {user_id}"
        return "QQ"

    def _archive_qq_send(self, text: str, user_id: str = "", group_id: str = "") -> None:
        """QQ -> 小天才 发送成功后归档到本地消息库（带来源标签）。
        - 发送的整条消息是插件格式 `[MM-DD HH:MM] [QQ昵称] 内容` -> 拆出昵称与内容；
        - 命令文本（/小天才 …）与系统提示不入库。"""
        m = re.match(r"^\[(\d{2}-\d{2} \d{2}:\d{2})\] \[(.+?)\] (.*)$", text)
        if m:
            sender, content = m.group(2), m.group(3)
        else:
            sender, content = "QQ", text
        content = (content or "").strip()
        if not content:
            return
        if any(content.startswith(p) for p in self._system_msg_prefixes()):
            return
        if self._xtc_cmd_prefix and content.startswith(self._xtc_cmd_prefix):
            return
        self.msgs.append("qq", sender, content,
                         source=self._qq_source(user_id, group_id),
                         source_id=str(group_id or user_id or ""))

    def _confirm_delivery(self) -> bool:
        return bool((self.cfg.get("target") or {}).get("confirm_delivery", True))

    def _send_confirm(self, user_id: str, group_id: str, message: str) -> None:
        """向 QQ 发送方发送送达确认（无 request_id 时的降级路径，走插件 /api/forward）。"""
        try:
            if group_id:
                ok = self.forwarder.send("group", str(group_id), message)
            elif user_id:
                ok = self.forwarder.send("private", str(user_id), message)
            else:
                return
            self._log("info" if ok else "error",
                      f"[送达确认] {message} -> {group_id or user_id}（{'成功' if ok else '失败'}）")
        except Exception as e:  # noqa: BLE001
            self._log("warning", f"送达确认发送异常: {e}")

    def _confirm_xtc_delivery(self, message: str) -> None:
        """小天才消息转发到 QQ 成功后，在小天才聊天内回复「发送成功：<转发内容>」。
        确认消息以"发送成功"开头且为家长侧消息（右侧气泡），读取路径按前缀过滤，不会循环转发。

        这段是**低优先级任务**（见 `_queue_confirm_xtc`）：要往聊天页打字，占界面锁好几秒，
        所以排在用户新发的 QQ 消息后面做；能用预输入就用（~1 秒）。"""
        if not self._confirm_delivery():
            return
        try:
            contact = (self.cfg.get("target") or {}).get("xtc_contact", "")
            # 能用预输入时不必先 dump 一次查"在不在聊天页"（门闩已经保证刚确认过聊天页）
            if not self._blind_send_allowed(contact) and not self.xtc.is_in_chat():
                return  # 不在聊天页就不打扰
            confirm_text = "发送成功：" + message
            self.echo.mark(confirm_text)
            if self._push_text_to_xtc(confirm_text, tag="送达确认"):
                self._log("info", f"[送达确认] 已在小天才聊天回复 {confirm_text}")
            else:
                self._log("warning", f"[送达确认] 未能在小天才聊天回复 {confirm_text}")
        except Exception as e:  # noqa: BLE001
            self._log("debug", f"小天才送达确认跳过: {e}")

