"""回收目录里「删除」批次的自动清理: 按保留天数与容量上限永久清理最旧的批次.

只管类型为 ``delete`` 的批次 (删除任务与零散删除挪进来的内容); 旧图片回收站的批次、重复影片处理与清除旧文件
挪进来的内容, 以及没有清单的历史内容不自动清理, 由用户在回收站面板处置. 清理走 ``fsops.purge`` (写清理记录).
测试模式开启时什么也不做: 此时清理只会把内容再挪进存放处, 没有意义.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import structlog

from .. import failures
from ..utils.settle import stop_requested, write_in_thread
from ..utils.threads import in_thread
from . import fsops
from .journal import get_journal
from .recycle import (
    BATCH_MANIFEST_NAME,
    LedgerUnreadable,
    TrashBatchKind,
    batch_originals,
    is_reparse,
    last_ledger_time,
    read_manifest,
    remove_batch,
    store_refusal,
    tree_size,
)
from .rules import TRASH_DIRNAME
from .trash import IMAGE_TRASH_LIST_LIMIT  # (fork)

logger = structlog.get_logger()


@dataclass
class PurgeSummary:
    batches: int = 0
    """清理掉的批次数."""
    bytes: int = 0
    """清理掉的字节数."""
    failed: list[str] = field(default_factory=list)
    """没清理掉的批次及原因."""


def _remove_batch(batch_dir: Path) -> None:
    """永久删除一个批次 (改名、删内容、最后删清单, 见 ``recycle.remove_batch``)."""
    remove_batch(batch_dir, fsops.rmtree_nofollow, check_child=fsops.refuse_mounts)  # (fork)


def _expired(batch_dir: Path, started_at: datetime, *, now: datetime, retention_days: int) -> bool:
    """开始时间与台账最后一条的时间都已超过保留期; 任一在未来 (时钟错乱) 都不算到期."""
    keep = timedelta(days=retention_days)
    if started_at > now or now - started_at < keep:
        return False
    try:
        last = last_ledger_time(batch_dir)
    except LedgerUnreadable:  # (fork) 读不出不算到期
        return False
    return last is None or (last <= now and now - last >= keep)


@write_in_thread
def purge_expired(
    library_root: Path,
    *,
    retention_days: int,
    max_bytes: int,
    now: datetime | None = None,
    ledger_only: bool = False,
) -> PurgeSummary:
    """清理 ``library_root`` 回收目录里到期或超出容量的删除批次.

    ``retention_days`` 为 0 不按时间清理, ``max_bytes`` 为 0 不按容量清理. 先清到期的, 再在剩下的里从最旧的
    开始清到总量不超过 ``max_bytes`` (容量按批次整批清理, 因此可能清得比上限略多).

    ``ledger_only``: 没有台账的批次一律不碰 (库根之外的回收目录).

    (fork) 调用方取消 (退出程序) 时做完手上这一批就停, 没清的下次再清.
    """
    summary = PurgeSummary()
    if get_journal().active or (retention_days <= 0 and max_bytes <= 0):
        return summary
    now = now or datetime.now(UTC)
    trash_dir = library_root / TRASH_DIRNAME
    refusal = store_refusal(trash_dir, library_root)
    if refusal is not None:
        summary.failed.append(f"{TRASH_DIRNAME}: {refusal}")
        logger.warning("trash purge refused", trash=str(trash_dir), reason=refusal)
        return summary
    try:
        children = [child for child in trash_dir.iterdir() if child.is_dir() and not is_reparse(child)]
    except FileNotFoundError:
        return summary
    except OSError as exc:  # (fork) 列不出不是「没有批次」
        summary.failed.append(f"{TRASH_DIRNAME}: 回收目录读不出, {failures.reason_of(exc)}")
        failures.note(f"trash_list:{library_root}", "回收目录读不出, 到期清理没做", exc)
        return summary
    failures.ok(f"trash_list:{library_root}")
    batches: list[tuple[datetime, Path]] = []
    unreadable: LedgerUnreadable | None = None  # (fork)
    for child in children:
        if stop_requested():  # (fork)
            return summary
        manifest = read_manifest(child)
        if manifest is None and (child / BATCH_MANIFEST_NAME).exists():  # (fork) 清单在但读不出
            summary.failed.append(f"{child.name}: 批次清单读不出, 这一批不会自动清理")
            logger.warning("trash batch manifest unreadable", batch=str(child))
        if manifest is not None and manifest.kind is TrashBatchKind.DELETE:
            if ledger_only and not batch_originals(child):  # (fork)
                continue
            try:  # (fork) 台账读不出就不知道里面的文件是什么时候放进来的: 按时间、按容量都不清
                last_ledger_time(child)
            except LedgerUnreadable as exc:
                summary.failed.append(f"{child.name}: {exc}, 这一批没有清")
                logger.warning("trash batch kept, ledger unreadable", batch=str(child), error=str(exc))
                unreadable = exc
                continue
            batches.append((manifest.started_at, child))
    batches.sort(key=lambda item: (item[0], item[1].name))
    key = f"trash_ledger:{library_root}"  # (fork)
    if unreadable is None:
        failures.ok(key)
    else:
        failures.note(
            key, "回收台账读不出, 有批次暂不清理", unreadable, threshold=1, hint="确认后可在回收站里手动清理这一批"
        )

    def purge(batch_dir: Path, reason: str) -> bool:
        size = tree_size(batch_dir)
        try:
            fsops.purge(batch_dir, library_root=library_root, reason=reason, remover=_remove_batch)
        except (OSError, ValueError) as exc:
            summary.failed.append(f"{batch_dir.name}: {exc}")
            logger.warning("trash purge failed", batch=str(batch_dir), error=str(exc))
            return False
        summary.batches += 1
        summary.bytes += size
        return True

    remaining: list[tuple[datetime, Path]] = []
    for started_at, batch_dir in batches:
        if stop_requested():  # (fork)
            return summary
        if retention_days > 0 and _expired(batch_dir, started_at, now=now, retention_days=retention_days):
            if not purge(batch_dir, f"超过保留期 {retention_days} 天"):
                remaining.append((started_at, batch_dir))
        else:
            remaining.append((started_at, batch_dir))
    if max_bytes > 0:
        sizes: dict[Path, int] = {}
        for _started, batch_dir in remaining:
            if stop_requested():  # (fork)
                return summary
            sizes[batch_dir] = tree_size(batch_dir)
        total = sum(sizes.values())
        for _started, batch_dir in remaining:
            if total <= max_bytes or stop_requested():  # (fork)
                break
            if purge(batch_dir, f"超过容量上限 {max_bytes} 字节"):
                total -= sizes[batch_dir]
    return summary


def _manual_batches(library_root: Path) -> list[Path]:
    """(fork) 手动清理管得到的批次目录: 带清单、不是链接 (与 ``purge_batches`` 的判据相同). 回收目录是链接等情况下为空."""
    trash_dir = library_root / TRASH_DIRNAME
    if store_refusal(trash_dir, library_root) is not None:
        return []
    try:
        children = sorted(trash_dir.iterdir())
    except FileNotFoundError:
        return []
    return [c for c in children if c.is_dir() and not is_reparse(c) and read_manifest(c) is not None]


@dataclass
class TrashUsage:
    """(fork) 回收站里现有的批次."""

    names: list[str] = field(default_factory=list)
    bytes: int = 0
    listed_bytes: int = 0
    """名单前 ``IMAGE_TRASH_LIST_LIMIT`` 批 (一次清得掉的) 的占用."""


@in_thread
def trash_usage(library_root: Path) -> TrashUsage:
    """(fork) 全部批次的名字与占用 (不受列表接口的文件条数上限影响); 回收目录读不出时抛 ``OSError``."""
    batches = _manual_batches(library_root)
    sizes = [tree_size(b) for b in batches]
    return TrashUsage(
        names=[b.name for b in batches], bytes=sum(sizes), listed_bytes=sum(sizes[:IMAGE_TRASH_LIST_LIMIT])
    )


@write_in_thread
def purge_batches(library_root: Path, names: list[str], *, reason: str) -> PurgeSummary:
    """手动永久清理指定的批次 (任意类型, 但必须带清单); 名字不合法或没有清单的记入失败, 不动磁盘."""
    summary = PurgeSummary()
    trash_dir = library_root / TRASH_DIRNAME
    refusal = store_refusal(trash_dir, library_root)
    if refusal is not None:
        summary.failed.append(f"{TRASH_DIRNAME}: {refusal}")
        return summary
    for name in dict.fromkeys(names):
        batch_dir = trash_dir / name
        if not name or name in {".", ".."} or any(ch in name for ch in "/\\:") or read_manifest(batch_dir) is None:
            summary.failed.append(f"{name}: 不是回收站里的批次")
            continue
        if is_reparse(batch_dir):
            summary.failed.append(f"{name}: 批次目录是链接")
            continue
        size = tree_size(batch_dir)
        try:
            fsops.purge(batch_dir, library_root=library_root, reason=reason, remover=_remove_batch)
        except (OSError, ValueError) as exc:
            summary.failed.append(f"{name}: {exc}")
            continue
        summary.batches += 1
        summary.bytes += size
    return summary
