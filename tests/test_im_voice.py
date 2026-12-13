# -*- coding: utf-8 -*-
"""IM 语音消息与未知二进制内容的解析回归（离线，不需要设备/AstrBot）。

背景：2026-12-13 线上日志显示，手表发来的语音消息被当成文字，把整段
protobuf 裸包转发到了 QQ（`内容='\x02\n...opus?token=...'`）。语音在 IM
协议里是「JSON 头 + protobuf 裸字节」的混合体，必须识别成「语音」占位，
并且任何未识别的二进制内容都不能原样进入转发链路。

用法：python3 -B tests/test_im_voice.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

try:  # Windows 控制台默认 GBK，中文用例名会整条丢失
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

from xtc_qq_bridge.im.server_xtc import ServerXiaotiancai  # noqa: E402

_checks = 0
_fails: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    global _checks
    _checks += 1
    print(f"[{'PASS' if ok else 'FAIL'}] {label}" + (f"  {detail}" if detail else ""))
    if not ok:
        _fails.append(label + (f" — {detail}" if detail else ""))


# 线上日志里语音消息的实际形态：控制字符 + opus 地址 + 末尾 JSON 元数据
_VOICE_RAW = (
    "\x02\n\x02\x03\xef\x0b\xef\x01"
    "https://down-im-hn.okii.com/bbkim-CN_BJ-csib0bbzcd0bdowcypw0mykumwr6m5t7.opus"
    "?e=1797770162&token=IAM-NLonDv8bzOHWeqqWztrutzucxxvLXOaesMtxDZg3:1Y5r_Un0wB4aTll65yL7qJhoOkA="
    "\x0c a76e6852b719479292304f0c568d2771\x10\x01\x00\x13\x01\x00\x16\x01\x00"
    "\x171bbkim-CN_BJ-csib0bbzcd0bdowcypw0mykumwr6m5t7.opus"
    '\x19E{"bubbleId":"226","isContentSensitive":0,"shareType":0,"voiceType":0}'
)


def test_voice() -> None:
    kind, url, label = ServerXiaotiancai._classify(_VOICE_RAW)
    check("语音消息识别为 voice", kind == "voice", kind)
    check("语音不返回媒体地址", url == "", url)
    check("语音占位为「语音」", label == "语音", repr(label))
    check("语音正文走占位而不是原始字节",
          ServerXiaotiancai._display_text("voice", _VOICE_RAW) == "语音",
          repr(ServerXiaotiancai._display_text("voice", _VOICE_RAW))[:60])
    check("直接提取语音文本也返回占位",
          ServerXiaotiancai._extract_text(_VOICE_RAW) == "[不支持的消息]",
          repr(ServerXiaotiancai._extract_text(_VOICE_RAW))[:60])
    check("语音内容不会被当成文本", ServerXiaotiancai._classify(_VOICE_RAW)[0] != "text")


def test_unknown_binary() -> None:
    raw = "\x00\x01\x02\x03未知富媒体"
    check("未知二进制判为 unsupported",
          ServerXiaotiancai._classify(raw)[0] == "unsupported",
          str(ServerXiaotiancai._classify(raw)))
    check("未知二进制正文为占位",
          ServerXiaotiancai._display_text("unsupported", raw) == "[不支持的消息]",
          repr(ServerXiaotiancai._display_text("unsupported", raw)))
    check("未知二进制不会被原样返回",
          ServerXiaotiancai._extract_text(raw) == "[不支持的消息]",
          repr(ServerXiaotiancai._extract_text(raw)))


def test_normal_messages_unchanged() -> None:
    text_raw = '{"content":"你好\\n第二行","textMsgType":0}'
    check("普通文本仍按文本解析",
          ServerXiaotiancai._classify(text_raw)[0] == "text",
          str(ServerXiaotiancai._classify(text_raw)))
    check("普通文本内容不变",
          ServerXiaotiancai._display_text("text", text_raw) == "你好\n第二行",
          repr(ServerXiaotiancai._display_text("text", text_raw)))
    check("普通文本不触发二进制兜底",
          not ServerXiaotiancai._looks_binary("你好\n第二行\tOK"))

    sticker_raw = '{"content":"{\\"appPath\\":\\"https://x/y.gif\\",\\"code\\":\\"doge\\",\\"emojiType\\":1}","textMsgType":0}'
    kind, url, label = ServerXiaotiancai._classify(sticker_raw)
    check("表情包仍识别为 sticker", kind == "sticker", kind)
    check("表情包保留媒体地址", url.startswith("https://"), url)
    check("表情包占位使用编码/标签",
          ServerXiaotiancai._display_text("sticker", sticker_raw, label) == label,
          repr(label))

    photo_raw = ('{"msgNewType":6,"textMsgType":2,"msgNewContent":'
                 '"{\\"source\\":{\\"downloadUrl\\":\\"https://x/p.jpg\\"}}"}')
    kind, url, _ = ServerXiaotiancai._classify(photo_raw)
    check("照片仍识别为 image", kind == "image", kind)
    check("照片保留下载地址", url.startswith("https://"), url)
    check("照片占位为「图片」",
          ServerXiaotiancai._display_text("image", photo_raw) == "图片")


def main() -> int:
    test_voice()
    test_unknown_binary()
    test_normal_messages_unchanged()
    print(f"\n===== 结果：{_checks - len(_fails)} 通过 / {len(_fails)} 失败 =====")
    for f in _fails:
        print(" -", f)
    return 0 if not _fails else 1


if __name__ == "__main__":
    raise SystemExit(main())
