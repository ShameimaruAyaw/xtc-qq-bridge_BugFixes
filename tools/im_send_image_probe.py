# -*- coding: utf-8 -*-
"""IM 模式发送图片实机探测工具（独立脚本，不参与主程序运行）。

用途：
1. `--dry-run`：离线构造并打印 `cmd 40` 图片消息的 `tag14` JSON 与 TLV 字节长度，
   不发起任何网络连接。
2. `--url <https_url>`：直接用 `passthrough_url` 模式发一条 `cmd 40` 图片帧，
   实测小天才手表是否接受外部 HTTPS 图片链接。
3. `--file <local_img> --space-type <name>`：测试小天才云端
   `POST /token/uploadNew/{spaceType}` 上传流程，打印脱敏响应字段与最终发图结果。

示例：
    python3 -B tools/im_send_image_probe.py --dry-run --file tests/fixtures/pattern.jpg
    python3 -B tools/im_send_image_probe.py --url https://example.com/a.jpg --contact 孩子
    python3 -B tools/im_send_image_probe.py --file a.jpg --space-type im --contact 孩子
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

from xtc_qq_bridge.im.media_upload import ImMediaUploader  # noqa: E402
from xtc_qq_bridge.im.session import ImSession  # noqa: E402
from xtc_qq_bridge.utils.imgtool import image_info  # noqa: E402


def _mask(obj):
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            lk = str(k).lower()
            if any(s in lk for s in ("token", "secret", "password", "key")) and isinstance(v, str) and len(v) > 8:
                out[k] = v[:4] + "***" + v[-4:]
            else:
                out[k] = _mask(v)
        return out
    if isinstance(obj, list):
        return [_mask(x) for x in obj]
    return obj


def main() -> int:
    ap = argparse.ArgumentParser(description="小天才 IM 发送图片探测工具")
    ap.add_argument("--credentials", default="~/.config/xtc-bridge/imoo-credentials.json",
                    help="IM 凭据文件路径")
    ap.add_argument("--contact", default="", help="目标联系人名称或 imAccountId")
    ap.add_argument("--url", default="", help="直接测试的公网图片 HTTPS URL")
    ap.add_argument("--file", default="", help="本地图片路径")
    ap.add_argument("--mode", default="", choices=["", "auto", "imoo", "passthrough_url", "webhook"],
                    help="上传模式（留空按参数自动推断）")
    ap.add_argument("--space-type", default="im", help="POST /token/uploadNew/{spaceType} 的 spaceType")
    ap.add_argument("--msg-type", type=int, default=1, help="cmd 40 tag13 (msgType)，默认 1")
    ap.add_argument("--content-type", type=int, default=3, help="cmd 40 tag16 (contentType)，默认 3")
    ap.add_argument("--dry-run", action="store_true", help="仅构造并打印报文，不连接服务器")
    args = ap.parse_args()

    data = b""
    ext = ""
    if args.file:
        p = Path(args.file).expanduser()
        if not p.is_file():
            print(f"[错误] 找不到图片文件：{p}")
            return 1
        data = p.read_bytes()
        ext = p.suffix.lstrip(".").lower()

    if not data and not args.url:
        print("[错误] 请至少指定 --url 或 --file")
        return 1

    det_ext, w, h = image_info(data) if data else (ext or "jpg", 0, 0)
    md5 = hashlib.md5(data).hexdigest() if data else hashlib.md5(args.url.encode("utf-8")).hexdigest()
    print(f"[信息] ext={det_ext or ext or 'jpg'} size={len(data)}B dim={w}x{h} md5={md5}")

    if args.dry_run:
        dl = args.url or f"https://example.invalid/im_pic_{md5[:12]}.{det_ext or 'jpg'}"
        content = ImSession.build_image_content(dl, width=w, height=h, track_md5=md5)
        print("[dry-run] tag14 JSON:")
        print(content)
        dummy_cfg = {"im_sender_account_id": 10001, "im_regist_id": 20002}
        # 不建连接，只复用载荷构造逻辑
        sess = object.__new__(ImSession)
        payload = sess.build_image_payload(
            30003, dl, width=w, height=h, track_md5=md5,
            msg_type=args.msg_type, content_type=args.content_type, cfg=dummy_cfg,
        )
        print(f"[dry-run] cmd 40 TLV payload 长度 = {len(payload)} 字节")
        return 0

    cred_path = Path(args.credentials).expanduser()
    if not cred_path.is_file():
        print(f"[错误] 找不到凭据文件：{cred_path}")
        return 1
    cred = json.loads(cred_path.read_text("utf-8"))

    # 解析接收方 imAccountId
    peer_id = 0
    if args.contact.isdigit():
        peer_id = int(args.contact)
    elif args.contact:
        contacts = cred.get("im_contacts") or {}
        if args.contact in contacts:
            peer_id = int(contacts[args.contact])
        else:
            for k, v in contacts.items():
                if args.contact in k or k in args.contact:
                    peer_id = int(v)
                    break
    if not peer_id:
        print("[错误] 请通过 --contact 指定有效的联系人名或数字 imAccountId")
        return 1

    mode = args.mode or ("passthrough_url" if args.url and not data else "imoo")
    uploader = ImMediaUploader(
        mode=mode, space_type=args.space_type, cred=cred,
        logger=lambda lvl, msg: print(f"[{lvl}] {msg}"),
    )
    media, err = uploader.prepare(data=data, url=args.url, ext=det_ext or ext)
    if media is None:
        print(f"[失败] 图片准备/上传失败：{err}")
        return 1
    print(f"[上传完成] source={media.source} url={media.download_url} dim={media.width}x{media.height}")
    if media.raw:
        print("[上传响应（已脱敏）]", json.dumps(_mask(media.raw), ensure_ascii=False))

    session = ImSession(log=lambda lvl, msg: print(f"[IM/{lvl}] {msg}"))
    try:
        login_code = session.login_from_config(cred)
        print(f"[IM] 登录状态码：{login_code}")
        if login_code != 200:
            return 1
        code = session.send_image(
            peer_id, media.download_url,
            width=media.width, height=media.height,
            track_md5=media.md5, url_deadline=media.url_deadline,
            msg_type=args.msg_type, content_type=args.content_type,
            cfg=cred,
        )
        print(f"[IM] send_image 返回状态码：{code}")
        return 0 if code == 200 else 1
    finally:
        session.close()


if __name__ == "__main__":
    raise SystemExit(main())
