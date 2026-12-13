"""成果清单核对: 把清单里「应有东西」的当前行逐个和磁盘比, 只读、不改 NAS、不修复.

每行得到一个状态 (``CheckStatus``):

- ``ok``: 一致.
- ``missing``: 丢了 (路径上什么都没有).
- ``modified``: 被改了 -- 大小不同、小文件哈希不同; 大文件 (清单里没有哈希) 只比大小和修改时间 (容差 ``MTIME_TOLERANCE_NS``, 与测试模式账本一致);
  符号链接目标不同也算. 有原文的 (NFO / strm / 字幕) 给出和清单里原文的差异摘要 (``text_diff``).
- ``replaced``: 被换成别的东西 (清单记的是文件, 现在是链接 / 目录, 或反过来).
- ``unreadable``: 读不了 (库根不可达、权限、网络错误): 不能据此说丢了或被改了.

库根不可达 (NAS 掉线) 时整库的行一律 ``unreadable``, 不会被误报成「丢了」. 读 NAS 要限速: 调用方一次只读一个文件, 每秒不超过
``max_per_second`` 个 (见 ``check_batch``).
"""

from __future__ import annotations

import difflib
import os
import stat
import time
from collections.abc import Callable, Iterable, Mapping
from compression import zstd
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from ..utils.path import link_target
from .journal import HASH_LIMIT_BYTES, MTIME_TOLERANCE_NS
from .outputs import TEXT_KINDS, file_sha256

DETAIL_LIMIT = 4000
"""说明文字的上限 (字符)."""
DIFF_LINES = 12
"""差异摘要最多列出的变化行数."""
DEFAULT_MAX_PER_SECOND = 20


class CheckStatus(StrEnum):
    OK = "ok"
    MISSING = "missing"
    MODIFIED = "modified"
    REPLACED = "replaced"
    UNREADABLE = "unreadable"


@dataclass(frozen=True)
class RowCheck:
    status: CheckStatus
    detail: str | None = None


def text_diff(old: bytes, new: bytes) -> str:
    """两份文本的差异摘要: 先给增删行数, 再列前几处变化 (每行截断)."""
    old_lines = old.decode("utf-8", errors="replace").splitlines()
    new_lines = new.decode("utf-8", errors="replace").splitlines()
    changes = [
        line
        for line in difflib.unified_diff(old_lines, new_lines, lineterm="", n=0)
        if line[:1] in "+-" and not line.startswith(("+++", "---"))
    ]
    added = sum(1 for line in changes if line.startswith("+"))
    removed = len(changes) - added
    shown = [(line if len(line) <= 160 else line[:157] + "...") for line in changes[:DIFF_LINES]]
    head = f"增 {added} 行 / 删 {removed} 行"
    more = f"\n... 另有 {len(changes) - DIFF_LINES} 处变化" if len(changes) > DIFF_LINES else ""
    return (head + "\n" + "\n".join(shown) + more)[:DETAIL_LIMIT]


def _entry_of(mode: int) -> str:
    if stat.S_ISLNK(mode):
        return "link"
    if stat.S_ISDIR(mode):
        return "dir"
    return "file"


_ENTRY_NAMES = {"file": "文件", "link": "链接", "dir": "目录"}


def check_row(row: Mapping[str, Any]) -> RowCheck:
    """核对一行 (``OutputsStore.checkable`` 给出的完整行, 含原文)."""
    path = Path(row["path"])
    try:
        st = os.lstat(path)
    except FileNotFoundError, NotADirectoryError:
        return RowCheck(CheckStatus.MISSING, "路径上没有东西")
    except OSError as exc:
        return RowCheck(CheckStatus.UNREADABLE, f"读不了: {exc}")
    expected = row.get("entry") or "file"
    actual = _entry_of(st.st_mode)
    if actual != expected:
        return RowCheck(
            CheckStatus.REPLACED, f"清单记的是{_ENTRY_NAMES.get(expected, expected)}, 现在是{_ENTRY_NAMES[actual]}"
        )
    if actual == "dir":
        return RowCheck(CheckStatus.OK)
    if actual == "link":
        try:
            now = str(link_target(path))
        except OSError as exc:
            return RowCheck(CheckStatus.UNREADABLE, f"读不了链接目标: {exc}")
        want = row.get("link_target")
        if want is not None and now != want:
            return RowCheck(CheckStatus.MODIFIED, f"链接目标不同: 清单 {want}, 现在 {now}")
        return RowCheck(CheckStatus.OK)
    return _check_file(row, path, st)


def _check_file(row: Mapping[str, Any], path: Path, st: os.stat_result) -> RowCheck:
    want_size = row.get("size")
    want_sha = row.get("sha256")
    if want_size is not None and st.st_size != want_size:
        detail = f"大小不同: 清单 {want_size} 字节, 现在 {st.st_size} 字节"
        return RowCheck(CheckStatus.MODIFIED, detail + _diff_suffix(row, path))
    if want_sha is None:
        # 大文件 (或当时读不了): 只比大小与修改时间.
        want_mtime = row.get("mtime_ns")
        if want_mtime is not None and abs(st.st_mtime_ns - want_mtime) > MTIME_TOLERANCE_NS:
            return RowCheck(CheckStatus.MODIFIED, "修改时间不同 (大小一致, 未比对内容)")
        return RowCheck(CheckStatus.OK)
    if st.st_size > HASH_LIMIT_BYTES:
        return RowCheck(CheckStatus.OK)
    try:
        now = file_sha256(path)
    except OSError as exc:
        return RowCheck(CheckStatus.UNREADABLE, f"读不了: {exc}")
    if now == want_sha:
        return RowCheck(CheckStatus.OK)
    return RowCheck(CheckStatus.MODIFIED, "内容哈希不同" + _diff_suffix(row, path))


def _diff_suffix(row: Mapping[str, Any], path: Path) -> str:
    """有清单原文的种类 (NFO / strm / 字幕), 附上和现状的差异摘要."""
    content = row.get("content")
    if content is None or row.get("kind") not in TEXT_KINDS:
        return ""
    try:
        old = zstd.decompress(bytes(content))
        with path.open("rb") as handle:
            new = handle.read(256 * 1024 + 1)
    except OSError, ValueError:
        return ""
    if len(new) > 256 * 1024:
        return "\n(现在的文件太大, 不给差异)"
    return "\n" + text_diff(old, new)


def root_reachable(root: str | None, cache: dict[str, bool]) -> bool:
    """库根目录是否读得到 (一次核对里每个库根只探测一次); 没记库根的行按可达处理."""
    if not root:
        return True
    if root not in cache:
        try:
            cache[root] = Path(root).is_dir()
        except OSError:
            cache[root] = False
    return cache[root]


def check_batch(
    rows: Iterable[Mapping[str, Any]],
    *,
    max_per_second: int,
    reachable: dict[str, bool],
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> list[tuple[Mapping[str, Any], RowCheck]]:
    """一个接一个核对 (同一时刻只读一个文件), 相邻两次读之间至少隔 ``1 / max_per_second`` 秒."""
    interval = 1.0 / max(1, max_per_second)
    results: list[tuple[Mapping[str, Any], RowCheck]] = []
    last = clock() - interval
    for row in rows:
        if not root_reachable(row.get("library_root"), reachable):
            results.append((row, RowCheck(CheckStatus.UNREADABLE, f"库根不可达: {row.get('library_root')}")))
            continue
        wait = interval - (clock() - last)
        if wait > 0:
            sleep(wait)
        last = clock()
        try:
            results.append((row, check_row(row)))
        except Exception as exc:  # 一行出错不拖累其余
            results.append((row, RowCheck(CheckStatus.UNREADABLE, f"{type(exc).__name__}: {exc}")))
    return results
