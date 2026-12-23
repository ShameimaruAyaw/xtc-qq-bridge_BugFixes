# -*- coding: utf-8 -*-
"""IM 模式图片上传/托管适配器（纯标准库，零额外依赖）。

小天才 IM 协议发图（`cmd 40`）要求消息体里的 `msgNewContent.source.downloadUrl`
指向一个手表端可拉取的图片地址。本模块提供可插拔的上传策略：

1. ``imoo``：经 :class:`ImooApiClient` 请求 ``POST /token/uploadNew/{spaceType}``
   取得上传令牌与目标地址，再用 ``multipart/form-data`` 上传图片字节；
2. ``passthrough_url``：直接透传入站消息自带的公网 HTTPS 图片链接（如 QQ / NapCat
   临时图链），供实机验证手表是否接受外部 URL，无需二次上传；
3. ``webhook``：将图片 POST 到用户自建图床接口（返回 ``{"url": "..."}``）；
4. ``auto``（默认）：优先尝试 ``imoo``（凭据齐全时），否则若入站自带 ``url`` 则
   退化为 ``passthrough_url``；若配置了 ``upload_webhook_url`` 则尝试 ``webhook``。
"""
from __future__ import annotations

import hashlib
import json
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from typing import Any

from ..utils.imgtool import image_info

DEFAULT_MAX_IMAGE_BYTES = 5 * 1024 * 1024   # 5 MB
DEFAULT_URL_TTL_MS = 7 * 86400 * 1000       # 7 天
DEFAULT_SPACE_TYPE = "im"
_UPLOAD_MODES = frozenset({"auto", "imoo", "passthrough_url", "webhook"})

_MIME_MAP = {
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "gif": "image/gif",
    "webp": "image/webp",
}


@dataclass
class UploadedMedia:
    """上传或透传完成后可直接填入 IM `msgNewContent` 的媒体元数据。"""

    download_url: str
    width: int = 0
    height: int = 0
    md5: str = ""
    url_deadline: int = 0
    ext: str = "jpg"
    size: int = 0
    source: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


def _encode_multipart(fields: dict[str, str], file_field: str, filename: str,
                      content_type: str, data: bytes) -> tuple[bytes, str]:
    """纯标准库拼装 multipart/form-data 请求体，返回 `(body_bytes, content_type_header)`。"""
    boundary = f"----XtcBridge{uuid.uuid4().hex}"
    parts: list[bytes] = []
    for k, v in fields.items():
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{k}"\r\n\r\n'
            f"{v}\r\n".encode("utf-8")
        )
    parts.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n".encode("utf-8")
    )
    parts.append(data)
    parts.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def _pick_first(obj: Any, keys: tuple[str, ...]) -> str:
    """在嵌套 dict（最多两层）里按候选键名取第一个非空字符串。"""
    if not isinstance(obj, dict):
        return ""
    for k in keys:
        v = obj.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    for sub in obj.values():
        if isinstance(sub, dict):
            for k in keys:
                v = sub.get(k)
                if isinstance(v, str) and v.strip():
                    return v.strip()
    return ""


def _pick_deadline(obj: Any) -> int:
    if not isinstance(obj, dict):
        return 0
    for k in ("urlDeadline", "deadline", "expireTime", "expiresAt"):
        v = obj.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
            iv = int(v)
            return iv * 1000 if iv < 10**11 else iv
    return 0


def download_image_bytes(url: str, *, max_bytes: int = DEFAULT_MAX_IMAGE_BYTES,
                         timeout: float = 15.0) -> tuple[bytes, str]:
    """从 HTTP(S) 地址下载图片字节，返回 `(bytes, error_reason)`。"""
    u = str(url or "").strip()
    if not u or not (u.startswith("http://") or u.startswith("https://")):
        return b"", "图片 URL 必须以 http:// 或 https:// 开头"
    req = urllib.request.Request(u, headers={"User-Agent": "xtc-qq-bridge"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            chunks: list[bytes] = []
            total = 0
            while True:
                buf = resp.read(65536)
                if not buf:
                    break
                total += len(buf)
                if total > max_bytes:
                    return b"", f"图片体积超过上限（>{max_bytes} 字节）"
                chunks.append(buf)
            data = b"".join(chunks)
            if not data:
                return b"", "下载到的图片为空"
            return data, ""
    except urllib.error.HTTPError as e:
        return b"", f"下载图片失败：HTTP {e.code}"
    except Exception as e:  # noqa: BLE001 网络超时/连接失败
        return b"", f"下载图片失败：{type(e).__name__}: {e}"


class ImMediaUploader:
    """IM 模式图片上传器。"""

    def __init__(self, *, mode: str = "auto", space_type: str = DEFAULT_SPACE_TYPE,
                 max_bytes: int = DEFAULT_MAX_IMAGE_BYTES, timeout: float = 20.0,
                 api_client=None, cred: dict | None = None,
                 webhook_url: str = "", webhook_token: str = "",
                 logger=None) -> None:
        raw_mode = str(mode or "auto").strip().lower()
        self.mode = raw_mode if raw_mode in _UPLOAD_MODES else "auto"
        self.space_type = str(space_type or DEFAULT_SPACE_TYPE).strip() or DEFAULT_SPACE_TYPE
        try:
            mb = int(max_bytes or DEFAULT_MAX_IMAGE_BYTES)
        except (TypeError, ValueError):
            mb = DEFAULT_MAX_IMAGE_BYTES
        self.max_bytes = max(64 * 1024, min(mb, 32 * 1024 * 1024))
        self.timeout = max(3.0, min(float(timeout or 20.0), 120.0))
        self._api_client = api_client
        self._cred = cred or {}
        self.webhook_url = str(webhook_url or "").strip()
        self.webhook_token = str(webhook_token or "").strip()
        self.logger = logger

    def _log(self, level: str, msg: str) -> None:
        if self.logger is None:
            return
        if callable(self.logger):
            self.logger(level, msg)
        else:
            fn = getattr(self.logger, level, None) or getattr(self.logger, "info", None)
            if fn:
                fn(msg)

    def _get_api_client(self):
        if self._api_client is not None:
            return self._api_client
        if not self._cred:
            return None
        from ..api.client import ImooApiClient
        from ..api.crypto import HttpAccount

        acc = HttpAccount(
            bind_number=str(self._cred.get("bind_number") or "").strip(),
            chip_id=str(self._cred.get("chip_id") or "").strip(),
            account_id=str(self._cred.get("account_id") or "").strip(),
            regist_id=int(self._cred.get("im_regist_id") or self._cred.get("regist_id") or 0),
            inner_model=str(self._cred.get("inner_model") or "").strip(),
            soft_version=str(self._cred.get("soft_version") or "").strip(),
            encrypt_key=str(self._cred.get("encrypt_key") or "").strip(),
            grey=str(self._cred.get("grey") or "0").strip() or "0",
            data_center=str(self._cred.get("data_center") or "CN_BJ").strip() or "CN_BJ",
        )
        client = ImooApiClient(acc, enabled=True, timeout=self.timeout, logger=None)
        ok, _why = client.ready()
        if not ok:
            return None
        self._api_client = client
        return client

    def prepare(self, *, data: bytes = b"", url: str = "",
                ext: str = "") -> tuple[UploadedMedia | None, str]:
        """准备可发送的媒体对象，返回 `(UploadedMedia, error_reason)`。"""
        clean_url = str(url or "").strip()
        if data and len(data) > self.max_bytes:
            return None, f"图片体积过大（{len(data)} > {self.max_bytes} 字节）"

        # 1) passthrough_url：直接透传外部 HTTPS URL
        if self.mode == "passthrough_url":
            return self._passthrough(clean_url, data=data, ext=ext)

        # 2) webhook：上传到自定义图床
        if self.mode == "webhook":
            return self._via_webhook(data=data, url=clean_url, ext=ext)

        # 3) imoo：强制走小天才云端上传接口
        if self.mode == "imoo":
            return self._via_imoo(data=data, url=clean_url, ext=ext)

        # 4) auto：优先 imoo（凭据齐全）-> webhook（若已配置）-> passthrough_url（若有 url）
        if self._get_api_client() is not None:
            media, err = self._via_imoo(data=data, url=clean_url, ext=ext)
            if media is not None:
                return media, ""
            self._log("warning", f"[IM发图] 小天才云端上传失败（{err}）"
                                 + ("，尝试回退到图链透传" if clean_url else ""))
            if clean_url:
                return self._passthrough(clean_url, data=data, ext=ext)
            return None, err

        if self.webhook_url:
            media, err = self._via_webhook(data=data, url=clean_url, ext=ext)
            if media is not None:
                return media, ""
            if clean_url:
                return self._passthrough(clean_url, data=data, ext=ext)
            return None, err

        if clean_url:
            return self._passthrough(clean_url, data=data, ext=ext)

        return None, ("无法上传图片：缺少小天才 HTTP 凭据（bind_number/chip_id/account_id），"
                      "且入站消息未附带可用图片 URL")

    # ---------------------------------------------------------- 具体策略

    def _passthrough(self, url: str, *, data: bytes = b"",
                     ext: str = "") -> tuple[UploadedMedia | None, str]:
        if not url or not (url.startswith("http://") or url.startswith("https://")):
            return None, "图链透传模式需要以 http:// 或 https:// 开头的图片 URL"
        det_ext, w, h = image_info(data) if data else ("", 0, 0)
        final_ext = det_ext or (ext or "jpg").lstrip(".").lower() or "jpg"
        md5 = hashlib.md5(data).hexdigest() if data else hashlib.md5(url.encode("utf-8")).hexdigest()
        return UploadedMedia(
            download_url=url,
            width=w,
            height=h,
            md5=md5,
            url_deadline=int(time.time() * 1000) + DEFAULT_URL_TTL_MS,
            ext=final_ext,
            size=len(data),
            source="passthrough_url",
        ), ""

    def _ensure_bytes(self, data: bytes, url: str) -> tuple[bytes, str]:
        if data:
            if len(data) > self.max_bytes:
                return b"", f"图片体积过大（{len(data)} > {self.max_bytes} 字节）"
            return data, ""
        if url:
            return download_image_bytes(url, max_bytes=self.max_bytes, timeout=self.timeout)
        return b"", "缺少图片数据与 URL"

    def _via_imoo(self, *, data: bytes = b"", url: str = "",
                  ext: str = "") -> tuple[UploadedMedia | None, str]:
        client = self._get_api_client()
        if client is None:
            return None, "缺少小天才 HTTP API 凭据（account_id / bind_number / chip_id）"
        raw_bytes, err = self._ensure_bytes(data, url)
        if not raw_bytes:
            return None, err

        det_ext, w, h = image_info(raw_bytes)
        final_ext = det_ext or (ext or "jpg").lstrip(".").lower() or "jpg"
        md5 = hashlib.md5(raw_bytes).hexdigest()
        filename = f"im_pic_{md5[:16]}.{final_ext}"
        mime = _MIME_MAP.get(final_ext, "application/octet-stream")

        # 1. 向小天才申请上传令牌：POST /token/uploadNew/{spaceType}
        token_path = f"/token/uploadNew/{urllib.parse.quote(self.space_type, safe='')}"
        res = client.post(token_path, {
            "fileName": filename,
            "fileSize": len(raw_bytes),
            "md5": md5,
        })
        if not res.ok:
            return None, f"申请上传令牌失败（{token_path}）：{res.error or res.code}"

        payload = res.data if isinstance(res.data, dict) else {}
        upload_token = _pick_first(payload, ("token", "uploadToken", "upToken"))
        upload_url = _pick_first(payload, ("uploadUrl", "upHost", "host", "url"))
        file_key = _pick_first(payload, ("key", "fileKey", "objectKey", "path")) or filename
        domain = _pick_first(payload, ("domain", "downloadDomain", "cdnDomain", "baseUrl"))
        direct_download = _pick_first(payload, ("downloadUrl", "fileUrl", "imageUrl"))
        deadline = _pick_deadline(payload) or (int(time.time() * 1000) + DEFAULT_URL_TTL_MS)

        # 2. 若返回了上传地址 + 令牌，执行 multipart 上传（兼容七牛 / 通用表单）
        if upload_url and not upload_url.startswith(("http://", "https://")):
            upload_url = "https://" + upload_url.lstrip("/")

        if not upload_url:
            if direct_download:
                return UploadedMedia(
                    download_url=direct_download, width=w, height=h, md5=md5,
                    url_deadline=deadline, ext=final_ext, size=len(raw_bytes),
                    source="imoo", raw=payload,
                ), ""
            return None, f"上传令牌响应缺少上传地址（可用字段：{sorted(payload.keys())}）"

        fields: dict[str, str] = {"key": file_key}
        if upload_token:
            fields["token"] = upload_token
        body, ctype = _encode_multipart(fields, "file", filename, mime, raw_bytes)
        req = urllib.request.Request(
            upload_url, data=body, method="POST",
            headers={"Content-Type": ctype, "User-Agent": "xtc-qq-bridge"},
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                up_raw = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read()[:160].decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                pass
            return None, f"图片上传失败：HTTP {e.code} {detail}".strip()
        except Exception as e:  # noqa: BLE001
            return None, f"图片上传网络异常：{type(e).__name__}: {e}"

        up_obj: dict[str, Any] = {}
        try:
            parsed = json.loads(up_raw) if up_raw.strip() else {}
            if isinstance(parsed, dict):
                up_obj = parsed
        except ValueError:
            up_obj = {}

        final_url = (
            _pick_first(up_obj, ("downloadUrl", "url", "fileUrl", "imageUrl"))
            or direct_download
        )
        if not final_url and domain:
            base = domain if domain.startswith(("http://", "https://")) else "https://" + domain.lstrip("/")
            resp_key = _pick_first(up_obj, ("key", "path")) or file_key
            final_url = base.rstrip("/") + "/" + resp_key.lstrip("/")
        if not final_url:
            return None, f"上传成功但未返回下载 URL（响应字段：{sorted(up_obj.keys())}）"

        return UploadedMedia(
            download_url=final_url,
            width=w,
            height=h,
            md5=md5,
            url_deadline=_pick_deadline(up_obj) or deadline,
            ext=final_ext,
            size=len(raw_bytes),
            source="imoo",
            raw={"token_resp": payload, "upload_resp": up_obj},
        ), ""

    def _via_webhook(self, *, data: bytes = b"", url: str = "",
                     ext: str = "") -> tuple[UploadedMedia | None, str]:
        if not self.webhook_url:
            return None, "未配置自定义图片上传地址（xiaotiancai.im.upload_webhook_url）"
        raw_bytes, err = self._ensure_bytes(data, url)
        if not raw_bytes:
            return None, err

        det_ext, w, h = image_info(raw_bytes)
        final_ext = det_ext or (ext or "jpg").lstrip(".").lower() or "jpg"
        md5 = hashlib.md5(raw_bytes).hexdigest()
        filename = f"im_pic_{md5[:16]}.{final_ext}"
        mime = _MIME_MAP.get(final_ext, "application/octet-stream")

        body, ctype = _encode_multipart({"md5": md5}, "file", filename, mime, raw_bytes)
        headers = {"Content-Type": ctype, "User-Agent": "xtc-qq-bridge"}
        if self.webhook_token:
            headers["Authorization"] = f"Bearer {self.webhook_token}"
        req = urllib.request.Request(self.webhook_url, data=body, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                up_raw = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return None, f"自定义图床上传失败：HTTP {e.code}"
        except Exception as e:  # noqa: BLE001
            return None, f"自定义图床上传异常：{type(e).__name__}: {e}"

        try:
            obj = json.loads(up_raw)
        except ValueError:
            return None, f"自定义图床响应不是 JSON：{up_raw[:120]}"
        dl = _pick_first(obj, ("downloadUrl", "url", "fileUrl", "imageUrl"))
        if not dl:
            return None, "自定义图床响应缺少 url / downloadUrl 字段"
        return UploadedMedia(
            download_url=dl,
            width=w,
            height=h,
            md5=md5,
            url_deadline=_pick_deadline(obj) or (int(time.time() * 1000) + DEFAULT_URL_TTL_MS),
            ext=final_ext,
            size=len(raw_bytes),
            source="webhook",
            raw=obj if isinstance(obj, dict) else {},
        ), ""
