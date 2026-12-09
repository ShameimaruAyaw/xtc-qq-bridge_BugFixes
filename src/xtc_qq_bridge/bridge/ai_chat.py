# -*- coding: utf-8 -*-
"""小天才端与 AstrBot AI 对话（桥接侧）。

为什么单独一个 mixin + 独立线程：
* AI 请求可能要等几十秒（模型思考 + 插件转发），绝不能占用发送/命令工作线程，
  否则用户发到手表的消息会排在 AI 回复后面；
* 上下文记录是可选的，关闭时连 `ai_chat_history.json` 都不应创建
  （落盘位置由 `runtime_paths.data_path()` 决定，IM 模式下按账号隔离到
  `data/accounts/<账号键>/`）；
* 失败（插件未就绪、超时、回复为空）只回一句错误给手表，线程必须继续活下去。
"""
from __future__ import annotations

from .shared import *  # noqa: F401,F403
from ..ai_history import AIChatHistory
from ..plugin_client import PluginClient


class AIChatMixin:
    """小天才聊天里的 `/小天才 对话 <内容>`：把问题交给 AstrBot 的 AI。"""

    _AI_DEFAULT_SESSION = "xtc-watch-ai"
    _AI_QUEUE_SIZE = 8              # 有界：连续提问时最多排队 8 条
    _AI_HISTORY_FILE = "ai_chat_history.json"

    # ------------------------------------------------------------------ 配置与生命周期
    @staticmethod
    def _ai_cfg_bool(cfg: dict, key: str, default: bool) -> bool:
        value = cfg.get(key, default)
        if isinstance(value, str):
            return value.strip().lower() not in ("", "0", "false", "no", "off")
        return bool(value)

    @staticmethod
    def _ai_cfg_int(cfg: dict, key: str, default: int, low: int, high: int) -> int:
        try:
            value = int(cfg.get(key, default))
        except (TypeError, ValueError):
            value = int(default)
        return max(low, min(value, high))

    @staticmethod
    def _ai_cfg_float(cfg: dict, key: str, default: float,
                      low: float, high: float) -> float:
        try:
            value = float(cfg.get(key, default))
        except (TypeError, ValueError):
            value = float(default)
        return max(low, min(value, high))

    def _init_ai_chat(self) -> None:
        """读配置并准备队列/线程状态（core.__init__ 末尾调用，不启动线程）。"""
        raw = self.cfg.get("ai_chat") if isinstance(self.cfg, dict) else None
        cfg = raw if isinstance(raw, dict) else {}
        # 默认开启；配置写坏时按默认值继续，不让整个桥接启动失败。
        self._ai_enabled = self._ai_cfg_bool(cfg, "enabled", True)
        self._ai_history_enabled = self._ai_cfg_bool(cfg, "history", True)
        self._ai_history_max = self._ai_cfg_int(cfg, "history_max_messages", 20, 1, 200)
        self._ai_timeout = self._ai_cfg_float(cfg, "timeout", 60.0, 5.0, 120.0)
        # 语义是「一次 AI 回复的总字数上限」：超出后截断并说明，写回手表时再由
        # `_reply_ai_text` 按单条上限分条。默认 1800 = 默认单条 900 的两条。
        self._ai_max_reply = self._ai_cfg_int(cfg, "max_reply_chars", 1800, 1, 8000)
        sid = str(cfg.get("session_id") or "").strip()
        self._ai_session_id = sid or self._AI_DEFAULT_SESSION
        # AstrBot 人格：名称或 ID，留空 = AstrBot 配置的默认人格。
        # 桥接不做任何校验，原样交给插件解析（人格在 AstrBot 侧，桥接看不到列表）。
        self._ai_persona = str(cfg.get("persona") or "").strip()
        # 可选的补充渠道说明，追加到自动生成的渠道上下文末尾。
        self._ai_channel_hint = str(cfg.get("channel_hint") or "").strip()
        self._ai_channel_context = self._build_ai_channel_context()

        fwd = self.cfg.get("forward") if isinstance(self.cfg, dict) else None
        fwd = fwd if isinstance(fwd, dict) else {}
        # 这里不调用 normalize_forward_mode：load_config 已经校验过，直接读配置的
        # 旧/手写场景应当容错（写错模式只让 AI 不可用，而不是在构造桥接时 SystemExit）。
        mode = str(fwd.get("mode") or "log").strip()
        plugin = fwd.get("plugin")
        plugin = plugin if isinstance(plugin, dict) else {}

        self._ai_client = None
        self._ai_history = None
        plugin_mode = self._ai_enabled and mode == "plugin"
        if plugin_mode:
            try:
                self._ai_client = PluginClient(
                    base_url=str(plugin.get("base_url") or "http://127.0.0.1:11452"),
                    token=plugin.get("token", ""))
            except Exception as e:  # noqa: BLE001 配置写坏只禁用 AI，不影响桥接主链路
                self._log("warning", f"AI 对话客户端初始化失败（对话命令不可用）: {e}")
            if self._ai_history_enabled:
                try:
                    # 只建对象不读盘：AIChatHistory 懒加载，history=false 时根本不会走到这里。
                    self._ai_history = AIChatHistory(
                        path=str(runtime_paths.data_path(self._AI_HISTORY_FILE)),
                        max_messages=self._ai_history_max,
                        logger=self.logger)
                except Exception as e:  # noqa: BLE001 历史不可用只影响上下文
                    self._log("warning", f"AI 对话历史初始化失败（按无上下文运行）: {e}")

        self._ai_queue: queue.Queue = queue.Queue(maxsize=self._AI_QUEUE_SIZE)
        self._ai_lock = threading.Lock()
        self._ai_stop = threading.Event()
        self._ai_thread: threading.Thread | None = None

    def _start_ai_chat(self) -> None:
        """启动单 daemon 工作线程（core.start() 调用）。"""
        if not self._ai_enabled or self._ai_client is None:
            return
        with self._ai_lock:
            if self._ai_thread is not None and self._ai_thread.is_alive():
                return
            self._ai_stop.clear()
            self._ai_thread = threading.Thread(target=self._ai_chat_worker,
                                               name="xtc-ai-chat", daemon=True)
            self._ai_thread.start()
        self._log("info", "[AI对话] 线程已启动（上下文记录："
                         + ("开" if self._ai_history is not None else "关")
                         + f"，超时 {self._ai_timeout:.0f}s）")

    def _stop_ai_chat(self) -> None:
        """停止工作线程并落盘上下文（core.stop() 里、flush 之前调用）。"""
        self._ai_stop.set()
        thread = self._ai_thread
        if thread is not None and thread.is_alive():
            try:
                self._ai_queue.put_nowait(None)   # 哨兵：让线程立刻从 get() 返回
            except queue.Full:
                pass                              # 队列满时线程处理完当前任务会看停止标志
            thread.join(timeout=5)
            if thread.is_alive():
                self._log("warning", "[AI对话] 停止超时（请求可能仍在等插件），"
                                     "线程将随进程退出")
        self._ai_thread = None
        # 无论 join 是否成功都要落盘：AI 回复是低频数据，丢了上下文会让下一轮回答失忆。
        hist = self._ai_history
        if hist is not None:
            try:
                hist.flush()
            except Exception as e:  # noqa: BLE001 退出路径不能因为落盘失败而中断
                self._log("warning", f"[AI对话] 上下文落盘失败: {e}")

    # ------------------------------------------------------------------ 命令入口
    def fetch_ai_chat(self, text: str) -> str | None:
        """把问题放入 AI 队列。

        返回 None = 已入队（稍后由工作线程把回复写回聊天）；
        返回 str  = 可立即回复给用户的错误文本（未开启/不可用/队列满）。
        """
        msg = str(text or "").strip()
        if not msg:
            return "用法：/小天才 对话 <内容>"
        if not getattr(self, "_ai_enabled", False):
            return "AI 对话未开启（config.yaml -> ai_chat.enabled: true 可开启）"
        if getattr(self, "_ai_client", None) is None:
            return "AI 对话不可用：需要 forward.mode: plugin，且 AstrBot 插件已运行"
        try:
            self._ai_queue.put_nowait(msg)
        except queue.Full:
            self._log("warning", "[AI对话] 队列已满，拒绝新问题")
            return "AI 对话正忙，请稍后再试"
        return None

    def clear_ai_chat_history(self) -> bool:
        """清空当前会话上下文；返回是否开启了上下文记录。"""
        hist = getattr(self, "_ai_history", None)
        if hist is None:
            return False
        try:
            # 与命令线程串行：清空后立刻落盘，避免刚清完又被工作线程写回旧内容。
            with self._ai_lock:
                hist.clear(self._ai_session_id)
                hist.flush()
        except Exception as e:  # noqa: BLE001 清空失败只记日志
            self._log("warning", f"[AI对话] 清空上下文失败: {e}")
        return True

    # ------------------------------------------------------------------ 工作线程
    def _ai_chat_worker(self) -> None:
        """单线程串行处理 AI 请求；任何一条出错都不能让线程退出。"""
        while not self._ai_stop.is_set():
            try:
                item = self._ai_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                if item is None:
                    break
                self._handle_ai_chat(str(item))
            except Exception as e:  # noqa: BLE001 兜底：线程必须继续服务后续问题
                self._log("error", f"[AI对话] 任务处理异常: {type(e).__name__}: {e}")
            finally:
                try:
                    self._ai_queue.task_done()
                except ValueError:  # noqa: BLE001 理论上不会发生
                    pass

    def _handle_ai_chat(self, text: str) -> None:
        """执行一轮 AI 请求：读上下文 -> 调插件 -> 记历史 -> 写回小天才聊天。"""
        started = time.monotonic()
        self._log("info", f"[AI对话] 收到问题: {text[:80]!r}")
        hist = getattr(self, "_ai_history", None)
        contexts: list[dict] = []
        if hist is not None:
            try:
                contexts = hist.recent(self._ai_session_id, self._ai_history_max)
            except Exception as e:  # noqa: BLE001 历史读失败按无上下文继续
                self._log("warning", f"[AI对话] 读取上下文失败（按无上下文继续）: {e}")
        self._log("debug", f"[AI对话] 请求插件: session={self._ai_session_id!r} "
                           f"contexts={len(contexts)} timeout={self._ai_timeout:.0f}s "
                           f"persona={self._ai_persona!r}")
        try:
            resp = self._ai_client.ai_chat(
                text,
                session_id=self._ai_session_id,
                contexts=contexts,
                timeout=self._ai_timeout,
                persona=self._ai_persona,
                channel_context=self._ai_channel_context)
        except TypeError:
            # 兼容旧插件客户端/第三方实现：没有 persona/channel_context 参数时
            # 退回旧调用，AI 至少能用（只是拿不到人格与渠道说明）。
            self._log("warning", "[AI对话] 插件客户端不支持 persona/channel_context，"
                                 "已退回旧请求格式")
            try:
                resp = self._ai_client.ai_chat(
                    text,
                    session_id=self._ai_session_id,
                    contexts=contexts,
                    timeout=self._ai_timeout)
            except Exception as e:  # noqa: BLE001
                self._log("error", f"[AI对话] 请求插件异常: {type(e).__name__}: {e}")
                resp = None
        except Exception as e:  # noqa: BLE001 客户端异常按"连不上插件"处理
            self._log("error", f"[AI对话] 请求插件异常: {type(e).__name__}: {e}")
            resp = None
        elapsed = time.monotonic() - started
        if self._ai_stop.is_set():
            return                              # 正在退出：不再写聊天/历史

        if not isinstance(resp, dict):
            reason = "插件无响应（连不上或超时，请确认 AstrBot 与插件已运行）"
            self._log("error", f"[AI对话] 失败：{reason}（用时 {elapsed:.1f}s）")
            self._reply_ai_text(f"AI 对话失败：{reason}")
            return
        if not resp.get("ok"):
            reason = str(resp.get("error") or "").strip() or "插件返回失败"
            self._log("error", f"[AI对话] 失败：{reason}（用时 {elapsed:.1f}s）")
            self._reply_ai_text(f"AI 对话失败：{reason}")
            return
        used_persona = str(resp.get("persona") or "").strip()
        if used_persona:
            # 插件知道自己实际用了哪个人格（名称或 ID）；桥接只负责记一行日志。
            self._log("info", f"[AI对话] 使用人格: {used_persona}")
        reply = str(resp.get("reply") or "").strip()
        if not reply:
            self._log("error", f"[AI对话] 失败：AI 回复为空（用时 {elapsed:.1f}s）")
            self._reply_ai_text("AI 对话失败：AI 回复为空")
            return
        if len(reply) > self._ai_max_reply:
            # `_ai_max_reply` 是**总字数上限**（默认 1800）；这里先截断并说明，
            # 写回手表时再由 `_reply_ai_text` 按单条上限分条发送。
            marker = "（回复过长，已截断）"
            keep = self._ai_max_reply - len(marker)
            if keep > 0:
                reply = reply[:keep] + marker
            else:
                # 上限比说明文字还短：只留截断后的正文，保证不超过配置的上限
                reply = reply[:self._ai_max_reply]

        # 只有成功才写历史：失败/空回复不应该污染下一轮的上下文。
        if hist is not None and not self._ai_stop.is_set():
            try:
                hist.append(self._ai_session_id, "user", text)
                hist.append(self._ai_session_id, "assistant", reply)
            except Exception as e:  # noqa: BLE001 历史写失败不影响本次回复
                self._log("warning", f"[AI对话] 上下文写入失败: {e}")

        self._log("info", f"[AI对话] 成功（用时 {elapsed:.1f}s，回复 {len(reply)} 字）")
        self._reply_ai_text(reply)

    def _reply_ai_text(self, text: str) -> bool:
        """把 AI 结果写回小天才聊天：按单条上限分条，每段各自重试一次。

        为什么不是整段重试：第 2 段失败时重发第 1 段会让用户看到前文重复，
        所以逐段发送、逐段重试（失败段只重试自己）；某段仍失败就停，后续段不再发。
        """
        try:
            limit = int(getattr(self, "_xtc_max_text_chars", 900) or 900)
        except (TypeError, ValueError):
            limit = 900
        chunks = split_xtc_text(str(text or ""), limit)
        if not chunks:
            self._log("warning", "[AI对话] 回复为空，未写回聊天")
            return False
        total = len(chunks)
        for idx, chunk in enumerate(chunks, 1):
            ok = False
            try:
                ok = bool(self._reply_into_xtc(chunk))
            except Exception as e:  # noqa: BLE001 发送异常不能让工作线程死掉
                self._log("warning", f"[AI对话] 写回聊天异常"
                                     + (f"（第 {idx}/{total} 段）" if total > 1 else "")
                                     + f": {e}")
            if not ok:
                self._log("warning", f"[AI对话] 写回聊天失败"
                                     + (f"（第 {idx}/{total} 段）" if total > 1 else "")
                                     + "，2 秒后重试一次")
                time.sleep(2)
                try:
                    ok = bool(self._reply_into_xtc(chunk))
                except Exception as e:  # noqa: BLE001
                    self._log("warning", f"[AI对话] 重试写回聊天异常"
                                         + (f"（第 {idx}/{total} 段）" if total > 1 else "")
                                         + f": {e}")
                    ok = False
            if not ok:
                self._log("error", f"[AI对话] 第 {idx}/{total} 段回复写入小天才聊天失败"
                                   "（已重试一次），后续段不再发送")
                return False
        return True

    # ------------------------------------------------------------------ 渠道上下文
    @staticmethod
    def _ctx_id_values(value, cap: int = 10) -> list[str]:
        """把配置里的号码字段归一成去重字符串列表（str/int/列表都接受，最多 cap 个）。

        只用于给 AI 的渠道说明：写错类型时宁可少列几个号，也不让整段上下文生成失败。
        """
        if value is None:
            return []
        if isinstance(value, str):
            items = [value]
        elif isinstance(value, (list, tuple)):
            items = list(value)
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            items = [value]
        else:
            return []
        out: list[str] = []
        for item in items:
            s = str(item).strip()
            if s and s not in out:
                out.append(s)
                if len(out) >= cap:
                    break
        return out

    def _build_ai_channel_context(self) -> str:
        """生成给模型的渠道说明，回答"小天才端为什么不知道 QQ 群号"这类问题。

        背景：小天才聊天里的 AI 请求走的是 QQ 机器人插件，但用户是在手表上打字。
        模型很容易把上下文当成 QQ 群聊、去读 QQ 会话或编造群号；这里明确告诉它
        当前渠道、已知的 QQ 目标（配置里的转发目标与白名单）以及 QQ 专属能力的边界。
        总长控制在 800 字以内（极端配置下逐步压缩号码列表，别把系统提示撑爆）。
        """
        cfg = self.cfg if isinstance(self.cfg, dict) else {}
        target = cfg.get("target")
        target = target if isinstance(target, dict) else {}
        webhook = cfg.get("webhook")
        webhook = webhook if isinstance(webhook, dict) else {}
        contact = str(target.get("xtc_contact") or "").strip()
        # 四个来源各最多列 10 个；去重是为了同一号码同时出现在目标与白名单时不重复。
        groups_def = [
            ("QQ 私聊目标", self._ctx_id_values(target.get("qq_private"))),
            ("QQ 群目标", self._ctx_id_values(target.get("qq_group"))),
            ("接收白名单私聊号", self._ctx_id_values(webhook.get("allow_from"))),
            ("接收白名单群号", self._ctx_id_values(webhook.get("allow_groups"))),
        ]
        hint = str(getattr(self, "_ai_channel_hint", "") or "").strip()
        if len(hint) > 200:
            # 补充说明过长时只留前 200 字：整段上下文有 800 字硬上限，
            # 不能为了一句自定义说明把渠道边界与号码列表挤掉。
            hint = hint[:199] + "…"
        header = ("渠道说明：本次对话来自小天才手表 App 的聊天窗口"
                  + (f"（对话对象昵称：{contact}）" if contact else "")
                  + "，不是 QQ 群聊或 QQ 私聊。")
        guidance = ("QQ 专属能力（读取 QQ 会话上下文、按群号 @ 提醒、查询其它群信息等）"
                    "在小天才端不可用；被问到时应说明该限制，并建议到 QQ 端操作；"
                    "若问的是上面已列出的号码，可直接如实回答。")
        # 极端配置（四个列表都填满且号码很长）可能超过 800 字：按 10 -> 5 -> 3 -> 1
        # 逐级压缩号码列表，优先保住渠道身份、能力边界与补充说明。
        text = ""
        for cap in (10, 5, 3, 1):
            lines = [header]
            known: list[str] = []
            for label, values in groups_def:
                if not values:
                    continue
                shown = "、".join(values[:cap])
                if len(values) > cap:
                    shown += "…"
                known.append(f"{label}：{shown}")
            if known:
                lines.append("桥接已配置的已知 QQ 目标：")
                lines.extend(known)
            else:
                lines.append("桥接未配置已知 QQ 目标，请勿编造 QQ 群号或私聊号。")
            lines.append(guidance)
            if hint:
                lines.append("补充说明：" + hint)
            text = "\n".join(lines)
            if len(text) <= 800:
                return text
        return text[:800]
