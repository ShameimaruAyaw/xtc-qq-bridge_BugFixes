# -*- coding: utf-8 -*-
"""AI 对话上下文历史（AIChatHistory）。

为什么单独一个模块：AI 对话上下文的生命周期与消息库/去重表不同——它只在
`ai_chat.enabled` 且 `forward.mode=plugin` 时使用，容量很小，并且可以整体关闭。
独立实现让 `ai_chat.history: false` 真正做到**不创建、不读取**
`data/ai_chat_history.json`（IM 模式按账号隔离到 `data/accounts/<账号键>/`），
而不是建好对象再绕过。

存储格式（便于人工查看/迁移）：

    {"version": 1,
     "sessions": {"<session_id>": [
         {"role": "user", "content": "...", "ts": 123.4},
         {"role": "assistant", "content": "...", "ts": 123.5}
     ]}}

并发：命令线程（清空）与 AI 工作线程（读写）都会访问，所有入口共用同一把
Lock；落盘沿用仓库既有做法——**唯一临时文件 + os.replace**（见
utils/deduplicate.py），读者永远看到完整快照，不会读到写了一半的 JSON。
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path

_FORMAT_VERSION = 1
# 硬容量保护：即使配置写错/被改大，也不会让一个 JSON 文件无限增长。
_MAX_MESSAGES_PER_SESSION = 200
_MAX_SESSIONS = 20


class AIChatHistory:
    """按会话保存的 AI 对话上下文（线程安全、懒加载、原子落盘）。"""

    def __init__(self, path: str = "", max_messages: int = 20, logger=None):
        self._path = str(path or "")
        self._logger = logger
        self._lock = threading.Lock()
        self._sessions: dict[str, list[dict]] = {}
        self._loaded = False
        self._dirty = False
        self.last_error = ""
        try:
            self.max_messages = max(1, min(int(max_messages), _MAX_MESSAGES_PER_SESSION))
        except (TypeError, ValueError):
            self.max_messages = 20

    # ------------------------------------------------------------------ 日志
    def _log(self, level: str, msg: str) -> None:
        if self._logger is None:
            return
        getattr(self._logger, level, self._logger.info)(msg)

    # ------------------------------------------------------------------ 读写
    def _load_locked(self) -> None:
        """首次访问时从磁盘读一次；文件不存在/损坏都不影响主流程。"""
        if self._loaded:
            return
        self._loaded = True
        if not self._path:
            return
        try:
            raw = Path(self._path).read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except OSError as e:  # 权限/ACL 等：按空历史运行，但保留错误信息
            self.last_error = f"{type(e).__name__}: {e}"
            self._log("warning", f"AI 对话历史读取失败（按空历史运行）: {e}")
            return
        try:
            obj = json.loads(raw) if raw.strip() else {}
        except ValueError as e:
            # 内容损坏：改名隔离，避免下一次写入把唯一一份旧数据直接覆盖掉。
            self._quarantine_locked(str(e))
            return
        sessions = obj.get("sessions") if isinstance(obj, dict) else None
        if not isinstance(sessions, dict):
            return
        loaded: dict[str, list[dict]] = {}
        for sid, rows in sessions.items():
            if not isinstance(rows, list):
                continue
            clean: list[dict] = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                role = str(row.get("role") or "").strip()
                content = row.get("content")
                if not role or content is None:
                    continue
                try:
                    ts = float(row.get("ts") or 0.0)
                except (TypeError, ValueError):
                    ts = 0.0
                clean.append({"role": role, "content": str(content), "ts": ts})
            if clean:
                loaded[str(sid)] = clean[-_MAX_MESSAGES_PER_SESSION:]
        # 只保留最近的若干个会话（dict 插入顺序 = 落盘顺序）
        if len(loaded) > _MAX_SESSIONS:
            loaded = dict(list(loaded.items())[-_MAX_SESSIONS:])
        self._sessions = loaded

    def _quarantine_locked(self, why: str) -> None:
        try:
            bad = f"{self._path}.corrupt-{int(time.time())}"
            os.replace(self._path, bad)
            self._log("warning", f"AI 对话历史内容损坏（{why}），已隔离到 {bad}")
        except OSError as e:
            self._log("warning", f"AI 对话历史内容损坏（{why}），隔离失败: {e}")

    def _save_locked(self) -> bool:
        """把内存快照原子写入磁盘；失败只记日志（下一次 flush 会重试）。"""
        if not self._path:
            return False
        tmp = ""
        try:
            Path(self._path).parent.mkdir(parents=True, exist_ok=True)
            tmp = f"{self._path}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
            payload = {"version": _FORMAT_VERSION, "sessions": self._sessions}
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
            os.replace(tmp, self._path)  # 原子替换：读者不会读到半个文件
            tmp = ""
            self._dirty = False
            self.last_error = ""
            return True
        except Exception as e:  # noqa: BLE001 写盘失败不致命
            self.last_error = f"{type(e).__name__}: {e}"
            self._log("warning", f"AI 对话历史写入失败: {e}")
            if tmp:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            return False

    # ------------------------------------------------------------------ 对外接口
    def recent(self, session_id: str, limit: int | None = None) -> list[dict]:
        """返回该会话最近 limit 条上下文（只含 role/content，供插件请求体直接用）。"""
        sid = str(session_id or "").strip()
        if not sid:
            return []
        try:
            n = int(limit)
        except (TypeError, ValueError):
            n = self.max_messages
        n = max(0, min(n, _MAX_MESSAGES_PER_SESSION))
        if n == 0:
            return []
        with self._lock:
            self._load_locked()
            rows = self._sessions.get(sid) or []
            return [{"role": r["role"], "content": r["content"]} for r in rows[-n:]]

    def append(self, session_id: str, role: str, content: str,
               ts: float | None = None) -> None:
        """追加一条消息并按上限裁剪；成功/失败都落盘（失败保留脏标记）。"""
        sid = str(session_id or "").strip()
        role = str(role or "").strip()
        if not sid or not role or content is None:
            return
        try:
            when = time.time() if ts is None else float(ts)
        except (TypeError, ValueError):
            when = time.time()
        with self._lock:
            self._load_locked()
            # 先删再插：把刚用过的会话移到末尾，会话数超限时淘汰最久未使用的。
            rows = self._sessions.pop(sid, [])
            rows.append({"role": role, "content": str(content), "ts": when})
            cap = min(self.max_messages, _MAX_MESSAGES_PER_SESSION)
            if len(rows) > cap:
                rows = rows[-cap:]
            self._sessions[sid] = rows
            while len(self._sessions) > _MAX_SESSIONS:
                self._sessions.pop(next(iter(self._sessions)))
            self._dirty = True
            # 对话频率很低，直接落盘比"节流 + 依赖退出时 flush"更不容易丢上下文。
            self._save_locked()

    def clear(self, session_id: str | None = None) -> bool:
        """清空指定会话；session_id 为 None 时清空全部。返回是否真的删了东西。"""
        with self._lock:
            self._load_locked()
            if session_id is None:
                changed = bool(self._sessions)
                self._sessions.clear()
            else:
                changed = self._sessions.pop(str(session_id).strip(), None) is not None
            if changed:
                self._dirty = True
                self._save_locked()
            return changed

    def flush(self) -> bool:
        """立即把脏数据落盘（stop()/测试显式调用）；没有脏数据时是空操作。"""
        with self._lock:
            self._load_locked()
            if not self._dirty:
                return True
            return self._save_locked()
