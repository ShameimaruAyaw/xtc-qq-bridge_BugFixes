# -*- coding: utf-8 -*-
"""AstrBot 插件客户端（替代 HTTP API）：把消息 POST 到 AstrBot 插件在本机暴露的
端点 /api/forward。纯标准库（urllib），无需 requests。

注意：AstrBot 插件尚未就绪时，config.yaml 的 forward.mode 保持 "log"；
插件就绪后改为 "plugin" 并填写 base_url / token。

**超时说明**：插件要等 QQ 侧真实发送结果才回包（避免"假成功"），最长 30 秒；
所以这里的超时必须比它长——早先默认 10 秒，会把"发得慢但成功"误判成失败
（桥接还会因此重试，造成重复消息）。
"""
from __future__ import annotations

import json
import socket
import urllib.error
import urllib.parse
import urllib.request


def _auth_request(base_url: str, path: str, token: str,
                  headers: dict | None = None) -> tuple[str, dict]:
    """拼出带鉴权的请求 URL 与请求头（token 为空时不加任何鉴权信息）。

    为什么不能无脑塞进 `X-Bridge-Token` 头：HTTP 头只能按 latin-1 编码，
    token 含中文/emoji 时 `urllib` 会抛 `UnicodeEncodeError` —— 客户端直接
    崩在组包阶段，watch 线程重试也救不回来，`/api/result` 回执全丢。
    这种情况下改走 `?access_token=<percent-encoded>`：桥接侧 qq_webhook.py
    与插件 _auth 都同时接受请求头与查询参数（且都是**请求头优先**），两端
    约定一致。ASCII / latin-1 token 的行为保持原样（仍走请求头）。
    """
    headers = dict(headers or {})
    token = str(token or "")
    url = base_url + path
    if not token:
        return url, headers
    try:
        token.encode("latin-1")
    except UnicodeEncodeError:
        sep = "&" if "?" in url else "?"
        return url + sep + "access_token=" + urllib.parse.quote(token, safe=""), headers
    headers["X-Bridge-Token"] = token
    return url, headers


class PluginClient:
    def __init__(self, base_url: str = "http://127.0.0.1:11452", token: str = "",
                 timeout: float = 35.0):
        # 强制类型转换：config.yaml 里写成 `token:`（YAML null）或没加引号时，
        # 传进来的可能是 None / 数字。旧实现直接把 token 塞进请求头，urllib 会抛
        # `TypeError: expected string or bytes-like object, got 'NoneType'`，
        # 每次发送都失败且错误信息完全指不到配置上。
        self.token = str(token or "")
        # base_url 同理：`base_url:` 为 null 时旧实现 `None.rstrip` 启动即崩，
        # 在这里给出能直接照着修的报错，而不是让用户在栈里找 AttributeError。
        raw_url = str(base_url or "").strip()
        if not raw_url:
            raise ValueError(
                "config.yaml -> forward.plugin.base_url 为空：插件模式必须填写"
                "插件监听地址（例如 http://127.0.0.1:11452），"
                "或把 forward.mode 改回 \"log\" 先不接插件。")
        self.base_url = raw_url.rstrip("/")
        self.timeout = timeout

    def ping(self) -> bool:
        try:
            req = urllib.request.Request(self.base_url + "/api/ping", method="GET")
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                data = json.loads(r.read().decode("utf-8", errors="replace"))
                return bool(data.get("ok"))
        except Exception:  # noqa: BLE001
            return False

    def send(self, target_type: str, target_id, message: str) -> bool:
        return self.send_detail(target_type, target_id, message)[0]

    def send_detail(self, target_type: str, target_id, message: str) -> tuple:
        """发送并返回 (是否成功, 失败原因)。

        为什么要返回原因：早先失败只报"插件未启动？检查 http_port/token"，
        但插件明明是好的、真正的原因是 QQ 侧（NapCat/QQNT）无法发送——
        错误信息把人带偏了。这里把 HTTP 状态码、插件返回的 error、以及
        连接/超时的真实异常都带出来。
        """
        payload = {
            "target_type": target_type,   # "private" | "group"
            "target_id": str(target_id),
            "message": message,
        }
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        url, headers = _auth_request(
            self.base_url, "/api/forward", self.token,
            {"Content-Type": "application/json"})
        req = urllib.request.Request(url, data=data, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                body = r.read().decode("utf-8", errors="replace")
                if r.status != 200:
                    return False, f"插件返回 HTTP {r.status}: {body[:200]}"
                try:
                    obj = json.loads(body) if body.strip() else {}
                except ValueError:
                    return False, f"插件返回的不是 JSON: {body[:200]}"
                if obj.get("ok") is False or obj.get("accepted") is False:
                    return False, f"QQ 侧发送失败: {obj.get('error') or obj or body[:200]}"
                if obj.get("queued"):
                    # 插件刚起来、事件循环还没跑：消息只是排队，**没有真的发出去**
                    return True, "queued"
                return True, ""
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", errors="replace")[:200]
            except Exception:  # noqa: BLE001
                pass
            if e.code == 401:
                return False, ("插件拒绝：token 不匹配（检查 config.yaml 的 "
                               "forward.plugin.token 与插件配置里的 token）")
            return False, f"插件返回 HTTP {e.code}: {detail}"
        except (socket.timeout, TimeoutError):
            return False, (f"等插件回包超时（{self.timeout:.0f}s）：插件要等 QQ 侧真实发送结果，"
                           "说明 QQ/NapCat 那边卡住了（重启 NapCat/QQ 通常即可）")
        except urllib.error.URLError as e:
            return False, (f"连不上插件 {self.base_url}（{e.reason}）：确认 AstrBot 已启动且"
                           "插件已加载（http_port/token 见插件配置）")
        except Exception as e:  # noqa: BLE001
            return False, f"转发异常: {type(e).__name__}: {e}"

    def send_image(self, target_type: str, target_id, image_b64: str,
                   caption: str = "") -> tuple:
        """发一张图片（base64 PNG）给 QQ，可带一句说明文字。返回 (是否成功, 失败原因)。

        用途：小天才 -> QQ 的**表情包单向转发**（贴纸按气泡位置截图后发过去）。
        走同一个 /api/forward 端点，多带一个 image_b64 字段；失败时调用方会退回发文字。
        """
        payload = {
            "target_type": target_type,   # "private" | "group"
            "target_id": str(target_id),
            "message": caption or "",
            "image_b64": image_b64,
        }
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        url, headers = _auth_request(
            self.base_url, "/api/forward", self.token,
            {"Content-Type": "application/json"})
        req = urllib.request.Request(url, data=data, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                body = r.read().decode("utf-8", errors="replace")
                if r.status != 200:
                    return False, f"插件返回 HTTP {r.status}: {body[:200]}"
                try:
                    obj = json.loads(body) if body.strip() else {}
                except ValueError:
                    return False, f"插件返回的不是 JSON: {body[:200]}"
                if obj.get("ok") is False or obj.get("accepted") is False:
                    return False, f"QQ 侧发送失败: {obj.get('error') or obj or body[:200]}"
                if obj.get("queued"):
                    return True, "queued"
                return True, ""
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", errors="replace")[:200]
            except Exception:  # noqa: BLE001
                pass
            if e.code == 401:
                return False, ("插件拒绝：token 不匹配（检查 config.yaml 的 "
                               "forward.plugin.token 与插件配置里的 token）")
            if e.code == 404:
                return False, "插件没有图片端点（AstrBot 插件版本过旧，请更新插件）"
            return False, f"插件返回 HTTP {e.code}: {detail}"
        except (socket.timeout, TimeoutError):
            return False, (f"等插件回包超时（{self.timeout:.0f}s）：QQ/NapCat 那边可能卡住了")
        except urllib.error.URLError as e:
            return False, (f"连不上插件 {self.base_url}（{e.reason}）：确认 AstrBot 已启动且"
                           "插件已加载（http_port/token 见插件配置）")
        except Exception as e:  # noqa: BLE001
            return False, f"转发异常: {type(e).__name__}: {e}"

    def reply_result(self, request_id: str, message: str) -> bool:
        """把命令处理结果回传给插件（插件据此在原会话引用+@ 回复发送人）。"""
        payload = {"request_id": request_id, "message": message}
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        url, headers = _auth_request(self.base_url, "/api/result", self.token)
        req = urllib.request.Request(url, data=data, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return r.status == 200
        except Exception:  # noqa: BLE001
            return False

    # ------------------------------------------------------------------ QQ 数据查询（xtc 侧命令用）
    def _post(self, path: str, payload: dict, timeout: float = 30.0) -> dict | None:
        """POST 到插件端点并解析 JSON；失败返回 None。"""
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        url, headers = _auth_request(
            self.base_url, path, self.token, {"Content-Type": "application/json"})
        req = urllib.request.Request(url, data=data, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                body = r.read().decode("utf-8", errors="replace")
                return json.loads(body) if body.strip() else None
        except Exception:  # noqa: BLE001 插件未启动/超时等
            return None

    def qq_search(self, keyword: str, allow_from: list, allow_groups: list,
                  limit: int = 30) -> dict | None:
        """在白名单 QQ 私聊/群聊里按昵称搜人。返回 {ok, people:[...]} 或 None。"""
        return self._post("/api/qq_search", {
            "keyword": keyword,
            "allow_from": [str(x) for x in (allow_from or [])],
            "allow_groups": [str(x) for x in (allow_groups or [])],
            "limit": int(limit),
        })

    def qq_online(self, minutes: int, allow_from: list, allow_groups: list) -> dict | None:
        """最近 N 分钟白名单会话发言的去重人数。返回 {ok, total, sessions:[...]} 或 None。"""
        return self._post("/api/qq_online", {
            "minutes": int(minutes),
            "allow_from": [str(x) for x in (allow_from or [])],
            "allow_groups": [str(x) for x in (allow_groups or [])],
        })

    def qq_remind(self, group_id, qq_id: str, text: str = "") -> dict | None:
        """在群内 @ 提醒某 QQ 用户。返回 {ok, error?} 或 None。"""
        return self._post("/api/qq_remind", {
            "group_id": str(group_id),
            "qq_id": str(qq_id),
            "text": text,
        })

    def ai_chat(self, message: str, session_id: str = "",
                contexts: list | None = None, timeout: float = 60.0,
                persona: str = "", channel_context: str = "") -> dict | None:
        """把问题交给插件里的 AstrBot AI，返回 {ok, reply} / {ok, error}。

        接口契约（与插件侧 /api/ai_chat 严格一致）：
        请求 {"message", "session_id", "contexts": [{"role","content"}], "timeout"}
        + 可选 "persona"（AstrBot 人格名称或 ID）与 "channel_context"（渠道说明）；
        空字符串时**不传**这两个字段，保持与旧插件的兼容。
        响应 HTTP 200 {"ok": true, "reply": "...", "persona": "..."}（persona 可缺省）
        或 {"ok": false, "error": "..."}。
        插件未就绪时可能是 HTTP 503 / 连不上，`_post` 统一返回 None，由调用方转成
        "AI 对话失败：..." 写回聊天。HTTP 超时比 AI 等待时间多留 10 秒，避免
        "AI 已经答完、插件还在回包"被误判成超时。
        """
        try:
            wait = float(timeout)
        except (TypeError, ValueError):
            wait = 60.0
        clean: list[dict] = []
        if isinstance(contexts, (list, tuple)):
            for item in contexts:
                if not isinstance(item, dict):
                    continue
                role = str(item.get("role") or "").strip()
                content = item.get("content")
                if not role or content is None:
                    continue
                clean.append({"role": role, "content": str(content)})
        payload = {
            "message": str(message or ""),
            "session_id": str(session_id or ""),
            "contexts": clean,
            "timeout": wait,
        }
        persona = str(persona or "").strip()
        if persona:
            payload["persona"] = persona
        channel_context = str(channel_context or "").strip()
        if channel_context:
            payload["channel_context"] = channel_context
        return self._post("/api/ai_chat", payload, timeout=wait + 10.0)
