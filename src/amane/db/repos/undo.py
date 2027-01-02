"""(fork) 撤销记录: 列表、详情、放回、清理."""

import asyncio
import shutil
import time
from collections.abc import AsyncGenerator, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import structlog
from sqlalchemy import func, or_
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ... import failures
from ...observability.recorder import task_dir_for
from ...undo import (
    FILES_KIND,
    RestoreBlocked,
    RestoreResult,
    files_dir,
    move_files,
    read_archive,
    recording,
    restore,
    undo_dir,
)
from ...undo.legacy import import_orphan_archives
from ...undo.restore import YIELD_SECONDS, return_files
from ...undo.rows import select_rows
from ...undo.store import ArchiveBroken, new_name
from ...undo.translations import KIND, backup_translations
from ..models import Metadata, Task, TaskStatus, TaskType
from ..undo_models import UndoRecord
from .base import RepositoryMixinBase, acquire_write_lock
from .merge_record import MERGE_KIND, restore_merge
from .review_record import ALIASES_ACTION, REVIEW_ACTOR, is_adoption, is_adoption_aliases, reviewing

if TYPE_CHECKING:
    from ..repository import Repository


logger = structlog.get_logger()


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
"""发现留档没有记录指向后再放这么久才删: 主库刚从备份换回来时还有机会找回."""
ORPHAN_SUFFIX = ".orphan"
BROKEN_REASON = "留档文件坏了或不在了, 这条恢复不了"


def _drop_orphans(directory: Path, known: set[str], cutoff: float) -> int:
    """提交没做成 (断电、取消) 或记录已没了而留下的文件. 7 天从第一次发现它没有记录起算 (旁边记一个 ``.orphan``),
    不按文件自己的时间: 换回旧备份时, 很早以前写的留档也会暂时没有记录指向."""
    found: dict[str, list[Path]] = {}
    for path in {*directory.glob("*/*.json.zst*"), *directory.glob("*/*.files")}:
        name = path.relative_to(directory).as_posix()
        for suffix in (ORPHAN_SUFFIX, ".part", ".db", ".files"):
            name = name.removesuffix(suffix)
        found.setdefault(name, []).append(path)
    dropped = 0
    for name, paths in found.items():
        marker = directory / f"{name}{ORPHAN_SUFFIX}"
        files = [p for p in paths if p != marker]
        if name in known or not files:
            marker.unlink(missing_ok=True)
            continue
        if not marker.exists():
            marker.touch()
        if marker.stat().st_mtime > cutoff:
            continue
        for path in files:
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)
            dropped += 1
        marker.unlink(missing_ok=True)
    return dropped


async def _flush_to_disk(session: AsyncSession) -> bool:
    """主库是 WAL + ``synchronous=NORMAL``, 提交不强制落盘; 做一次检查点把刚提交的记录写实. 返回检查点是否做完."""
    result = await (await session.connection()).exec_driver_sql("PRAGMA wal_checkpoint(FULL)")
    row = result.first()
    await session.commit()
    return row is None or not row[0]


def _damaged(directory: Path, row: UndoRecord, decode: bool) -> bool:
    """留档 (及另带的备份库) 确实不在或解不开. 暂时读不了 (被别的程序占着) 不算坏."""
    if not (directory / row.file).is_file() or (row.kind == KIND and not (directory / f"{row.file}.db").is_file()):
        return True
    if not decode:
        return False
    try:
        read_archive(directory, row.file)
    except FileNotFoundError, ArchiveBroken:
        return True
    except OSError:
        return False
    return False


_TASK_LOGS = "task-logs"
"""(fork, Q627) 删掉的任务的日志目录先放在撤销目录里的这里, 任务行放回时搬回原处."""


def _hold_dirs(undo_root: Path, log_dir: Path, task_ids: Iterable[int]) -> None:
    for task_id in task_ids:
        source = task_dir_for(log_dir, task_id)
        if not source.is_dir():
            continue
        held = undo_root / _TASK_LOGS / source.name
        try:
            shutil.rmtree(held, ignore_errors=True)  # 任务号被新任务复用过: 留最后删的
            held.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(source, held)
            held.with_name(f"{held.name}.from").write_text(str(source), encoding="utf-8")
        except OSError:
            logger.warning("task logs not held", path=str(source), exc_info=True)  # 留在原处, 不删


def _return_dirs(undo_root: Path, task_ids: Iterable[int]) -> list[str]:
    notes: list[str] = []
    for task_id in task_ids:
        held = undo_root / _TASK_LOGS / f"task-{task_id}"
        origin = held.with_name(f"{held.name}.from")
        if not held.is_dir() or not origin.is_file():
            continue
        try:
            target = Path(origin.read_text(encoding="utf-8"))
            if target.exists():
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(held, target)
            origin.unlink()
        except OSError as exc:
            notes.append(f"任务 #{task_id} 的日志目录没能搬回: {exc}")
    return notes


def _drop_held_logs(undo_root: Path, before: float | None) -> None:
    """放进来早于 ``before`` 的 (``None`` = 全部) 删掉: 能放回它们的记录已经没了."""
    for origin in (undo_root / _TASK_LOGS).glob("*.from"):
        if before is None or origin.stat().st_mtime < before:
            shutil.rmtree(origin.with_suffix(""), ignore_errors=True)
            origin.unlink(missing_ok=True)


ACTOR_SCRAPING = "这位演员的资料正在刮削, 等它跑完再放回 (跑到一半放回, 它会按放回前的判定把这个站重新采用)"


async def _actor_scrape_running(session: AsyncSession, actor_id: int) -> bool:
    """(fork) 这位演员有没有正在跑的演员刮削 (在调用方的写事务里查: 任务开跑要写库, 查完到放回提交之间开不了跑)."""
    stmt = (
        select(Task.id)
        .where(
            col(Task.type) == TaskType.ACTOR_SCRAPE,
            col(Task.status) == TaskStatus.RUNNING,
            func.json_extract(col(Task.payload), "$.actor_id") == actor_id,
        )
        .limit(1)
    )
    return (await session.exec(stmt)).first() is not None


def _add_result(total: RestoreResult, one: RestoreResult) -> None:
    total.already = total.already and one.already
    total.restored += one.restored
    total.missing += one.missing
    total.skipped += one.skipped
    total.notes += one.notes
    total.renames += one.renames
    total.films += one.films
    total.libraries_restored += one.libraries_restored
    total.merges_undone += one.merges_undone
    total.reverted += one.reverted
    total.inserted += one.inserted


class UndoRepoMixin(RepositoryMixinBase):
    _undo_files: asyncio.Lock | None = None  # (fork) 放回撤销记录时搬文件用, 第一次用时建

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

    async def restore_undo(self, record_id: int, *, keep_marked: bool = True) -> RestoreResult | None:
        """(fork) ``keep_marked`` 见 ``undo/restore.py::restore``. 演员待审「是同一人」那一条连同之后记下的别名一起放回 (``_restore_adoption``)."""
        async with self._session() as session:
            record = await session.get(UndoRecord, record_id)
        if record is None:
            return None
        if record.kind == MERGE_KIND:
            return await self._restore_merge(record)
        if is_adoption(record):
            return await self._restore_adoption(record, keep_marked=keep_marked)
        # (fork) 同时只放回一条: 搬文件在写锁外, 两次点击不能交错着搬
        if self._undo_files is None:
            self._undo_files = asyncio.Lock()
        async with self._undo_files:
            # (fork) 文件先搬回来: 网络盘没响应时不占写锁
            files = await return_files(self._session, self._write_session, record_id)
            # 程序内的写锁全程持着 (别的写入排队等); 大批量时分批提交, 别的进程也写得进库
            async with self._write_session() as session:
                await acquire_write_lock(session)
                result = await restore(session, record_id, chunked=True, keep_marked=keep_marked, files=files)
        if result is not None:
            await self._notify_inserted(result)
            await self._return_task_logs(result)
        return result

    async def hold_task_logs(self, log_dir: Path, task_ids: Iterable[int]) -> None:
        """(fork, Q627) 任务行删掉之后调: 日志目录挪进撤销目录, 不直接删."""
        async with self._session() as session:
            directory = undo_dir(session)
        await asyncio.to_thread(_hold_dirs, directory, log_dir, list(task_ids))

    async def _return_task_logs(self, result: RestoreResult) -> None:
        ids = [row["id"] for table, row, _ in result.inserted if table == "tasks"]
        if not ids:
            return
        async with self._session() as session:
            directory = undo_dir(session)
        result.notes.extend(await asyncio.to_thread(_return_dirs, directory, ids))

    async def _notify_inserted(self, result: RestoreResult) -> None:
        for table, row, _ in result.inserted:
            if table == "metadata":
                await self.notify_media_changed(row["id"])

    async def _restore_adoption(self, record: UndoRecord, *, keep_marked: bool) -> RestoreResult:
        """(fork) 撤销「是同一人」: 先放回确认本身; 放回了 (或早已放回), 再把这位演员在它之后记下的别名变化 (``ALIASES_ACTION``,
        不论批次) 按时间倒序放回. 别名行是整表替换的, 只有从最新一条往回逐条放, 每条才对得上它写完时的样子.

        - 确认被挡下 (之后又改过) 时别名一条不动: 确认还在, 之后的刮削照样往里记.
        - 这位演员的刮削正在跑时不放回: 它开跑时读的身份判定里这个站还是采用的, 跑完会把采用写回去、把这个站的别名并进来.
        - 全程持程序内的写锁: 放回途中演员刮削不会开跑, 也写不进别名 (放回之后再写的查不到这次确认, 不再记)."""
        assert record.id is not None and record.entity_id is not None
        if self._undo_files is None:
            self._undo_files = asyncio.Lock()
        async with self._undo_files, self._write_session() as session:
            await acquire_write_lock(session)
            current = await session.get(UndoRecord, record.id, populate_existing=True)
            if current is None:
                return RestoreResult(already=True)
            if current.restored_at is None and await _actor_scrape_running(session, record.entity_id):
                raise RestoreBlocked(ACTOR_SCRAPING)
            total = await restore(session, record.id, chunked=True, keep_marked=keep_marked) or RestoreResult()
            await session.commit()  # 挡下 / 早已放回时 ``restore`` 不提交: 结束这个写事务
            current = await session.get(UndoRecord, record.id, populate_existing=True)
            if current is None or current.restored_at is None:
                return total
            later = (
                await session.exec(
                    select(UndoRecord.id)
                    .where(
                        col(UndoRecord.entity_id) == record.entity_id,
                        col(UndoRecord.entity) == "actors",
                        col(UndoRecord.kind) == REVIEW_ACTOR,
                        col(UndoRecord.action) == ALIASES_ACTION,
                        col(UndoRecord.id) > record.id,
                        col(UndoRecord.restored_at).is_(None),
                    )
                    .order_by(col(UndoRecord.id).desc())
                )
            ).all()
            await session.commit()  # 结束上面的读事务, 每条放回各开一个写事务
            for alias_id in later:
                if alias_id is None:
                    continue
                await acquire_write_lock(session)
                try:
                    one = await restore(session, alias_id, chunked=True, keep_marked=keep_marked)
                except RestoreBlocked as exc:  # 留档不在等: 记下来, 别的照放
                    one = None
                    total.already = False
                    total.notes.append(f"第 {alias_id} 条 (确认之后并进的别名) 没能放回: {exc}")
                await session.commit()  # 挡下 / 没有变化时 ``restore`` 不提交: 结束这个写事务
                if one is not None:
                    _add_result(total, one)
        await self._notify_inserted(total)
        return total

    async def restore_undo_batch(self, batch: str) -> RestoreResult | None:
        """整批放回 (后做的先放, 每条一个事务); 没有这个批次返回 None.
        (fork) 确认「是同一人」之后记下的别名随它的确认放回 (``_restore_adoption``), 不单独放: 确认被挡下时别名不动."""
        async with self._session() as session:
            stmt = select(UndoRecord).where(col(UndoRecord.batch) == batch).order_by(col(UndoRecord.id).desc())
            rows = list((await session.exec(stmt)).all())
        if not rows:
            return None
        total = RestoreResult(already=True)
        for row in rows:
            if row.id is None or is_adoption_aliases(row):
                continue
            try:
                one = await self.restore_undo(row.id)
            except Exception as exc:  # 一条出错记下来, 别的照放
                total.already = False
                total.notes.append(f"第 {row.id} 条没能放回: {exc}")
                continue
            if one is None:
                continue
            _add_result(total, one)
            await asyncio.sleep(YIELD_SECONDS)  # 给别的进程留写库的空当
        return total

    @asynccontextmanager
    async def cover_review_record(self, review_id: int, metadata_id: int, *others: int) -> AsyncGenerator[None]:
        """封面待审的处理分几个事务: 前后各取一次像, 处理成功才记."""
        async with self._session() as session, reviewing(session, "review_cover") as keep:
            await keep.watch("metadata", metadata_id)
            for one in (review_id, *others):  # (fork, Q592) 按组处理的几行一起记
                await keep.watch("image_reviews", one)
            await session.commit()  # 结束读事务: 中间的处理在别的事务里写
            yield
            async with self._write_session() as after:
                await acquire_write_lock(after)
                keep.bind(after)
                film = await after.get(Metadata, metadata_id)
                title = f"封面待审: {film.number if film else metadata_id}"
                await keep.commit(title, "metadata", metadata_id)

    @asynccontextmanager
    async def series_folder_review_record(self, review_id: int, metadata_id: int) -> AsyncGenerator[None]:
        """(fork, Q592) 系列文件夹待审的处理: 改系列和改待审状态分两个事务, 前后各取一次像, 处理成功才记; 放回后系列、锁、待审一起还原."""
        async with self._session() as session, reviewing(session, "review_series_folder") as keep:
            await keep.watch("metadata", metadata_id)
            await keep.watch("series_folder_reviews", review_id)
            await session.commit()  # 结束读事务: 中间的处理在别的事务里写
            yield
            async with self._write_session() as after:
                await acquire_write_lock(after)
                keep.bind(after)
                film = await after.get(Metadata, metadata_id)
                title = f"系列文件夹待审: {film.number if film else metadata_id}"
                await keep.commit(title, "metadata", metadata_id)

    async def _restore_merge(self, record: UndoRecord) -> RestoreResult:
        """合并记录的放回走查重合并的撤销 (它自己开写事务)."""
        if record.restored_at is not None:
            return RestoreResult(already=True)
        if record.blocked_reason:
            raise RestoreBlocked(record.blocked_reason)
        async with self._session() as session:
            directory = undo_dir(session)
        result = await restore_merge(cast("Repository", self), directory, record)
        await self.mark_undo_restored(record.id or 0)
        return result

    async def undo_watermark(self) -> tuple[int, datetime | None]:
        """(fork) 现有记录里最大的 id 与最晚的时间; 没有记录为 ``(0, None)``."""
        async with self._session() as session:
            stmt = select(func.max(UndoRecord.id), func.max(UndoRecord.created_at))
            through_id, through_at = (await session.exec(stmt)).one()
        return through_id or 0, through_at

    async def clear_undo(self, *, through_id: int, through_at: datetime | None) -> UndoCleanup:
        """删掉记录与留档 (数据占用页, 用户确认过). (fork) 只删用户统计时就有的 (``undo_watermark``).

        时间也要核: 删过最大号的记录后, 新记录可能复用那个号."""
        if through_at is None:
            return UndoCleanup(0, 0)
        async with self._write_session() as session:
            await acquire_write_lock(session)
            directory = undo_dir(session)
            stmt = select(UndoRecord).where(col(UndoRecord.id) <= through_id, col(UndoRecord.created_at) <= through_at)
            rows = list((await session.exec(stmt)).all())
            for row in rows:
                await session.delete(row)
            await session.commit()
        _unlink(directory, rows)
        await self._prune_task_logs()
        return UndoCleanup(len(rows), sum(row.bytes for row in rows))

    async def _prune_task_logs(self) -> None:
        """(fork, Q627) 比现存最早的「删除任务」记录还早放进来的任务日志, 已经放不回去了."""
        async with self._session() as session:
            directory = undo_dir(session)
            stmt = select(func.min(col(UndoRecord.created_at))).where(
                col(UndoRecord.kind) == "task_delete", col(UndoRecord.restored_at).is_(None)
            )
            oldest = (await session.exec(stmt)).one()
        before = None if oldest is None else (oldest if oldest.tzinfo else oldest.replace(tzinfo=UTC)).timestamp()
        await asyncio.to_thread(_drop_held_logs, directory, before)

    async def record_translation_clear(self, translations_db: Path) -> None:
        """清空译文缓存之前: 整库备一份并记一条. 备不成抛 ``UndoWriteError``, 调用方不清."""
        if not translations_db.is_file():
            return
        async with self._session() as session:
            directory = undo_dir(session)
        # 整库备份放在写锁外; 名字照留档的起法, 中途退出留下的由清孤儿文件那一步收走
        staging = directory / f"{new_name()}.db"
        try:
            await asyncio.to_thread(backup_translations, translations_db, staging)
            await self._record_translation_backup(staging)
            await self._make_durable()  # 之后就清缓存了: 记录要先落盘
        finally:
            staging.unlink(missing_ok=True)

    async def _make_durable(self) -> None:
        async with self._session() as session:
            if await _flush_to_disk(session):
                return
        async with self._write_session() as session:  # 被别的连接挡住没做完: 占住写锁再做一次
            if not await _flush_to_disk(session):
                logger.warning("undo record not flushed to disk, checkpoint busy")

    async def _record_translation_backup(self, staging: Path) -> None:
        async with (
            self._write_session() as session,
            recording(
                session, kind=KIND, title="清空译文缓存", action="clear_translation_cache", entity="translations"
            ) as rec,
        ):
            rec.side_path.parent.mkdir(parents=True, exist_ok=True)
            staging.replace(rec.side_path)
            directory = undo_dir(session)
            rec.payload["backup"] = rec.side_path.relative_to(directory).as_posix()
            await rec.commit()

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
    ) -> list[Path]:
        """要删的缓存: 资源行记进修改记录, 文件挪到记录旁边. 记录写成了才动文件. 返回挪不动 (被占着) 的文件."""

        def scan() -> tuple[list[dict[str, str]], int]:
            found = [
                {"from": path.relative_to(data_dir).as_posix(), "kept": f"{index}{path.suffix}"}
                for index, path in enumerate(dict.fromkeys(files))
                if path.is_file() and path.is_relative_to(data_dir)
            ]
            return found, sum((data_dir / m["from"]).stat().st_size for m in found)

        moves, size = await asyncio.to_thread(scan)  # 查盘放在写锁外
        if not urls and not moves:
            return []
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
                record.bytes += size
            rec.committed = True
            await session.commit()
            directory = undo_dir(session)
        await self._make_durable()  # 之后就挪文件了: 记录要先落盘
        if record is None:
            return []
        return await asyncio.to_thread(move_files, data_dir, files_dir(directory, record.file), moves)

    async def check_undo_records(self, limit: int = 200) -> int:
        """启动时核没恢复过的记录: 留档 (及另带的备份库) 不在、最近 ``limit`` 条里解不开的标上原因 (返回标了几条);
        以前标过、现在读得了的去掉标记; 顺带清掉没有记录指向的旧留档."""
        async with self._session() as session:
            known = set((await session.exec(select(UndoRecord.file))).all())
            await asyncio.to_thread(_drop_orphans, undo_dir(session), known, time.time() - _ORPHAN_AGE)
        async with self._session() as session:
            stmt = (
                select(UndoRecord)
                .where(
                    col(UndoRecord.restored_at).is_(None),
                    or_(col(UndoRecord.blocked_reason).is_(None), col(UndoRecord.blocked_reason) == BROKEN_REASON),
                )
                .order_by(col(UndoRecord.id).desc())
            )
            rows = [r for r in (await session.exec(stmt)).all() if r.file]
            directory = undo_dir(session)

        def check() -> tuple[list[int | None], list[int | None]]:
            bad: list[int | None] = []
            healed: list[int | None] = []
            for index, row in enumerate(rows):
                marked = row.blocked_reason is not None
                damaged = _damaged(directory, row, marked or index < limit)
                if damaged != marked:
                    (bad if damaged else healed).append(row.id)
            return bad, healed

        bad, healed = await asyncio.to_thread(check)
        if not (bad or healed):
            return 0
        async with self._write_session() as session:
            for record_id in (*bad, *healed):
                if record := await session.get(UndoRecord, record_id):
                    record.blocked_reason = BROKEN_REASON if record_id in bad else None
                    session.add(record)
            await session.commit()
        if not bad:
            return 0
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
                    hint="在「日志与数据 › 占用与清理」里清空, 或在设置里调大上限",
                )
            for row in doomed.values():
                await session.delete(row)
            await session.commit()
        _unlink(directory, doomed.values())  # 提交之后删文件: 反过来会留下没有留档的记录
        await self._prune_task_logs()
        return UndoCleanup(len(doomed), sum(row.bytes for row in doomed.values()))
