"""JavLibrary 状态同步的数据访问: 片库现状、账本、想要清单. 业务见 ``amane.javlibrary_sync``."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, case, delete, func, or_
from sqlmodel import col, select

from ...javlibrary_sync.codes import fold_key, number_key, video_code_from_url
from ...javlibrary_sync.plan import LibraryFilm
from ..cloud115_models import Cloud115File
from ..javlibrary_sync_models import JavlibrarySyncEntry, JavlibraryWantedEntry
from ..models import MediaFile, Metadata
from .base import RepositoryMixinBase, chunks

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable

# 该站快照只在「不是旧快照 (_stale) 且身份核对没把它排除 (_identity 缺省或 released)」时才当证据 (口径同 facets.py 的标题证据):
# 被排除的快照可能是另一部片的页面, 它的站内编号 / 写接口 id 不能拿来写账号.
_JAVLIBRARY_USABLE = and_(
    func.json_extract(Metadata.raw, "$.javlibrary._stale").is_(None),
    or_(
        func.json_extract(Metadata.raw, "$.javlibrary._identity").is_(None),
        func.json_extract(Metadata.raw, "$.javlibrary._identity.state") == "released",
    ),
)


def _usable(path: str) -> Any:
    return case((_JAVLIBRARY_USABLE, func.json_extract(Metadata.raw, path)), else_=None)


_JAVLIBRARY_SOURCE_URL = _usable("$.javlibrary.source_url")
_JAVLIBRARY_AJAX_ID = _usable("$.javlibrary.ajax_id")
_JAVLIBRARY_NUMBER = _usable("$.javlibrary.number")
_PAGE = 2000
#: 算「115 上有云端数据」的文件类别 (值同 ``cloud115.classify.Cloud115Category``).
_CLOUD_CATEGORIES = ("video", "archive")


@dataclass(frozen=True, slots=True)
class LedgerEntry:
    number: str
    video_code: str | None = None
    ajax_id: str | None = None
    page_number: str | None = None
    owned: bool | None = None
    watched: bool | None = None
    synced_at: datetime | None = None
    last_error: str | None = None
    delete_confirmed: bool = False
    updated_at: datetime | None = None
    owned_pending: bool | None = None
    watched_pending: bool | None = None


@dataclass(frozen=True, slots=True)
class WantedRow:
    number: str
    video_code: str
    first_seen_at: datetime
    last_seen_at: datetime


@dataclass(frozen=True, slots=True)
class LibrarySyncView:
    """片库里每部片的同步输入: 规范化番号 → 影片 (同号多个条目合并: 只要有一个没弃置就算在库), 加上各片已知的写接口 id."""

    films: dict[str, LibraryFilm]
    ajax_ids: dict[str, str]
    """影片 raw 快照里记着的写接口 id (新刮削才有)."""
    page_numbers: dict[str, str]
    """同一份快照上的番号 (页面自报的); 与 ``ajax_ids`` 的键一一对应, 用前要核对."""


def _entry(row: JavlibrarySyncEntry) -> LedgerEntry:
    return LedgerEntry(
        number=row.number,
        video_code=row.video_code,
        ajax_id=row.ajax_id,
        page_number=row.page_number,
        owned=row.owned,
        watched=row.watched,
        synced_at=row.synced_at,
        last_error=row.last_error,
        delete_confirmed=row.delete_confirmed,
        updated_at=row.updated_at,
        owned_pending=row.owned_pending,
        watched_pending=row.watched_pending,
    )


class JavlibrarySyncRepoMixin(RepositoryMixinBase):
    async def javlibrary_library_view(self) -> LibrarySyncView:
        """全部影片的 (番号, 是否弃置, JavLibrary 站内编号, 写接口 id); 不取整份 ``raw`` (只用 SQL 抽两个键)."""
        films: dict[str, LibraryFilm] = {}
        ajax_ids: dict[str, str] = {}
        page_numbers: dict[str, str] = {}
        with_video, on_cloud = await self._owned_evidence()
        after = 0
        while True:
            async with self._session() as session:
                # sqlmodel 的 select 只有 4 列以内的重载, 这里 7 列, 故按序列展开
                columns = (
                    col(Metadata.id),
                    col(Metadata.number),
                    col(Metadata.discarded_at),
                    _JAVLIBRARY_SOURCE_URL,
                    _JAVLIBRARY_AJAX_ID,
                    _JAVLIBRARY_NUMBER,
                    col(Metadata.title),
                )
                stmt = select(*columns).where(col(Metadata.id) > after).order_by(col(Metadata.id)).limit(_PAGE)  # type: ignore[call-overload]  # ty: ignore[no-matching-overload]
                rows = (await session.exec(stmt)).all()
            if not rows:
                break
            after = rows[-1][0]
            for metadata_id, number, discarded_at, source_url, ajax_id, page_number, title in rows:
                key = number_key(number)
                code = video_code_from_url(source_url) if isinstance(source_url, str) else None
                old = films.get(key)
                discarded = discarded_at is not None
                films[key] = LibraryFilm(
                    number=key,
                    # 同号的兄弟条目: 任何一个在库就算在库 (只有全部弃置才按弃置).
                    discarded=discarded if old is None else (old.discarded and discarded),
                    video_code=code or (old.video_code if old else None),
                    metadata_id=old.metadata_id if old is not None and old.metadata_id is not None else metadata_id,
                    has_video=metadata_id in with_video or (old is not None and old.has_video),
                    on_cloud115=fold_key(key) in on_cloud,
                    title=(old.title if old is not None else None) or title,
                )
                if (
                    isinstance(ajax_id, str)
                    and ajax_id.isdigit()
                    and isinstance(page_number, str)
                    and key not in ajax_ids
                ):
                    ajax_ids[key] = ajax_id
                    page_numbers[key] = page_number
        return LibrarySyncView(films=films, ajax_ids=ajax_ids, page_numbers=page_numbers)

    async def _owned_evidence(self) -> tuple[set[int], set[str]]:
        """(有在库视频的影片 id, 115 上有视频或压缩包的番号比对键). 「生效番号」即 ``match_key``; 手动认领成空串 (不是影片) 的不算."""
        async with self._session() as session:
            with_video = (
                await session.exec(select(MediaFile.metadata_id).where(col(MediaFile.metadata_id).is_not(None)))
            ).all()
            keys = (
                await session.exec(
                    select(Cloud115File.match_key).where(
                        col(Cloud115File.is_dir).is_(False),
                        col(Cloud115File.category).in_(_CLOUD_CATEGORIES),
                        col(Cloud115File.match_key).is_not(None),
                        or_(col(Cloud115File.manual_number).is_(None), col(Cloud115File.manual_number) != ""),
                    )
                )
            ).all()
        return {i for i in with_video if i is not None}, {k for k in keys if k}

    async def javlibrary_ledger(self) -> dict[str, LedgerEntry]:
        async with self._session() as session:
            rows = (await session.exec(select(JavlibrarySyncEntry))).all()
        return {row.number: _entry(row) for row in rows}

    async def javlibrary_ledger_save(self, entry: LedgerEntry) -> None:
        """按番号整行写入 (没有就建, 有就覆盖); 调用方先读后改, 同一时间只有一个同步任务在写."""
        async with self._write_session() as session:
            row = await session.get(JavlibrarySyncEntry, entry.number)
            if row is None:
                row = JavlibrarySyncEntry(number=entry.number)
            row.video_code = entry.video_code
            row.ajax_id = entry.ajax_id
            row.page_number = entry.page_number
            row.owned = entry.owned
            row.watched = entry.watched
            row.synced_at = entry.synced_at
            row.owned_pending = entry.owned_pending
            row.watched_pending = entry.watched_pending
            row.last_error = entry.last_error
            row.delete_confirmed = entry.delete_confirmed
            row.updated_at = datetime.now(UTC)
            session.add(row)
            await session.commit()

    async def javlibrary_wanted_replace(self, entries: Iterable[tuple[str, str]]) -> tuple[int, int]:
        """想要清单整体对账: ``entries`` 是 ``(番号, 站内编号)``. 新的加入 (记首次看到时间), 已有的更新站内编号与最后看到时间,
        不在 ``entries`` 里的删除. 返回 (新增数, 删除数). 只在完整读完清单后调用 (读了一半会误删)."""
        now = datetime.now(UTC)
        wanted = {number_key(number): code for number, code in entries}
        added = 0
        async with self._write_session() as session:
            existing = {row.number: row for row in (await session.exec(select(JavlibraryWantedEntry))).all()}
            for key, code in wanted.items():
                row = existing.get(key)
                if row is None:
                    session.add(JavlibraryWantedEntry(number=key, video_code=code, first_seen_at=now, last_seen_at=now))
                    added += 1
                else:
                    row.video_code = code
                    row.last_seen_at = now
                    session.add(row)
            gone = [key for key in existing if key not in wanted]
            for chunk in chunks(gone):
                await session.exec(delete(JavlibraryWantedEntry).where(col(JavlibraryWantedEntry.number).in_(chunk)))  # type: ignore[call-overload]
            await session.commit()
        return added, len(gone)

    async def javlibrary_wanted_drop(self, numbers: Collection[str]) -> int:
        """从本地想要清单里删掉这些番号 (我们自己撤了想要之后用; 下次同步读到的账号清单本来也没有它们)."""
        keys = sorted({number_key(n) for n in numbers})
        removed = 0
        async with self._write_session() as session:
            for chunk in chunks(keys):
                result = await session.exec(
                    delete(JavlibraryWantedEntry).where(col(JavlibraryWantedEntry.number).in_(chunk))  # type: ignore[call-overload]
                )
                removed += result.rowcount or 0
            await session.commit()
        return removed

    async def javlibrary_known_video_codes(self, numbers: Collection[str]) -> dict[str, str]:
        """账本与想要清单里已记着的站内编号 (规范化番号 -> 编号), 省一次检索; 账本优先."""
        keys = sorted({number_key(n) for n in numbers})
        out: dict[str, str] = {}
        for chunk in chunks(keys):
            async with self._session() as session:
                wanted = (
                    await session.exec(
                        select(JavlibraryWantedEntry.number, JavlibraryWantedEntry.video_code).where(
                            col(JavlibraryWantedEntry.number).in_(chunk)
                        )
                    )
                ).all()
                ledger = (
                    await session.exec(
                        select(JavlibrarySyncEntry.number, JavlibrarySyncEntry.video_code).where(
                            col(JavlibrarySyncEntry.number).in_(chunk), col(JavlibrarySyncEntry.video_code).is_not(None)
                        )
                    )
                ).all()
            out.update({n: c for n, c in wanted if c})
            out.update({n: c for n, c in ledger if c})
        return out

    async def javlibrary_wanted_list(self, *, limit: int, offset: int = 0) -> tuple[list[WantedRow], int]:
        """想要清单 (按首次看到时间新到旧, 同时间按番号) 与总数."""
        async with self._session() as session:
            total = (await session.exec(select(func.count()).select_from(JavlibraryWantedEntry))).one()
            rows = (
                await session.exec(
                    select(JavlibraryWantedEntry)
                    .order_by(col(JavlibraryWantedEntry.first_seen_at).desc(), col(JavlibraryWantedEntry.number))
                    .offset(offset)
                    .limit(limit)
                )
            ).all()
        return [WantedRow(r.number, r.video_code, r.first_seen_at, r.last_seen_at) for r in rows], int(total)

    async def javlibrary_wanted_count(self) -> int:
        async with self._session() as session:
            return int((await session.exec(select(func.count()).select_from(JavlibraryWantedEntry))).one())

    async def javlibrary_ledger_count(self) -> int:
        async with self._session() as session:
            return int((await session.exec(select(func.count()).select_from(JavlibrarySyncEntry))).one())
