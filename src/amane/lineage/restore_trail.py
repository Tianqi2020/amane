"""(fork, Q336) 修改记录放回 (``undo/restore.py``) 改演员表的记录. 放回用原生 SQL 改行, 写库守卫看不到, 这里自己取前后像.

每提交一部分记一次 (``open_part`` 在拿到写锁、动手之前, ``close_part`` 在提交之后): 大批量放回中途让出写锁时, 别的写入各记各的,
不会算进放回; 中途出错时没提交的那部分回滚, 也就不记."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

import structlog
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from .. import failures
from ..db.models import Metadata, MetadataActor
from . import guard, runtime

logger = structlog.get_logger()

ORIGIN = "undo_restore"
_CHUNK = 500


class CastTrail:
    def __init__(self, session: AsyncSession, entries: Sequence[Mapping[str, Any]], *, record_id: int, title: str):
        self.session = session
        self.record_id = record_id
        self.title = title
        self.films: set[int] = set()
        """放回可能改到名单或演员连接的影片 (记录里的编号)."""
        self.actors: set[int] = set()
        """放回里改名的演员: 改名之后入库的片也会跟着改回, 按连接找."""
        self.deleted: set[int] = set()
        """记录里删掉的影片: 整部放回不算演员表改动."""
        for entry in entries:
            table, before, after = entry["t"], entry["before"], entry["after"]
            row = after or before
            if table == "metadata":
                if after is None:
                    self.deleted.add(row["id"])
                elif before is not None:
                    self.films.add(row["id"])
            elif table == "metadata_actors":
                self.films.add(row["metadata_id"])
            elif table == "actors" and before and after and before.get("name", after.get("name")) != after.get("name"):
                self.actors.add(row["id"])
        self._scope: guard.Scope | None = None
        self._names: dict[int, tuple[str, str, list[str]]] = {}

    async def _read(self, ids: Sequence[int]) -> dict[int, tuple[str, str, list[str]]]:
        out: dict[int, tuple[str, str, list[str]]] = {}
        for start in range(0, len(ids), _CHUNK):
            rows = await self.session.exec(
                select(Metadata.id, Metadata.number, Metadata.variant, Metadata.actors).where(
                    col(Metadata.id).in_(ids[start : start + _CHUNK])
                )
            )
            for metadata_id, number, variant, actors in rows.all():
                if metadata_id is not None:
                    out[metadata_id] = (number, variant or "", list(actors or []))
        return out

    async def open_part(self, mapped: Mapping[tuple[str, Any], Any], inserted: Sequence[tuple[str, Any, Any]]) -> None:
        """``mapped`` 是记录里的编号 → 现在的编号, ``inserted`` 是已经写回的行."""
        self._scope = None
        try:
            films = {mapped.get(("metadata", i), i) for i in self.films - self.deleted}
            actors = sorted({mapped.get(("actors", i), i) for i in self.actors if isinstance(i, int)})
            for start in range(0, len(actors), _CHUNK):
                stmt = select(MetadataActor.metadata_id).where(
                    col(MetadataActor.actor_id).in_(actors[start : start + _CHUNK])
                )
                films.update((await self.session.exec(stmt)).all())
            films -= {row["id"] for table, row, _ in inserted if table == "metadata"}
            ids = sorted(i for i in films if isinstance(i, int))
            if not ids or runtime.get_store() is None:
                return
            sc = guard.Scope(ORIGIN)
            self._names = await self._read(ids)
            with guard.use_scope(sc):
                await guard.note_cast_links(self.session, ids, before=True)
            self._scope = sc
        except Exception as exc:  # 记录取不到不挡放回
            self._lost(exc)

    async def close_part(self) -> None:
        """这一部分已经提交: 算前后差写进第二层, 读完把只读事务结束掉."""
        sc, self._scope = self._scope, None
        if sc is None:
            return
        try:
            now = await self._read(sorted(self._names))
            with guard.use_scope(sc):
                await guard.note_cast_links(self.session, now, before=False)
                runtime.annotate_cast(refs={"undo_record_id": self.record_id, "detail": f"修改记录放回: {self.title}"})
            for metadata_id, (number, variant, actors) in now.items():
                was = self._names[metadata_id][2]
                if actors != was:
                    sc.changes[(number, variant)] = {"actors": actors}
                    sc.before[(number, variant)] = {"actors": was}
            await self.session.commit()
            await runtime.flush_scope(sc)
        except Exception as exc:
            self._lost(exc)

    def _lost(self, exc: Exception) -> None:
        logger.error("lineage restore trail failed", record_id=self.record_id, exc_info=True)
        failures.lost("lineage_record", "放回修改记录的演员表改动没写进第二层", exc)
