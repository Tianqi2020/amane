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

from ..utils.threads import in_thread
from . import fsops
from .journal import get_journal
from .recycle import BATCH_LEDGER_NAME, BATCH_MANIFEST_NAME, TrashBatchKind, last_ledger_time, read_manifest, tree_size
from .rules import TRASH_DIRNAME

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
    """永久删除一个批次: 先删内容, 最后才删台账与清单, 再删目录.

    中途失败 (文件被占用等) 时批次仍带清单, 照常出现在回收站里并由下一轮清理重试, 不会留下没人认领的孤儿内容.
    """
    for child in sorted(batch_dir.iterdir()):
        if child.name not in {BATCH_MANIFEST_NAME, BATCH_LEDGER_NAME}:
            fsops.rmtree_nofollow(child)
    (batch_dir / BATCH_LEDGER_NAME).unlink(missing_ok=True)
    (batch_dir / BATCH_MANIFEST_NAME).unlink(missing_ok=True)
    batch_dir.rmdir()


def _expired(batch_dir: Path, started_at: datetime, *, now: datetime, retention_days: int) -> bool:
    """开始时间与台账最后一条的时间都已超过保留期; 任一在未来 (时钟错乱) 都不算到期."""
    keep = timedelta(days=retention_days)
    if started_at > now or now - started_at < keep:
        return False
    last = last_ledger_time(batch_dir)
    return last is None or (last <= now and now - last >= keep)


@in_thread
def purge_expired(
    library_root: Path,
    *,
    retention_days: int,
    max_bytes: int,
    now: datetime | None = None,
) -> PurgeSummary:
    """清理 ``library_root`` 回收目录里到期或超出容量的删除批次.

    ``retention_days`` 为 0 不按时间清理, ``max_bytes`` 为 0 不按容量清理. 先清到期的, 再在剩下的里从最旧的
    开始清到总量不超过 ``max_bytes`` (容量按批次整批清理, 因此可能清得比上限略多).
    """
    summary = PurgeSummary()
    if get_journal().active or (retention_days <= 0 and max_bytes <= 0):
        return summary
    now = now or datetime.now(UTC)
    trash_dir = library_root / TRASH_DIRNAME
    try:
        children = [child for child in trash_dir.iterdir() if child.is_dir() and not child.is_symlink()]
    except OSError:
        return summary
    batches: list[tuple[datetime, Path]] = []
    for child in children:
        manifest = read_manifest(child)
        if manifest is not None and manifest.kind is TrashBatchKind.DELETE:
            batches.append((manifest.started_at, child))
    batches.sort(key=lambda item: (item[0], item[1].name))

    def purge(batch_dir: Path, reason: str) -> bool:
        size = tree_size(batch_dir)
        try:
            fsops.purge(batch_dir, library_root=library_root, reason=reason, remover=_remove_batch)
        except OSError as exc:
            summary.failed.append(f"{batch_dir.name}: {exc}")
            logger.warning("trash purge failed", batch=str(batch_dir), error=str(exc))
            return False
        summary.batches += 1
        summary.bytes += size
        return True

    remaining: list[tuple[datetime, Path]] = []
    for started_at, batch_dir in batches:
        if retention_days > 0 and _expired(batch_dir, started_at, now=now, retention_days=retention_days):
            if not purge(batch_dir, f"超过保留期 {retention_days} 天"):
                remaining.append((started_at, batch_dir))
        else:
            remaining.append((started_at, batch_dir))
    if max_bytes > 0:
        sizes = {batch_dir: tree_size(batch_dir) for _started, batch_dir in remaining}
        total = sum(sizes.values())
        for _started, batch_dir in remaining:
            if total <= max_bytes:
                break
            if purge(batch_dir, f"超过容量上限 {max_bytes} 字节"):
                total -= sizes[batch_dir]
    return summary


@in_thread
def purge_batches(library_root: Path, names: list[str], *, reason: str) -> PurgeSummary:
    """手动永久清理指定的批次 (任意类型, 但必须带清单); 名字不合法或没有清单的记入失败, 不动磁盘."""
    summary = PurgeSummary()
    trash_dir = library_root / TRASH_DIRNAME
    for name in dict.fromkeys(names):
        batch_dir = trash_dir / name
        if not name or name in {".", ".."} or any(ch in name for ch in "/\\:") or read_manifest(batch_dir) is None:
            summary.failed.append(f"{name}: 不是回收站里的批次")
            continue
        if batch_dir.is_symlink() or batch_dir.is_junction():
            summary.failed.append(f"{name}: 批次目录是链接")
            continue
        size = tree_size(batch_dir)
        try:
            fsops.purge(batch_dir, library_root=library_root, reason=reason, remover=_remove_batch)
        except OSError as exc:
            summary.failed.append(f"{name}: {exc}")
            continue
        summary.batches += 1
        summary.bytes += size
    return summary
