"""(fork) 115 网盘整理的数据访问: 文件索引、文件标注、盘点进度、操作记录. 业务见 ``amane.cloud115``.

本模块不认番号、不分类: 写入的分类与番号由调用方算好传进来 (``cloud115.classify``), 这里只按比对键与片库对上.
唯一例外是要看全文件夹才能定的分集号 (``cloud115.parts``): 文件夹里有进出或改名时重新认.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import delete, func, or_, tuple_, update
from sqlalchemy import select as sa_select
from sqlmodel import col, select

from ...cloud115.parts import Named, folder_parts
from ...compilation.kinds import CompilationKind
from ...crawlers.series_facets import WorkFormat, work_format
from ...undo import recording  # (fork)
from ..cloud115_models import (
    SCAN_ABANDONED,
    Cloud115File,
    Cloud115Mark,
    Cloud115Op,
    Cloud115OpKind,
    Cloud115OpReason,
    Cloud115OpStatus,
    Cloud115Scan,
)
from ..cloud115_sort import Cloud115BatchSortField, Cloud115FileSortField, batch_order, file_order
from ..models import (
    DiscardPack,
    Metadata,
    Series,
    SeriesCatalog,
    SeriesCatalogLink,
    SeriesCatalogWork,
    SeriesWorkKind,
    metadata_vr_predicate,
)
from ..sql_casefold import folded  # (fork)
from .base import RepositoryMixinBase, chunks

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Mapping, Sequence

    from sqlalchemy import ColumnElement
    from sqlalchemy.ext.asyncio import AsyncConnection
    from sqlalchemy.orm import Mapped
    from sqlmodel.ext.asyncio.session import AsyncSession

    from ...parsing import ContentType
    from ..models import SortOrder

ROOT_ID = "0"
ROOT_PATH = "/"
_PAGE = 5000


_FILM_CATEGORIES = ("video", "archive")
"""装着影片的分类 (同 ``cloud115.plan.FILM_CATEGORIES``)."""


def _films(rows: Iterable[Cloud115File | FileRow]) -> list[Named]:
    return [
        Named(row.id, row.name, row.number if row.number_from == "name" else None)
        for row in rows
        if not row.is_dir and (row.category in _FILM_CATEGORIES or row.name.lower().endswith(".iso"))
    ]


def _rederived(rows: Sequence[FileRow], derive: Callable[[FileRow, list[str]], Derived]) -> dict[str, FileRow]:
    """(同步) 按新规则算出来和现在不一样的行: id → 新值."""
    changed: dict[str, FileRow] = {}
    for row in rows:
        folders = [part for part in row.path.split("/")[1:-1] if part]
        found = derive(row, folders)
        if (found.category, found.number, found.number_from, found.cd) != (
            row.category,
            row.number,
            row.number_from,
            row.cd,
        ):
            changed[row.id] = replace(
                row,
                category=found.category,
                number=found.number,
                number_from=found.number_from,
                cd=found.cd,
                match_key=_key_of(found.number, row.manual_number),
            )
    return changed


def _all_parts(films: Mapping[str, Sequence[Named]]) -> dict[str, int | None]:
    parts: dict[str, int | None] = {}
    for members in films.values():
        parts.update(folder_parts(members))
    return parts


def with_folder_parts(rows: Sequence[FileRow]) -> list[FileRow]:
    """按整个文件夹补上分集号 (``_1``、``_2`` 这类), 返回副本."""
    folders: dict[str, list[FileRow]] = {}
    for row in rows:
        folders.setdefault(row.parent_id, []).append(row)
    parts: dict[str, int | None] = {}
    for members in folders.values():
        parts.update(folder_parts(_films(members)))
    return [replace(row, cd=parts[row.id]) if row.id in parts and row.cd != parts[row.id] else row for row in rows]


def library_key(number: str) -> str:
    """片库番号的比对键 (与 ``cloud115.classify.match_key`` 同口径, 测试守着一致)."""
    return number.casefold().replace("-", "").replace(" ", "")


@dataclass(frozen=True, slots=True)
class FileRow:
    """索引里的一行 (整理清单与界面列表用的轻量形状)."""

    id: str
    parent_id: str
    is_dir: bool
    name: str
    path: str
    size: int
    sha1: str | None
    pick_code: str | None
    duration_s: int | None
    definition: int | None
    uploaded_at: datetime | None
    category: str
    number: str | None
    number_from: str | None
    cd: int | None
    manual_number: str | None
    match_key: str | None
    hold: bool
    excluded: bool

    @property
    def effective_number(self) -> str | None:
        """生效番号: 手动认领优先 (空串 = 用户确认不是影片)."""
        if self.manual_number is not None:
            return self.manual_number or None
        return self.number


@dataclass(frozen=True, slots=True)
class Derived:
    """调用方按规则算出的分类与番号."""

    category: str
    number: str | None
    number_from: str | None
    cd: int | None


@dataclass(frozen=True, slots=True)
class ListedEntry:
    """一次列目录得到的一项, 加上算好的分类与番号."""

    id: str
    name: str
    is_dir: bool
    size: int
    sha1: str | None
    pick_code: str | None
    duration_s: int | None
    definition: int | None
    uploaded_at: datetime | None
    derived: Derived
    excluded: bool = False


@dataclass(frozen=True, slots=True)
class FileMark:
    """一个文件归档前的位置与用户选的版本 (``Cloud115Mark``)."""

    origin: str | None = None
    version: str | None = None


@dataclass(frozen=True, slots=True)
class LibraryFilm:
    metadata_id: int
    number: str
    discarded: bool
    content_type: ContentType
    series: str
    """空串 = 没有系列 (单集片)."""
    studio: str = ""
    """片商; FC2 作品是卖家."""


@dataclass(frozen=True, slots=True)
class ListedWork:
    """系列补全清单里的一部作品. 同一番号的几条不一致的那一项为 ``None``."""

    series: str | None
    form: WorkFormat | None
    compilation: bool | None = False
    """要单独放的总集编 (清单的作品种类)."""


@dataclass(frozen=True, slots=True)
class BatchSummary:
    batch: int
    created_at: datetime
    kinds: dict[str, int]
    reasons: dict[str, int]
    done: int
    undone: int
    undo_failed: int
    pending: int


@dataclass(frozen=True, slots=True)
class FileQuery:
    category: str | None = None
    number: str | None = None
    """按生效番号的比对键筛."""
    path_prefix: str | None = None
    text: str | None = None
    """文件名包含 (不分大小写)."""
    unrecognized: bool = False
    """只看没认出番号的视频."""
    held: bool | None = None


def _row(r: Cloud115File) -> FileRow:
    return FileRow(
        id=r.id,
        parent_id=r.parent_id,
        is_dir=r.is_dir,
        name=r.name,
        path=r.path,
        size=r.size,
        sha1=r.sha1,
        pick_code=r.pick_code,
        duration_s=r.duration_s,
        definition=r.definition,
        uploaded_at=r.uploaded_at,
        category=r.category,
        number=r.number,
        number_from=r.number_from,
        cd=r.cd,
        manual_number=r.manual_number,
        match_key=r.match_key,
        hold=r.hold,
        excluded=r.excluded,
    )


def _key_of(number: str | None, manual: str | None) -> str | None:
    effective = (manual or None) if manual is not None else number
    return library_key(effective) if effective else None


def child_path(parent_path: str, name: str) -> str:
    return f"{parent_path.rstrip('/')}/{name}"


def _parent(path: str) -> str:
    return path.rsplit("/", 1)[0] or ROOT_PATH


def _under(path: str) -> ColumnElement[bool]:
    """``path`` 之下 (不含它自己) 的行: 用前缀比较, 不用 LIKE (名字里可能有 ``%`` ``_``)."""
    prefix = f"{path.rstrip('/')}/"
    return func.substr(col(Cloud115File.path), 1, len(prefix)) == prefix


def _once(archive: str | None) -> list[ColumnElement[bool]]:
    """``archive`` 不为空 (复制归档): 归档外、归档里已有同内容的不再计一次."""
    if archive is None:
        return []
    content = tuple_(col(Cloud115File.sha1), col(Cloud115File.size))
    copied = sa_select(col(Cloud115File.sha1), col(Cloud115File.size)).where(
        _under(archive), col(Cloud115File.sha1).is_not(None), col(Cloud115File.sha1) != ""
    )
    return [or_(_under(archive), col(Cloud115File.sha1).is_(None), content.not_in(copied))]


async def _metadata_column[T](connection: AsyncConnection, column: Mapped[T]) -> dict[int, T]:
    """``metadata`` 一列的全部值, 按条目 id. 列上要有索引, 才不读整行."""
    rows = await connection.execute(sa_select(col(Metadata.id), column))
    return {metadata_id: value for metadata_id, value in rows if metadata_id is not None}


class Cloud115RepoMixin(RepositoryMixinBase):
    # --- 盘点 ---

    async def cloud115_latest_scan(self, *, finished: bool = False) -> Cloud115Scan | None:
        async with self._session() as session:
            stmt = select(Cloud115Scan)
            if finished:
                stmt = stmt.where(col(Cloud115Scan.finished_at).is_not(None), col(Cloud115Scan.stopped).is_(None))
            return (await session.exec(stmt.order_by(col(Cloud115Scan.id).desc()).limit(1))).first()

    async def cloud115_open_scan(self) -> Cloud115Scan:
        """接着最近一次没做完的盘点; 没有就新开一次. 根目录行随之标成本次已见、待列.

        「从头盘点」由提交方先 ``cloud115_abandon_scan``, 不作为任务参数: 任务被程序重启打断后会重跑, 带着参数就会每次都从头来.
        """
        async with self._write_session() as session:
            latest = (await session.exec(select(Cloud115Scan).order_by(col(Cloud115Scan.id).desc()).limit(1))).first()
            if latest is None or latest.finished_at is not None:
                latest = Cloud115Scan(rules_fp=latest.rules_fp if latest is not None else None)
                session.add(latest)
                await session.flush()
            assert latest.id is not None
            root = await session.get(Cloud115File, ROOT_ID)
            if root is None:
                root = Cloud115File(
                    id=ROOT_ID,
                    parent_id=ROOT_ID,
                    is_dir=True,
                    name="",
                    path=ROOT_PATH,
                    category="dir",
                    seen_scan=latest.id,
                )
            root.seen_scan = latest.id
            session.add(root)
            await session.commit()
            await session.refresh(latest)
            return latest

    async def cloud115_any_listed(self, scan_id: int) -> bool:
        """这次盘点一开始就有按「已列过」算的目录 (只列一部分, 或续做)."""
        query = select(col(Cloud115File.id)).where(col(Cloud115File.listed_scan) == scan_id).limit(1)
        async with self._session() as session:
            return (await session.exec(query)).first() is not None

    async def cloud115_partial_scan(self, path: str | None = None) -> bool:
        """在做完的盘点上新开一次只列一部分的: ``path`` 与它下面的, 不传时只列从没列过的 (新加进范围的). 其余按已列过算.

        最近一次盘点没做完时不动, 返回 ``False``.
        """
        async with self._write_session() as session:
            latest = (await session.exec(select(Cloud115Scan).order_by(col(Cloud115Scan.id).desc()).limit(1))).first()
            if latest is None or not latest.completed:
                return False
            scan = Cloud115Scan(rules_fp=latest.rules_fp)
            session.add(scan)
            await session.flush()
            await session.exec(update(Cloud115File).values(seen_scan=scan.id))  # type: ignore[call-overload]
            await session.exec(
                update(Cloud115File)
                .where(col(Cloud115File.is_dir), col(Cloud115File.listed_scan).is_not(None))
                .values(listed_scan=scan.id)
            )  # type: ignore[call-overload]
            if path is not None:
                await session.exec(
                    update(Cloud115File)
                    .where(col(Cloud115File.is_dir), or_(col(Cloud115File.path) == path, _under(path)))
                    .values(listed_scan=None)
                )  # type: ignore[call-overload]
            await session.commit()
            return True

    async def cloud115_apply_scope(self, *, enters: Callable[[str], bool], covers: Callable[[str], bool]) -> int:
        """按现在的整理范围更新索引: 目录重标 ``excluded``, 范围外的文件与范围外目录下的行删除. 返回删除的行数.

        ``enters`` = 这个目录要列, ``covers`` = 这个路径在范围内. 只被「要列」而不在范围内的 (指定文件夹的上级) 与范围的起点
        改成未列: 上次列它们时的范围可能更窄, 当时没写进索引的文件要补上.
        """
        removed = 0
        async with self._write_session() as session:
            dirs = (
                await session.exec(
                    select(Cloud115File)
                    .where(col(Cloud115File.is_dir), col(Cloud115File.id) != ROOT_ID)
                    .order_by(col(Cloud115File.path))
                )
            ).all()
            dropped: set[str] = set()
            for row in dirs:
                if _parent(row.path) in dropped:
                    dropped.add(row.path)
                    continue
                row.excluded = not enters(row.path)
                if row.excluded:
                    result = await session.exec(delete(Cloud115File).where(_under(row.path)))  # type: ignore[call-overload]
                    removed += result.rowcount or 0
                    dropped.add(row.path)
                    row.listed_scan = None
                elif not covers(row.path) or not covers(_parent(row.path)):
                    row.listed_scan = None
                    if not covers(row.path):
                        removed += await self._drop_files_in(session, row.id)
                session.add(row)
            root = await session.get(Cloud115File, ROOT_ID)
            if root is not None:
                root.listed_scan = None
                session.add(root)
                removed += await self._drop_files_in(session, ROOT_ID)
            await session.commit()
        return removed

    async def _drop_files_in(self, session: AsyncSession, dir_id: str) -> int:
        """删掉目录里直接放着的文件行 (子目录不动)."""
        result = await session.exec(
            delete(Cloud115File).where(col(Cloud115File.parent_id) == dir_id, col(Cloud115File.is_dir).is_(False))
        )  # type: ignore[call-overload]
        return result.rowcount or 0

    async def cloud115_unlisted_under(self, paths: Collection[str]) -> list[str]:
        """``paths`` 里还没盘点完的文件夹: 索引里没有它, 或它与它下面还有没列过的目录 (跳过的不算)."""
        result: list[str] = []
        async with self._session() as session:
            for path in paths:
                listed = (
                    await session.exec(
                        select(col(Cloud115File.listed_scan)).where(
                            col(Cloud115File.path) == path, col(Cloud115File.is_dir)
                        )
                    )
                ).first()
                below = (
                    await session.exec(
                        select(col(Cloud115File.id))
                        .where(
                            _under(path),
                            col(Cloud115File.is_dir),
                            col(Cloud115File.listed_scan).is_(None),
                            col(Cloud115File.excluded).is_(False),
                        )
                        .limit(1)
                    )
                ).first()
                if listed is None or below is not None:
                    result.append(path)
        return result

    async def cloud115_dirs_to_list(self, scan_id: int, limit: int) -> list[tuple[str, str]]:
        """本次已见、还没列完、不在排除范围的目录 ``(id, path)``, 按路径排序 (由浅入深地往下列)."""
        async with self._session() as session:
            stmt = (
                select(col(Cloud115File.id), col(Cloud115File.path))
                .where(
                    col(Cloud115File.is_dir),
                    col(Cloud115File.seen_scan) == scan_id,
                    or_(col(Cloud115File.listed_scan).is_(None), col(Cloud115File.listed_scan) != scan_id),
                    col(Cloud115File.excluded).is_(False),
                )
                .order_by(col(Cloud115File.path))
                .limit(limit)
            )
            return [(row[0], row[1]) for row in (await session.exec(stmt)).all()]

    async def cloud115_store_listing(
        self, scan_id: int, dir_id: str, dir_path: str, entries: list[ListedEntry]
    ) -> None:
        """写入目录 ``dir_id`` 列出的全部内容: 有的更新、新的插入, 索引里这个目录下没再列到的连同其下的一并删除; 目录标成本次已列完.

        ``scan_id`` 用于标「本次已见」; 整理后刷新单个目录时传最近一次盘点的 id.
        """
        listed_ids = {entry.id for entry in entries}
        async with self._write_session() as session:
            await self._drop_missing_children(session, dir_id, listed_ids)
            existing: dict[str, Cloud115File] = {}
            ids = sorted(listed_ids)
            for chunk in chunks(ids):
                for row in (await session.exec(select(Cloud115File).where(col(Cloud115File.id).in_(chunk)))).all():
                    existing[row.id] = row
            marks = await self._marks(session, listed_ids - existing.keys())
            for entry in entries:
                row = existing.get(entry.id)
                path = child_path(dir_path, entry.name)
                if row is None:
                    row = Cloud115File(id=entry.id, parent_id=dir_id, is_dir=entry.is_dir, name=entry.name, path=path)
                    if (mark := marks.get(entry.id)) is not None:
                        row.manual_number = mark.manual_number
                        row.hold = mark.hold
                elif row.is_dir and row.path != path:
                    # 目录改名或挪了位置: 其下已索引的路径作废, 等列到它时重建.
                    await session.exec(delete(Cloud115File).where(_under(row.path)))  # type: ignore[call-overload]
                row.parent_id = dir_id
                row.is_dir = entry.is_dir
                row.name = entry.name
                row.path = path
                row.size = entry.size
                row.sha1 = entry.sha1
                row.pick_code = entry.pick_code
                row.duration_s = entry.duration_s
                row.definition = entry.definition
                row.uploaded_at = entry.uploaded_at
                row.category = entry.derived.category
                row.number = entry.derived.number
                row.number_from = entry.derived.number_from
                row.cd = entry.derived.cd
                row.match_key = _key_of(row.number, row.manual_number)
                row.excluded = entry.excluded
                row.seen_scan = scan_id
                session.add(row)
            await self._resequence(session, dir_id)
            parent = await session.get(Cloud115File, dir_id)
            if parent is not None:
                parent.listed_scan = scan_id
                session.add(parent)
            scan = await session.get(Cloud115Scan, scan_id)
            if scan is not None and scan.finished_at is None:
                scan.dirs_listed += 1
                scan.entries_seen += len(entries)
                session.add(scan)
            await session.commit()

    async def _drop_missing_children(self, session: AsyncSession, dir_id: str, keep: Collection[str]) -> None:
        children = (
            await session.exec(
                select(col(Cloud115File.id), col(Cloud115File.is_dir), col(Cloud115File.path)).where(
                    col(Cloud115File.parent_id) == dir_id, col(Cloud115File.id) != ROOT_ID
                )
            )
        ).all()
        gone = [(child_id, is_dir, path) for child_id, is_dir, path in children if child_id not in keep]
        for _, is_dir, path in gone:
            if is_dir:
                await session.exec(delete(Cloud115File).where(_under(path)))  # type: ignore[call-overload]
        for chunk in chunks([child_id for child_id, _, _ in gone]):
            await session.exec(delete(Cloud115File).where(col(Cloud115File.id).in_(chunk)))  # type: ignore[call-overload]

    async def cloud115_drop_dir(self, dir_id: str) -> None:
        """目录在 115 上已不存在: 删掉它和它下面的全部行 (根目录不删)."""
        if dir_id == ROOT_ID:
            return
        async with self._write_session() as session:
            row = await session.get(Cloud115File, dir_id)
            if row is not None:
                await session.exec(delete(Cloud115File).where(_under(row.path)))  # type: ignore[call-overload]
                await session.delete(row)
            await session.commit()

    async def cloud115_finish_scan(self, scan_id: int, rules_fp: str | None) -> int:
        """盘点做完: 本次没列到的行删除, 记完成时间. 返回删除的行数."""
        async with self._write_session() as session:
            result = await session.exec(
                delete(Cloud115File).where(col(Cloud115File.seen_scan) < scan_id, col(Cloud115File.id) != ROOT_ID)
            )  # type: ignore[call-overload]
            scan = await session.get(Cloud115Scan, scan_id)
            if scan is not None:
                scan.finished_at = datetime.now(UTC)
                scan.stopped = None
                scan.rules_fp = rules_fp
                session.add(scan)
            await session.commit()
            return result.rowcount or 0

    async def cloud115_mark_scan_stopped(self, scan_id: int, reason: str) -> None:
        """记下没做完的盘点为什么停下; 已经做完或中止的不动."""
        await self._close_scan(scan_id, reason, finished=False)

    async def cloud115_abandon_scan(self) -> bool:
        """中止没做完的盘点: 下次从根目录重新列. 没有没做完的返回 ``False``."""
        latest = await self.cloud115_latest_scan()
        if latest is None or latest.id is None:
            return False
        return await self._close_scan(latest.id, SCAN_ABANDONED, finished=True)

    async def _close_scan(self, scan_id: int, reason: str, *, finished: bool) -> bool:
        async with self._write_session() as session:
            scan = await session.get(Cloud115Scan, scan_id)
            if scan is None or scan.finished_at is not None:
                return False
            scan.stopped = reason
            if finished:
                scan.finished_at = datetime.now(UTC)
            session.add(scan)
            await session.commit()
            return True

    async def cloud115_reclassify(self, derive: Callable[[FileRow, list[str]], Derived], rules_fp: str) -> int:
        """分类规则变了: 按新规则整表重算分类与番号 (不联网), 记到最近一次盘点上. 返回改动的行数."""
        changed = 0
        after = ""
        films: dict[str, list[Named]] = {}
        """上级 id → 影片文件: 分集号要看全文件夹."""
        cds: dict[str, int | None] = {}
        while True:  # 分批读; 计算放线程, 只有写回占写锁
            async with self._session() as session:
                stmt = select(Cloud115File).where(col(Cloud115File.id) > after, col(Cloud115File.id) != ROOT_ID)
                rows = [
                    _row(row) for row in (await session.exec(stmt.order_by(col(Cloud115File.id)).limit(_PAGE))).all()
                ]
            if not rows:
                break
            after = rows[-1].id
            updates = await asyncio.to_thread(_rederived, rows, derive)
            for row in rows:
                new = updates.get(row.id, row)
                if not new.is_dir:
                    films.setdefault(new.parent_id, []).extend(_films([new]))
                    cds[new.id] = new.cd
            if updates:
                async with self._write_session() as session:
                    ids = list(updates)
                    stored = await session.exec(select(Cloud115File).where(col(Cloud115File.id).in_(ids)))
                    for item in stored.all():
                        new = updates[item.id]
                        item.category, item.number, item.number_from = new.category, new.number, new.number_from
                        item.cd = new.cd
                        # 读出来以后手填的番号可能改过: 比对键按现在的算.
                        item.match_key = _key_of(new.number, item.manual_number)
                        session.add(item)
                    await session.commit()
                changed += len(updates)
        parts = await asyncio.to_thread(_all_parts, films)
        moved = {file_id: part for file_id, part in parts.items() if cds.get(file_id) != part}
        for chunk in chunks(list(moved)):
            async with self._write_session() as session:
                for item in (await session.exec(select(Cloud115File).where(col(Cloud115File.id).in_(chunk)))).all():
                    item.cd = moved[item.id]
                    session.add(item)
                await session.commit()
        async with self._write_session() as session:
            scan = (await session.exec(select(Cloud115Scan).order_by(col(Cloud115Scan.id).desc()).limit(1))).first()
            if scan is not None:
                scan.rules_fp = rules_fp
                session.add(scan)
                await session.commit()
        return changed

    # --- 读索引 ---

    async def cloud115_files(self, *, include_dirs: bool = False) -> list[FileRow]:
        """索引里的全部文件 (不含排除范围内的目录行); ``include_dirs`` 时连目录一起."""
        result: list[FileRow] = []
        after = ""
        while True:
            async with self._session() as session:
                stmt = select(Cloud115File).where(col(Cloud115File.id) > after)
                if not include_dirs:
                    stmt = stmt.where(col(Cloud115File.is_dir).is_(False))
                rows = (await session.exec(stmt.order_by(col(Cloud115File.id)).limit(_PAGE))).all()
            if not rows:
                break
            after = rows[-1].id
            result.extend(_row(row) for row in rows)
        return result

    async def cloud115_file(self, file_id: str) -> FileRow | None:
        async with self._session() as session:
            row = await session.get(Cloud115File, file_id)
            return _row(row) if row is not None else None

    async def cloud115_query(
        self,
        query: FileQuery,
        *,
        offset: int,
        limit: int,
        sort: Cloud115FileSortField | None = None,
        order: SortOrder | None = None,
    ) -> tuple[list[FileRow], int]:
        conditions: list[ColumnElement[bool]] = [col(Cloud115File.id) != ROOT_ID]
        if query.category is not None:
            conditions.append(col(Cloud115File.category) == query.category)
        if query.number is not None:
            conditions.append(col(Cloud115File.match_key) == library_key(query.number))
        if query.path_prefix is not None:
            conditions.append(_under(query.path_prefix))
        if query.text:
            needle = query.text.casefold()
            conditions.append(func.instr(folded(col(Cloud115File.name), needle), needle) > 0)
        if query.unrecognized:
            conditions.extend([col(Cloud115File.category) == "video", col(Cloud115File.match_key).is_(None)])
        if query.held is not None:
            conditions.append(col(Cloud115File.hold).is_(query.held))
        async with self._session() as session:
            total = (
                await session.exec(select(func.count()).select_from(Cloud115File).where(*conditions))  # type: ignore[arg-type]
            ).one()
            rows = (
                await session.exec(
                    select(Cloud115File)
                    .where(*conditions)  # type: ignore[arg-type]
                    .order_by(*file_order(sort, order))
                    .offset(offset)
                    .limit(limit)
                )
            ).all()
        return [_row(row) for row in rows], int(total)

    async def cloud115_for_keys(self, keys: Collection[str]) -> list[FileRow]:
        """生效番号比对键在 ``keys`` 里的文件, 按路径排序 (影片详情的「115 原档」、加入下载前的提示)."""
        result: list[FileRow] = []
        async with self._session() as session:
            for chunk in chunks(sorted(keys)):
                stmt = select(Cloud115File).where(
                    col(Cloud115File.match_key).in_(chunk), col(Cloud115File.is_dir).is_(False)
                )
                result.extend(_row(row) for row in (await session.exec(stmt)).all())
        return sorted(result, key=lambda row: row.path)

    async def cloud115_category_totals(self, *, once_under: str | None = None) -> dict[str, tuple[int, int]]:
        """各分类的 (个数, 总大小); 目录只计个数."""
        async with self._session() as session:
            rows = (
                await session.exec(
                    select(col(Cloud115File.category), func.count(), func.coalesce(func.sum(Cloud115File.size), 0))
                    .where(col(Cloud115File.id) != ROOT_ID, *_once(once_under))
                    .group_by(col(Cloud115File.category))
                )
            ).all()
        return {category: (int(count), int(size)) for category, count, size in rows}

    async def cloud115_keys(self, category: str, *, once_under: str | None = None) -> dict[str | None, int]:
        """一类文件按番号比对键的个数; 键为空 = 没认出番号 (或确认不是影片)."""
        async with self._session() as session:
            rows = (
                await session.exec(
                    select(col(Cloud115File.match_key), func.count())
                    .where(col(Cloud115File.category) == category, *_once(once_under))
                    .group_by(col(Cloud115File.match_key))
                )
            ).all()
        return {key: int(count) for key, count in rows}

    async def cloud115_library_films(self) -> dict[str, list[LibraryFilm]]:
        """片库每个番号的比对键 → 条目 (同号多个条目都列出).

        逐列各走自己的索引: 一次选多列就要读整行, 而 ``content_type``、``discarded_at`` 排在体积很大的 ``raw`` 之后,
        等于把全部抓取结果从磁盘读一遍. 115 页在盘点时每几秒取一次状态, 读整行会一直占着磁盘和连接.
        """
        async with self._session() as session:
            connection = await session.connection()
            numbers = await _metadata_column(connection, col(Metadata.number))
            types = await _metadata_column(connection, col(Metadata.content_type))
            series = await _metadata_column(connection, col(Metadata.series))
            studios = await _metadata_column(connection, col(Metadata.studio))
            gone = select(Metadata.id).where(col(Metadata.discarded_at).is_not(None))
            discarded = set((await session.exec(gone)).all())
        films: dict[str, list[LibraryFilm]] = {}
        for metadata_id, number in sorted(numbers.items()):
            content_type = types.get(metadata_id)
            if number and content_type is not None:
                films.setdefault(library_key(number), []).append(
                    LibraryFilm(
                        metadata_id=metadata_id,
                        number=number,
                        discarded=metadata_id in discarded,
                        content_type=content_type,
                        series=(series.get(metadata_id) or "").strip(),
                        studio=(studios.get(metadata_id) or "").strip(),
                    )
                )
        return films

    async def cloud115_vr_films(self) -> set[int]:
        """片库里 VR 片的条目 id: 标签 (``Metadata.vr`` 的口径) 或标题上的【VR】."""
        async with self._session() as session:
            found = await session.exec(
                select(Metadata.id).where(or_(metadata_vr_predicate(), col(Metadata.title).contains("【VR】")))
            )
            return {metadata_id for metadata_id in found.all() if metadata_id is not None}

    async def cloud115_listed_works(
        self, compilation_kinds: Collection[CompilationKind] = tuple(CompilationKind)
    ) -> dict[str, ListedWork]:
        """系列补全清单里每部作品的番号比对键 → 系列名 (清单关联到片库系列时用片库的名字)、2D / VR 与是不是总集编.

        清单只分得出精选总集编, ``compilation_kinds`` (要单独放的种类) 里没有它时都不算.
        """
        apart = CompilationKind.SELECTION in compilation_kinds
        async with self._session() as session:
            catalogs = (await session.exec(select(SeriesCatalog.id, SeriesCatalog.name))).all()
            names = {catalog_id: name for catalog_id, name in catalogs if catalog_id is not None}
            linked = await session.exec(
                select(col(SeriesCatalogLink.catalog_id), col(Series.name))
                .join(Series, col(Series.id) == col(SeriesCatalogLink.series_id))
                .where(col(SeriesCatalogLink.catalog_id).is_not(None))
                .order_by(col(Series.id).desc())
            )
            names.update((catalog_id, name) for catalog_id, name in linked.all() if catalog_id is not None)
            works = (
                await session.exec(
                    select(
                        SeriesCatalogWork.number,
                        SeriesCatalogWork.catalog_id,
                        SeriesCatalogWork.title,
                        SeriesCatalogWork.kind,
                    )
                )
            ).all()
        listed: dict[str, ListedWork] = {}
        for number, catalog_id, title, kind in works:
            key = library_key(number)
            work = ListedWork(names[catalog_id], work_format(title), apart and kind is SeriesWorkKind.COMPILATION)
            known = listed.get(key, work)
            listed[key] = ListedWork(
                series=work.series if known.series == work.series else None,
                form=work.form if known.form == work.form else None,
                compilation=work.compilation if known.compilation == work.compilation else None,
            )
        return listed

    async def cloud115_metadata_number(self, metadata_id: int) -> str | None:
        async with self._session() as session:
            row = await session.get(Metadata, metadata_id)
            return row.number if row is not None else None

    # --- 用户标注 ---

    async def _marks(self, session: AsyncSession, file_ids: Collection[str]) -> dict[str, Cloud115Mark]:
        found: dict[str, Cloud115Mark] = {}
        for chunk in chunks(sorted(file_ids)):
            for mark in (await session.exec(select(Cloud115Mark).where(col(Cloud115Mark.file_id).in_(chunk)))).all():
                found[mark.file_id] = mark
        return found

    async def cloud115_marks(self, file_ids: Collection[str] | None = None) -> dict[str, FileMark]:
        """文件 id → 归档前的位置与用户选的版本; 不传 ``file_ids`` 时给全部."""
        async with self._session() as session:
            if file_ids is not None:
                rows = list((await self._marks(session, file_ids)).values())
            else:
                rows = list((await session.exec(select(Cloud115Mark))).all())
        return {row.file_id: FileMark(origin=row.origin, version=row.version) for row in rows}

    async def cloud115_mark_origin(self, file_id: str, path: str) -> None:
        """归档前记下文件原来在哪里."""
        async with self._write_session() as session:
            mark = await session.get(Cloud115Mark, file_id) or Cloud115Mark(file_id=file_id)
            mark.origin = path
            mark.updated_at = datetime.now(UTC)
            session.add(mark)
            await session.commit()

    async def cloud115_index_copied(self, entry: Cloud115File, *, origin: str | None, version: str | None) -> None:
        """复制出来的新文件写进索引, 带上记录: 原件的位置、来源、手动番号与「不整理」."""
        async with self._write_session() as session:
            await session.merge(entry)
            mark = await session.get(Cloud115Mark, entry.id) or Cloud115Mark(file_id=entry.id)
            mark.origin, mark.version = origin, version
            mark.manual_number, mark.hold = entry.manual_number, entry.hold
            mark.updated_at = datetime.now(UTC)
            session.add(mark)
            await self._resequence(session, entry.parent_id)
            await session.commit()

    async def cloud115_done_copies(self, file_id: str) -> list[Cloud115Op]:
        """复制出这个文件、做成了且没撤销的记录."""
        query = select(Cloud115Op).where(
            col(Cloud115Op.file_id) == file_id,
            col(Cloud115Op.kind) == Cloud115OpKind.COPY.value,
            col(Cloud115Op.status) == Cloud115OpStatus.DONE.value,
        )
        async with self._session() as session:
            return list((await session.exec(query)).all())

    async def cloud115_made_by_copy(self, file_id: str) -> bool:
        """这个文件是不是本软件复制出来、没撤销的."""
        query = select(col(Cloud115Op.id)).where(
            col(Cloud115Op.file_id) == file_id,
            col(Cloud115Op.kind) == Cloud115OpKind.COPY.value,
            col(Cloud115Op.status) != Cloud115OpStatus.UNDONE.value,
        )
        async with self._session() as session:
            return (await session.exec(query.limit(1))).first() is not None

    async def cloud115_restores(self) -> tuple[set[str], set[str]]:
        """「复制回原文件夹」做过、没撤销的: (目标路径, 其中复制出来换了写法、还没改回名字的)."""
        query = select(Cloud115Op).where(
            col(Cloud115Op.reason) == Cloud115OpReason.RESTORE_ORIGINALS.value,
            col(Cloud115Op.status) == Cloud115OpStatus.DONE.value,
        )
        async with self._session() as session:
            ops = (await session.exec(query)).all()
        renamed = {op.path_after for op in ops if op.kind == Cloud115OpKind.RENAME.value}
        copies = [(op.path_after, op.name_after) for op in ops if op.kind == Cloud115OpKind.COPY.value]
        restored = {path for path, _ in copies if path}
        unrenamed = {path for path, name in copies if path and name != path.rsplit("/", 1)[-1] and path not in renamed}
        return restored, unrenamed

    async def cloud115_copied_as(self, op_id: int, name: str) -> None:
        """复制出来的那一份实际叫什么 (记在 ``name_after``; ``path_after`` 仍是要叫的)."""
        async with self._write_session() as session:
            op = await session.get(Cloud115Op, op_id)
            if op is not None:
                op.name_after = name
                session.add(op)
                await session.commit()

    async def cloud115_move_records(self) -> list[tuple[str, str, str]]:
        """本软件移动过、没撤销的: (文件 id, 移动前路径, 移动后路径)."""
        query = select(col(Cloud115Op.file_id), col(Cloud115Op.path_before), col(Cloud115Op.path_after)).where(
            col(Cloud115Op.kind) == Cloud115OpKind.MOVE.value,
            col(Cloud115Op.status).in_((Cloud115OpStatus.DONE.value, Cloud115OpStatus.UNDO_FAILED.value)),
        )
        async with self._session() as session:
            return [(row[0], row[1] or "", row[2] or "") for row in (await session.exec(query)).all()]

    async def _resequence(self, session: AsyncSession, *dir_ids: str) -> None:
        """这些文件夹里的文件有进出或改名: 按现在的全部文件重新认分集."""
        for dir_id in set(dir_ids):
            rows = (await session.exec(select(Cloud115File).where(col(Cloud115File.parent_id) == dir_id))).all()
            parts = folder_parts(_films(rows))
            for row in rows:
                if row.id in parts and row.cd != parts[row.id]:
                    row.cd = parts[row.id]
                    session.add(row)

    async def cloud115_annotate(
        self,
        file_id: str,
        *,
        manual_number: str | None = None,
        clear_manual: bool = False,
        hold: bool | None = None,
        version: str | None = None,
    ) -> FileRow | None:
        """手动认领番号 (空串 = 不是影片) / 撤销认领 / 标「不整理」/ 选版本 (空串 = 不再手动选). 文件不在索引里返回 ``None``."""
        async with self._write_session() as session:
            row = await session.get(Cloud115File, file_id)
            if row is None:
                return None
            async with recording(  # (fork, Q627) 手填值可从修改记录取回
                session,
                kind="cloud115_annotate",
                title=f"115 手填值: {row.name}",
                action="update",
                entity="cloud115_files",
            ) as rec:
                await rec.capture_rows("cloud115_files", "id", [file_id], full=True)
                await rec.capture_rows("cloud115_marks", "file_id", [file_id], full=True)
                await self._annotate(session, row, manual_number, clear_manual, hold, version)
                await rec.commit()
            await session.refresh(row)
            return _row(row)

    @staticmethod
    async def _annotate(
        session: AsyncSession,
        row: Cloud115File,
        manual_number: str | None,
        clear_manual: bool,
        hold: bool | None,
        version: str | None,
    ) -> None:
        if clear_manual:
            row.manual_number = None
        elif manual_number is not None:
            row.manual_number = manual_number.strip().upper()
        if hold is not None:
            row.hold = hold
        row.match_key = _key_of(row.number, row.manual_number)
        session.add(row)
        mark = await session.get(Cloud115Mark, file_id) or Cloud115Mark(file_id=file_id)
        mark.manual_number = row.manual_number
        mark.hold = row.hold
        if version is not None:
            mark.version = version or None
        mark.updated_at = datetime.now(UTC)
        session.add(mark)

    async def cloud115_forget_mark(self, file_id: str, *, drop: bool) -> None:
        """(fork, Q627) 撤销用: 去掉本软件记下的归档前位置; ``drop``: 文件是那次操作造出来的, 整行去掉. 没别的要记就删行."""
        async with self._write_session() as session:
            mark = await session.get(Cloud115Mark, file_id)
            if mark is None:
                return
            mark.origin = None
            if drop or (mark.version is None and mark.manual_number is None and not mark.hold):
                await session.delete(mark)
            else:
                mark.updated_at = datetime.now(UTC)
                session.add(mark)
            await session.commit()

    # --- 整理时就地改索引 ---

    async def cloud115_index_moved(self, file_id: str, *, parent_id: str, name: str, path: str) -> None:
        async with self._write_session() as session:
            row = await session.get(Cloud115File, file_id)
            if row is not None:
                before = row.parent_id
                if row.is_dir and row.path != path:
                    await session.exec(delete(Cloud115File).where(_under(row.path)))  # type: ignore[call-overload]
                row.parent_id = parent_id
                row.name = name
                row.path = path
                session.add(row)
                await self._resequence(session, before, parent_id)
            # 弃置记录上的 115 位置跟着走 (找包用的是文件 id, 路径给界面与导出看)
            moved = update(DiscardPack).where(col(DiscardPack.remote_id) == file_id).values(remote_path=path)
            await session.exec(moved)  # type: ignore[call-overload]
            await session.commit()

    async def cloud115_index_add_dir(self, dir_id: str, *, parent_id: str, name: str, path: str, scan_id: int) -> None:
        async with self._write_session() as session:
            row = await session.get(Cloud115File, dir_id) or Cloud115File(
                id=dir_id, parent_id=parent_id, is_dir=True, name=name, path=path
            )
            row.parent_id = parent_id
            row.name = name
            row.path = path
            row.category = "dir"
            row.seen_scan = scan_id
            row.listed_scan = scan_id
            session.add(row)
            await session.commit()

    async def cloud115_index_remove(self, file_ids: Iterable[str]) -> None:
        ids = [file_id for file_id in file_ids if file_id != ROOT_ID]
        async with self._write_session() as session:
            left: list[str] = []
            for file_id in ids:
                row = await session.get(Cloud115File, file_id)
                if row is None:
                    continue
                if row.is_dir:
                    await session.exec(delete(Cloud115File).where(_under(row.path)))  # type: ignore[call-overload]
                else:
                    left.append(row.parent_id)
                await session.delete(row)
            await self._resequence(session, *left)
            await session.commit()

    # --- 操作记录 ---

    async def cloud115_add_op(self, op: Cloud115Op) -> Cloud115Op:
        async with self._write_session() as session:
            session.add(op)
            await session.commit()
            await session.refresh(op)
            return op

    async def cloud115_confirm_op(self, op_id: int, *, file_id: str) -> None:
        """「将做」的一步做成了. ``file_id``: 新建文件夹要到做成后才知道."""
        async with self._write_session() as session:
            op = await session.get(Cloud115Op, op_id)
            if op is not None:
                op.status = Cloud115OpStatus.DONE
                op.file_id = file_id
                op.error = None
                session.add(op)
                await session.commit()

    async def cloud115_drop_op(self, op_id: int) -> None:
        """「将做」的一步确实没做成, 不留记录."""
        async with self._write_session() as session:
            op = await session.get(Cloud115Op, op_id)
            if op is not None and op.status == Cloud115OpStatus.PENDING:
                await session.delete(op)
                await session.commit()

    async def cloud115_pending_ops(self, batch: int | None = None) -> list[Cloud115Op]:
        """「将做」还没落定的步骤 (旧的在前); ``batch`` 为空时全部批次."""
        query = select(Cloud115Op).where(col(Cloud115Op.status) == Cloud115OpStatus.PENDING.value)
        if batch is not None:
            query = query.where(col(Cloud115Op.batch) == batch)
        async with self._session() as session:
            return list((await session.exec(query.order_by(col(Cloud115Op.id)))).all())

    async def cloud115_staging_ops(self) -> list[Cloud115Op]:
        """(fork, Q511) 清掉暂存区孤立包的记录."""
        query = select(Cloud115Op).where(
            col(Cloud115Op.batch) == 0, col(Cloud115Op.reason) == Cloud115OpReason.STAGING_ORPHAN.value
        )
        async with self._session() as session:
            return list((await session.exec(query.order_by(col(Cloud115Op.id)))).all())

    async def cloud115_ops(self, batch: int) -> list[Cloud115Op]:
        async with self._session() as session:
            return list(
                (
                    await session.exec(
                        select(Cloud115Op).where(col(Cloud115Op.batch) == batch).order_by(col(Cloud115Op.id))
                    )
                ).all()
            )

    async def cloud115_renamed_from(self, batch: int, file_id: str) -> str | None:
        """这一批给这个文件改名 (没撤销) 之前, 它在哪."""
        query = select(col(Cloud115Op.path_before)).where(
            col(Cloud115Op.batch) == batch,
            col(Cloud115Op.file_id) == file_id,
            col(Cloud115Op.kind) == Cloud115OpKind.RENAME.value,
            col(Cloud115Op.status) != Cloud115OpStatus.UNDONE.value,
        )
        async with self._session() as session:
            return (await session.exec(query.order_by(col(Cloud115Op.id)).limit(1))).first()

    async def cloud115_op_status(self, op_id: int, status: Cloud115OpStatus, error: str | None = None) -> None:
        async with self._write_session() as session:
            op = await session.get(Cloud115Op, op_id)
            if op is not None:
                op.status = status
                op.error = error
                if status in (Cloud115OpStatus.UNDONE, Cloud115OpStatus.UNDO_FAILED):
                    op.undone_at = datetime.now(UTC)
                session.add(op)
                await session.commit()

    async def cloud115_batches(
        self,
        limit: int = 50,
        offset: int = 0,
        batch: int | None = None,
        sort: Cloud115BatchSortField | None = None,
        order: SortOrder | None = None,
    ) -> tuple[list[BatchSummary], int]:
        """整理批次 (默认新的在前) 的一页与各批的操作统计, 附总批数. 重新打包的换包 (负的批次号, 一份一批) 不列."""
        query = select(col(Cloud115Op.batch)).where(col(Cloud115Op.batch) > 0)
        if batch is not None:
            query = query.where(col(Cloud115Op.batch) == batch)
        grouped_query = query.group_by(col(Cloud115Op.batch))
        async with self._session() as session:
            total = (await session.exec(select(func.count()).select_from(grouped_query.subquery()))).one()
            batch_ids = (
                await session.exec(grouped_query.order_by(*batch_order(sort, order)).offset(offset).limit(limit))
            ).all()
            ops = (
                (await session.exec(select(Cloud115Op).where(col(Cloud115Op.batch).in_(list(batch_ids))))).all()
                if batch_ids
                else []
            )
        grouped: dict[int, list[Cloud115Op]] = {}
        for op in ops:
            grouped.setdefault(op.batch, []).append(op)
        summaries: list[BatchSummary] = []
        for batch in batch_ids:
            items = grouped.get(batch, [])
            if not items:
                continue
            statuses = Counter(op.status for op in items)
            summaries.append(
                BatchSummary(
                    batch=batch,
                    created_at=min(op.created_at for op in items),
                    kinds=dict(Counter(op.kind for op in items)),
                    reasons=dict(Counter(op.reason for op in items)),
                    done=statuses.get(Cloud115OpStatus.DONE, 0),
                    undone=statuses.get(Cloud115OpStatus.UNDONE, 0),
                    undo_failed=statuses.get(Cloud115OpStatus.UNDO_FAILED, 0),
                    pending=statuses.get(Cloud115OpStatus.PENDING, 0),
                )
            )
        return summaries, total
