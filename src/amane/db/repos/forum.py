"""论坛下载的数据访问: 追踪项、帖子、链接. 业务见 ``amane.forum``."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import PureWindowsPath
from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy import case, delete, func
from sqlmodel import col, select

from ...forum.plan import RESULT_EXPIRED
from ...javlibrary_sync.codes import number_key
from ...undo import recording  # (fork)
from ..forum_models import ForumLink, ForumResource, ForumTracking
from ..javlibrary_sync_models import JavlibraryWantedEntry
from ..models import MediaFile, MediaFileStatus, Metadata, SortOrder
from ..review_sort import ForumTrackingSortField, order_clauses
from ..search_pattern import LIKE_ESCAPE, contains_pattern  # (fork)
from ..sql_casefold import folded_upper  # (fork)
from .base import RepositoryMixinBase, acquire_write_lock, chunks

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Sequence


@dataclass(frozen=True, slots=True)
class TrackingRow:
    number: str
    origin: str
    release_date: date | None = None
    added_at: datetime | None = None
    next_search_at: datetime | None = None
    last_searched_at: datetime | None = None
    stop_after: datetime | None = None
    found: bool = False
    last_result: str | None = None


@dataclass(frozen=True, slots=True)
class ResourceRow:
    resource_id: str
    number: str
    board_id: str | None = None
    board_name: str | None = None
    title: str = ""
    found_at: datetime | None = None
    downloaded_at: datetime | None = None
    download_file: str | None = None
    last_error: str | None = None


@dataclass(frozen=True, slots=True)
class LinkRow:
    number: str
    resource_id: str
    source: str
    value: str
    extract_code: str | None = None
    unzip_password: str | None = None
    id: int | None = None
    created_at: datetime | None = None
    decode_status: str | None = None
    decoded_url: str | None = None
    decoded_code: str | None = None


def _tracking(row: ForumTracking) -> TrackingRow:
    return TrackingRow(
        number=row.number,
        origin=row.origin,
        release_date=row.release_date,
        added_at=row.added_at,
        next_search_at=row.next_search_at,
        last_searched_at=row.last_searched_at,
        stop_after=row.stop_after,
        found=row.found,
        last_result=row.last_result,
    )


def _resource(row: ForumResource) -> ResourceRow:
    return ResourceRow(
        resource_id=row.resource_id,
        number=row.number,
        board_id=row.board_id,
        board_name=row.board_name,
        title=row.title,
        found_at=row.found_at,
        downloaded_at=row.downloaded_at,
        download_file=row.download_file,
        last_error=row.last_error,
    )


def _link(row: ForumLink) -> LinkRow:
    return LinkRow(
        number=row.number,
        resource_id=row.resource_id,
        source=row.source,
        value=row.value,
        extract_code=row.extract_code,
        unzip_password=row.unzip_password,
        id=row.id,
        created_at=row.created_at,
        decode_status=row.decode_status,
        decoded_url=row.decoded_url,
        decoded_code=row.decoded_code,
    )


def _link_conditions(number: str | None, sources: Collection[str] | None) -> list:
    """链接清单的筛选条件."""
    conditions = []
    if number:
        conditions.append(
            folded_upper(col(ForumLink.number), number_key(number)).like(
                contains_pattern(number_key(number)), escape=LIKE_ESCAPE
            )
        )
    if sources:
        conditions.append(col(ForumLink.source).in_(sorted(sources)))
    return conditions


@dataclass(frozen=True, slots=True)
class LinkFact:
    """一条链接与它所在帖子的标题 (判停止条件用: 来源种类 + 标题里的清晰度 / 字幕标记)."""

    number: str
    source: str
    resource_id: str
    title: str
    value: str
    extract_code: str | None = None
    unzip_password: str | None = None
    decode_status: str | None = None
    decoded_url: str | None = None
    decoded_code: str | None = None


_PART_SUFFIX = re.compile(r"[\s._-]*(?<![A-Za-z])(?:cd|part|pt|disc|disk)[\s._-]*\d{1,2}$", re.IGNORECASE)


def _strip_part_suffix(stem: str) -> str:
    """分段片 (``-cd1`` / ``part2`` ...) 的文件名去掉段号后缀: 字幕对整部片, 不带段号 (取不出别的东西时保留原样)."""
    return _PART_SUFFIX.sub("", stem) or stem


def parse_release_date(text: str | None) -> date | None:
    """片库 ``Metadata.release`` 是来源给的日期文本 (多为 ``YYYY-MM-DD``, 也见 ``YYYY/MM/DD``); 解析不了为 ``None``."""
    if not text:
        return None
    head = text.strip()[:10].replace("/", "-").replace(".", "-")
    try:
        return date.fromisoformat(head)
    except ValueError:
        return None


class ForumRepoMixin(RepositoryMixinBase):
    # --- 想要清单与片库 (只读) ---

    async def forum_wanted_numbers(self) -> list[str]:
        """JavLibrary「我想要」清单里的番号 (规范化)."""
        async with self._session() as session:
            rows = (await session.exec(select(JavlibraryWantedEntry.number))).all()
        return sorted(number_key(number) for number in rows)

    async def forum_release_dates(self, numbers: Iterable[str]) -> dict[str, date]:
        """片库里这些番号的发售日 (规范化番号 -> 日期); 片库没有或没有发售日的不返回."""
        keys = sorted({number_key(number) for number in numbers})
        found: dict[str, date] = {}
        for chunk in chunks(keys):
            async with self._session() as session:
                rows = (
                    await session.exec(
                        select(Metadata.number, Metadata.release).where(
                            col(Metadata.number).collate("NOCASE").in_(chunk), col(Metadata.release).is_not(None)
                        )
                    )
                ).all()
            for number, release in rows:
                parsed = parse_release_date(release)
                if parsed is not None:
                    found.setdefault(number_key(number), parsed)
        return found

    # --- 追踪 ---

    async def forum_tracking_all(self) -> dict[str, TrackingRow]:
        async with self._session() as session:
            rows = (await session.exec(select(ForumTracking))).all()
        return {row.number: _tracking(row) for row in rows}

    async def forum_tracking_get_many(self, numbers: Iterable[str]) -> dict[str, TrackingRow]:
        keys = sorted({number_key(n) for n in numbers})
        found: dict[str, TrackingRow] = {}
        for chunk in chunks(keys):
            async with self._session() as session:
                rows = (await session.exec(select(ForumTracking).where(col(ForumTracking.number).in_(chunk)))).all()
            found.update({row.number: _tracking(row) for row in rows})
        return found

    async def forum_tracking_get(self, number: str) -> TrackingRow | None:
        async with self._session() as session:
            row = await session.get(ForumTracking, number_key(number))
        return _tracking(row) if row is not None else None

    async def forum_tracking_list(
        self,
        *,
        limit: int,
        offset: int = 0,
        sort: ForumTrackingSortField | None = None,
        order: SortOrder | None = None,
    ) -> tuple[list[TrackingRow], int]:
        """追踪列表: 默认还在找的 (按下次搜索时间) 在前, 找到 / 已结束的在后; ``sort`` 给定时按所选列, 同键仍按默认顺序."""
        # 状态: 还在找 0 / 已找到 1 / 已结束 2 (与界面的状态徽标一致)
        status = case(
            (col(ForumTracking.found).is_(True), 1),
            (col(ForumTracking.next_search_at).is_(None), 2),
            else_=0,
        )
        async with self._session() as session:
            total = (await session.exec(select(func.count()).select_from(ForumTracking))).one()
            rows = (
                await session.exec(
                    select(ForumTracking)
                    .order_by(
                        *order_clauses(
                            {
                                ForumTrackingSortField.NUMBER: [col(ForumTracking.number)],
                                ForumTrackingSortField.STATUS: [status],
                                ForumTrackingSortField.ORIGIN: [col(ForumTracking.origin)],
                                ForumTrackingSortField.NEXT_SEARCH_AT: [col(ForumTracking.next_search_at)],
                                ForumTrackingSortField.LAST_SEARCHED_AT: [col(ForumTracking.last_searched_at)],
                                ForumTrackingSortField.STOP_AFTER: [col(ForumTracking.stop_after)],
                            },
                            sort,
                            order,
                            [
                                col(ForumTracking.next_search_at).is_(None),
                                col(ForumTracking.next_search_at),
                                col(ForumTracking.number),
                            ],
                        )
                    )
                    .offset(offset)
                    .limit(limit)
                )
            ).all()
        return [_tracking(row) for row in rows], int(total)

    async def forum_tracking_due(self, now: datetime) -> list[TrackingRow]:
        async with self._session() as session:
            rows = (
                await session.exec(
                    select(ForumTracking)
                    .where(
                        col(ForumTracking.found).is_(False),
                        col(ForumTracking.next_search_at).is_not(None),
                        col(ForumTracking.next_search_at) <= now,
                    )
                    .order_by(col(ForumTracking.next_search_at), col(ForumTracking.number))
                )
            ).all()
        return [_tracking(row) for row in rows]

    async def forum_tracking_save(self, rows: Iterable[TrackingRow]) -> None:
        """按番号整行写入 (没有就建, 有就覆盖)."""
        async with self._write_session() as session:
            for item in rows:
                row = await session.get(ForumTracking, item.number)
                if row is None:
                    row = ForumTracking(number=item.number, origin=item.origin)
                row.origin = item.origin
                row.release_date = item.release_date
                row.added_at = item.added_at or row.added_at
                row.next_search_at = item.next_search_at
                row.last_searched_at = item.last_searched_at
                row.stop_after = item.stop_after
                row.found = item.found
                row.last_result = item.last_result
                session.add(row)
            await session.commit()

    async def forum_tracking_add_manual(self, rows: Iterable[TrackingRow]) -> None:
        """(fork) 手动添加: 没有的行按给的建; 已有的行不动来源 / 加入时间 / 搜索记录, 只让它立即到期. 写锁内读改."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            for item in rows:
                row = await session.get(ForumTracking, item.number)
                if row is None:
                    row = ForumTracking(number=item.number, origin=item.origin)
                    row.added_at = item.added_at or row.added_at
                row.release_date = row.release_date or item.release_date
                if row.last_result == RESULT_EXPIRED:  # 重新排上了, 「已过期」不再成立
                    row.last_result = None
                row.found = False
                row.next_search_at = item.next_search_at
                row.stop_after = item.stop_after
                session.add(row)
            await session.commit()

    async def forum_tracking_add_missing(self, rows: Iterable[TrackingRow]) -> None:
        """(fork) 只建还没有的行: 读清单之后别处刚加上的行不被盖掉."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            for item in rows:
                if await session.get(ForumTracking, item.number) is not None:
                    continue
                row = ForumTracking(number=item.number, origin=item.origin)
                row.release_date = item.release_date
                row.added_at = item.added_at or row.added_at
                row.next_search_at = item.next_search_at
                row.stop_after = item.stop_after
                row.last_result = item.last_result
                session.add(row)
            await session.commit()

    async def forum_tracking_update(
        self,
        number: str,
        *,
        expect_origin: Collection[str] | None = None,
        **fields: object,
    ) -> bool:
        """只更新给出的字段 (``origin`` / 排期四项 / ``found`` / ``last_result`` / ``stop_after``); 行不存在不建、没给的字段不碰.

        论坛任务运行期间用户可能取消 / 重新加入 / 对账改了这一行: 任务只写它自己负责的排期字段, 不能用开头读到的旧行整行写回.
        ``expect_origin`` 给了就只在来源仍属其中时才写. 返回是否写了."""
        allowed = {
            "origin",
            "next_search_at",
            "last_searched_at",
            "stop_after",
            "found",
            "last_result",
            "release_date",
        }
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"unknown tracking fields: {sorted(unknown)}")
        async with self._write_session() as session:
            row = await session.get(ForumTracking, number_key(number))
            if row is None or (expect_origin is not None and row.origin not in expect_origin):
                return False
            for name, value in fields.items():
                setattr(row, name, value)
            session.add(row)
            await session.commit()
        return True

    async def forum_tracking_delete(self, numbers: Collection[str], *, undoable: bool = False) -> int:
        """``undoable``: 用户在页面上删的, 记一条撤销记录 (程序自己撤掉的不记)."""
        keys = sorted({number_key(number) for number in numbers})
        removed = 0
        async with self._write_session() as session:
            title = f"不再追踪 {'、'.join(keys[:3])}"
            async with recording(session, kind="tracking_delete", title=title, action="delete_tracking") as rec:
                if undoable:
                    await rec.capture("forum_tracking", keys, "number")
                for chunk in chunks(keys):
                    result = await session.exec(delete(ForumTracking).where(col(ForumTracking.number).in_(chunk)))  # type: ignore[call-overload]
                    removed += result.rowcount or 0
                await rec.commit()
        return removed

    async def forum_tracking_counts(self) -> dict[str, int]:
        """追踪项的统计: 总数、还在找的、已找到."""
        async with self._session() as session:
            total = (await session.exec(select(func.count()).select_from(ForumTracking))).one()
            found = (
                await session.exec(select(func.count()).select_from(ForumTracking).where(col(ForumTracking.found)))
            ).one()
            active = (
                await session.exec(
                    select(func.count())
                    .select_from(ForumTracking)
                    .where(col(ForumTracking.found).is_(False), col(ForumTracking.next_search_at).is_not(None))
                )
            ).one()
        return {"total": int(total), "found": int(found), "active": int(active)}

    # --- 帖子 ---

    async def forum_resource_get(self, resource_id: str) -> ResourceRow | None:
        async with self._session() as session:
            row = await session.get(ForumResource, resource_id)
        return _resource(row) if row is not None else None

    async def forum_resources_by_ids(self, resource_ids: Collection[str]) -> dict[str, ResourceRow]:
        found: dict[str, ResourceRow] = {}
        for chunk in chunks(sorted(set(resource_ids))):
            async with self._session() as session:
                rows = (
                    await session.exec(select(ForumResource).where(col(ForumResource.resource_id).in_(chunk)))
                ).all()
            found.update({row.resource_id: _resource(row) for row in rows})
        return found

    async def forum_resources_downloaded(self) -> list[ResourceRow]:
        """已下载 (有下载文件) 的帖子, 供存量补处理重新抽取."""
        async with self._session() as session:
            rows = (
                await session.exec(
                    select(ForumResource).where(
                        col(ForumResource.downloaded_at).is_not(None), col(ForumResource.download_file).is_not(None)
                    )
                )
            ).all()
        return [_resource(row) for row in rows]

    async def forum_resource_save(self, item: ResourceRow) -> None:
        """按帖子 id 整行写入 (没有就建, 有就覆盖); ``found_at`` 保留首次的值."""
        async with self._write_session() as session:
            row = await session.get(ForumResource, item.resource_id)
            if row is None:
                row = ForumResource(resource_id=item.resource_id, number=item.number)
            row.number = item.number
            row.board_id = item.board_id
            row.board_name = item.board_name
            row.title = item.title
            row.downloaded_at = item.downloaded_at
            row.download_file = item.download_file
            row.last_error = item.last_error
            session.add(row)
            await session.commit()

    # --- 链接 ---

    async def forum_links_add(self, links: Sequence[LinkRow]) -> int:
        """写入链接, ``(resource_id, source, value)`` 已有的跳过; 返回新增条数."""
        added = 0
        async with self._write_session() as session:
            for item in links:
                existing = (
                    await session.exec(
                        select(ForumLink.id).where(
                            col(ForumLink.resource_id) == item.resource_id,
                            col(ForumLink.source) == item.source,
                            col(ForumLink.value) == item.value,
                        )
                    )
                ).first()
                if existing is not None:
                    continue
                session.add(
                    ForumLink(
                        number=item.number,
                        resource_id=item.resource_id,
                        source=item.source,
                        value=item.value,
                        extract_code=item.extract_code,
                        unzip_password=item.unzip_password,
                        decode_status=item.decode_status,
                        decoded_url=item.decoded_url,
                        decoded_code=item.decoded_code,
                    )
                )
                added += 1
            await session.commit()
        return added

    async def forum_link_set_decoded(
        self, link_id: int, *, status: str, url: str | None = None, code: str | None = None
    ) -> LinkRow | None:
        """记下二维码的解码结果; 只写还没解过的行 (``decode_status`` 为空), 已解过的原样返回 (幂等). 没有这一行返回 ``None``."""
        async with self._write_session() as session:
            row = await session.get(ForumLink, link_id)
            if row is None:
                return None
            if row.decode_status is None:
                row.decode_status, row.decoded_url, row.decoded_code = status, url, code
                session.add(row)
                await session.commit()
                await session.refresh(row)
            return _link(row)

    async def forum_link_get(self, link_id: int) -> LinkRow | None:
        async with self._session() as session:
            row = await session.get(ForumLink, link_id)
        return _link(row) if row is not None else None

    async def forum_links_page(
        self, *, number: str | None, sources: Collection[str] | None, limit: int, offset: int
    ) -> tuple[list[LinkRow], int]:
        """按番号分页的链接 (一页 ``limit`` 个番号, 新抽出的番号在前); 返回该页全部链接与符合条件的番号总数."""
        conditions = _link_conditions(number, sources)
        async with self._session() as session:
            total = (
                await session.exec(select(func.count(func.distinct(col(ForumLink.number)))).where(*conditions))
            ).one()
            page_numbers = (
                await session.exec(
                    select(ForumLink.number)
                    .where(*conditions)
                    .group_by(col(ForumLink.number))
                    .order_by(func.max(col(ForumLink.created_at)).desc(), col(ForumLink.number))
                    .offset(offset)
                    .limit(limit)
                )
            ).all()
            rows = (
                (
                    await session.exec(
                        select(ForumLink)
                        .where(col(ForumLink.number).in_(list(page_numbers)), *conditions)
                        .order_by(col(ForumLink.id))
                    )
                ).all()
                if page_numbers
                else []
            )
        order = {name: index for index, name in enumerate(page_numbers)}
        ordered = sorted(rows, key=lambda r: (order[r.number], r.id or 0))
        return [_link(row) for row in ordered], int(total)

    async def forum_links_matching(self, *, number: str | None, sources: Collection[str] | None) -> list[LinkRow]:
        """符合筛选条件的全部链接 (不分页), 按入库次序."""
        async with self._session() as session:
            stmt = select(ForumLink).where(*_link_conditions(number, sources)).order_by(col(ForumLink.id))
            return [_link(row) for row in (await session.exec(stmt)).all()]

    async def forum_links_to_count(
        self, *, number: str | None, sources: Collection[str] | None, exclude: Collection[str]
    ) -> tuple[int, list[LinkRow]]:
        """数合并后总条数要的东西 (不含 ``exclude`` 里的番号): 只有一条链接的番号个数, 与其余番号的链接 (按入库次序).

        只取合并用得到的列, 不建 ORM 对象."""
        conditions = [*_link_conditions(number, sources), col(ForumLink.number).not_in(sorted(exclude))]
        by_number = select(ForumLink.number).where(*conditions).group_by(col(ForumLink.number))
        single = by_number.having(func.count() == 1).subquery()
        columns = (
            col(ForumLink.id),
            col(ForumLink.number),
            col(ForumLink.resource_id),
            col(ForumLink.source),
            col(ForumLink.value),
            col(ForumLink.extract_code),
            col(ForumLink.unzip_password),
            col(ForumLink.decode_status),
            col(ForumLink.decoded_url),
            col(ForumLink.decoded_code),
        )
        async with self._session() as session:
            singles = (await session.exec(select(func.count()).select_from(single))).one()
            stmt = (
                sa.select(*columns)
                .where(*conditions, col(ForumLink.number).in_(by_number.having(func.count() > 1)))
                .order_by(col(ForumLink.id))
            )
            connection = await session.connection()  # 只要列值: 走连接, 不经 ORM
            rows = (await connection.execute(stmt)).all()
        return int(singles), [LinkRow(**row._mapping) for row in rows]

    async def forum_links_of(self, number: str) -> list[LinkRow]:
        """这个番号的全部链接, 按入库次序."""
        async with self._session() as session:
            stmt = select(ForumLink).where(col(ForumLink.number) == number_key(number)).order_by(col(ForumLink.id))
            return [_link(row) for row in (await session.exec(stmt)).all()]

    async def forum_link_facts(self, numbers: Iterable[str]) -> dict[str, list[LinkFact]]:
        """这些番号 (规范化) 的全部链接及所属帖子标题 (只读)."""
        keys = sorted({number_key(n) for n in numbers})
        out: dict[str, list[LinkFact]] = {}
        for chunk in chunks(keys):
            async with self._session() as session:
                rows = (
                    await session.exec(
                        select(ForumLink, ForumResource.title)
                        .join(ForumResource, col(ForumResource.resource_id) == col(ForumLink.resource_id), isouter=True)
                        .where(col(ForumLink.number).in_(chunk))
                    )
                ).all()
            for link, title in rows:
                out.setdefault(link.number, []).append(
                    LinkFact(
                        link.number,
                        link.source,
                        link.resource_id,
                        title or "",
                        value=link.value,
                        extract_code=link.extract_code,
                        unzip_password=link.unzip_password,
                        decode_status=link.decode_status,
                        decoded_url=link.decoded_url,
                        decoded_code=link.decoded_code,
                    )
                )
        return out

    async def forum_number_has_links(self, number: str) -> bool:
        async with self._session() as session:
            row = (
                await session.exec(select(ForumLink.id).where(col(ForumLink.number) == number_key(number)).limit(1))
            ).first()
        return row is not None

    async def forum_subtitle_resource_ids(self, resource_ids: Collection[str]) -> set[str]:
        """这些帖子里带外挂字幕文件 (有 ``subtitle`` 链接) 的帖子 id."""
        found: set[str] = set()
        for chunk in chunks(sorted(set(resource_ids))):
            async with self._session() as session:
                rows = (
                    await session.exec(
                        select(ForumLink.resource_id)
                        .where(col(ForumLink.resource_id).in_(chunk), col(ForumLink.source) == "subtitle")
                        .distinct()
                    )
                ).all()
            found.update(rows)
        return found

    async def forum_library_video_stems(self, numbers: Collection[str]) -> dict[str, str]:
        """片库里这些番号 (规范化) 的视频文件名 (不含目录与后缀, 去掉 ``-cd1`` 这类段号); 一个番号有多个文件时取最早登记的; 扫描失败 / 跳过的文件不算. 只读, 供字幕改名用."""
        keys = sorted({number_key(number) for number in numbers})
        stems: dict[str, str] = {}
        for chunk in chunks(keys):
            async with self._session() as session:
                rows = (
                    await session.exec(
                        select(MediaFile.number, MediaFile.path)
                        .where(
                            folded_upper(col(MediaFile.number), "".join(chunk)).in_(chunk),
                            col(MediaFile.status).not_in([MediaFileStatus.FAILED, MediaFileStatus.SKIP]),
                        )
                        .order_by(col(MediaFile.id))
                    )
                ).all()
            for number, path in rows:
                if number:
                    stems.setdefault(number_key(number), _strip_part_suffix(PureWindowsPath(path).stem))
        return stems
