"""名称中文版的读写 (fork 自有; 业务见 ``amane.localized_names``).

只读写 ``localized_names`` 一张表, 外加生成任务要的原名清单; 从不改原名所在的表.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import ColumnElement, delete
from sqlmodel import col, select

from ...enums import NameKind
from ...localized_names.rules import source_key
from ...undo import recording  # (fork)
from ..localized_name_models import ORIGIN_RANK, LocalizedName, LocalizedNameStatus, NameOrigin
from ..models import Actor, ActorAlias, FacetKind, Metadata, MetadataActor, Publisher, Series, Studio
from ..search_pattern import LIKE_ESCAPE  # (fork)
from .base import RepositoryMixinBase, acquire_write_lock, chunks

_FACET_MODELS: dict[NameKind, type[Series] | type[Studio] | type[Publisher]] = {
    NameKind.SERIES: Series,
    NameKind.STUDIO: Studio,
    NameKind.PUBLISHER: Publisher,
}
_METADATA_COLUMN = {
    NameKind.SERIES: Metadata.series,
    NameKind.STUDIO: Metadata.studio,
    NameKind.PUBLISHER: Metadata.publisher,
}


@dataclass(frozen=True, slots=True)
class ActorNameEvidence:
    """生成演员中文版要用的: 各站快照 (只取维基两站) 与本人的其他艺名."""

    actor_id: int
    raw: dict[str, dict[str, Any]]
    aliases: list[str]


def _same(row: LocalizedName, draft: LocalizedName) -> bool:
    return (row.value, row.origin, row.status, row.evidence) == (
        draft.value,
        draft.origin,
        draft.status,
        draft.evidence,
    )


class LocalizedNamesRepoMixin(RepositoryMixinBase):
    async def localized_names(
        self, kind: NameKind, target: str, texts: Collection[str] | None = None
    ) -> dict[str, LocalizedName]:
        """原名 -> 中文版行 (含失败的); ``texts`` 为空表示这一种类的全部."""
        async with self._session() as session:
            stmt = select(LocalizedName).where(col(LocalizedName.kind) == kind, col(LocalizedName.target) == target)
            if texts is None:
                rows = list((await session.exec(stmt)).all())
            else:
                keys = sorted({source_key(t) for t in texts if t and t.strip()})
                rows = []
                for part in chunks(keys):
                    rows.extend((await session.exec(stmt.where(col(LocalizedName.source_key).in_(part)))).all())
            return {row.source_text: row for row in rows}

    async def manual_localized_names(self, kind: NameKind) -> list[LocalizedName]:
        """这一种类各目标变体下的手动中文版 (换了简繁时生成任务据此转写)."""
        async with self._session() as session:
            stmt = select(LocalizedName).where(
                col(LocalizedName.kind) == kind, col(LocalizedName.origin) == NameOrigin.MANUAL
            )
            return list((await session.exec(stmt)).all())

    async def save_localized_names(self, drafts: Sequence[LocalizedName]) -> list[LocalizedName]:
        """按 ``(种类, 原名, 目标)`` 写入, 返回真有变化 (值 / 来历 / 状态 / 依据) 的行; 没变化的不动 ``updated_at``.

        来历等级 (``ORIGIN_RANK``) 低于现值的草稿整条丢掉: 草稿是按早先读到的现值算的, 这期间用户可能已手动填写.
        在写锁内与现值比.
        """
        changed: list[LocalizedName] = []
        if not drafts:
            return changed
        async with self._write_session() as session:
            await acquire_write_lock(session)
            now = datetime.now(UTC)
            for draft in drafts:
                draft.source_key = source_key(draft.source_text)
                row = (
                    await session.exec(
                        select(LocalizedName).where(
                            col(LocalizedName.kind) == draft.kind,
                            col(LocalizedName.source_key) == draft.source_key,
                            col(LocalizedName.target) == draft.target,
                        )
                    )
                ).first()
                if row is not None and ORIGIN_RANK[draft.origin] < ORIGIN_RANK[row.origin]:
                    continue
                if row is not None and _same(row, draft):
                    if row.attempts != draft.attempts:
                        row.attempts = draft.attempts
                        session.add(row)
                    continue
                if row is None:
                    row = LocalizedName(
                        kind=draft.kind,
                        source_key=draft.source_key,
                        source_text=draft.source_text.strip(),
                        target=draft.target,
                        origin=draft.origin,
                    )
                row.value = draft.value
                row.origin = draft.origin
                row.status = draft.status
                row.evidence = dict(draft.evidence)
                row.attempts = draft.attempts
                row.updated_at = now
                session.add(row)
                changed.append(row)
            await session.commit()
            for row in changed:
                await session.refresh(row)
        return changed

    async def delete_localized_name(
        self, kind: NameKind, text: str, target: str, *, record: bool = True, up_to: NameOrigin | None = None
    ) -> LocalizedName | None:
        """删掉一行 (撤销手动中文版、清过期行时用), 返回删掉的行; 没删返回 ``None``.

        ``up_to``: 只删来历等级 (``ORIGIN_RANK``) 不高于它的行, 在写锁内与现值比 (调用方读现值之后用户可能已手动填写);
        不给则不限 (用户自己撤销).
        """
        async with (
            self._write_session() as session,
            recording(
                session,
                kind="localized_name_delete",
                title=f"删除中文名: {text}",
                action="delete",
                entity="localized_names",
            ) as entry,
        ):
            await acquire_write_lock(session)
            key = source_key(text)
            row = (
                await session.exec(
                    select(LocalizedName).where(
                        col(LocalizedName.kind) == kind,
                        col(LocalizedName.source_key) == key,
                        col(LocalizedName.target) == target,
                    )
                )
            ).first()
            if row is None or (up_to is not None and ORIGIN_RANK[row.origin] > ORIGIN_RANK[up_to]):
                return None
            if record:
                await entry.capture(str(LocalizedName.__tablename__), [row.id])
            await session.exec(delete(LocalizedName).where(col(LocalizedName.id) == row.id))
            if record:
                await entry.commit()
            else:
                await session.commit()
            return row

    async def names_to_localize(self, kind: NameKind) -> list[str]:
        """这一种类现在用着的原名: 演员取有作品的展示名 (别名不管), 系列 / 片商 / 厂牌取有影片在用的, 片名取全部影片的标题."""
        async with self._session() as session:
            if kind is NameKind.ACTOR:
                stmt = (
                    select(Actor.name)
                    .join(MetadataActor, col(MetadataActor.actor_id) == col(Actor.id))
                    .distinct()
                    .order_by(Actor.name)
                )
            elif kind is NameKind.TITLE:
                stmt = (
                    select(Metadata.title).where(col(Metadata.title).is_not(None)).distinct().order_by(Metadata.title)
                )
            else:
                column = _METADATA_COLUMN[kind]
                stmt = select(column).where(col(column).is_not(None)).distinct().order_by(column)
            return [name for name in (await session.exec(stmt)).all() if name and name.strip()]

    async def actor_name_evidence(self, names: Collection[str]) -> dict[str, ActorNameEvidence]:
        """展示名 -> 维基两站的快照与本人的其他艺名."""
        out: dict[str, ActorNameEvidence] = {}
        async with self._session() as session:
            for part in chunks(sorted(set(names))):
                actors = (await session.exec(select(Actor).where(col(Actor.name).in_(part)))).all()
                ids = [a.id for a in actors if a.id is not None]
                aliases: dict[int, list[str]] = {}
                for alias in (await session.exec(select(ActorAlias).where(col(ActorAlias.actor_id).in_(ids)))).all():
                    aliases.setdefault(alias.actor_id, []).append(alias.name)
                for actor in actors:
                    raw = {site: dict(snap) for site, snap in (actor.raw or {}).items() if site in _WIKI_SITES}
                    out[actor.name] = ActorNameEvidence(
                        actor_id=actor.id or 0, raw=raw, aliases=aliases.get(actor.id or 0, [])
                    )
        return out

    async def localized_source_texts(self, kind: NameKind, target: str, query: str, *, limit: int = 200) -> list[str]:
        """中文版里含 ``query`` 的原名 (片库搜索用中文也能找到); 只看成功的行."""
        text = query.strip()
        if not text:
            return []
        async with self._session() as session:
            stmt = (
                select(LocalizedName.source_text)
                .where(
                    col(LocalizedName.kind) == kind,
                    col(LocalizedName.target) == target,
                    col(LocalizedName.status) == LocalizedNameStatus.OK,
                    col(LocalizedName.value).contains(text, autoescape=True),
                )
                .limit(limit)
            )
            return list((await session.exec(stmt)).all())


_WIKI_SITES = frozenset({"wikipedia", "wikidata"})

FACET_NAME_KINDS: dict[FacetKind, NameKind] = {
    FacetKind.ACTOR: NameKind.ACTOR,
    FacetKind.SERIES: NameKind.SERIES,
    FacetKind.STUDIO: NameKind.STUDIO,
    FacetKind.PUBLISHER: NameKind.PUBLISHER,
}


def localized_match(kind: NameKind, column: str | None, pattern: str) -> ColumnElement[bool]:
    """原名列 ``column`` (模型的列属性, 如 ``Actor.name``) 的中文版 (成功的行, 不分简繁) 匹配 ``pattern`` (``contains_pattern`` 的产物):
    片库、演员与分类的搜索框用中文也能找到."""
    return col(column).in_(
        select(LocalizedName.source_text).where(
            col(LocalizedName.kind) == kind,
            col(LocalizedName.status) == LocalizedNameStatus.OK,
            col(LocalizedName.value).ilike(pattern, escape=LIKE_ESCAPE),
        )
    )
