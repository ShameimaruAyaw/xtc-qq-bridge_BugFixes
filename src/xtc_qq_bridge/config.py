# -*- coding: utf-8 -*-
"""配置读取：把 config.yaml 读成 dict（UTF-8/GBK 自适应）。"""
from __future__ import annotations

import json
import locale
from pathlib import Path


def read_text_auto(path: str) -> str:
    """读配置文本：优先 UTF-8（含 BOM），失败再按系统 ANSI（中文 Windows = GBK）读。

    中文 Windows 上 Python 的默认文件编码是 cp936，而配置模板/大多数编辑器
    保存的是 UTF-8；不显式处理会在读取时报 UnicodeDecodeError 或读成乱码。
    """
    raw = Path(path).read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig")
    for enc in ("utf-8", locale.getpreferredencoding(False), "gbk"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def _as_mapping(obj, path: str) -> dict:
    """配置必须是"键值映射"。返回非 dict 时给出明确报错。

    为什么必须拦：yaml.safe_load 对 `- a\n- b` 这类内容返回 list，对 `hello`
    返回 str。下游全部是 cfg.get(...)，拿到非 dict 会抛
    `AttributeError: 'list' object has no attribute 'get'` —— 用户完全看不出
    是自己把 config.yaml 写成了列表，只会以为程序坏了。
    """
    if obj is None:
        return {}
    if isinstance(obj, dict):
        return obj
    raise SystemExit(
        f"配置文件格式不对：{path} 的顶层必须是「键: 值」的映射，"
        f"当前是 {type(obj).__name__}。请对照 config.example.yaml 检查"
        "（常见原因：开头多了 `- ` 列表符号，或整份文件只是一行文本）。")


# 已知的顶层配置段：每一项下游都会当映射用（`cfg.get(段) -> .get(...)`）。
# 只校验顶层还不够 —— 用户很容易写成简写 `logging: INFO`，它能通过顶层校验，
# 随后在 cli/main.py 的 `_log_cfg.get(...)` 处抛裸
# `AttributeError: 'str' object has no attribute 'get'`，完全看不出是配置写错了。
_KNOWN_SECTIONS = (
    "adb", "xiaotiancai", "target", "forward", "webhook", "msg_log",
    "logging", "root", "performance", "bridge", "media", "ui", "emoji",
)


def _check_sections(cfg: dict, path: str) -> dict:
    """校验已知顶层段必须是映射（`段:` 下面缩进的键值对），否则给出清晰报错。"""
    for key in _KNOWN_SECTIONS:
        if key not in cfg:
            continue
        val = cfg[key]
        if val is None or isinstance(val, dict):
            continue
        raise SystemExit(
            f"配置文件格式不对：{path} 的 `{key}:` 段必须是「键: 值」的映射，"
            f"当前是 {type(val).__name__}（{val!r}）。"
            f"常见原因：把 `{key}:` 写成了标量简写，请对照 config.example.yaml "
            "改成缩进的键值对（例如 logging: 下面另起一行写 level: INFO）。")
    return cfg


# 监听地址的默认值。**只允许回环地址作为兜底**：host 留空时交给操作系统会
# 绑定 0.0.0.0（所有网卡），本地回调端口会被局域网访问到（token 也空时可被任意写入）。
DEFAULT_BIND_HOST = "127.0.0.1"
DEFAULT_WEBHOOK_PORT = 5000

# forward.mode 的合法取值（与 config.example.yaml、README 的口径一致）。
FORWARD_MODES = ("plugin", "log")


def normalize_bind_host(value, *, where: str = "webhook.host",
                        default: str = DEFAULT_BIND_HOST, warn=None) -> str:
    """归一化监听地址：留空 / null 回落到 127.0.0.1 并告警，其它非字符串直接报错。

    为什么必须在这里收口：`ThreadingHTTPServer(("", 5000))` 会监听 **所有网卡**
    （0.0.0.0），而 `ThreadingHTTPServer((None, 5000))` 抛的是
    `TypeError: str, bytes or bytearray expected, not NoneType` —— 后者还会从
    CLI 的 `except OSError` 里漏出去，带着已经启动的桥接线程裸栈退出。
    两条路都不能接受，所以空值一律显式回落本机回环（并留下告警），
    想监听局域网必须显式写 `0.0.0.0` 或具体网卡 IP。
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        if warn is not None:
            warn(f"{where} 为空（或未填写），已回落到本机回环地址 {default}；"
                 "不会监听 0.0.0.0（如需局域网访问请显式填写 0.0.0.0 或本机 IP）")
        return default
    if not isinstance(value, str):
        raise SystemExit(
            f"配置错误：{where} 必须是字符串（例如 \"{default}\"），"
            f"当前是 {type(value).__name__}（{value!r}）。")
    return value.strip()


def normalize_bind_port(value, *, where: str = "webhook.port",
                        default: int = DEFAULT_WEBHOOK_PORT,
                        allow_zero: bool = False) -> int:
    """把监听端口归一成合法整数；空值 / 非数字 / 越界都给出能照着改的报错。

    旧实现直接 `int(wh_cfg.get("port", 5000))`：`port:`（YAML null）抛
    `TypeError: int() argument must be ... not 'NoneType'`；`port: "abc"` 抛
    ValueError。两者都在 CLI 的 `except OSError` 之外，用户只能看到裸栈。
    这里统一转成带字段名的 SystemExit（CLI 会打印并干净退出）。
    `allow_zero` 只给内部/测试用（port=0 让系统分配临时端口）。
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        raise SystemExit(
            f"配置错误：{where} 为空，请填写 {1 if not allow_zero else 0}-65535 的"
            f"端口号（默认 {default}），或删除该行使用默认值。")
    if isinstance(value, bool):
        raise SystemExit(
            f"配置错误：{where} 必须是整数端口号，当前是布尔值（{value!r}）。")
    if isinstance(value, int):
        port = value
    elif isinstance(value, str) and value.strip().isdigit():
        port = int(value.strip())
    else:
        raise SystemExit(
            f"配置错误：{where} 必须是整数端口号（如 {default}），"
            f"当前是 {type(value).__name__}（{value!r}）。")
    low = 0 if allow_zero else 1
    if not low <= port <= 65535:
        raise SystemExit(
            f"配置错误：{where}={value!r} 超出端口范围（{low}-65535）。")
    return port


def normalize_forward_mode(value, *, where: str = "forward.mode") -> str:
    """校验 forward.mode 白名单：只认 plugin / log，**绝不静默降级**。

    旧实现 `fwd.get("mode", "log")` 把 "Plugin" / "plugin " / "napcat" / ""
    全部映射成 LogForwarder，而 LogForwarder.send() 恒返回 True —— 消息被当成
    "已转发"写进历史库、永不补发，QQ 侧静默丢消息，日志里只有一行"转发-占位"。
    写错配置必须在启动时就停下，而不是把用户的聊天悄悄吞掉。
    """
    if value is None:
        raise SystemExit(
            f"配置错误：{where} 不能为空。可选值：plugin（经 AstrBot 插件发到 QQ）、"
            "log（只打印日志、不真正发送）。")
    if not isinstance(value, str):
        raise SystemExit(
            f"配置错误：{where} 必须是字符串，可选 plugin / log，"
            f"当前是 {type(value).__name__}（{value!r}）。")
    if value not in FORWARD_MODES:
        hint = ""
        if value.strip() in FORWARD_MODES:
            hint = "（注意不要带首尾空格）"
        raise SystemExit(
            f"配置错误：{where}={value!r} 不是有效模式{hint}。可选值：plugin"
            "（经 AstrBot 插件发到 QQ）、log（只打印日志、不真正发送）；"
            "模式区分大小写。")
    return value


def _check_forward_mode(cfg: dict, path: str) -> dict:
    """配置加载阶段的 forward.mode 校验（写错/留空就拒绝启动）。

    `forward` 段整体缺失或没写 mode 时沿用历史默认 log（兼容旧配置）；
    但只要用户**写了** mode，就必须是白名单里的值。
    """
    fwd = cfg.get("forward")
    if not isinstance(fwd, dict) or "mode" not in fwd:
        return cfg
    try:
        normalize_forward_mode(fwd.get("mode"), where=f"{path} -> forward.mode")
    except SystemExit as e:
        raise SystemExit(str(e)) from None
    return cfg


def load_config(path: str) -> dict:
    try:
        # 读文件也放进 try：BOM + 非 UTF-8 字节时旧代码在 try 之外解码，
        # 用户只会看到一堆 UnicodeDecodeError 栈，不知道是配置文件编码的问题。
        text = read_text_auto(path)
        try:
            import yaml
        except ImportError:
            try:  # JSON 是 YAML 子集，无 pyyaml 时可用 JSON 格式配置
                return _check_forward_mode(
                    _check_sections(_as_mapping(json.loads(text), path), path), path)
            except SystemExit:
                raise
            except Exception:
                raise SystemExit("无法解析配置：请先 pip install pyyaml（或将 config.yaml 写成 JSON 格式）")
        return _check_forward_mode(
            _check_sections(_as_mapping(yaml.safe_load(text), path), path), path)
    except SystemExit:
        raise
    except Exception as e:
        raise SystemExit(f"配置文件解析失败: {e}")


