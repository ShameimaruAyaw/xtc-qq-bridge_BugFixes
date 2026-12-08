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
        self._ai_max_reply = self._ai_cfg_int(cfg, "max_reply_chars", 900, 1, 4000)
        sid = str(cfg.get("session_id") or "").strip()
        self._ai_session_id = sid or self._AI_DEFAULT_SESSION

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
                           f"contexts={len(contexts)} timeout={self._ai_timeout:.0f}s")
        try:
            resp = self._ai_client.ai_chat(
                text,
                session_id=self._ai_session_id,
                contexts=contexts,
                timeout=self._ai_timeout)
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
        reply = str(resp.get("reply") or "").strip()
        if not reply:
            self._log("error", f"[AI对话] 失败：AI 回复为空（用时 {elapsed:.1f}s）")
            self._reply_ai_text("AI 对话失败：AI 回复为空")
            return
        if len(reply) > self._ai_max_reply:
            # 聊天输入框本身也有上限（_reply_into_xtc 的 900 字），先按配置截断并说明来源，
            # 避免用户以为 AI 只说了半句话。
            reply = reply[:self._ai_max_reply] + "（回复过长，已截断）"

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
        """把 AI 结果写回小天才聊天；失败隔 2 秒重试一次，仍失败只记 error。"""
        ok = False
        try:
            ok = bool(self._reply_into_xtc(text))
        except Exception as e:  # noqa: BLE001 发送异常不能让工作线程死掉
            self._log("warning", f"[AI对话] 写回聊天异常: {e}")
        if ok:
            return True
        self._log("warning", "[AI对话] 写回聊天失败，2 秒后重试一次")
        time.sleep(2)
        try:
            ok = bool(self._reply_into_xtc(text))
        except Exception as e:  # noqa: BLE001
            self._log("warning", f"[AI对话] 重试写回聊天异常: {e}")
            ok = False
        if not ok:
            self._log("error", "[AI对话] 回复写入小天才聊天失败（已重试一次）")
        return ok
