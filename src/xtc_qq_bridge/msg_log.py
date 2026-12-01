# -*- coding: utf-8 -*-
"""本地消息库：`/小天才 历史消息` 的数据源，同时是"这条消息处理过没有"的判定库。

记录桥接处理过的**真实对话消息**（手表侧读到的消息 + 从 QQ 发进小天才的消息），
不记录系统提示（发送成功/发送失败）、命令文本、桥接自己的回复。
每条记录都带**来源**（source：手表 / QQ私聊 xxx / QQ群 xxx），历史消息按来源标注。

分库（用户要求）
----------------
- `cap`：最多保留多少条；**0 = 不限制**。
- `shard_size`：每写满这么多条就新建一个分库文件；**0 = 不分库**（单文件，
  文件名沿用 `msg_log.json`，兼容旧数据）。
- `read_shards`：启动时加载最新几个分库用于判定/历史查询，默认 **1**。
  判定"这条消息在不在库里"只需要最新的库，所以默认只读一个，需要追溯更早数据时才惰性加载。

分库文件命名：`msg_log-0001.json`、`msg_log-0002.json` ……（序号补零，字典序即时间序；
首次开启分库时会把老的 `msg_log.json` 自动迁移成 `0001` 号分库）。

效率：追加时只重写**当前分库**（≤ shard_size 条），不像单文件那样每次重写全量。

内存：常驻进程最多在内存里保留 `cap` 条（只丢**完全落在窗口之外**的分库，部分
在窗口内的整库保留），需要时由 `_all_locked()` 惰性从磁盘补齐，因此内存占用有上界，
不随运行时长无限增长；`cap=0`（不限制）时全部保留，与单文件模式一致。
"""
from __future__ import annotations

import atexit
import json
import os
import threading
import time
import uuid
import weakref
from pathlib import Path

from . import runtime_paths

_SHARD_DIGITS = 4


class _ShardUnreadable(Exception):
    """分库文件**暂时**读不了（权限 / ACL / 杀软占用 / IO 错误）。

    这跟"内容损坏"必须分开：内容损坏才需要改名隔离，暂时读不了时改名反而会让
    一次偶发失败变成整库合法数据被永久移出（下次启动就读不到了）。
    """

    def __init__(self, path: Path, cause: OSError) -> None:
        super().__init__(f"{type(cause).__name__}: {cause}")
        self.path = path
        self.cause = cause


class _ShardCorrupt(Exception):
    """分库文件内容损坏（编码错误 / JSON 解析失败 / 顶层不是数组）。"""

    def __init__(self, path: Path, cause: Exception, isolated: bool) -> None:
        super().__init__(f"{type(cause).__name__}: {cause}")
        self.path = path
        self.cause = cause
        # 改名隔离是否成功；失败时原文件仍在，调用方绝不能往里追加/覆盖。
        self.isolated = isolated


# 节流刷盘参数（性能）：append() 位于每条消息的转发路径上，分库写满瞬间最坏要
# 231.84 ms；默认逐条同步写盘太贵。改为脏标记 + 合并写，最多每 `_FLUSH_INTERVAL`
# 秒或累计 `_FLUSH_PENDING` 条才真正落盘（首次 append 仍立即写，保证“刚写就崩”和安全）。
_FLUSH_INTERVAL = 1.0
_FLUSH_PENDING = 20

# “暂时不可读”分库的重试间隔（秒）：启动时被 ACL/杀软挡住的文件可能在运行中恢复，
# 但读失败不能永久缓存成“空库”。写盘/查询/判重路径都很热，所以重试按间隔节流，
# 避免一个长期锁死的文件让每条消息都多一次失败的系统调用。
_RETRY_INTERVAL = 2.0


def _path_key(path) -> str:
    """把消息库路径归一成比较用的 key（同一文件的不同写法视为同一个）。"""
    try:
        return os.path.normcase(os.path.abspath(os.fspath(path)))
    except (TypeError, ValueError):
        return str(path)


# 本进程里还活着的消息库实例：新建**同路径**实例前先把已有实例刷盘，
# 保证「同一进程内换一个实例读同一文件」仍能读到最新数据（测试/重启模拟依赖这个）。
# 跨进程可见性由 `_save()` 的「写前读磁盘并合并」保证。
_LIVE_LOGS: "weakref.WeakSet" = weakref.WeakSet()


def _flush_live_peers(path) -> None:
    """新建实例前，把同路径的存活实例的脏数据先落盘。"""
    key = _path_key(path)
    for obj in list(_LIVE_LOGS):
        try:
            if _path_key(obj.path) == key:
                obj.flush()
        except Exception:  # noqa: BLE001 别人的刷盘失败不影响本实例初始化
            continue


def _flush_all_logs() -> None:
    """进程退出前把脏数据落盘（等价于在 MessageBridge.stop() 里显式 flush）。"""
    for obj in list(_LIVE_LOGS):
        try:
            obj.flush(timeout=0.5)
        except Exception:  # noqa: BLE001 退出阶段不再抛异常
            continue


atexit.register(_flush_all_logs)


def _entry_sig(entry: dict) -> str:
    """条目的比较签名（合并磁盘/内存时判重、且不依赖字段顺序）。"""
    try:
        return json.dumps(entry, sort_keys=True, ensure_ascii=False)
    except (TypeError, ValueError):
        return repr(entry)


class MessageLog:
    def __init__(self, path: str = "", cap: int = 1000, shard_size: int = 0,
                 read_shards: int = 1, logger=None):
        # 默认放可写数据目录：Nuitka onefile 下是 exe 旁边，而不是退出即删的临时目录
        self.path = Path(path) if path else runtime_paths.data_path("msg_log.json")
        self.cap = max(0, int(cap))                 # 0 = 不限制
        self.shard_size = max(0, int(shard_size))   # 0 = 不分库
        self.read_shards = max(1, int(read_shards))
        self.logger = logger
        self._lock = threading.Lock()
        # 已加载的分库内容（旧 -> 新）；默认只有最新 read_shards 个
        self._entries: list[dict] = []
        # 内存中各分库的边界：[(分库序号, 该分库在 _entries 里的起始下标)]，旧 -> 新。
        # 序号 0 表示"不分库"时的 msg_log.json 本身。
        # `_cur_start` / `_current` / `_loaded_first_seq` 都由它推导（唯一真相来源），
        # 避免多份状态不同步 —— 曾经因为 `_cur_start` 写死为 0，在 read_shards>1 时
        # 把更老分库的内容一并写进最新分库文件（历史消息出现重复，且每轮重启翻倍）。
        self._mem_shards: list[tuple[int, int]] = [(0, 0)]
        # 非内存分库的条目缓存：分库序号 -> 条目（惰性从磁盘读入，供历史查询）。
        # 为什么按序号存：启动时最新分库暂时读不了时，我们会另起一个更大的新序号
        # 继续写，那个被跳过的分库序号**夹在**内存分库之间；只按“比内存最老分库
        # 更老”拼接会把它漏掉（判重/历史少一整库）。按序号拼回才不依赖它在哪一段。
        self._disk_cache: dict[int, list[dict]] = {}
        self._disk_cache_loaded = False
        # 启动/查询时“暂时不可读”的分库：序号 -> 路径。读到内容后并入 _disk_cache
        # 并移除标记；读失败绝不当成空库缓存，否则本进程余下时间都不会再读它。
        self._retry_shards: dict[int, Path] = {}
        self._last_retry = 0.0
        # 节流刷盘状态（见模块顶部 _FLUSH_*）：append() 只改内存并标脏，
        # 按间隔/条数合并写盘；flush() 供进程退出/测试显式落盘。
        self._dirty = False
        self._pending = 0
        self._last_save = 0.0
        self._save_warned = False                   # 写盘失败只告警一次
        self._save_failed = False                   # 上次落盘失败（节流窗口内不重试）
        self.last_error = ""                        # 最近一次写盘失败原因（诊断用）
        # 已告警过的"暂时不可读"分库（按文件名），避免历史查询每次重试都刷一条日志。
        self._unreadable_warned: set[str] = set()
        # 非内存分库的条数缓存：文件名 -> ((mtime_ns, size), 条数)。
        # 按 cap 从最新往回累加时要数老分库的条数，缓存避免每次 append 都重读整库。
        self._count_cache: dict[str, tuple[tuple[int, int], int]] = {}
        # 新建同路径实例前先把已有实例的脏数据落盘：本进程内跨实例可见性与
        # 原先的“每次 append 立即落盘”一致（跨进程由 _save 的读合并保证）。
        _flush_live_peers(self.path)
        self._load()
        _LIVE_LOGS.add(self)

    # ------------------------------------------------------------------ 内部状态
    @property
    def _cur_start(self) -> int:
        """当前分库在 `_entries` 里的起始下标（写盘只写这一段）。"""
        return self._mem_shards[-1][1]

    @property
    def _current(self) -> Path:
        """当前分库文件（不分库时就是 msg_log.json）。"""
        seq = self._mem_shards[-1][0]
        return self.path if not seq else self._shard_path(seq)

    @property
    def _loaded_first_seq(self) -> int:
        """内存里最老那个分库的序号（惰性补齐更老分库时的分界）。"""
        return self._mem_shards[0][0]

    # ------------------------------------------------------------------ 分库文件
    def _shard_files(self) -> list[Path]:
        """磁盘上**已存在**的分库文件（旧 -> 新）。

        注意：这里跟本实例有没有开分库（shard_size）无关——只要盘上有分库文件就要认，
        否则只读工具（live_probe / 历史消息查询）会以为库是空的。
        """
        pat = f"{self.path.stem}-{'[0-9]' * _SHARD_DIGITS}{self.path.suffix}"
        return sorted(self.path.parent.glob(pat))

    def _seq(self, p: Path) -> int:
        """分库文件的序号（裸文件名算 0）。"""
        try:
            return int(p.stem.rsplit("-", 1)[1])
        except (IndexError, ValueError):
            return 0

    def _shard_path(self, seq: int) -> Path:
        return self.path.with_name(
            f"{self.path.stem}-{seq:0{_SHARD_DIGITS}d}{self.path.suffix}")

    def _warn(self, msg: str) -> None:
        """写一条告警到日志（没有 logger 时直接打印，绝不静默丢信息）。"""
        if self.logger is not None:
            try:
                self.logger.warning(msg)
                return
            except Exception:  # noqa: BLE001 日志本身出错不能影响主流程
                pass
        print(msg)

    def _isolate_corrupt(self, p: Path, err: Exception) -> bool:
        """把**内容损坏**的分库改名隔离为 `*.corrupt-<时间戳>`，返回是否成功。

        为什么必须隔离：旧实现解析失败只返回 `[]`，随后 `append()` 用“只剩新条目”
        的内容覆盖该分库 —— 历史与 `seen()` 判重数据**永久丢失且毫无告警**，
        重启后这些消息会被当成新消息重新转发。改名保留原文件既方便事后人工抢救，
        也保证之后不会再往里追加（新分库从空文件重新开始）。

        改名失败时必须如实告警、且让调用方知道原文件还在（随后绝不能覆盖它）：
        日志若仍写“已改名隔离为 <原名>”会让人误以为有备份而删掉最后一份数据。
        """
        stamp = time.strftime("%Y%m%d-%H%M%S")
        dest = p.with_name(f"{p.name}.corrupt-{stamp}")
        try:
            n = 1
            while dest.exists():     # 同一秒内损坏多个分库时不要互相覆盖
                dest = p.with_name(f"{p.name}.corrupt-{stamp}-{n}")
                n += 1
            p.rename(dest)
        except OSError as rename_err:
            reason = f"{type(err).__name__}: {err}"
            self.last_error = (f"分库文件损坏且改名隔离失败（文件保留原样，本次不写入该文件）: "
                               f"{p.name}（{reason}；改名失败 {type(rename_err).__name__}: {rename_err}）")
            if p.name not in self._unreadable_warned:
                self._unreadable_warned.add(p.name)
                self._warn(self.last_error)
            return False
        reason = f"{type(err).__name__}: {err}"
        self.last_error = f"分库文件损坏已隔离: {dest.name}（{reason}）"
        self._warn(f"消息库文件损坏，已改名隔离为 {dest.name}（原内容保留，不再追加）: {reason}")
        return True

    def _read_file(self, p: Path) -> list[dict]:
        """读一个分库文件，并把“暂时读不了”和“内容损坏”分开处理。

        - 文件不存在：返回 []（可能是并发删除，不告警）；
        - 权限 / ACL / 杀软 / IO 等 OSError：抛 `_ShardUnreadable`，**不改名、不删除**。
          改名隔离只在内容确实损坏时做，否则一次暂时性读失败就会把整库合法数据
          永久移出加载范围；
        - 编码错误 / JSON 解析失败 / 顶层不是数组：改名隔离后抛 `_ShardCorrupt`，
          由调用方决定从空库继续还是另起新分库（隔离失败时原文件还在，不能覆盖）。
        """
        try:
            raw = p.read_bytes()
        except FileNotFoundError:
            return []
        except OSError as e:
            raise _ShardUnreadable(p, e) from e
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError) as e:   # UnicodeDecodeError / JSONDecodeError
            isolated = self._isolate_corrupt(p, e)
            raise _ShardCorrupt(p, e, isolated) from e
        if not isinstance(data, list):
            # 顶层不是数组同样属于损坏：按坏文件隔离，避免下一次 append 把它覆盖掉。
            cause = ValueError(f"顶层不是数组（{type(data).__name__}）")
            isolated = self._isolate_corrupt(p, cause)
            raise _ShardCorrupt(p, cause, isolated) from cause
        return [e for e in data if isinstance(e, dict)]

    def _note_unreadable(self, p: Path, err: Exception) -> None:
        """记录“暂时不可读”的告警，并把它挂进重试列表（同一文件告警只打印一次）。"""
        self.last_error = (f"分库文件暂时不可读（不是内容损坏，文件保留原样，"
                           f"写入会避开它）: {p.name}（{err}）")
        # 关键：记进重试列表。旧实现只在注释里说“下次查询再试”，但 _older 缓存与
        # “只读 seq < first”的条件让启动时被跳过的最新分库本进程永不重读 ——
        # 判重会把那一整库里的消息当成新消息重发，历史也少一整库。
        self._retry_shards[self._seq(p)] = p
        if p.name in self._unreadable_warned:
            return
        self._unreadable_warned.add(p.name)
        self._warn(self.last_error)

    def _invalidate_disk_cache(self) -> None:
        """丢弃非内存分库缓存，等下次查询按需重读。

        缓存内容全部来自磁盘上的分库文件，所以清掉是安全的：内存分库边界/保留窗口
        变化后，只要重新按序号读一遍盘上的非内存分库即可；暂时读不了的会重新进
        重试列表，不会被“空结果”永久占位。
        """
        self._disk_cache = {}
        self._disk_cache_loaded = False

    def _load_disk_cache_locked(self) -> None:
        """把内存里没有的分库读进缓存（只读一次，之后由重试列表补齐读失败的）。"""
        if self._disk_cache_loaded:
            return
        self._disk_cache_loaded = True
        mem_seqs = {seq for seq, _ in self._mem_shards}
        for p in self._shard_files():
            seq = self._seq(p)
            if seq in mem_seqs or seq in self._disk_cache:
                continue
            try:
                self._disk_cache[seq] = self._read_file(p)
            except _ShardUnreadable as e:
                # 暂时读不了：不进缓存（否则会被当成空库永久占位），挂重试列表。
                self._note_unreadable(p, e)
            except _ShardCorrupt:
                # 内容损坏已在 _read_file 里告警并尝试隔离；这里跳过即可。
                pass

    def _retry_unreadable_locked(self) -> None:
        """重新尝试读取“暂时不可读”的分库；成功则并入缓存并移除重试标记。

        为什么必须重试：启动时一个分库被权限/杀软/IO 暂时挡住，本次只能跳过；如果
        就此把它当成空库缓存，那个分库在本进程余下的生命周期里都不会再被读到 ——
        `read_shards>=2` 时被跳过的又往往是最新分库（判重最需要的那一库）。失败与
        “内容为空/损坏”严格区分：只有真正读到内容才清标记，失败就留着下轮再试。
        """
        if not self._retry_shards:
            return
        now = time.monotonic()
        if now - self._last_retry < _RETRY_INTERVAL:
            return
        self._last_retry = now
        mem_seqs = {seq for seq, _ in self._mem_shards}
        for seq, p in list(self._retry_shards.items()):
            if not p.exists():
                # 文件已被删除/改名隔离：没有可重试的内容了。
                self._retry_shards.pop(seq, None)
                continue
            if seq in mem_seqs:
                # 已经作为内存分库在用了（例如 _avoid_overwrite 换库后），不必再读。
                self._retry_shards.pop(seq, None)
                continue
            try:
                entries = self._read_file(p)
            except _ShardUnreadable as e:
                self._note_unreadable(p, e)      # 仍不可读：保留标记，下轮再试
                continue
            except _ShardCorrupt:
                self._retry_shards.pop(seq, None)  # 已按损坏处理（隔离或保留原样）
                self._disk_cache.pop(seq, None)
                continue
            self._disk_cache[seq] = entries
            self._retry_shards.pop(seq, None)

    def _load(self) -> None:
        # 首次开启分库：把老的单文件迁成 0001 号分库
        if self.shard_size and self.path.exists():
            first = self._shard_path(1)
            try:
                if not first.exists():
                    self.path.replace(first)
            except Exception:  # noqa: BLE001 迁移失败就按现状继续
                pass
        files = self._shard_files()
        self._invalidate_disk_cache()
        if files:
            # 只要磁盘上已经有分库文件就按分库读（哪怕本实例没开分库）：
            # 否则只读工具（live_probe / 历史消息）会看到"库是空的"这种假象。
            loaded = files[-self.read_shards:]
            self._entries = []
            self._mem_shards = []
            skipped: set[int] = set()   # 这次读不了、但文件仍在盘上的分库序号
            for p in loaded:
                seq = self._seq(p)
                try:
                    entries = self._read_file(p)
                except _ShardUnreadable as e:
                    # 暂时读不了：本次跳过它（数据仍在原文件里），换新分库写入。
                    skipped.add(seq)
                    self._note_unreadable(p, e)
                    continue
                except _ShardCorrupt as e:
                    if not e.isolated:
                        # 损坏但改名失败：文件还在，绝不能把它当当前分库继续追加。
                        # last_error 已由 _isolate_corrupt 写成“隔离失败/保留原样”，
                        # 这里不要再覆盖成“暂时不可读”，以免误导排查方向。
                        skipped.add(seq)
                    continue
                self._mem_shards.append((seq, len(self._entries)))
                self._entries.extend(entries)
            if not self._mem_shards:
                # 所有加载的分库都不可用：从头开始，且不复用它们的名称
                #（损坏的已改名隔离；暂时读不了的仍在原处，新序号一定避开它）。
                # 盘上已有分库时即使 shard_size=0 也要用新序号，避免写到单文件路径
                # 把可能存在的旧单文件数据覆盖掉。
                self._entries = []
                self._mem_shards = [(self._next_seq(), 0)]
            elif self._seq(loaded[-1]) in skipped:
                # 序号最大的分库这次读不了却仍占着文件名：若把更老的分库当“当前分库”
                # 继续追加，新数据会排在它前面，下次它恢复可读时顺序/判重都会错乱。
                # 因此另起一个新分库；老文件原样保留，下次启动还能重读。
                self._mem_shards.append((self._next_seq(), len(self._entries)))
            return
        # 没有分库文件：按单文件处理（单文件损坏时会先被隔离，随后写新文件）
        try:
            self._entries = self._read_file(self.path) if self.path.exists() else []
        except _ShardUnreadable as e:
            # 单文件暂时读不了：本次按空库运行，但写盘会拒绝覆盖它（见 _save）。
            self._note_unreadable(self.path, e)
            self._entries = []
        except _ShardCorrupt:
            self._entries = []
        self._mem_shards = [(1 if self.shard_size else 0, 0)]
        if not self.shard_size and self.cap:
            self._entries = self._entries[-self.cap:]

    def _next_seq(self) -> int:
        seqs = [self._seq(p) for p in self._shard_files()]
        seqs = [s for s in seqs if s > 0]
        return (max(seqs) + 1) if seqs else 1

    def _merge_shard(self, mem: list[dict], disk: list[dict]) -> list[dict]:
        """把磁盘上当前分库里有、内存里没有的条目合并进来（写入前调用）。

        多进程共用同一个数据目录时，各方都持有自己的内存快照；直接全量覆盖会让
        后写者把先写者刚追加的记录抹掉（实测：两个实例分别 append，磁盘只剩后者，
        重启后前者被重新转发）。合并按条目签名判重，磁盘独有的条目按时间插入。
        """
        if not disk:
            return mem
        out = list(mem)
        seen = {_entry_sig(e) for e in out}
        for e in disk:
            sig = _entry_sig(e)
            if sig in seen:
                continue
            seen.add(sig)
            # 按时间戳插入（保持“旧 -> 新”的顺序；时间不可比时退化为追加到末尾）
            pos = len(out)
            while pos > 0:
                prev, cur = out[pos - 1].get("t"), e.get("t")
                if not (isinstance(prev, (int, float)) and isinstance(cur, (int, float))):
                    break
                if prev > cur:
                    pos -= 1
                else:
                    break
            out.insert(pos, e)
        return out

    def _avoid_overwrite(self, target: Path, err: Exception) -> Path:
        """当前分库读不了时改写到新分库，绝不覆盖原文件。

        单文件模式（序号 0）没有“新分库”可换，只能让本次写盘失败（保留脏数据、
        下次重试）：宁可暂时不落盘，也不能把读不到的原文件覆盖成只剩内存里的几条。
        """
        if self._seq(target) <= 0:
            raise RuntimeError(f"消息库文件暂时不可读，本次不写盘以免覆盖原文件: "
                               f"{target.name}（{err}）") from err
        start = self._cur_start
        seq = self._next_seq()
        # 用当前分库在内存里的整段作为新分库的起点：极端情况下（原文件后来恢复可读）
        # 可能与原文件内容重复，但重复远好过丢消息。加载阶段读不了的分库在 _load 里
        # 已直接换了新序号，不会复制旧内容，因此这里只剩“运行中权限突然变化”这一条路径。
        self._mem_shards.append((seq, start))
        self._invalidate_disk_cache()
        new_path = self._shard_path(seq)
        self._warn(f"消息库分库 {target.name} 暂时不可读，已改写到新分库 {new_path.name}"
                   f"（原文件保留原样，稍后可再读）: {err}")
        return new_path

    def _save(self) -> bool:
        """只重写当前分库（这是分库带来的效率提升）；返回**是否确认写成功**。

        写盘前先重读该分库并把磁盘独有的条目合并进来：多实例不会互相丢记录
        （见 `_merge_shard`）。临时文件名带进程号与随机串，避免并发写互相踩踏。

        **失败/未确认时保留 `_dirty`**：轮换依赖“写满的分库已确认落盘”才敢换新分库，
        若照旧在 finally 里清掉脏标记，紧接着的轮换会让这批（最多 19 条）未落盘
        记录永久失去写入机会（_cur_start 越过它们之后不会再被重写）。
        """
        target = self._current
        tmp = ""
        ok = False
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            # 写盘路径也顺手给“暂时不可读”的分库一次重试：若它已恢复，先并入缓存，
            # 让判重/历史在本次进程内尽快恢复完整。
            self._retry_unreadable_locked()
            # 写后复核 + 重试：两个进程"同时读-改-写"的极小窗口里，对方可能读到我们
            # 写盘前的快照并把它写回、把我们刚写的记录覆盖掉。写完重新读一遍，发现
            # 自己的条目不在磁盘上就重新合并再写（最多 3 轮，双方会收敛到并集）。
            verified = False
            for _attempt in range(3):
                mem = self._entries[self._cur_start:]
                try:
                    disk = self._read_file(target) if target.exists() else []
                except _ShardUnreadable as e:
                    target = self._avoid_overwrite(target, e)
                    disk = []
                except _ShardCorrupt as e:
                    if not e.isolated:
                        target = self._avoid_overwrite(target, e)
                    disk = []      # 已改名隔离（原内容在 *.corrupt-* 里），可写新文件
                if disk:
                    mem = self._merge_shard(mem, disk)
                    if not self.shard_size and self.cap:   # 单文件模式仍受条数上限约束
                        mem = mem[-self.cap:]
                tmp = f"{target}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
                Path(tmp).write_text(json.dumps(mem, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, target)
                tmp = ""
                written = {_entry_sig(e) for e in mem}
                try:
                    now_disk = self._read_file(target) if target.exists() else []
                except (_ShardUnreadable, _ShardCorrupt):
                    # 文件已原子替换成功，只是复核读不了：不能因此判定失败，否则
                    # 一个长期读不了的分库会让轮换/清脏永远卡住。
                    verified = True
                    break
                if written.issubset({_entry_sig(e) for e in now_disk}):
                    verified = True
                    break          # 自己的条目都在 -> 本轮写入有效
            if verified:
                self.last_error = ""
                ok = True
            else:
                # 3 轮“写后复核”都确认不了自己的键：绝不能当成写成功。旧实现到这里
                # 直接 `last_error=""` + 视为成功，`_rotate_if_needed` 据此换新分库，
                # 于是被覆盖的那批记录既不在新分库、也不会再被旧分库重写 —— 永久丢失
                # 且毫无告警（D5 的确认偏差）。保留 dirty 与错误原因，等下一轮重试。
                self.last_error = ("消息库写后复核失败：3 轮写入后磁盘上仍缺本次的条目"
                                   "（可能被并发写入覆盖），保留脏数据待重试")
                if not self._save_warned:
                    self._save_warned = True
                    self._warn(f"消息库写入未确认（历史与判重可能缺记录，稍后重试）: "
                               f"{self.last_error}")
        except Exception as e:  # noqa: BLE001 写盘失败不影响运行，但要让用户知道
            # 静默失败会让"历史消息/是否已处理"的判定库悄悄停止更新（磁盘满、
            # 目录只读、被杀毒软件占用等），因此首次失败记一条告警。
            self.last_error = f"{type(e).__name__}: {e}"
            if tmp:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            if not self._save_warned:
                self._save_warned = True
                self._warn(f"消息库写入失败（历史与判重将停留在内存中）: {self.last_error}")
        finally:
            # 只有确认成功才清脏标记：失败/未确认时保留，轮换与后续 flush 才有机会重试。
            # 但刷新节流窗口（并清 pending），避免磁盘满时每条消息都重试写盘拖慢转发。
            self._save_failed = not ok
            if ok:
                self._dirty = False
            self._pending = 0
            self._last_save = time.time()
        return ok

    def _maybe_save(self) -> None:
        """节流刷盘：首次 append、累计条数到上限、或距上次写盘超过间隔时真正落盘。"""
        if not self._dirty:
            return
        now = time.time()
        if (self._last_save <= 0.0 or self._pending >= _FLUSH_PENDING
                or now - self._last_save >= _FLUSH_INTERVAL):
            self._save()

    def flush(self, timeout: float | None = None) -> None:
        """立即把脏数据落盘（进程退出 / 测试显式调用）。无脏数据时是空操作。

        `timeout`：等锁的最长秒数（atexit 里用短超时）。退出阶段若某个守护线程
        恰好持着锁且已被冻结，阻塞等待会让进程卡在退出上，宁可丢掉这一小段
        脏数据也要能正常退出。
        """
        acquired = self._lock.acquire() if timeout is None \
            else self._lock.acquire(timeout=timeout)
        if not acquired:
            return
        try:
            if self._dirty:
                self._save()
        finally:
            self._lock.release()

    def _rotate_if_needed(self) -> bool:
        """当前分库写满 -> 换新分库（并把更老的分库移出内存）。

        返回值表示这次是否发生了轮换：调用方据此**立即落盘**新分库的第一条记录
        （轮换本身很少发生，这一次同步写不影响性能，但能保证新分库文件立刻存在）。

        保存失败时**不轮换**：写满的分库一旦不再是 `_current`，就不会再被重写，
        那批未落盘的记录（最多 `_FLUSH_PENDING - 1` 条）会永久丢失。留在旧分库里
        继续标脏，下次 append / flush 会再试；代价只是该分库会暂时超出 shard_size
        几条，远小于丢消息的代价。
        """
        if not self.shard_size:
            return False
        if len(self._entries) - self._cur_start < self.shard_size:
            return False
        # 写满的分库必须在换到新分库**之前**成功落盘：确认成功才轮换。
        if self._dirty:
            if self._save_failed and time.time() - self._last_save < _FLUSH_INTERVAL:
                # 刚失败过：先在节流窗口内多留几条，别让磁盘满时每条 append 都写一次。
                return False
            if not self._save():
                return False
        self._mem_shards.append((self._next_seq(), len(self._entries)))
        self._trim_memory()
        return True

    def _trim_memory(self) -> None:
        """内存里只丢弃**完全落在 `cap` 窗口之外**的分库；部分在窗口内的整库保留。

        为什么要裁剪：常驻进程跑几周后 `_entries` 会积累到几万条，`seen()` 每次都要
        倒序扫一遍。但旧实现按“整库丢弃”算得过于激进：`cap` 小于一个分库时（或
        `cap` 不能被 `shard_size` 整除时），窗口起点落在某个分库中间，仍然必须保留
        这个分库 —— 否则内存里的 `count()/recent()` 会比磁盘少一整个分库的数据。
        `cap=0`（不限制）时不裁剪 —— “全部保留”是用户的显式选择。
        """
        if not (self.shard_size and self.cap):
            return
        while len(self._mem_shards) > 1:
            # 窗口起点：最近 cap 条在 _entries 里的下标。随每次裁剪重新计算。
            cutoff = len(self._entries) - self.cap
            if cutoff <= 0:                 # 总数还没超过 cap：全部都在窗口内
                break
            end_of_first = self._mem_shards[1][1]
            if end_of_first > cutoff:
                break          # 第一个分库有内容落在窗口内，整库保留
            if end_of_first <= 0:
                break
            del self._entries[:end_of_first]
            self._mem_shards.pop(0)
            self._mem_shards = [(seq, st - end_of_first) for seq, st in self._mem_shards]
            self._invalidate_disk_cache()   # 内存边界变了，非内存分库要重算

    def _disk_shard_count(self, p: Path) -> int | None:
        """数一个不在内存里的分库有多少条（按 (mtime, size) 缓存）；读不了返回 None。

        为什么需要：判断“某个老分库是否完全落在最近 cap 条之外”必须知道条数，
        不能拿 `shard_size` 猜（用户改过配置、分库可能未写满）。只从最新往回
        累加，累计到 cap 就停，因此通常只读 2~3 个文件；缓存避免每次 append 重读。
        """
        try:
            st = p.stat()
        except OSError:
            return None
        stamp = (st.st_mtime_ns, st.st_size)
        cached = self._count_cache.get(p.name)
        if cached and cached[0] == stamp:
            return cached[1]
        try:
            entries = self._read_file(p)
        except _ShardUnreadable as e:
            self._note_unreadable(p, e)
            return None
        except _ShardCorrupt as e:
            if not e.isolated:
                return None    # last_error 已记录“隔离失败/保留原样”
            entries = []       # 已改名隔离，不占保留窗口
        # 这次读成功：说明之前“暂时不可读”的分库已经恢复。顺手并入缓存并清掉
        # 重试标记，避免同一次 append 里先标记、随后查询又白读一遍。
        seq = self._seq(p)
        self._retry_shards.pop(seq, None)
        if self._disk_cache_loaded:
            self._disk_cache[seq] = entries
        n = len(entries)
        self._count_cache[p.name] = (stamp, n)
        return n

    def _enforce_shard_cap(self) -> None:
        """按「最近 cap 条」删掉窗口之外的旧分库（从最新分库往回累加条数）。

        旧实现用 `keep = ceil(cap / shard_size)` 按**分库个数**删，`cap < shard_size`
        时 `keep` 恒为 1 —— 一次轮换就把上一整个仍在保留窗口内的分库删掉（实测
        cap=1000、shard=2000 时只剩 1 条）。这里改为从最新分库往回累加实际条数，
        累计到 cap 即停：允许略多保留（分库粒度所致），但绝不会少保留。
        条数读不出来的老分库按“保留”处理（宁可多留，不能误删窗口内数据）。
        """
        if not (self.shard_size and self.cap):
            return
        files = self._shard_files()
        if not files:
            return
        # 内存里的分库直接按边界算条数（比读盘准，也包含尚未落盘的新条目）。
        mem_counts: dict[int, int] = {}
        for i, (seq, start) in enumerate(self._mem_shards):
            end = (self._mem_shards[i + 1][1]
                   if i + 1 < len(self._mem_shards) else len(self._entries))
            mem_counts[seq] = max(0, end - start)
        keep: set[int] = set()
        total = 0
        for p in reversed(files):
            seq = self._seq(p)
            n = mem_counts.get(seq)
            if n is None:
                n = self._disk_shard_count(p)
            keep.add(seq)
            if n is None:
                continue       # 读不出来的老分库：保留，也保守地不把它算进累计条数
            total += n
            if total >= self.cap:
                break          # 更老的分库已经整库落在窗口之外
        deleted = False
        for p in files:
            if self._seq(p) in keep:
                continue
            try:
                p.unlink()
                deleted = True
                self._count_cache.pop(p.name, None)
            except OSError:
                pass
        if deleted:
            # 缓存里可能有已删分库的条目，必须重算
            self._invalidate_disk_cache()
        # 被删掉的分库若还在内存里，也要一并丢弃（否则 count()/recent() 会算进已删除的数据）
        existing = {self._seq(p) for p in self._shard_files()}
        while len(self._mem_shards) > 1 and self._mem_shards[0][0] not in existing:
            start = self._mem_shards[1][1]
            if start > 0:
                del self._entries[:start]
            self._mem_shards.pop(0)
            self._mem_shards = [(seq, st - start) for seq, st in self._mem_shards]
            self._invalidate_disk_cache()

    # ------------------------------------------------------------------ 写入 / 查询
    def append(self, kind: str, sender: str, text: str,
               t: float | None = None, source: str = "",
               source_id: str = "", media: str = "") -> None:
        """追加一条消息。

        kind:      'xtc'（手表侧）/ 'qq'（QQ 发入小天才）
        source:    人类可读来源标签，如「手表」「QQ私聊 10001」「QQ群 123456」
        source_id: 来源标识（QQ 号 / 群号 / 联系人名），便于按来源过滤
        media:     图片/表情在 `media_store` 里的短引用码（没有图时为空）。
                   只存这个十几字节的码，图片本体在 data/history_media/ 下，
                   历史消息据此可以显示 `[图片 #code]` 并用 `/小天才 查看图片 code` 取回。
        """
        text = str(text or "").strip()
        if not text:
            return
        entry = {
            "t": t if t is not None else time.time(),
            "kind": kind,
            "sender": str(sender or "").strip(),
            "text": text,
            "source": str(source or "").strip(),
            "source_id": str(source_id or "").strip(),
        }
        if media:
            entry["media"] = str(media)
        with self._lock:
            rotated = self._rotate_if_needed()
            self._entries.append(entry)
            if not self.shard_size and self.cap and len(self._entries) > self.cap:
                del self._entries[:len(self._entries) - self.cap]
            self._dirty = True
            self._pending += 1
            # 发生轮换时立即落盘（新分库文件马上建立、第一条记录不延迟）；
            # 其余情况走节流：append 在每条消息的转发路径上，逐条全量写盘太贵。
            if rotated:
                self._save()
            else:
                self._maybe_save()
            # 保留窗口按“逻辑条目”算（含节流窗口里尚未落盘的新条目），因此这里
            # 可以立即按窗口删旧分库；被删的整库一定落在窗口之外，不会少保留。
            self._enforce_shard_cap()

    def seen(self, text: str, kind: str = "") -> bool:
        """库里有没有这条消息（只查已加载的分库，默认就是最新那个）。

        这是"从最新往回走、撞库即停"的判定入口：命中说明这条已经处理过。
        """
        needle = str(text or "").strip()
        if not needle:
            return False
        with self._lock:
            # 判重前先给“暂时不可读”的分库一次重试机会：启动时被跳过的最新分库
            # 一旦恢复，就必须参与判重，否则里面处理过的消息会被当新消息重发。
            self._retry_unreadable_locked()
            for e in reversed(self._entries):        # 从新往旧找，命中更快
                if e.get("text") == needle and (not kind or e.get("kind") == kind):
                    return True
            # 重试成功的最新分库不在 _entries 里（当时我们另起新分库继续写），但它
            # 仍属于“已加载的最新范围”。只扫序号不低于内存最老分库的缓存分库：
            # 更老的分库只服务历史查询，不该悄悄放大“这条消息处理过没有”的判定。
            if self._disk_cache:
                first = self._loaded_first_seq
                for seq, entries in self._disk_cache.items():
                    if seq < first:
                        continue
                    for e in reversed(entries):
                        if e.get("text") == needle and (not kind or e.get("kind") == kind):
                            return True
        return False

    def _all_locked(self) -> list[dict]:
        """已加载的 + 盘上其余分库（按分库序号拼回，不重复计入内存里已有的）。

        为什么按序号拼：`_entries` 里可能已经包含本进程自己写出来的多个分库；启动时
        暂时读不了的分库被跳过后，我们又会用更大的新序号继续写，于是那个分库的序号
        可能夹在内存分库之间（甚至比内存分库新）。只按“比最老分库更老”来补，会让
        它永远进不来 —— 判重/历史少一整库。按序号取并集之后，无论它落在哪一段都能
        回到正确位置，也不会把同一批消息数两遍（内存分库的序号不再从缓存里取）。

        注意提前返回的条件：只有**确实处于单文件模式**（内存里唯一的分库序号是 0）
        才能直接返回内存。不能看配置项 `self.shard_size` —— 盘上已有分库、用户又把
        `msg_log.shard_size` 改成 0 时，`_load()` 仍按分库只读最新几个；若这里按
        “没开分库”提前返回，更老的分库就永远不会被读：`/小天才 历史消息` 丢老消息，
        `seen()` 漏判导致重复转发。
        """
        if self._mem_shards and self._mem_shards[0][0] == 0:
            return self._entries
        self._load_disk_cache_locked()
        # 历史查询也是重试“暂时不可读”分库的时机：恢复了就并入，没恢复就下次再试。
        self._retry_unreadable_locked()
        if not self._disk_cache:
            return self._entries
        mem_by_seq: dict[int, list[dict]] = {}
        for i, (seq, start) in enumerate(self._mem_shards):
            end = (self._mem_shards[i + 1][1]
                   if i + 1 < len(self._mem_shards) else len(self._entries))
            mem_by_seq[seq] = self._entries[start:end]
        out: list[dict] = []
        for seq in sorted(set(mem_by_seq) | set(self._disk_cache)):
            if seq in mem_by_seq:
                out.extend(mem_by_seq[seq])
            else:
                out.extend(self._disk_cache[seq])
        return out

    def recent(self, count: int = 20) -> list[dict]:
        """返回最近 count 条（时间从旧到新）；不够时惰性加载更老的分库。"""
        n = max(1, int(count))
        with self._lock:
            items = self._all_locked()
            return list(items[-n:])

    def find_media(self, code: str) -> dict | None:
        """按图片引用码找那条消息（`/小天才 查看图片 <code>` 用）。

        除了精确命中，还接受"码的前缀"：用户从历史里抄码容易少几位，
        只要前缀在全部记录里**唯一**就认定。多个命中返回 None（宁可让用户重抄，
        也不要发错图 —— 与表情取图"重名不猜"的原则一致）。

        先转 str：码可能来自 HTTP 请求体，JSON 里的数字会让 .strip() 抛 AttributeError。
        """
        want = str(code or "").strip().lower()
        if not want:
            return None
        with self._lock:
            items = list(self._all_locked())
        hits = [e for e in items
                if (e.get("media") or "").lower() == want]
        if len(hits) == 1:
            return hits[0]
        if len(want) >= 4:
            pref = [e for e in items
                    if (e.get("media") or "").lower().startswith(want)]
            if len(pref) == 1:
                return pref[0]
            if len(pref) > 1:
                return None
        return None

    def media_codes(self) -> list[str]:
        """出现过的图片引用码（诊断用）。"""
        with self._lock:
            items = list(self._all_locked())
        return [str(e["media"]) for e in items if e.get("media")]

    def sources(self) -> list[str]:
        """出现过的来源标签（按首次出现顺序）。"""
        with self._lock:
            items = self._all_locked()
        out: list[str] = []
        for e in items:
            tag = (e.get("source") or e.get("kind") or "").strip()
            if tag and tag not in out:
                out.append(tag)
        return out

    def count(self) -> int:
        with self._lock:
            return len(self._all_locked())

    def shard_count(self) -> int:
        """分库文件数（诊断用）；单文件模式返回 1。"""
        return len(self._shard_files()) or (1 if self.path.exists() else 0)

    def memory_entries(self) -> int:
        """常驻内存里的条数（诊断用：应稳定在 read_shards 个分库以内）。"""
        return len(self._entries)
