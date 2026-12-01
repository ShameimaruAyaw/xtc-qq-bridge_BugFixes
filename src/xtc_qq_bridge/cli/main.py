# -*- coding: utf-8 -*-
# nuitka-project: --windows-console-mode=force
"""程序入口（源码运行 / Nuitka 编译后的单文件可执行程序 都走这里）。

用法：
  xtc-qq-bridge --check                # 环境自检后退出
  xtc-qq-bridge --debug dump-ui        # 打印当前界面控件（等价 tools/dump_ui.py）
  xtc-qq-bridge --debug adb-info       # 打印 adb/输入法/剪贴板诊断
  xtc-qq-bridge --once                 # 轮询一轮后退出（测试读取链路）
  xtc-qq-bridge --paths                # 打印运行路径（排障：配置在哪、日志在哪）
  xtc-qq-bridge --install-plugin       # 把捆绑的 AstrBot 插件装到 ~/.astrbot/...
  xtc-qq-bridge                        # 正常启动桥接

源码运行把 `xtc-qq-bridge` 换成 `python main.py` 即可。
"""
from __future__ import annotations

import importlib.util
import logging
import argparse
import shutil
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from .. import runtime_paths              # noqa: E402
from ..version import __version__         # noqa: E402

try:                                      # 非 UTF-8 控制台（Windows cp1252）下 print 中文不崩
    from ..utils.logger import make_console_tolerant
    make_console_tolerant()
except Exception:  # noqa: BLE001 兜底失败不影响主流程
    pass


from ..config import (  # noqa: E402
    load_config,
    normalize_bind_host,
    normalize_bind_port,
)


def install_plugin(dest: str = "") -> int:
    """把打包进来的 AstrBot 插件复制到 AstrBot 插件目录（编译版无需 Python/install 脚本）。

    返回 0 成功、1 失败。目标目录默认 ~/.astrbot/data/plugins/xtc_qq_bridge。
    """
    src = runtime_paths.resource_dir(runtime_paths.PLUGIN_SRC_DIR)
    if src is None:
        print("[错误] 找不到捆绑的插件源码目录 astrbot_plugin_xtc_bridge/"
              "（编译时需带 --include-data-dir=astrbot_plugin_xtc_bridge=astrbot_plugin_xtc_bridge）")
        return 1
    target = Path(dest).expanduser() if dest else runtime_paths.plugin_dir()
    target.mkdir(parents=True, exist_ok=True)
    copied = 0
    for f in sorted(src.iterdir()):
        if f.is_file() and f.suffix.lower() in (".py", ".yaml", ".json", ".md"):
            shutil.copy2(f, target / f.name)
            copied += 1
    print(f"[OK] 已复制 {copied} 个插件文件到: {target}")
    print("     下一步：AstrBot WebUI -> 插件管理 -> 重载/启用 xtc_qq_bridge")
    # 顺带把初始插件配置放到 AstrBot 的配置目录（已存在则不覆盖）
    cfg_dst = Path.home() / ".astrbot" / "data" / "config" / "xtc_qq_bridge_config.json"
    example = src / "plugin_config.example.json"
    if example.is_file() and not cfg_dst.exists():
        try:
            cfg_dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(example, cfg_dst)
            print(f"[OK] 插件初始配置: {cfg_dst}")
        except OSError as e:
            print(f"[warn] 插件初始配置写入失败（可在 WebUI 里配置）: {e}")
    else:
        print("[OK] 插件配置已存在，保持不变")
    return 0


def verify_bundle() -> int:
    """校验"这个可执行文件本身是否完整"（不连设备）：依赖、捆绑资源、可写目录、配置解析。

    编译产物分发给别人后，用 `xtc-qq-bridge --verify` 就能确认资源没丢、YAML 能读。
    """
    ok = True
    print(f"版本: {__version__}")
    print(runtime_paths.describe())

    print("---- 依赖 ----")
    try:
        import yaml
        print(f"  pyyaml      : OK ({yaml.__version__})")
    except Exception as e:  # noqa: BLE001
        ok = False
        print(f"  pyyaml      : FAIL {e}（配置是 YAML 时必须；编译时需 --include-package=yaml）")
    for mod in ("xtc_qq_bridge.adb_controller", "xtc_qq_bridge.bridge",
                "xtc_qq_bridge.xiaotiancai", "xtc_qq_bridge.plugin_client",
                "xtc_qq_bridge.qq_webhook", "xtc_qq_bridge.msg_log",
                # 历史图片仓库：编进产物失败时，`/小天才 历史消息` 会看不到图，
                # 但主流程照跑 —— 不在这里显式检查就没人会发现。
                "xtc_qq_bridge.media_store",
                # SSO 登录与 IM 协议层：不经 ADB 的能力都在这两个包里。
                # 必须显式 import —— 实测漏检过：api/crypto.py 依赖 gzip，
                # 而瘦身名单把 gzip 排掉了，`--verify` 因为没导入 api 包而一路绿灯，
                # 直到运行时续票才发现「Module 'gzip' was actively excluded」。
                # 编译后的冒烟测试会跑 --verify，把这两个包列进来就能在编译期暴露。
                "xtc_qq_bridge.api", "xtc_qq_bridge.im"):
        try:
            __import__(mod)
            print(f"  {mod:<30}: OK")
        except Exception as e:  # noqa: BLE001
            ok = False
            print(f"  {mod:<30}: FAIL {e}")

    print("---- 捆绑资源 ----")
    checks = [
        (runtime_paths.CONFIG_EXAMPLE_NAME, True),
        (runtime_paths.PLUGIN_SRC_DIR + "/main.py", True),
        ("assets/keyboardservice-debug.apk", True),
        ("README.md", False),
        (runtime_paths.PLUGIN_SRC_DIR + "/metadata.yaml", True),
    ]
    for name, required in checks:
        p = runtime_paths.resource(*name.split("/"))
        if p.exists():
            print(f"  {name:<32}: OK  {p}")
        elif required:
            ok = False
            print(f"  {name:<32}: FAIL 缺失（编译时需 --include-data-*）")
        else:
            print(f"  {name:<32}: (缺，可选)")

    print("---- 可写目录 ----")
    runtime_paths.ensure_dirs()
    # 必须探 data_dir() 而不是 DATA_DIR：DATA_DIR 只是**首选**位置，真正落盘的位置
    # 可能是回落后的用户数据目录（data/ 被 root 占用、带外来 ACL、或本身是个文件时）。
    # 探首选目录会在这种环境里报 FAIL，而实际上历史/判重完全正常，属于误诊。
    real_dir = runtime_paths.data_dir()
    try:
        probe = real_dir / ".verify_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        print(f"  数据目录可写 : OK  {real_dir}")
        if real_dir != runtime_paths.DATA_DIR:
            print(f"  数据目录回落 : 首选 {runtime_paths.DATA_DIR} 不可写，"
                  f"已改用户数据目录（{runtime_paths.DATA_DIR_REASON}）")
    except OSError as e:
        ok = False
        print(f"  数据目录可写 : FAIL {e}")

    print("---- 配置 ----")
    cfg_path = runtime_paths.resolve_config()
    if cfg_path.exists():
        try:
            cfg = load_config(str(cfg_path))
            keys = ", ".join(sorted(cfg.keys())) or "(空)"
            print(f"  {cfg_path}")
            print(f"  解析         : OK（顶层键: {keys}）")
        except SystemExit as e:
            ok = False
            print(f"  解析         : FAIL {e}")
    else:
        print(f"  {cfg_path} 不存在 —— 首次运行会自动从模板生成，编辑后再启动")

    print("\n结果: " + ("全部通过" if ok else "存在问题（见上面的 FAIL）"))
    return 0 if ok else 1


def _apply_account_scope(cfg: dict) -> None:
    """按账号隔离数据目录（见 `runtime_paths.set_account`）。

    账号键优先取 IM 凭据里的 `mobile_id`（= 该账号绑定的手表 ID，全局唯一），
    拿不到就退回登录手机号。这样换账号后 syncKey、去重历史、消息日志各归各的，
    不会出现"新账号被旧账号的去重表挡掉"。
    """
    import json as _json
    import pathlib as _pathlib

    xc = cfg.get("xiaotiancai") or {}
    key = ""
    im_sub = xc.get("im") or xc.get("server") or {}
    cred_path = str(im_sub.get("credentials") or "").strip()
    if cred_path:
        try:
            data = _json.loads(
                _pathlib.Path(cred_path).expanduser().read_text("utf-8"))
            key = str(data.get("mobile_id") or data.get("phone") or "")
        except Exception:
            key = ""            # 凭据读不到不该拦住启动，退回下面的手机号
    if not key:
        key = str((xc.get("login") or {}).get("phone") or "")
    if not key:
        return
    # 目录名用短哈希：既稳定区分账号，又不会在路径里暴露手机号或手表 ID
    import hashlib as _hashlib

    runtime_paths.set_account(_hashlib.sha256(key.encode("utf-8")).hexdigest()[:16])
    runtime_paths.ensure_dirs()


def _load_dump_ui():
    """加载 `tools/dump_ui.py`（供 `--debug dump-ui` 使用），失败时返回 None。

    为什么不能直接 `from tools import dump_ui`：仓库根 `main.py` 的 `_bootstrap()`
    为了让仓库里的 `packaging/` 不遮蔽第三方 `packaging` 包，特意把**仓库根目录
    从 sys.path 里移除**；而本文件只把 `<repo>/src` 加进去。`tools/` 在仓库根下，
    于是源码运行时 `import tools` 必然 ModuleNotFoundError（`--debug dump-ui`
    直接崩溃，退出码 1）。

    也不能把仓库根重新塞回 sys.path（会把 packaging 遮蔽问题带回来），所以这里
    改按**文件路径**单独加载；冻结产物（Nuitka）已把 `tools.dump_ui` 编进二进制，
    直接 import 即可。两处都找不到时返回 None，由调用方给出明确错误。
    """
    try:
        from tools import dump_ui          # 冻结产物 / 仓库根恰好还在 sys.path 上
        return dump_ui
    except ImportError:
        pass
    # 按 runtime_paths 的资源查找顺序猜仓库根：只读资源目录 -> 可写数据目录
    # （源码运行时就是仓库根）-> 源码根 -> 当前目录。同一路径只试一次。
    seen: set[Path] = set()
    for base in (runtime_paths.BUNDLE_DIR, runtime_paths.APP_DIR,
                 runtime_paths.SOURCE_ROOT, Path.cwd()):
        try:
            script = (Path(base) / "tools" / "dump_ui.py").resolve()
        except OSError:
            continue
        if script in seen:
            continue
        seen.add(script)
        if not script.is_file():
            continue
        spec = importlib.util.spec_from_file_location(
            "xtc_qq_bridge_dump_ui", script)
        if spec is None or spec.loader is None:   # 极少见：路径不是常规 .py
            continue
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    return None


def start_webhook(cfg: dict, bridge, log=None):
    """按 config.yaml -> webhook 段创建并启动反向回调服务；未启用时返回 None。

    失败路径必须**先停桥接再退出**：旧实现把 host/port 归一写成
    `wh_cfg.get("host", "127.0.0.1")` + `int(wh_cfg.get("port", 5000))`，
    `host:`（null）会在 `ThreadingHTTPServer` 里抛 TypeError，而这里只捕 OSError，
    于是裸栈退出，`bridge.start()` 已经拉起的轮询线程与 ADB 连接没人收尾。
    统一收口后：配置错误给出可照改的中文提示，端口占用给出换端口提示，
    两种情况都尽量 `bridge.stop()` 后再 SystemExit(1)。
    """
    wh_cfg = cfg.get("webhook") or {}
    if not wh_cfg.get("enabled"):
        return None

    def _emit(level: str, msg: str) -> None:
        if log is not None:
            getattr(log, level, log.info)(msg)
        else:
            print(msg)

    def _warn(msg: str) -> None:
        _emit("warning", f"[警告] {msg}")

    from ..qq_webhook import create_webhook_server

    try:
        # host 留空/null 回落到 127.0.0.1 并告警（绝不静默监听 0.0.0.0）；
        # port 为空/非整数/越界直接给带字段名的报错。
        wh_host = normalize_bind_host(wh_cfg.get("host", "127.0.0.1"),
                                      where="webhook.host", warn=_warn)
        wh_port = normalize_bind_port(wh_cfg.get("port", 5000),
                                      where="webhook.port")
        webhook_server = create_webhook_server(
            bridge, host=wh_host, port=wh_port,
            path=wh_cfg.get("path", "/qq_callback"),
            token=wh_cfg.get("token", ""), logger=log)
    except (OSError, ValueError, SystemExit) as e:
        reason = str(e) or type(e).__name__
        _emit("error", f"反向回调启动失败：{reason}")
        _emit("error", "请检查 config.yaml -> webhook.host / webhook.port"
                       "（端口被占用或配置非法）；只做 QQ->手表 方向时可先把"
                       " webhook.enabled 设为 false。")
        try:
            bridge.stop()
        except Exception as stop_err:  # noqa: BLE001 停止失败不掩盖原始错误
            _emit("warning", f"[警告] 启动失败后停止桥接时出错: {stop_err}")
        raise SystemExit(1) from e

    threading.Thread(target=webhook_server.serve_forever, daemon=True).start()
    _emit("info", f"反向回调已启动: http://{wh_host}:{wh_port}"
                  f"{wh_cfg.get('path', '/qq_callback')}")
    return webhook_server


def main() -> None:
    ap = argparse.ArgumentParser(description=f"XTC-QQ-Bridge（小天才 <-> QQ 桥接）{__version__}")
    ap.add_argument("--config", default="", help="配置文件路径（默认：exe 旁边的 config.yaml）")
    ap.add_argument("--check", action="store_true", help="环境自检后退出")
    ap.add_argument("--debug", choices=["dump-ui", "adb-info"], help="调试命令")
    ap.add_argument("--once", action="store_true", help="轮询一轮后退出")
    ap.add_argument("--catchup", nargs="?", const="0", default=None, metavar="SCREENS",
                    help="一次性补发积压消息后退出（可选：指定向上滚动的屏数，默认按配置）")
    ap.add_argument("--no-adbkeyboard", action="store_true", help="跳过 ADBKeyBoard 自动安装")
    ap.add_argument("--paths", action="store_true", help="打印运行路径（配置/日志/数据目录）后退出")
    ap.add_argument("--verify", action="store_true",
                    help="校验本可执行文件是否完整（依赖/捆绑资源/配置解析，不连设备）")
    ap.add_argument("--install-plugin", nargs="?", const="", default=None, metavar="DEST",
                    help="把捆绑的 AstrBot 插件复制到 ~/.astrbot/data/plugins/xtc_qq_bridge"
                         "（可指定目标目录）")
    ap.add_argument("--no-banner", action="store_true", help="不打印启动横幅")
    ap.add_argument("--version", action="version", version=f"xtc-qq-bridge {__version__}")
    args = ap.parse_args()

    from ..utils.logger import setup_logger

    runtime_paths.ensure_dirs()

    if args.paths:
        print(runtime_paths.describe())
        print(f"版本          : {__version__}")
        sys.exit(0)

    if args.verify:
        sys.exit(verify_bundle())

    if args.install_plugin is not None:
        sys.exit(install_plugin(args.install_plugin))

    if args.check:
        print(f"版本: {__version__}")
        print(runtime_paths.describe())
        sys.exit(run_check(args.config))

    # 配置文件：命令行 > exe 旁边 > 当前目录 > 打包资源目录；缺失时从模板生成一份
    cfg_path = runtime_paths.resolve_config(args.config)
    if runtime_paths.ensure_config(cfg_path):
        setup_logger(level="INFO", file="logs/xtc-qq-bridge.log")
        print(f"[初始化] 已从模板生成配置文件: {cfg_path}")
        print("         请先编辑它（QQ 号、联系人、账密、token），然后重新运行。")
        sys.exit(2)
    if not cfg_path.exists():
        print(f"[错误] 找不到配置文件: {cfg_path}")
        sys.exit(2)

    cfg = load_config(str(cfg_path))
    _apply_account_scope(cfg)
    # 速度/稳定档位：把 performance.profile 的默认值**填空**进 cfg（用户写死的键不动）
    from .. import speed_profile
    _profile, _filled, _pinned = speed_profile.apply_profile(cfg)
    # 日志文件：**每次启动新建一个**，按启动时间命名（logs/xtc-qq-bridge-YYYYmmdd-HHMMSS.log）。
    # 默认**不清理任何旧日志**；需要留最近 N 份时把 logging.keep_runs 设成 N。
    # 想在单文件里连续追加，把 logging.per_run 设成 false。
    _log_cfg = cfg.get("logging") or {}
    _log_file = _log_cfg.get("file") or "logs/xtc-qq-bridge.log"
    if _log_cfg.get("per_run", True):
        from ..utils.logger import run_log_path
        try:
            _log_file = str(run_log_path(_log_file,
                                         keep=int(_log_cfg.get("keep_runs", 0) or 0)))
        except Exception as e:  # noqa: BLE001 生成失败就退回固定文件
            print(f"[警告] 生成本次日志文件失败（改用固定日志文件）: {e}")
    log = setup_logger(level=_log_cfg.get("level", "INFO"), file=_log_file)
    if not args.no_banner:
        log.info(f"XTC-QQ-Bridge {__version__}（小天才 <-> QQ 桥接）| 配置: {cfg_path}")
        log.info(f"数据目录: {runtime_paths.APP_DIR}（{'冻结' if runtime_paths.IS_FROZEN else '源码'}运行）"
                 f"{'' if runtime_paths.IS_FROZEN else ''}")
        # 只在真的有文件处理器时取文件名：日志文件打不开时 setup_logger 会退化成
        # 只输出到控制台，此时 handlers[-1] 是 StreamHandler，取 baseFilename 会
        # 直接抛 AttributeError —— "日志写不了不致命"反而变成启动崩溃。
        _fh = next((h for h in reversed(log.handlers)
                    if isinstance(h, logging.FileHandler)), None)
        log.info(f"日志文件: {_fh.baseFilename if _fh else '（本次未能创建日志文件，仅输出到控制台）'}")
        log.info(f"速度档位: {_profile}（已应用 {len(_filled)} 项默认值；"
                 f"可通过 config.yaml -> performance.profile 修改，单独指定某项可覆盖档位设置）")
        if _pinned:
            log.info(f"  · 在 config.yaml 中显式指定、不受档位影响的 {len(_pinned)} 项："
                     + "、".join(_pinned[:8]) + ("…" if len(_pinned) > 8 else "")
                     + "（如需以档位配置为准，请设置 performance.force: true）")
        _raw = speed_profile.raw_profile(cfg)
        if _raw and _raw.lower() not in speed_profile.PROFILES:
            log.warning(f"performance.profile={_raw!r} 不是有效档位"
                        f"（可选 {'/'.join(speed_profile.PROFILE_NAMES)}），已按 {_profile} 运行")

    # ---------------------------------------------------------------
    # 模式切换：
    #   xiaotiancai.mode = "adb"（默认，界面自动化）
    #                    | "im"（直连 IM 协议，不依赖 ADB）
    #   "server" 是 "im" 的旧名字，仍然接受
    # ---------------------------------------------------------------
    _mode = str((cfg.get("xiaotiancai") or {}).get("mode") or "adb").strip().lower()
    if _mode in ("im", "server"):
        return _run_im_mode(cfg, log, args, webhook_ctx=None)

    from ..adb_controller import ADBController
    adb_cfg = cfg.get("adb") or {}
    adb = ADBController(adb_path=adb_cfg.get("path", ""),
                        host=adb_cfg.get("host", "127.0.0.1"),
                        port=int(adb_cfg.get("port", 5555)),
                        serial=adb_cfg.get("serial", ""), logger=log,
                        extra_ports=adb_cfg.get("extra_ports") or [],
                            input_retries=int(adb_cfg.get("input_retries", 2) or 2),
                        dump_retries=int(adb_cfg.get("dump_retries", 2) or 2),
                        dump_delay=float(adb_cfg.get("dump_delay", 0.8) or 0.8),
                        focus_ttl=float(adb_cfg.get("focus_cache_ttl", 1.5) or 0.0),
                        dump_timeout=float(adb_cfg.get("dump_timeout", 60) or 60),
                        # 原样传下去，由控制器做类型兜底（写错值不会让启动崩溃）
                        dump_deadline=adb_cfg.get("dump_deadline", 0.0) or 0.0)

    if args.debug == "dump-ui":
        dump_ui = _load_dump_ui()
        if dump_ui is None:
            print("[错误] 找不到 tools/dump_ui.py（--debug dump-ui 需要它）。")
            print("       源码运行：文件应位于 <仓库根>/tools/dump_ui.py，"
                  "请确认没有被删除；")
            print("       pip 安装态不含该开发工具，请改用源码运行或编译产物；")
            print("       编译产物：构建时需带上 --include-module=tools.dump_ui。")
            sys.exit(1)
        sys.exit(dump_ui.run(adb))

    if args.debug == "adb-info":
        print(adb.dump_diagnostics())
        sys.exit(0)

    adb.ensure_connected(
        auto_launch_emulator=bool(adb_cfg.get("auto_launch_emulator", False)))
    log.info(f"ADB 就绪: {adb.device_summary()} | 屏幕 {adb.get_screen_size()}")
    if adb.runtime_tag() in ("Waydroid", "Genymotion"):
        log.info(f"检测到 {adb.runtime_tag()} 环境（输入法={adb.current_ime() or '未知'}，"
                 f"软键盘显示={adb.ime_shown()}）")

    # 关闭窗口/转场/属性动画：持续动画会让 uiautomator dump 一直 "could not get
    # idle state"（静默失败并读到旧文件），关闭后 dump 才能稳定工作。
    if (adb_cfg.get("disable_animations", True)):
        for key in ("window_animation_scale", "transition_animation_scale",
                    "animator_duration_scale"):
            try:
                adb.shell(f"settings put global {key} 0")
            except Exception:  # noqa: BLE001 个别镜像不允许写设置，忽略
                pass
        log.info("已关闭系统动画（uiautomator dump 稳定性）")

    # 保持屏幕常亮：设备的虚拟屏闲置后会 Asleep，之后 uiautomator 一直报
    # "null root node"，每次读界面都要先唤醒（实机单次 dump 从 1s 变 20~45s）。
    if adb_cfg.get("keep_awake", True):
        if adb.keep_awake():
            log.info("已请求设备保持常亮（避免息屏后 uiautomator 无法读取界面）")
        else:
            log.warning("保持常亮设置未生效（镜像可能不允许写设置）；息屏时桥接会自动唤醒屏幕")

    from ..xiaotiancai import Xiaotiancai
    # 发送按钮坐标缓存落盘：重启后第一条 QQ 消息也能走"预输入"（否则要多等两三次 dump）
    xtc = Xiaotiancai(adb, cfg.get("xiaotiancai") or {}, logger=log,
                      cache_path=str(runtime_paths.data_path("ui_send_cache.json")))
    xtc.launch()

    xc_cfg = cfg.get("xiaotiancai") or {}
    auto_login = bool(xc_cfg.get("auto_login", True))
    acc = xc_cfg.get("login") or {}
    has_cred = bool(str(acc.get("phone", "")).strip() and str(acc.get("password", "")).strip())
    state = xtc.login_state(force=True)
    if state == xtc.NOT_LOGGED_IN:
        if auto_login and has_cred:
            log.warning("小天才 App 未登录——约 5 秒后自动账密登录"
                        "（若失败会按 login_retry_interval 自动重试，可在 QQ 发 /小天才 自动登录 关闭）")
        elif auto_login and not has_cred:
            log.warning("小天才 App 未登录，但未配置 xiaotiancai.login.phone/password"
                        " -> 自动登录不会生效，请手动登录或补齐配置")
        else:
            log.warning("小天才 App 未登录（自动登录已关闭）——请手动登录")
    elif state == xtc.LOGIN_UNKNOWN:
        # 无法读取界面（息屏/锁屏/App 不在前台）时不再谎报"未登录"
        log.warning("暂时无法确认小天才登录态（界面无法读取或 App 不在前台）；"
                    "桥接会继续运行并按需自动恢复，不视为未登录")

    if xc_cfg.get("auto_install_adbkeyboard", True) and not args.no_adbkeyboard:
        adb.install_adbkeyboard()

    from ..bridge import MessageBridge, make_forwarder
    bridge = MessageBridge(cfg, adb, xtc, make_forwarder(cfg, log), logger=log)

    if args.catchup is not None:
        # 一次性补发：不启动轮询/webhook，只把"库里没有"的消息按原顺序补发出去。
        # 用途：桥接停过一段时间（ADB 掉线、设备休眠）后，把积压的图片/文字补齐。
        n = bridge.catchup_now(screens=int(args.catchup or 0))
        log.info(f"一次性补发结束：本次共转发 {n} 条")
        return

    bridge.start()
    if args.once:
        time.sleep(3)  # 至少执行一轮
        bridge.stop()
        log.info("--once 测试完成")
        return

    # 反向回调（NapCat / AstrBot 插件就绪后再启用 webhook.enabled）。
    # **必须放在 catchup / once 分支之后**：这两个分支不会调用 bridge.start()，
    # 任务队列没有消费者；先把 webhook 起起来的话，插件发来的入站消息会拿到
    # 200 OK 却被静默丢弃（旧代码的注释写着"不启动 webhook"，实现却正好相反）。
    # 顺带也避免端口被占用时 OSError 把 --catchup 补发流程直接打断。
    webhook_server = start_webhook(cfg, bridge, log)
    wh_cfg = cfg.get("webhook") or {}
    if webhook_server is not None and not (wh_cfg.get("allow_from")
                                           or wh_cfg.get("allow_groups")):
        log.warning("webhook 白名单为空：QQ->小天才 将拒绝所有消息，"
                    "请在 config.yaml -> webhook.allow_from（私聊）/ allow_groups（群聊）配置")

    log.info("桥接运行中，Ctrl+C 退出")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        bridge.stop()
        if webhook_server:
            webhook_server.shutdown()
        log.info("已停止")


def run_check(config_path=None) -> int:
    from ..adb_controller import (ADBController, AdbError, IS_WINDOWS, available_launchers,
                                platform_tag, waydroid_present)
    # **必须和正常运行用同一套 adb 配置**：以前这里直接 ADBController() 自动探测，于是
    # "检测用的 adb"和"桥接真正用的 adb"可能是两个不同的可执行文件（实机踩过：config 里
    # 写的是 platform-tools，--check 却报 LDPlayer 自带的那个），排障时会被彻底带偏。
    adb_cfg = {}
    root_cfg = {}
    xtc_cfg = {}
    try:
        cfg_path = runtime_paths.resolve_config(config_path)
        if cfg_path.exists():
            _c = load_config(str(cfg_path))
            from .. import speed_profile
            _p, _f, _pinned = speed_profile.apply_profile(_c)
            adb_cfg = (_c.get("adb") or {})
            root_cfg = (_c.get("root") or {})
            xtc_cfg = (_c.get("xiaotiancai") or {})
            print(f"速度档位: {_p}（套用 {len(_f)} 项默认值"
                  + (f"，另有 {len(_pinned)} 项在 config.yaml 里写死" if _pinned else "") + "）")
    except (Exception, SystemExit) as e:  # noqa: BLE001 配置有问题时退回自动探测，别让自检本身失败
        # 必须连 SystemExit 一起接住：load_config() 在配置非法时抛的是 SystemExit
        # （它是 BaseException 的子类，`except Exception` 接不住）。旧代码于是只打印
        # 一行解析错误就退出 1，平台/adb/UI dump/APK 等自检信息一条都看不到 ——
        # 而自检的价值恰恰是在环境（含配置）异常时给出诊断。
        adb_cfg = {}
        root_cfg = {}
        xtc_cfg = {}
        print(f"配置有误，已退回自动探测: {e}")
    try:
        adb = ADBController(adb_path=adb_cfg.get("path", ""),
                            host=adb_cfg.get("host", "127.0.0.1"),
                            port=int(adb_cfg.get("port", 5555)),
                            serial=adb_cfg.get("serial", ""),
                            extra_ports=adb_cfg.get("extra_ports") or [],
                            )
    except AdbError as e:
        print(f"FAIL 查找 adb: {e}")
        return 1
    print(f"平台: {platform_tag()}")
    print(f"adb: {adb.adb_path}")
    if IS_WINDOWS:
        print(f"内置探测：候选端口={adb._port_candidates()}")
    else:
        print(f"内置探测：Waydroid={waydroid_present()} "
              f"可用启动器={available_launchers() or '(无)'} 候选端口={adb._port_candidates()}")
    if not adb.is_connected():
        try:
            adb.connect()
        except Exception as e:  # noqa: BLE001
            print(f"FAIL 连接: {e}")
            return 1
    if not adb.is_connected():
        print("FAIL 连接：没有在线设备")
        print(adb._connect_hint())
        return 1
    print(adb.dump_diagnostics())
    # root（可选）：报告是否可用；可用时说明它能做什么、不能做什么
    try:
        from ..root_access import RootAccess, describe as describe_root
        _root = RootAccess(adb, root_cfg)
        for line in describe_root(_root, xtc_cfg.get("package", "com.xtc.watch")):
            print(line)
    except Exception as e:  # noqa: BLE001 诊断失败不影响自检
        print(f"root          : 探测失败 {e}")
    apk = runtime_paths.bundled_apk()
    print(f"捆绑 APK: {apk or '(未找到：设备上未安装 ADBKeyBoard 时无法输入中文)'}")
    plug = runtime_paths.resource_dir(runtime_paths.PLUGIN_SRC_DIR)
    print(f"捆绑插件: {plug or '(未找到：编译时需 --include-data-dir)'}"
          f"{'' if plug else f'（可用 --install-plugin 安装到 {runtime_paths.plugin_dir()}）'}")
    try:
        root = adb.dump_ui()
        print(f"UI dump: OK（{len(list(root.iter('node')))} 节点）")
    except Exception as e:  # noqa: BLE001
        print(f"UI dump: FAIL {e}")
    if not adb.adbkeyboard_ready():
        print("提示: 未检测到 ADBKeyBoard（main.py 启动时会自动安装本地 APK）")
    elif adb.current_ime() != "com.android.adbkeyboard/.AdbIME":
        print(f"提示: 当前输入法为 {adb.current_ime() or '(未知)'}，发送前会自动切到 ADBKeyBoard")
    print("自检完成。")
    return 0


if __name__ == "__main__":
    main()


def _run_im_mode(cfg: dict, log, args, webhook_ctx=None) -> None:
    """IM 模式：不启动 ADB，直接走小天才 IM 服务器。"""
    import threading as _threading
    import time as _time

    from ..im.server_xtc import ServerXiaotiancai

    xc_cfg = cfg.get("xiaotiancai") or {}
    log.info("运行模式: im（直连小天才 IM 服务器，不使用 ADB）")

    # 收消息需要知道"消息归属哪个联系人"（IM 帧里只有 watchId，没有显示名）
    _im_cfg = dict(xc_cfg)
    _im_cfg.setdefault("target_contact", str((cfg.get("target") or {}).get("xtc_contact") or ""))
    xtc = ServerXiaotiancai(_im_cfg, logger=log,
                            cache_path=str(runtime_paths.data_path("ui_send_cache.json")))
    contacts = getattr(xtc, "contacts", {}) or {}
    if contacts:
        log.info(f"已加载联系人映射 {len(contacts)} 条")
    else:
        log.warning("联系人映射为空：请在 config.yaml -> xiaotiancai.server.contacts "
                    "里配置「联系人名 -> 对方 imAccountId」，否则无法定位收件人")

    state = xtc.login_state(force=True)
    if state == xtc.NOT_LOGGED_IN:
        log.error("IM 会话不可用，请检查 xiaotiancai.server.credentials 指向的凭据文件")
        if args.once:
            return

    from ..bridge import MessageBridge, make_forwarder
    bridge = MessageBridge(cfg, getattr(xtc, "adb", None), xtc,
                           make_forwarder(cfg, log), logger=log)

    webhook_server = None
    wh_cfg = cfg.get("webhook") or {}
    if wh_cfg.get("enabled"):
        from ..qq_webhook import create_webhook_server

        webhook_server = create_webhook_server(
            bridge, host=wh_cfg.get("host", "127.0.0.1"),
            port=int(wh_cfg.get("port", 5000)),
            path=wh_cfg.get("path", "/qq_callback"),
            token=wh_cfg.get("token", ""), logger=log)
        _threading.Thread(target=webhook_server.serve_forever, daemon=True).start()
        log.info(f"反向回调已启动: http://{wh_cfg.get('host', '127.0.0.1')}:"
                 f"{wh_cfg.get('port', 5000)}{wh_cfg.get('path', '/qq_callback')}")

    bridge.start()
    if args.once:
        _time.sleep(3)
        bridge.stop()
        log.info("--once 测试完成")
        return

    log.info("桥接运行中（im 模式），Ctrl+C 退出")
    try:
        while True:
            _time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        bridge.stop()
        if webhook_server:
            webhook_server.shutdown()
        log.info("已停止")
