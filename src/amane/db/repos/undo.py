"""(fork) 撤销记录: 列表、详情、放回、清理."""

import asyncio
import shutil
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import func
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ... import failures
from ...undo import (
    FILES_KIND,
    RestoreResult,
    files_dir,
    move_files,
    read_archive,
    recording,
    restore,
    undo_dir,
)
from ...undo.legacy import import_orphan_archives
from ...undo.rows import select_rows
from ...undo.translations import KIND, backup_translations
from ..undo_models import UndoRecord
from .base import RepositoryMixinBase, acquire_write_lock


@dataclass(frozen=True, slots=True)
class UndoCleanup:
    records: int
    bytes: int


def _unlink(directory: Path, rows: Iterable[UndoRecord]) -> None:
    for row in rows:
        if row.file:
            (directory / row.file).unlink(missing_ok=True)
            (directory / f"{row.file}.db").unlink(missing_ok=True)
            shutil.rmtree(files_dir(directory, row.file), ignore_errors=True)  # 过期的弃置片缓存, 到这里才真删


_ORPHAN_AGE = 7 * 86400
"""没有记录指向的留档放这么久才删: 主库刚从备份换回来时还有机会找回."""


def _drop_orphans(directory: Path, known: set[str], cutoff: float) -> int:
    """提交没做成 (断电、取消) 或记录已没了而留下的文件."""
    dropped = 0
    for path in [*directory.glob("*/*.json.zst*"), *directory.glob("*/*.files")]:
        name = path.relative_to(directory).as_posix()
        for suffix in (".part", ".db", ".files"):
            name = name.removesuffix(suffix)
        if name in known or path.stat().st_mtime > cutoff:
            continue
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)
        dropped += 1
    return dropped


async def _flush_to_disk(session: AsyncSession) -> None:
    """主库是 WAL + ``synchronous=NORMAL``, 提交不强制落盘; 做一次检查点把刚提交的记录写实."""
    await (await session.connection()).exec_driver_sql("PRAGMA wal_checkpoint(FULL)")
    await session.commit()


def _readable(directory: Path, name: str) -> bool:
    try:
        read_archive(directory, name)
    except Exception:  # 空文件、半截文件、不在了都算
        return False
    return True


class UndoRepoMixin(RepositoryMixinBase):
    async def list_undo_records(
        self,
        *,
        kind: str | None = None,
        query: str | None = None,
        entity: str | None = None,
        entity_id: int | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        restored: bool | None = None,
        batch: str | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> tuple[list[UndoRecord], int]:
        """新的在前; 返回 ``(本页, 总数)``."""
        where: list[Any] = []
        if kind:
            where.append(col(UndoRecord.kind) == kind)
        if query:
            where.append(col(UndoRecord.title).contains(query, autoescape=True))
        if batch:
            where.append(col(UndoRecord.batch) == batch)
        if entity:
            where.append(col(UndoRecord.entity) == entity)
        if entity_id is not None:
            where.append(col(UndoRecord.entity_id) == entity_id)
        if since is not None:
            where.append(col(UndoRecord.created_at) >= since)
        if until is not None:
            where.append(col(UndoRecord.created_at) <= until)
        if restored is not None:
            column = col(UndoRecord.restored_at)
            where.append(column.is_not(None) if restored else column.is_(None))
        async with self._session() as session:
            total = (await session.exec(select(func.count()).select_from(UndoRecord).where(*where))).one()
            stmt = select(UndoRecord).where(*where).order_by(col(UndoRecord.id).desc()).offset(offset).limit(limit)
            return list((await session.exec(stmt)).all()), total

    async def get_undo_record(self, record_id: int) -> tuple[UndoRecord, dict[str, Any] | None] | None:
        """记录与留档内容 (留档不在时第二项 None)."""
        async with self._session() as session:
            record = await session.get(UndoRecord, record_id)
            if record is None:
                return None
            if not record.file:
                return record, None
            try:
                return record, await asyncio.to_thread(read_archive, undo_dir(session), record.file)
            except OSError:
                return record, None

    async def restore_undo(self, record_id: int) -> RestoreResult | None:
        async with self._write_session() as session:
            await acquire_write_lock(session)
            result = await restore(session, record_id)
        if result is not None:
            for table, row, _ in result.inserted:
                if table == "metadata":
                    await self.notify_media_changed(row["id"])
        return result

    async def restore_undo_batch(self, batch: str) -> RestoreResult | None:
        """整批放回 (后做的先放, 每条一个事务); 没有这个批次返回 None."""
        async with self._session() as session:
            stmt = select(UndoRecord.id).where(col(UndoRecord.batch) == batch).order_by(col(UndoRecord.id).desc())
            ids = [i for i in (await session.exec(stmt)).all() if i is not None]
        if not ids:
            return None
        total = RestoreResult(already=True)
        for record_id in ids:
            try:
                one = await self.restore_undo(record_id)
            except Exception as exc:  # 一条出错记下来, 别的照放
                total.already = False
                total.notes.append(f"第 {record_id} 条没能放回: {exc}")
                continue
            if one is None:
                continue
            total.already = total.already and one.already
            total.restored += one.restored
            total.missing += one.missing
            total.skipped += one.skipped
            total.notes += one.notes
            total.renames += one.renames
            total.films += one.films
            total.libraries_restored += one.libraries_restored
        return total

    async def clear_undo(self) -> UndoCleanup:
        """全部记录与留档删掉 (数据占用页, 用户确认过)."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            directory = undo_dir(session)
            rows = list((await session.exec(select(UndoRecord))).all())
            for row in rows:
                await session.delete(row)
            await session.commit()
        _unlink(directory, rows)
        return UndoCleanup(len(rows), sum(row.bytes for row in rows))

    async def record_translation_clear(self, translations_db: Path) -> None:
        """清空译文缓存之前: 整库备一份并记一条. 备不成抛 ``UndoWriteError``, 调用方不清."""
        if not translations_db.is_file():
            return
        async with (
            self._write_session() as session,
            recording(
                session, kind=KIND, title="清空译文缓存", action="clear_translation_cache", entity="translations"
            ) as rec,
        ):
            await asyncio.to_thread(backup_translations, translations_db, rec.side_path)
            directory = undo_dir(session)
            rec.payload["backup"] = rec.side_path.relative_to(directory).as_posix()
            await rec.commit()
            await _flush_to_disk(session)  # 之后就清缓存了: 记录要先落盘

    async def import_legacy_orphan_archives(self) -> int:
        """启动时把上一版空条目清理的 jsonl 留档转成撤销记录 (见 ``undo.legacy``)."""
        async with self._write_session() as session:
            return await import_orphan_archives(session, undo_dir(session).parent)

    async def mark_undo_restored(self, record_id: int) -> None:
        """在库外放回过的记录 (设置) 标成已恢复."""
        async with self._write_session() as session:
            if record := await session.get(UndoRecord, record_id):
                record.restored_at = datetime.now(UTC)
                session.add(record)
                await session.commit()

    async def record_unrestorable(self, *, kind: str, title: str, action: str, entity: str, reason: str) -> None:
        """只记「改过了」、旧内容按规定不留的一条 (没有留档)."""
        async with self._write_session() as session:
            session.add(
                UndoRecord(kind=kind, title=title, action=action, entity=entity, blocked_reason=reason, file="")
            )
            await session.commit()

    async def record_kept(
        self, *, kind: str, title: str, action: str, batch: str | None, payload: dict[str, Any]
    ) -> None:
        """主库之外的东西删之前记一条 (``payload`` 交给 ``HANDLERS[kind]`` 放回); 写不进抛 ``UndoWriteError``."""
        async with (
            self._write_session() as session,
            recording(session, kind=kind, title=title, action=action, payload=payload, batch=batch) as rec,
        ):
            await rec.commit()

    async def keep_resource_files(
        self, *, data_dir: Path, urls: list[str], files: list[Path], title: str, batch: str | None
    ) -> None:
        """要删的缓存: 资源行记进修改记录, 文件挪到记录旁边. 记录写成了才动文件."""
        moves = [
            {"from": path.relative_to(data_dir).as_posix(), "kept": f"{index}{path.suffix}"}
            for index, path in enumerate(dict.fromkeys(files))
            if path.is_file() and path.is_relative_to(data_dir)
        ]
        if not urls and not moves:
            return
        async with (
            self._write_session() as session,
            recording(
                session,
                kind=FILES_KIND,
                title=title,
                action="delete_discarded",
                payload={"files": moves},
                batch=batch,
            ) as rec,
        ):
            for row in await select_rows(session, "resources", "url", urls):
                rec.add({"t": "resources", "before": row, "after": None, "root": True})
            record = await rec.stage()
            if record is not None:
                record.bytes += sum((data_dir / m["from"]).stat().st_size for m in moves)
            rec.committed = True
            await session.commit()
            directory = undo_dir(session)
            await _flush_to_disk(session)  # 之后就挪文件了: 记录要先落盘
        if record is not None:
            await asyncio.to_thread(move_files, data_dir, files_dir(directory, record.file), moves)

    async def check_undo_records(self, limit: int = 200) -> int:
        """启动时核没恢复过的记录: 留档 (及另带的备份库) 不在、最近 ``limit`` 条里解不开的标上原因 (返回标了几条); 顺带清掉没有记录指向的旧留档."""
        async with self._session() as session:
            known = set((await session.exec(select(UndoRecord.file))).all())
            await asyncio.to_thread(_drop_orphans, undo_dir(session), known, time.time() - _ORPHAN_AGE)
        async with self._session() as session:
            stmt = (
                select(UndoRecord)
                .where(col(UndoRecord.restored_at).is_(None), col(UndoRecord.blocked_reason).is_(None))
                .order_by(col(UndoRecord.id).desc())
            )
            rows = [r for r in (await session.exec(stmt)).all() if r.file]
            directory = undo_dir(session)

        def broken() -> list[int | None]:
            return [
                r.id
                for index, r in enumerate(rows)
                if not (directory / r.file).is_file()
                or (r.kind == KIND and not (directory / f"{r.file}.db").is_file())
                or (index < limit and not _readable(directory, r.file))
            ]

        bad = await asyncio.to_thread(broken)
        if not bad:
            return 0
        async with self._write_session() as session:
            for record_id in bad:
                if record := await session.get(UndoRecord, record_id):
                    record.blocked_reason = "留档文件坏了或不在了, 这条恢复不了"
                    session.add(record)
            await session.commit()
        failures.note(
            "undo_archive_check",
            f"{len(bad)} 条修改记录的留档坏了或不在了, 这些恢复不了",
            "undo archive unreadable",
            threshold=1,
            hint="在「修改记录」里可以看到是哪几条",
        )
        return len(bad)

    async def undo_usage(self) -> tuple[int, int]:
        """``(记录数, 留档总字节)``."""
        async with self._session() as session:
            stmt = select(func.count(), func.coalesce(func.sum(col(UndoRecord.bytes)), 0))
            count, size = (await session.exec(stmt.select_from(UndoRecord))).one()
            return count, size

    async def cleanup_undo(self, retention_days: int, max_bytes: int) -> UndoCleanup:
        """过了保留天数的删掉 (0 = 一直留); 总量超过 ``max_bytes`` 时从最旧的已恢复的开始删."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            directory = undo_dir(session)
            doomed: dict[int | None, UndoRecord] = {}
            if retention_days > 0:
                cutoff = datetime.now(UTC) - timedelta(days=retention_days)
                for row in (await session.exec(select(UndoRecord).where(col(UndoRecord.created_at) < cutoff))).all():
                    doomed[row.id] = row
            total = (await session.exec(select(func.coalesce(func.sum(col(UndoRecord.bytes)), 0)))).one()
            total -= sum(row.bytes for row in doomed.values())
            if max_bytes > 0 and total > max_bytes:
                stmt = select(UndoRecord).where(col(UndoRecord.restored_at).is_not(None)).order_by(col(UndoRecord.id))
                for row in (await session.exec(stmt)).all():
                    if total <= max_bytes:
                        break
                    if row.id not in doomed:
                        doomed[row.id] = row
                        total -= row.bytes
            if max_bytes > 0 and total > max_bytes:
                failures.note(
                    "undo_over_capacity",
                    f"修改记录的留档超过上限 {max_bytes >> 20} MB, 剩下的都是没恢复过的, 不会自动删",
                    "undo archives over capacity",
                    threshold=1,
                    hint="在「数据占用」里清空, 或在设置里调大上限",
                )
            for row in doomed.values():
                await session.delete(row)
            await session.commit()
        _unlink(directory, doomed.values())  # 提交之后删文件: 反过来会留下没有留档的记录
        return UndoCleanup(len(doomed), sum(row.bytes for row in doomed.values()))
