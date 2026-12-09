# -*- coding: utf-8 -*-
"""命令去重与 xtc 命令辅助（原 bridge.py 的一部分，逻辑未改动）。"""
from __future__ import annotations

from .shared import *  # noqa: F401,F403
# 白名单归一与反向链路共用同一份实现：command 侧自己写一套时，字符串写法会被
# 按字符拆开（`allow_from: "10001"` -> ['1','0',...]），`/小天才 提醒` 永远匹配不上群号。
from .reverse import _allow_values
from ..version import about_text


# `/小天才 对话` 的子命令用法（无参数时返回；与帮助列表里的一行互相补充）。
_AI_CHAT_CMD_USAGE = ("用法：/小天才 对话 <内容>\n"
                      "      /小天才 对话 清空    清空 AI 对话上下文\n"
                      "别名：ai / AI；清空也可写 清除 / clear / 重置")


class CommandMixin:
    """命令去重与 xtc 命令辅助"""

    def _load_cmd_done(self) -> None:
        """读取已执行命令身份 (side, text, time_label)。"""
        try:
            data = json.loads(Path(self._cmd_done_file).read_text(encoding="utf-8"))
            if isinstance(data, list):
                # 用 dict 保存并保持插入顺序（旧版是 set）：修剪时要淘汰**最旧**的记录，
                # 而 set 的顺序是任意哈希序，`list(set)[-N:]` 会随机丢掉记录，
                # 包括刚加进去的那条 —— 表现为"已执行过的命令又被执行一遍/重复回复"。
                self._cmd_done = {
                    tuple(x): None for x in data
                    if isinstance(x, list) and len(x) == 3
                }
        except Exception:  # noqa: BLE001 文件缺失/损坏不致命
            self._cmd_done = {}

    def _cmd_done_has(self, side: str, text: str, label: str) -> bool:
        with self._cmd_lock:
            return (side, text, label) in self._cmd_done

    def _cmd_done_add(self, side: str, text: str, label: str) -> None:
        with self._cmd_lock:
            key = (side, text, label)
            # 先删再插：让"刚执行过"的记录排到最新位置，修剪时不会优先淘汰它
            self._cmd_done.pop(key, None)
            self._cmd_done[key] = None
            # 修剪：按插入顺序淘汰**最旧**的（不能用 set，见 _load_cmd_done 的注释）
            while len(self._cmd_done) > 300:
                self._cmd_done.pop(next(iter(self._cmd_done)))
            try:
                Path(self._cmd_done_file).parent.mkdir(parents=True, exist_ok=True)
                tmp = self._cmd_done_file + ".tmp"
                Path(tmp).write_text(
                    json.dumps([list(x) for x in self._cmd_done], ensure_ascii=False),
                    encoding="utf-8")
                Path(tmp).replace(self._cmd_done_file)
            except Exception:  # noqa: BLE001 写盘失败不影响运行
                pass

    def _cmd_effective_label(self, side: str, text: str, time_label: str) -> str:
        """命令身份的**有效**时间标签：本次读不到时沿用最近一次非空标签（B5）。

        机制：命令身份是 (侧, 文本, 时间标签)，标签来自 App **当前屏可见**的日期节点
        （`xiaotiancai/chat.py` 的 `_group_label_for_bubble`）。列表一滚动、组首那个
        日期节点滚出屏幕，同一条命令的标签就从 "16:18" 变成 ""，身份随之变化 ——
        `_cmd_text_handled` / `_cmd_done` 都认不出，同一条命令会被再执行一次
        （用户实测：一次输入 /小天才 帮助，帮助列表回了两遍）。

        语义（有意约定）：
        * 标签非空 -> 更新缓存并作为身份；
        * 标签为空 -> 用缓存里 15 分钟内的最近非空标签（新时间组到来时标签不同，
          仍会执行一次 —— 不会被过度去重）；
        * **从头到尾读不到标签**（缓存里也没有）时身份为空，同组相同命令只执行一次：
          宁可不重复执行，也不要每隔 2 秒把同一条命令重跑一遍。
        * TTL 15 分钟：隔了很久的同一文本更可能是用户重新输入的一条命令，不能
          无限沿用旧标签把它当成"已执行"。
        """
        key = (side, (text or "").strip())
        label = (time_label or "").strip()
        now = time.monotonic()
        with self._cmd_lock:
            memo = self._cmd_label_memo
            ttl = float(getattr(self, "_cmd_label_memo_ttl", 900.0))
            cap = max(1, int(getattr(self, "_cmd_label_memo_cap", 200)))
            if label:
                # 先删再插：让"刚用过的标签"排到最新位置，修剪时不会优先被淘汰
                memo.pop(key, None)
                memo[key] = (label, now)
                while len(memo) > cap:
                    memo.pop(next(iter(memo)))
                return label
            hit = memo.get(key)
            if hit is not None and now - hit[1] <= ttl:
                return hit[0]
            return ""

    def _cmd_text_handled(self, side: str, text: str, time_label: str) -> bool:
        """这条命令（同侧同文本同有效标签）是否已经处理过——轮询时跳过重复触发。"""
        key = (side, (text or "").strip())
        label = self._cmd_effective_label(side, text, time_label)
        with self._cmd_lock:
            # 失败退避窗口内也当作"已处理"：否则轮询会每 2 秒打印一次"收到命令"
            # 却入不了队（`_maybe_xtc_cmd` 会挡掉），日志被刷满。退避到期后这里
            # 重新返回 False，命令自然重试（A6）。
            rec = self._cmd_retries.get(key)
            if rec and time.monotonic() < float(rec.get("next") or 0.0):
                return True
            if self._cmd_seen_text.get(key) == label:
                return True
            return (side, (text or "").strip(), label) in self._cmd_done

    def _maybe_xtc_cmd(self, side: str, text: str, time_label: str) -> None:
        """命令去重入队（手表侧/家长侧输入共用）。

        三层去重，彻底解决"同一条命令被反复执行/反复回复"：
        - pending：已入队未完成 -> 不再重复入队；
        - done（持久化）：身份相同（侧+文本+有效时间标签）-> 不再执行，重启也不重复；
        - **seen_text（会话级）**：同一侧的同一条命令文本，只要有效时间标签没变，
          就不再处理（含"桥接自己发出去的回复/结果"被读回的情况）。
          标签变了说明是用户新输入的一条（哪怕文本一样），仍会执行。
        `_cmd_effective_label` 负责把"日期节点滚出屏幕导致标签为空"折叠回上一次的
        非空标签，否则同一条命令会因身份跳变被再执行一次（B5）。
        """
        label = self._cmd_effective_label(side, text, time_label)
        key = (side, text)
        with self._cmd_lock:
            rec = self._cmd_retries.get(key)
            if rec and time.monotonic() < float(rec.get("next") or 0.0):
                return                       # 失败退避中：本轮不重试
            if text in self._cmd_pending:
                # 仍在队列里/正在执行：同一次输入不重复入队；
                # 若是用户新发的一条（标签变了），把标签更新为新值，
                # 这样执行成功后 done 记录的是最新身份，不会因旧标签被反复触发。
                if label and self._cmd_pending[text][1] != label:
                    self._cmd_pending[text] = (side, label)
                return
            if self._cmd_seen_text.get(key) == label:
                return
            if (side, text, label) in self._cmd_done:
                self._cmd_seen_text[key] = label
                return
            self._cmd_seen_text[key] = label
            if len(self._cmd_seen_text) > 200:
                recent = list(self._cmd_seen_text.items())[-200:]
                self._cmd_seen_text = dict(recent)
            # 登记"已入队"必须与上面的判重**在同一个临界区**内完成。
            # 此前这行写在 with 之外：两个 webhook 线程可能同时通过
            # `text in self._cmd_pending` 检查，于是同一条命令被入队两次、
            # 执行两次（表现为重复 @提醒、历史写两遍）。
            self._cmd_pending[text] = (side, label)
        self._log("info", f"[xtc命令] 收到: {text}")
        self._job_queue.put(("cmd", text))

    def _do_cmd_job(self, text: str) -> bool:
        """执行 xtc 侧命令。返回是否成功回复（失败时调用方复位去重，允许下轮重试）。
        语法错误 / 无法识别的子命令 / 缺参数 -> 一律回复完整帮助列表。"""
        raw = (text or "").strip()
        if not self._xtc_cmd_prefix or not raw.startswith(self._xtc_cmd_prefix):
            return True  # 非命令消息不应到任务里（轮询已过滤）
        rest = raw[len(self._xtc_cmd_prefix):].strip()
        if not rest or rest in ("帮助", "help", "-h", "?"):
            return self._reply_into_xtc(self._xtc_usage())
        sub, _, args = rest.partition(" ")
        sub = sub.strip()
        args = args.strip()
        reply = None
        try:
            if sub in ("历史消息", "history"):
                # 结果由子命令**自己写回聊天**，返回值是"写回是否成功"：
                # 必须原样往上返回，失败才能让工作线程复位重试（A6）。
                return self._settle_cmd_reply(self._cmd_history(args))
            elif sub in ("查看图片", "看图", "image"):
                return self._settle_cmd_reply(self._cmd_view_image(args))
            elif sub.lower() in ("对话", "聊天", "ai"):
                # 入队即算成功（A6）：AI 回复稍后由独立线程异步写回，
                # 不能让命令工作线程在这里等几十秒。
                return self._settle_cmd_reply(self._cmd_ai_chat(args))
            elif sub in ("搜索", "search"):
                reply = self._cmd_search(args)
            elif sub in ("在线人数", "online"):
                reply = self._cmd_online(args)
            elif sub in ("提醒", "remind"):
                reply = self._cmd_remind(args)
            elif sub in ("关于", "about", "版本", "version"):
                reply = about_text()
            else:
                reply = self._xtc_usage()            # 无法识别 -> 帮助列表
        except Exception as e:  # noqa: BLE001
            self._log("warning", f"xtc 命令执行异常: {e}")
            reply = self._xtc_usage()
        if reply is None:
            return True
        return self._reply_into_xtc(reply)

    def _settle_cmd_reply(self, out) -> bool:
        """把子命令的返回值归一成"回复是否成功"。

        `历史消息` / `查看图片` 两个子命令的结果是**自己写回聊天 / 发回 QQ** 的，
        不再走外层 `_reply_into_xtc`，所以它们直接返回 bool（写回是否成功）；
        参数错误时它们仍返回帮助文本（str），这里再用 `_reply_into_xtc` 发出去。
        以前这两个命令一律返回 None、外层当成"已回复"，写回失败也记成 done，
        命令就永久丢了（A6）。
        """
        if isinstance(out, bool):
            return out
        if not out:
            return True
        return bool(self._reply_into_xtc(out))

    def _cmd_history(self, args: str) -> bool | str:
        """参数：[条数] [来源]。

        返回 bool = 结果已写回聊天（True/False = 写回是否成功）；str = 帮助列表（参数错误）。
        """
        n = 20
        source = ""
        parts = (args or "").split()
        if parts:
            if parts[0].isdigit():
                n = int(parts[0])
                if not 1 <= n <= 100:
                    return self._xtc_usage()
                parts = parts[1:]
            else:
                n = 20
            if parts:
                source = " ".join(parts).strip()
        # 已处于工作线程：直接同步执行历史读取任务（结果写入小天才聊天）。
        # 返回值必须是"写回是否成功"：失败时调用方不写 done，下一轮重试。
        return self._do_history_job(n, "", into_chat=True, source=source)

    def _cmd_view_image(self, args: str) -> bool | str:
        """参数：<编码>。

        返回 bool = 已执行（True/False = 回写聊天是否成功）；str = 帮助/参数错误提示。

        编码就是 `/小天才 历史消息` 里图片行尾的 `#xxxxxxxx`（去掉 # 输入）。
        允许只写前几位（唯一命中即可），也接受带 # 的写法。
        """
        code = (args or "").strip().lstrip("#").strip()
        if not code:
            return ("用法：/小天才 查看图片 <编码>\n"
                    "编码在 /小天才 历史消息 的图片行尾（#xxxxxxxx），可直接复制。")
        # 已处于工作线程：直接同步执行（图通过转发器发回 QQ）；
        # 结果回写是否成功如实上报，失败才能重试（A6）。
        return self._do_history_media_job(code, "")

    def _cmd_ai_chat(self, args: str) -> bool | str:
        """参数：<内容> 或 清空。

        返回 True = 已入队（稍后异步回复）；str = 用法/立即错误（由外层写回聊天）。
        """
        text = (args or "").strip()
        if not text:
            return _AI_CHAT_CMD_USAGE
        if text.lower() in ("清空", "清除", "clear", "重置"):
            if self.clear_ai_chat_history():
                return "已清空 AI 对话上下文"
            return "未开启上下文记录"
        out = self.fetch_ai_chat(text)
        if out is None:
            return True          # 已入队：不触发命令重试
        return out

    def _cmd_search(self, args: str) -> str:
        if not args:
            return self._xtc_usage()
        allow_from, allow_groups = self._qq_scope()
        try:
            resp = self.forwarder.qq_search(args, allow_from, allow_groups)
        except Exception as e:  # noqa: BLE001
            self._log("warning", f"QQ 搜索调用异常: {e}")
            resp = None
        if not resp:
            return "QQ 搜索失败：AstrBot 插件未连接（请确认 AstrBot 与插件已运行）"
        if not resp.get("ok"):
            return f"QQ 搜索失败：{resp.get('error') or '未知错误'}"
        people = resp.get("people") or []
        if not people:
            return f"未找到昵称含「{args}」的人（白名单私聊/群聊）"
        now = time.time()
        lines = ["搜索结果："]
        for p in people:
            name = p.get("name") or p.get("qq") or "?"
            qq = p.get("qq") or ""
            if p.get("scope") == "group":
                head = f"群聊 {p.get('session_name') or p.get('session_id')}(群{p.get('session_id')}) {name}(QQ{qq})"
            else:
                head = f"私聊 {name}(QQ{qq})"
            ts = p.get("last_ts")
            if ts:
                try:
                    lines.append(f"{head}：上次发送 {self._fmt_dt(ts)}，距现在 {self._fmt_ago(ts, now)}")
                except Exception:  # noqa: BLE001
                    lines.append(f"{head}：上次发送时间未知")
            else:
                lines.append(f"{head}：未发送过任何消息")
        limit = int((resp.get("limit") or 0) or 0)
        if limit and len(people) >= limit:
            lines.append(f"（结果过多，仅显示前 {limit} 条）")
        return "\n".join(lines)

    def _cmd_online(self, args: str) -> str:
        try:
            minutes = int(args or "")
        except ValueError:
            return self._xtc_usage()
        if not 1 <= minutes <= 60:
            return self._xtc_usage()
        allow_from, allow_groups = self._qq_scope()
        try:
            resp = self.forwarder.qq_online(minutes, allow_from, allow_groups)
        except Exception as e:  # noqa: BLE001
            self._log("warning", f"QQ 在线人数调用异常: {e}")
            resp = None
        if not resp:
            return "在线人数查询失败：AstrBot 插件未连接（请确认 AstrBot 与插件已运行）"
        if not resp.get("ok"):
            return f"在线人数查询失败：{resp.get('error') or '未知错误'}"
        total = int(resp.get("total") or 0)
        lines = [f"在线人数（最近 {minutes} 分钟，白名单QQ会话）：{total} 人"]
        for s in resp.get("sessions") or []:
            if s.get("kind") == "private":
                lines.append(f"私聊：{s.get('count')} 人")
            else:
                sid = s.get("session_id") or ""
                name = s.get("session_name") or sid
                lines.append(f"群聊 {name}({sid})：{s.get('count')} 人")
        return "\n".join(lines)

    def _cmd_remind(self, args: str) -> str:
        parts = args.split(None, 2) if args else []
        if len(parts) < 2 or not (parts[0].isdigit() and parts[1].isdigit()):
            return self._xtc_usage()  # 参数缺失/非数字 -> 帮助列表
        group_id, qq_id = parts[0], parts[1]
        content = parts[2] if len(parts) > 2 else ""
        allow_from, allow_groups = self._qq_scope()
        if group_id not in allow_groups:
            return f"群 {group_id} 不在白名单（webhook.allow_groups），无法提醒"
        try:
            resp = self.forwarder.qq_remind(group_id, qq_id, content)
        except Exception as e:  # noqa: BLE001
            self._log("warning", f"QQ 提醒调用异常: {e}")
            resp = None
        if not resp:
            return "提醒失败：AstrBot 插件未连接（请确认 AstrBot 与插件已运行）"
        if resp.get("ok"):
            return f"已提醒 QQ{qq_id}（群 {group_id}）" + (f"：{content}" if content else "")
        return f"提醒失败：{resp.get('error') or '未知错误'}"

    def _reply_into_xtc(self, text: str) -> bool:
        """把命令结果写进小天才聊天（家长侧消息，转发路径按"自己发的"忽略，不会回传 QQ）。
        实测聊天输入支持换行：多行文本（帮助列表/历史消息等）按原样作为一条消息发送，
        与 QQ 帮助信息的排版一致。

        超长不再截断：按 `xiaotiancai.max_text_chars` 拆成多条，在**同一次**进入目标
        聊天后依次发送。任何一段失败就停（已发出去的段不撤回，也不重发，避免重复），
        返回 False 交给命令层重试。单段时日志与返回值语义与旧实现一致。
        """
        msg = (text or "").strip()
        if not msg:
            return False
        try:
            limit = int(getattr(self, "_xtc_max_text_chars", 900) or 900)
        except (TypeError, ValueError):
            limit = 900
        chunks = split_xtc_text(msg, limit)
        contact = (self.cfg.get("target") or {}).get("xtc_contact", "")
        if not contact:
            self._log("error", "回复小天才需要 config.yaml -> target.xtc_contact")
            return False
        multi = len(chunks) > 1
        sent = 0
        with self._op_lock:
            # **无条件**调用 open_chat（它自带标题校验）。`is_in_chat()` 只说明
            # "停在某个人的聊天窗口"，App 停在「奶奶」聊天里时旧实现会认为已经就位，
            # 把命令结果直接写进**别人的会话**（B3 的遗留入口）。进不去目标聊天就
            # 明确失败返回 False（调用方据此不写 done、留在队列里重试）。
            self.xtc.dismiss_blockers()
            if not self.xtc.open_chat(contact):
                self._log("error", "命令结果写入失败：无法进入小天才聊天窗口"
                                   f"（目标={contact!r}）")
                return False
            for idx, chunk in enumerate(chunks, 1):
                self.echo.mark(chunk)  # 本桥发出的消息，防止（理论上）被读回
                try:
                    ok = self.xtc.send_message(chunk)
                except Exception as e:  # noqa: BLE001
                    self._log("warning",
                              (f"命令结果写入异常（第 {idx}/{len(chunks)} 段）: {e}"
                               if multi else f"命令结果写入异常: {e}"))
                    ok = False
                if not ok:
                    if multi:
                        self._log("error", f"[xtc命令回复] 第 {idx}/{len(chunks)} 段发送失败"
                                           f"（已成功发送 {sent} 段；"
                                           "请检查小天才聊天窗口状态）")
                    else:
                        self._log("error", "[xtc命令回复] 发送失败"
                                           "（请检查小天才聊天窗口状态）")
                    return False
                sent += 1
        if multi:
            self._log("info", f"[xtc命令回复] 已分 {sent} 段发送: {msg[:150]!r}...")
        else:
            self._log("info", f"[xtc命令回复] {msg[:150]!r}...")
        return True

    def _qq_scope(self) -> tuple[list[str], list[str]]:
        """白名单范围：webhook.allow_from（私聊）+ allow_groups（群聊）。

        归一语义与反向链路（reverse.py 的 `qq_sender_allowed`）**完全一致**：
        都用 `reverse._allow_values` —— str/int 是单值（不拆字符）、list 逐项转 str。
        旧实现写的是 `[str(x) for x in (wh.get(...) or [])]`：
        `allow_from: "10001"` 会被拆成 ['1','0','0','0','1']，于是 `/小天才 提醒`
        永远匹配不上群号；写成整数则直接 TypeError（A5）。
        """
        wh = self.cfg.get("webhook") or {}
        if not isinstance(wh, dict):
            # 配置写坏了（例如整段写成了字符串）：按空白名单处理，至少不崩
            return [], []
        allow_from = sorted(_allow_values(wh.get("allow_from"), "allow_from",
                                          self._warn_allow_field_once))
        allow_groups = sorted(_allow_values(wh.get("allow_groups"), "allow_groups",
                                            self._warn_allow_field_once))
        return allow_from, allow_groups

    @staticmethod
    def _fmt_dt(ts) -> str:
        return datetime.fromtimestamp(float(ts)).strftime("%m-%d %H:%M")

    @staticmethod
    def _fmt_ago(ts, now: float | None = None) -> str:
        now = time.time() if now is None else now
        sec = max(0, now - float(ts))
        if sec < 60:
            return "刚刚"
        m = int(sec // 60)
        if m < 60:
            return f"{m} 分钟"
        h = int(m // 60)
        if h < 24:
            return f"{h} 小时"
        return f"{int(h // 24)} 天"

    @staticmethod
    def _login_status_text(status: str) -> str:
        return {
            "already": "已登录",
            "ok": "成功",
            "risk": "需安全验证（请手动完成）",
            "fail": "失败（账号或密码错误等）",
            "timeout": "超时/网络较慢（稍后自动重试）",
            "error": "出错（控件未找到）",
        }.get(status, status)

    def _login_check_loop(self) -> None:
        """检测登录态，未登录则自动账密登录（可被 /小天才 自动登录 关闭）。

        节奏（修复"自动登录不生效"）：
        - 启动后约 5s 立即检测一次；
        - 未登录且配置了账密 -> 立即触发登录，并按结果设置下次可尝试时间；
        - 登录成功 -> 按 login_check_interval（默认 600s）复查；
        - 登录超时/网络问题 -> login_retry_interval（默认 120s）后自动重试；
        - 明确的账号密码错误 -> login_retry_after_fail（默认 1800s）后重试；
        - 触发安全验证 -> login_retry_after_risk（默认 900s）后重试（等用户手动完成）。
        """
        time.sleep(5)  # 等 App 启动稳定，避免误判未登录
        while self.running:
            try:
                if not self._auto_login_enabled:
                    time.sleep(10)
                    continue
                now = time.monotonic()
                if self._login_inflight or now < self._login_not_before:
                    time.sleep(5)
                    continue
                if not self._op_lock.acquire(blocking=False):
                    time.sleep(5)
                    continue
                try:
                    state = self.xtc.login_state(force=True)
                finally:
                    self._op_lock.release()
                action = self._auto_login_decision(state)
                if action == "none":
                    if state == LOGIN_UNKNOWN:
                        # 无法判断（App 不在前台 / 息屏 / 界面无法读取）：**不去登录**，
                        # 只稍后再看。旧实现把这种情况当成"未登录"，于是已登录也报未登录。
                        self._log_once("login_unknown",
                                       "无法确认小天才登录态（App 不在前台或界面暂时无法读取），"
                                       "跳过本轮自动登录")
                        self._login_not_before = now + 60
                    else:
                        if self._pending_login_notify:
                            self._pending_login_notify = False
                            self._notify("小天才已重新登录，桥接继续运行")
                        self._login_not_before = now + self._login_check_interval
                        self._log("debug", "小天才登录态正常")
                    time.sleep(10)
                    continue
                if action == "no_cred":
                    if not self._warned_no_cred:
                        self._warned_no_cred = True
                        self._log("warning",
                                  "检测到小天才未登录，但没有配置账密"
                                  "（config.yaml -> xiaotiancai.login.phone / password）"
                                  "-> 自动登录不会生效，请手动登录或补齐配置")
                    self._login_not_before = now + self._login_check_interval
                    time.sleep(10)
                    continue
                self._log("info", "检测到小天才未登录，触发自动登录（手机号+密码）...")
                self.login_xiaotiancai()
            except Exception as e:  # noqa: BLE001
                self._log("warning", f"自动登录检测异常: {e}")
            time.sleep(5)

    def _auto_login_decision(self, state: str) -> str:
        """根据登录态决定自动登录动作（纯函数，便于测试）：

        - 'logged_in'      -> none（什么都不做）
        - 'unknown'        -> none（**不能**当成未登录，否则会误触发登录流程）
        - 'not_logged_in'  -> login（已配置账密）/ no_cred（未配置账密，提示一次）
        """
        if state in (LOGIN_LOGGED_IN, LOGIN_UNKNOWN):
            return "none"
        phone, password = self._has_credentials()
        return "login" if (phone and password) else "no_cred"

    def _log_once(self, key: str, text: str, interval: float = 600.0) -> None:
        """同类日志按 key 节流（避免每 5 秒重复输出）。

        `_log_seen` 的 key 含消息文本片段（如 `stale:<文本前 16 字>`）与失败原因，
        长期运行时条目只增不减 —— 每小时几百条新文本就能让它缓慢爬升，
        属于无界内存增长。这里按容量淘汰最久未触发的条目。
        """
        now = time.monotonic()
        if now - self._log_seen.get(key, float("-inf")) < interval:
            return
        self._log_seen[key] = now
        if len(self._log_seen) > 200:
            # 保留最近触发的 200 条：节流只关心"刚刚打过没有"，历史条目无用
            keep = sorted(self._log_seen.items(), key=lambda kv: kv[1])[-200:]
            self._log_seen = dict(keep)
        self._log("info", text)

    def _log_state(self, state: str) -> None:
        """状态变化时记一条 INFO；长时间停在非聊天状态则每 10 分钟提醒一次。

        目的：日志里能一眼看出"当时到底处于什么状态"，而不是满屏重复的失败告警
        （用户反馈"不能判断当前状态，还频繁提示找不到联系人"）。
        """
        text = self.xtc.STATE_TEXT.get(state, state)
        if state != self._last_state:
            self._last_state = state
            self._log("info", f"小天才状态: {text}")
            # 从现在起算 10 分钟，避免"状态没变"时立刻又提醒一次
            self._log_seen[f"stuck:{state}"] = time.monotonic()
            return
        if state not in (self.xtc.STATE_CHAT,):
            self._log_once(f"stuck:{state}", f"小天才状态持续为「{text}」", interval=600.0)

    def _notify_once(self, key: str, text: str, interval: float = 600.0) -> None:
        """同一类通知在 interval 秒内只发一次（避免重复输出）。"""
        now = time.monotonic()
        if now - self._notify_seen.get(key, float("-inf")) < interval:
            self._log("debug", f"[通知去重] {text}")
            return
        self._notify_seen[key] = now
        self._notify(text)

    def _notify(self, text: str) -> None:
        """发送登录相关通知到 QQ（target.notify_qq，缺省用 qq_private 第一个）。"""
        target = self._notify_target()
        if not target:
            self._log("info", f"[通知占位] {text}")
            return
        try:
            ok = self.forwarder.send("private", target, text)
            if ok:
                self._log("info", f"[通知] private:{target} <- {text}")
            else:
                self._log("error", f"[通知失败] private:{target} <- {text}")
        except Exception as e:  # noqa: BLE001
            self._log("error", f"通知发送异常: {e}")

    def _notify_target(self) -> str:
        t = self.cfg.get("target") or {}
        v = t.get("notify_qq")
        if v:
            return str(v[0]) if isinstance(v, (list, tuple)) else str(v)
        for mtype, tid in self._qq_targets():
            if mtype == "private":
                return tid
        return ""

    def _log(self, level: str, msg: str) -> None:
        if self.logger is None:
            return
        getattr(self.logger, level, self.logger.info)(msg)

