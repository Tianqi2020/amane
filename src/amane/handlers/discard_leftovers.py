"""(fork) 撤销弃置后再弃置: 上次留下的包, 内容和现在的文件一样就沿用, 不一样就移进回收目录再打新的.

只认这部片登记过的包; 别人的文件照旧拒绝 (``library.discard.precheck_sources``). 弃置任务只由用户发起.
"""

from __future__ import annotations

import asyncio
import os
import threading
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

import structlog

from ..config import DiscardConfig
from ..config.manager import DiscardPackKind
from ..db.discard import PackFile
from ..db.models import DiscardPack, Metadata
from ..db.repository import Repository
from ..library import discard as files
from ..library.discard_pack import data_path_for, internal_path_for
from ..library.pack_io import MEDIA_NAME, sha1_of
from ..library.rar import RarError
from ..library.recycle import RecycleBatch, recycle
from ..media.packs import Packed, check_pack, matches_current_key, pack_sums

logger = structlog.get_logger()


@dataclass
class Leftovers:
    reuse: dict[Path, Packed] = field(default_factory=dict)
    """视频包路径 → 直接沿用的旧包."""
    stale: list[Path] = field(default_factory=list)
    """要移进回收目录、重新打的包."""

    @property
    def replaceable(self) -> set[Path]:
        return {*self.reuse, *self.stale}

    async def clear(self, archive_root: Path) -> None:
        """过时的包移进等待上传文件夹上一级的回收目录 (放在文件夹里面会被当成待上传)."""
        batch = RecycleBatch.start()
        for path in self.stale:
            try:
                await asyncio.to_thread(recycle, path, library_root=archive_root.parent, batch=batch)
            except OSError as exc:
                raise files.DiscardError(f"上次留下的包移不进回收目录: {path}: {exc}") from exc
            logger.info("discard stale pack trashed", path=str(path))


async def find_leftovers(
    repo: Repository,
    config: DiscardConfig,
    metadata: Metadata,
    sources: Sequence[files.SourceFile],
    archive_root: Path,
    names: Sequence[str],
) -> Leftovers:
    """只读: 看各视频要写的位置上有没有这部片自己留下的包."""
    mine = {
        row.path: row
        for row in await repo.list_discard_packs()
        if row.retired_at is None
        and row.state not in ("writing", "replaced")
        and (row.number.casefold(), row.variant) == (metadata.number.casefold(), metadata.variant)
    }
    found = Leftovers()
    for source, name in zip(sources, names, strict=True):
        archive = files.plan_archive_path(source.video, source.library_root, archive_root, name)
        for companion in (data_path_for(archive), internal_path_for(archive)):
            row = mine.get(str(companion))
            # 「待补还原」的 .internal 是那些缓存文件仅存的一份, 不动
            if (
                row is not None
                and row.state != "restore_pending"
                and await asyncio.to_thread(os.path.lexists, companion)
            ):
                found.stale.append(companion)
        row = mine.get(str(archive))
        if row is None or not await asyncio.to_thread(os.path.lexists, archive):
            continue
        if await _same_content(config, row, archive, source.members):
            found.reuse[archive] = Packed(
                kind=DiscardPackKind.VIDEO,
                path=archive,
                key_id=row.key_id,
                password_id=row.password_id,
                file=PackFile(row.size, row.sha1),
                draft=None,
            )
        else:
            found.stale.append(archive)
    return found


async def _same_content(config: DiscardConfig, row: DiscardPack, archive: Path, members: Sequence[Path]) -> bool:
    """包能用现在的钥匙打开、数据完好, 且里面每个文件的大小与 SHA-1 和现在的原文件一样. 看不准的一律算不一样."""
    try:
        if not await matches_current_key(config, DiscardPackKind.VIDEO, row.key_id, row.password_id):
            return False
        await check_pack(config, archive, key_id=row.key_id, password_id=row.password_id)
        sums = await pack_sums(config, archive, key_id=row.key_id, password_id=row.password_id)
        packed = {name: (entry.size, entry.sha1) for name, entry in sums.items() if name != MEDIA_NAME}
        sizes = await asyncio.to_thread(lambda: {m.name: m.stat().st_size for m in members})
        if {name: size for name, (size, _) in packed.items()} != sizes:
            return False
        for member in members:
            if await asyncio.to_thread(sha1_of, member, threading.Event()) != packed[member.name][1]:
                return False
    except (RarError, OSError) as exc:
        logger.info("discard old pack not reusable", path=str(archive), error=str(exc))
        return False
    return True
