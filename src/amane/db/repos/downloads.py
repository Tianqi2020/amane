"""「加入下载」请求的数据访问 (业务见 ``amane.downloads``)."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import func
from sqlmodel import col, select

from ...javlibrary_sync.codes import number_key
from ..download_models import DownloadRequest
from ..models import MediaFile, Metadata, SeriesCatalogWork
from .base import RepositoryMixinBase, chunks
from .cloud115 import library_key
from .ownership import owned_evidence

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable

STATUS_ACTIVE = "active"
STATUS_CANCELED = "canceled"
STATUS_DONE = "done"

#: JavLibrary「我想要」写入状态 (``DownloadRequest.jl_state``).
JL_NONE = "none"
JL_PENDING_ADD = "pending_add"
JL_WRITING = "writing"
JL_ADDED = "added"
JL_PREEXISTING = "preexisting"
JL_PENDING_REMOVE = "pending_remove"
JL_REMOVED = "removed"
JL_NOT_ON_SITE = "not_on_site"
JL_FAILED = "failed"

#: 写入意图 (``DownloadRequest.jl_intent``).
INTENT_ADD = "add"
INTENT_ADD_SENT = "add_sent"
INTENT_REMOVE = "remove"
INTENT_ADD_RESUME = "add_resume"


@dataclass(frozen=True, slots=True)
class DownloadRow:
    number: str
    kind: str = "download"
    status: str = STATUS_ACTIVE
    search_mode: str = "listed"
    metadata_id: int | None = None
    source: str = "series"
    prev_origin: str | None = None
    jl_state: str = JL_NONE
    jl_intent: str | None = None
    jl_video_code: str | None = None
    jl_error: str | None = None
    jl_attempts: int = 0
    jl_next_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    canceled_at: datetime | None = None
    done_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class LibraryInfo:
    """片库里一部片 (按番号) 的现状, 供下载对账与角标用."""

    number: str
    metadata_id: int
    discarded: bool
    has_video: bool
    best_height: int | None = None
    """视频文件里最大的实测画面高度 (像素); 读不出为空."""
    best_definition: str | None = None
    has_subtitle: bool = False
    archived: bool = False
    """弃置了、没有在库视频、115 上有视频或压缩包: 算已拥有 (用户 12-28), 不能再加入下载, 要取回用「撤销弃置」."""
    cloud_only: bool = False
    """同上但没弃置 (比如 115 上只有压缩包): 一样算已拥有、不能加入下载, 提示里不提「撤销弃置」."""


def _row(row: DownloadRequest) -> DownloadRow:
    return DownloadRow(
        number=row.number,
        kind=row.kind,
        status=row.status,
        search_mode=row.search_mode,
        metadata_id=row.metadata_id,
        source=row.source,
        prev_origin=row.prev_origin,
        jl_state=row.jl_state,
        jl_intent=row.jl_intent,
        jl_video_code=row.jl_video_code,
        jl_error=row.jl_error,
        jl_attempts=row.jl_attempts,
        jl_next_at=row.jl_next_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
        canceled_at=row.canceled_at,
        done_at=row.done_at,
    )


_FIELDS = (
    "kind",
    "status",
    "search_mode",
    "metadata_id",
    "source",
    "prev_origin",
    "jl_state",
    "jl_intent",
    "jl_video_code",
    "jl_error",
    "jl_attempts",
    "jl_next_at",
    "canceled_at",
    "done_at",
)


def _release_writing(row: DownloadRequest, *, adding: bool, ours: bool) -> None:
    """没写成 (或不知道写没写成) 的 ``writing`` 退回哪个状态: 按请求**现在**的状态, 不只按进写入时的方向.

    - 加, 请求仍在进行中 -> ``pending_add`` (``ours``: 写请求可能已发出, 标 ``add_resume``);
    - 加, 请求已结束 (取消 / 入库) -> 写请求可能已发出的撤掉 (``pending_remove``), 没发出的作废 (``none``);
    - 撤, 请求仍已结束 -> ``pending_remove``;
    - 撤, 请求又加入了 -> ``pending_add`` 并标 ``add_resume`` (撤没发出时页面上仍是我们写的想要, 重写时算我们的).
    """
    active = row.status == STATUS_ACTIVE
    if adding and active:
        row.jl_state, row.jl_intent = JL_PENDING_ADD, INTENT_ADD_RESUME if ours else None
    elif adding:
        row.jl_state, row.jl_intent = (JL_PENDING_REMOVE if ours else JL_NONE), None
    elif active:
        row.jl_state, row.jl_intent = JL_PENDING_ADD, INTENT_ADD_RESUME
    else:
        row.jl_state, row.jl_intent = JL_PENDING_REMOVE, None


class DownloadsRepoMixin(RepositoryMixinBase):
    async def download_get(self, number: str) -> DownloadRow | None:
        async with self._session() as session:
            row = await session.get(DownloadRequest, number_key(number))
        return _row(row) if row is not None else None

    async def download_get_many(self, numbers: Iterable[str]) -> dict[str, DownloadRow]:
        keys = sorted({number_key(n) for n in numbers})
        found: dict[str, DownloadRow] = {}
        for chunk in chunks(keys):
            async with self._session() as session:
                rows = (await session.exec(select(DownloadRequest).where(col(DownloadRequest.number).in_(chunk)))).all()
            found.update({r.number: _row(r) for r in rows})
        return found

    async def download_list(self, statuses: Collection[str] | None = None) -> list[DownloadRow]:
        """请求列表, 新加的在前."""
        stmt = select(DownloadRequest).order_by(col(DownloadRequest.created_at).desc(), col(DownloadRequest.number))
        if statuses:
            stmt = stmt.where(col(DownloadRequest.status).in_(sorted(statuses)))
        async with self._session() as session:
            rows = (await session.exec(stmt)).all()
        return [_row(r) for r in rows]

    async def download_save(self, item: DownloadRow, now: datetime) -> None:
        """按番号整行写入 (没有就建, 有就覆盖). 只给服务层的「加入 / 取消 / 复活」用; JL 写入进度走 ``download_update``."""
        async with self._write_session() as session:
            row = await session.get(DownloadRequest, item.number)
            if row is None:
                row = DownloadRequest(number=item.number, created_at=item.created_at or now)
            for name in _FIELDS:
                setattr(row, name, getattr(item, name))
            row.updated_at = now
            session.add(row)
            await session.commit()

    async def download_replace(self, item: DownloadRow, now: datetime, old: DownloadRow | None) -> bool:
        """``download_save`` 的条件版: 行仍是读到时的样子 (``old`` 为 ``None`` = 仍没有这一行) 才整行写入; 变了返回假, 调用方重读再算."""
        async with self._write_session() as session:
            row = await session.get(DownloadRequest, item.number)
            if row is None:
                if old is not None:
                    return False
                row = DownloadRequest(number=item.number, created_at=item.created_at or now)
            elif old is None or (row.status, row.jl_state, row.jl_intent) != (old.status, old.jl_state, old.jl_intent):
                return False
            for name in _FIELDS:
                setattr(row, name, getattr(item, name))
            row.updated_at = now
            session.add(row)
            await session.commit()
        return True

    async def download_jl_release(
        self, number: str, now: datetime, *, adding: bool, ours: bool, **fields: Any
    ) -> DownloadRow | None:
        """``writing`` 的行退回待办 (见 ``_release_writing``); 读请求状态与写回在同一个写事务里. 不在 ``writing`` 返回 ``None``."""
        unknown = set(fields) - set(_FIELDS)
        if unknown:
            raise ValueError(f"unknown download fields: {sorted(unknown)}")
        async with self._write_session() as session:
            row = await session.get(DownloadRequest, number_key(number))
            if row is None or row.jl_state != JL_WRITING:
                return None
            _release_writing(row, adding=adding, ours=ours)
            for name, value in fields.items():
                setattr(row, name, value)
            if row.jl_state == JL_NONE:
                row.jl_error, row.jl_next_at = None, None
            row.updated_at = now
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return _row(row)

    async def download_update(
        self,
        number: str,
        now: datetime,
        *,
        expect_jl: Collection[str] | None = None,
        expect_status: Collection[str] | None = None,
        **fields: Any,
    ) -> DownloadRow | None:
        """条件更新: 行还在、且 (给了的话) 状态仍在 ``expect_*`` 里才写 (JL 写入中途被取消 / 重新加入时不覆盖). 返回更新后的行, 条件不满足返回 ``None``."""
        unknown = set(fields) - set(_FIELDS)
        if unknown:
            raise ValueError(f"unknown download fields: {sorted(unknown)}")
        async with self._write_session() as session:
            row = await session.get(DownloadRequest, number_key(number))
            if row is None:
                return None
            if expect_jl is not None and row.jl_state not in expect_jl:
                return None
            if expect_status is not None and row.status not in expect_status:
                return None
            for name, value in fields.items():
                setattr(row, name, value)
            row.updated_at = now
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return _row(row)

    async def download_jl_due(self, states: Collection[str], now: datetime, limit: int = 50) -> list[DownloadRow]:
        """到期要处理的 JavLibrary 写入项 (``jl_next_at`` 为空或已到点); 进行中的「站上没有」(``not_on_site``) 到了复查时间也算, 当待加处理."""
        async with self._session() as session:
            rows = (
                await session.exec(
                    select(DownloadRequest)
                    .where(
                        (
                            col(DownloadRequest.jl_state).in_(sorted(states))
                            # 已结束的请求不写想要 (正常路径不会留下这种行, 这里兜底)
                            & (
                                (col(DownloadRequest.jl_state) != JL_PENDING_ADD)
                                | (col(DownloadRequest.status) == STATUS_ACTIVE)
                            )
                            & ((col(DownloadRequest.jl_next_at).is_(None)) | (col(DownloadRequest.jl_next_at) <= now))
                        )
                        # 「站上没有」隔一段时间 (``jl_next_at``) 再查: JavLibrary 后来上架的片, 想要才写得上; 请求还在进行中才查
                        | (
                            (col(DownloadRequest.jl_state) == JL_NOT_ON_SITE)
                            & (col(DownloadRequest.status) == STATUS_ACTIVE)
                            & col(DownloadRequest.jl_next_at).is_not(None)
                            & (col(DownloadRequest.jl_next_at) <= now)
                        )
                    )
                    .order_by(col(DownloadRequest.updated_at), col(DownloadRequest.number))
                    .limit(limit)
                )
            ).all()
        return [_row(r) for r in rows]

    async def download_jl_reset_writing(self, now: datetime) -> int:
        """启动时遗留在 ``writing`` (上次写到一半进程没了) 的按写入意图和请求现在的状态恢复 (见 ``_release_writing``);
        没记意图的老行按加、写请求没发出处理."""
        async with self._write_session() as session:
            rows = (
                await session.exec(select(DownloadRequest).where(col(DownloadRequest.jl_state) == JL_WRITING))
            ).all()
            for row in rows:
                _release_writing(
                    row,
                    adding=row.jl_intent != INTENT_REMOVE,
                    ours=row.jl_intent in {INTENT_ADD_SENT, INTENT_ADD_RESUME},
                )
                row.updated_at = now
                session.add(row)
            await session.commit()
        return len(rows)

    async def download_release_pending_numbers(self) -> set[str]:
        """已取消 / 已完成、但 JavLibrary 上我们写的想要还没撤干净 (``writing`` / ``pending_remove``) 的番号.

        论坛任务从「想要清单」建追踪项时要跳过它们, 否则刚取消的片会被没撤掉的想要又拉回追踪 (见 ``forum.executor``)."""
        async with self._session() as session:
            rows = (
                await session.exec(
                    select(DownloadRequest.number).where(
                        col(DownloadRequest.status) != STATUS_ACTIVE,
                        col(DownloadRequest.jl_state).in_([JL_WRITING, JL_PENDING_REMOVE]),
                    )
                )
            ).all()
        return set(rows)

    async def download_keep_archives(self, number: str, archives: list[dict[str, object]], now: datetime) -> None:
        """记下旧弃置记录里的压缩包指向 (重新下载后只清除弃置标记时用); 没有请求行就建一个已完成的重下行."""
        key = number_key(number)
        async with self._write_session() as session:
            row = await session.get(DownloadRequest, key)
            if row is None:
                row = DownloadRequest(
                    number=key, kind="redownload", status=STATUS_DONE, source="meta", created_at=now, done_at=now
                )
            kept = [*(row.discard_archives or []), *archives]
            row.discard_archives = kept  # JSON 列整个换掉才会写库
            row.updated_at = now
            session.add(row)
            await session.commit()

    async def download_kept_archives(self, number: str) -> list[dict[str, object]]:
        async with self._session() as session:
            row = await session.get(DownloadRequest, number_key(number))
        return list(row.discard_archives or []) if row is not None else []

    async def download_counts(self) -> dict[str, int]:
        async with self._session() as session:
            rows = (
                await session.exec(select(DownloadRequest.status, func.count()).group_by(col(DownloadRequest.status)))
            ).all()
        return {status: int(count) for status, count in rows}

    async def download_titles(self, numbers: Iterable[str]) -> dict[str, str]:
        """这些番号 (规范化) 的片名: 片库里有取片库的, 没有取系列清单里的 (只读)."""
        keys = sorted({number_key(n) for n in numbers})
        out: dict[str, str] = {}
        for chunk in chunks(keys):
            async with self._session() as session:
                metas = (
                    await session.exec(
                        # 用排序规则比大小写, 不套 upper(): 套函数用不上索引
                        select(Metadata.number, Metadata.title).where(
                            col(Metadata.number).collate("NOCASE").in_(chunk), col(Metadata.title).is_not(None)
                        )
                    )
                ).all()
                works = (
                    await session.exec(
                        select(SeriesCatalogWork.number, SeriesCatalogWork.title).where(
                            col(SeriesCatalogWork.number).in_(chunk),  # 清单番号存的就是大写
                            col(SeriesCatalogWork.title).is_not(None),
                        )
                    )
                ).all()
            for number, title in works:
                if title:
                    out.setdefault(number_key(number), title)
            for number, title in metas:
                if title:
                    out[number_key(number)] = title
        return out

    # --- 片库现状 (只读) ---

    async def download_library_info(self, numbers: Iterable[str]) -> dict[str, LibraryInfo]:
        """这些番号 (规范化) 在片库里的现状; 片库没有的不返回. 同号有多个条目 (兄弟条目) 时合并: 任一有视频即有视频, 全部弃置才算弃置."""
        keys = sorted({number_key(n) for n in numbers})
        out: dict[str, LibraryInfo] = {}
        unfiled: dict[str, str] = {}  # 没有在库视频的: 115 比对键 -> 番号
        for chunk in chunks(keys):
            async with self._session() as session:
                metas = (
                    await session.exec(
                        select(Metadata.id, Metadata.number, Metadata.discarded_at).where(
                            col(Metadata.number).collate("NOCASE").in_(chunk)
                        )
                    )
                ).all()
                ids = [mid for mid, _n, _d in metas if mid is not None]
                files: dict[int, list[tuple[int | None, str | None, bool]]] = {}
                for id_chunk in chunks(ids):
                    rows = (await session.exec(select(MediaFile).where(col(MediaFile.metadata_id).in_(id_chunk)))).all()
                    for media in rows:
                        subtitle = (
                            media.chinese_subtitle
                            if media.chinese_subtitle is not None
                            else media.has_external_subtitle
                        )
                        if media.metadata_id is not None:
                            files.setdefault(media.metadata_id, []).append(
                                (media.video_height, media.definition, bool(subtitle))
                            )
            grouped: dict[str, list[tuple[int, bool]]] = {}
            for mid, number, discarded_at in metas:
                if mid is not None:
                    grouped.setdefault(number_key(number), []).append((mid, discarded_at is not None))
            for key, entries in grouped.items():
                all_files = [f for mid, _d in entries for f in files.get(mid, [])]
                heights = [h for h, _def, _s in all_files if h]
                definitions = [d for _h, d, _s in all_files if d]
                discarded = all(d for _m, d in entries)
                if not all_files:
                    unfiled[library_key(key)] = key
                out[key] = LibraryInfo(
                    number=key,
                    metadata_id=entries[0][0],
                    discarded=discarded,
                    has_video=bool(all_files),
                    best_height=max(heights) if heights else None,
                    best_definition=definitions[0] if definitions else None,
                    has_subtitle=any(s for _h, _d, s in all_files),
                )
        if unfiled:  # 一次查完 (写法不同的比对要读全库番号, 不按片重复读)
            async with self._session() as session:
                _, on_cloud = await owned_evidence(session, metadata_ids=[], cloud_keys=list(unfiled))
            for cloud_key in unfiled.keys() & on_cloud:
                info = out[unfiled[cloud_key]]
                out[info.number] = replace(info, archived=info.discarded, cloud_only=not info.discarded)
        return out


def with_fields(row: DownloadRow, **changes: object) -> DownloadRow:
    return replace(row, **changes)  # type: ignore[arg-type]


__all__ = ["DownloadRow", "DownloadsRepoMixin", "LibraryInfo", "with_fields"]
