"""(fork) 「暂停处理」标记的数据访问: 全程序唯一的判断入口 (规则与调用方式见 ``docs/dev/processing-hold.md``).

读取一律把数据库错误包成 ``ProcessingHoldUnavailable``: 读不出来时调用方停下, 不放行.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import col, select

from ...parsing import parse_file_info
from ..holds import (
    HoldListState,
    HoldReason,
    ProcessingHeld,
    ProcessingHoldSnapshot,
    ProcessingHoldUnavailable,
    hold_key,
)
from ..models import MediaFile, Metadata
from ..processing_hold_models import ProcessingHold, ProcessingHoldState
from .base import RepositoryMixinBase, chunks

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator


def _as_int(value: object) -> int | None:
    return value if isinstance(value, int) else None


@dataclass(frozen=True, slots=True)
class HoldEntry:
    number: str
    reason: HoldReason = HoldReason.AGE_UNVERIFIED
    note: str | None = None


@dataclass(frozen=True, slots=True)
class HoldStatus:
    state: HoldListState
    import_error: str | None


@asynccontextmanager
async def _guarded_read() -> AsyncGenerator[None]:
    try:
        yield
    except (SQLAlchemyError, OSError) as exc:
        raise ProcessingHoldUnavailable(f"读取暂停处理标记失败: {type(exc).__name__}") from exc


class ProcessingHoldsRepoMixin(RepositoryMixinBase):
    async def processing_hold_status(self) -> HoldStatus:
        async with _guarded_read(), self._session() as session:
            row = await session.get(ProcessingHoldState, 1)
        if row is None:
            return HoldStatus(HoldListState.NOT_INITIALIZED, None)
        state = HoldListState.READY if row.initialized_at is not None else HoldListState.NOT_INITIALIZED
        return HoldStatus(state, row.import_error)

    async def _active_hold_keys(self) -> frozenset[str]:
        async with _guarded_read(), self._session() as session:
            rows = await session.exec(select(ProcessingHold.key).where(col(ProcessingHold.released_at).is_(None)))
            return frozenset(rows.all())

    async def processing_hold_snapshot(self) -> ProcessingHoldSnapshot:
        """一次取全部 (给 115、论坛下载这类要把文件送出去或拿进来的调用方): 状态不是 ``READY`` 就先不执行.

        清单文件坏了时状态按 ``NOT_INITIALIZED`` 报. 读库失败抛 ``ProcessingHoldUnavailable``.
        """
        status = await self.processing_hold_status()
        state = HoldListState.NOT_INITIALIZED if status.import_error is not None else status.state
        return ProcessingHoldSnapshot(state, await self._active_hold_keys())

    async def processing_hold_keys(self) -> frozenset[str]:
        """本地流程 (刮削、整理等) 用的归一键: 没初始化按没有标记算; 清单文件坏了或读库失败抛异常, 不放行."""
        status = await self.processing_hold_status()
        if status.import_error is not None:
            raise ProcessingHoldUnavailable(f"暂停处理清单文件没有导入: {status.import_error}")
        return await self._active_hold_keys()

    async def held_numbers(self, numbers: Iterable[str | None]) -> set[str]:
        """``numbers`` 里暂停中的那些 (原样返回传入的写法); 本地流程用, 见 ``processing_hold_keys``."""
        keys = await self.processing_hold_keys()
        if not keys:
            return set()
        return {n for n in numbers if n and hold_key(n) in keys}

    async def is_held(self, number: str | None) -> bool:
        return bool(await self.held_numbers([number]))

    async def ensure_not_held(self, numbers: Iterable[str | None]) -> None:
        """任一番号暂停中就抛 ``ProcessingHeld`` (写盘、打包这类不可逆步骤前用)."""
        if await self.held_numbers(numbers):
            raise ProcessingHeld

    async def held_metadata_ids(self, metadata_ids: Iterable[int | None]) -> set[int]:
        """这些影片条目里番号暂停中的 id."""
        ids = [i for i in dict.fromkeys(metadata_ids) if i is not None]
        keys = await self.processing_hold_keys()
        if not keys or not ids:
            return set()
        held: set[int] = set()
        async with _guarded_read(), self._session() as session:
            for chunk in chunks(ids):
                rows = await session.exec(select(Metadata.id, Metadata.number).where(col(Metadata.id).in_(chunk)))
                held.update(i for i, number in rows.all() if i is not None and hold_key(number) in keys)
        return held

    async def held_films(self) -> list[Metadata]:
        """番号暂停中的全部影片条目."""
        keys = await self.processing_hold_keys()
        if not keys:
            return []
        async with _guarded_read(), self._session() as session:
            rows = await session.exec(select(Metadata.id, Metadata.number))
            ids = [i for i, number in rows.all() if i is not None and hold_key(number) in keys]
            films: list[Metadata] = []
            for chunk in chunks(ids):
                films.extend((await session.exec(select(Metadata).where(col(Metadata.id).in_(chunk)))).all())
        return films

    async def held_titles(self) -> set[str]:
        """暂停中影片的标题 (给按文字处理、认不出番号的流程, 如名称中文版)."""
        return {film.title.strip() for film in await self.held_films() if film.title}

    async def held_media_ids(self, media_ids: Iterable[int | None]) -> set[int]:
        """这些视频文件里暂停中的 id: 文件自己的番号、路径解析出的番号、绑定影片的番号任一命中即算."""
        ids = [i for i in dict.fromkeys(media_ids) if i is not None]
        keys = await self.processing_hold_keys()
        if not keys or not ids:
            return set()
        held: set[int] = set()
        async with _guarded_read(), self._session() as session:
            for chunk in chunks(ids):
                stmt = (
                    select(MediaFile.id, MediaFile.number, MediaFile.path, Metadata.number)
                    .join(Metadata, col(Metadata.id) == col(MediaFile.metadata_id), isouter=True)
                    .where(col(MediaFile.id).in_(chunk))
                )
                for media_id, number, path, film in (await session.exec(stmt)).all():
                    candidates = (number, film, parse_file_info(path).number)
                    if media_id is not None and any(n and hold_key(n) in keys for n in candidates):
                        held.add(media_id)
        return held

    async def held_paths(self, paths: Collection[str]) -> set[str]:
        """这些磁盘路径里属于暂停影片的那些: 文件名 / 所在目录名解析出的番号, 或同目录里登记的视频是暂停的片."""
        keys = await self.processing_hold_keys()
        if not keys or not paths:
            return set()
        async with _guarded_read(), self._session() as session:
            stmt = select(MediaFile.number, MediaFile.path, Metadata.number).join(
                Metadata, col(Metadata.id) == col(MediaFile.metadata_id), isouter=True
            )
            held_dirs = {
                str(Path(path).parent).casefold()
                for number, path, film in (await session.exec(stmt)).all()
                if any(n and hold_key(n) in keys for n in (number, film, parse_file_info(path).number))
            }
        out: set[str] = set()
        for raw in paths:
            path = Path(raw)
            names = (parse_file_info(raw).number, parse_file_info(str(path.parent)).number, path.parent.name)
            if str(path.parent).casefold() in held_dirs or any(n and hold_key(n) in keys for n in names):
                out.add(raw)
        return out

    async def drop_held_scrapes(self, payloads: Sequence[dict[str, object]]) -> list[dict[str, object]]:
        """(排任务时过滤) 去掉番号或视频暂停中的刮削载荷."""
        held_media = await self.held_media_ids([_as_int(p.get("media_file_id")) for p in payloads])
        held = await self.held_numbers([str(p.get("number") or "") for p in payloads])
        return [
            p for p in payloads if p.get("number") not in held and _as_int(p.get("media_file_id")) not in held_media
        ]

    # --- 只用于显示 (清单文件坏了也照常标出已有的标记, 不抛导入错误) ---

    async def marked_numbers(self, numbers: Iterable[str]) -> set[str]:
        keys = await self._active_hold_keys()
        return {n for n in numbers if hold_key(n) in keys} if keys else set()

    async def marked_metadata_ids(self) -> list[int]:
        keys = await self._active_hold_keys()
        if not keys:
            return []
        async with _guarded_read(), self._session() as session:
            rows = await session.exec(select(Metadata.id, Metadata.number))
            return [i for i, number in rows.all() if i is not None and hold_key(number) in keys]

    # --- 增删改 ---

    async def list_processing_holds(self, *, include_released: bool = False) -> Sequence[ProcessingHold]:
        stmt = select(ProcessingHold).order_by(col(ProcessingHold.id))
        if not include_released:
            stmt = stmt.where(col(ProcessingHold.released_at).is_(None))
        async with _guarded_read(), self._session() as session:
            return (await session.exec(stmt)).all()

    async def add_processing_holds(self, entries: Sequence[HoldEntry], *, initialize: bool = False) -> int:
        """批量加; 同一番号已有没解除的跳过. ``initialize`` 时同一事务里把清单记为就绪并清掉导入错误. 返回新增条数."""
        added = 0
        async with self._write_session() as session:
            connection = await session.connection()
            await connection.exec_driver_sql("BEGIN IMMEDIATE")
            rows = await session.exec(select(ProcessingHold.key).where(col(ProcessingHold.released_at).is_(None)))
            seen = set(rows.all())
            for entry in entries:
                key = hold_key(entry.number)
                if not key or key in seen:
                    continue
                seen.add(key)
                session.add(
                    ProcessingHold(
                        number=entry.number.strip(), key=key, reason=str(entry.reason), note=entry.note or None
                    )
                )
                added += 1
            if initialize:
                state = await session.get(ProcessingHoldState, 1) or ProcessingHoldState()
                state.initialized_at = state.initialized_at or datetime.now(UTC)
                state.import_error = None
                session.add(state)
            await session.commit()
        return added

    async def initialize_processing_holds(self) -> None:
        await self.add_processing_holds((), initialize=True)

    async def set_processing_hold_import_error(self, error: str) -> None:
        async with self._write_session() as session:
            state = await session.get(ProcessingHoldState, 1) or ProcessingHoldState()
            state.import_error = error
            session.add(state)
            await session.commit()

    async def release_processing_hold(self, hold_id: int, basis: str) -> ProcessingHold | None:
        """解除 (不删行). ``basis`` 是核实依据, 不能为空. 不存在或已解除返回 None."""
        if not basis.strip():
            raise ValueError("解除暂停处理必须填写核实依据")
        async with self._write_session() as session:
            row = await session.get(ProcessingHold, hold_id)
            if row is None or row.released_at is not None:
                return None
            row.released_at = datetime.now(UTC)
            row.release_basis = basis.strip()
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return row
