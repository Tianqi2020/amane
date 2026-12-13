"""演员合并的存档与还原 (Q185 ``ACTOR_DUP_MERGE``): 合并前把双方整行与会级联删除的关联行存进审核行的 ``affected``, 撤销时据此建回.

合并 (``merge_link_facets``) 会: 把被并方的人物字段填空并进主实体 (主实体的 ``provider_ids`` / ``raw`` / 资料字段 / 锁集随之改变), 删掉被并方的整行
以及它的 ``actor_identity_records`` / ``actor_field_reviews`` / ``actor_corrections`` / ``actor_performer_flags`` 行 (外键级联).
不存档的撤销只能按名字建一个空壳实体; 有存档时撤销把双方还原到合并前.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import delete as sqla_delete
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..models import Actor, ActorAlias, ActorCorrection, ActorFieldReview, ActorIdentityRecord
from ..performer_flag_models import ActorPerformerFlag
from ..repo_types import ActorFieldChange, ActorMergeArchive, ActorSourceArchive, _utcnow

__all__ = ["capture_actor_archive", "record_target_changes", "restore_actor_source", "restore_target_fields"]

_NOT_PERSON_FIELDS = frozenset({"id", "name", "match_key", "overview_hash", "created_at", "updated_at"})
"""不参与「合并改了哪些字段」比较的列 (标识列与由写入事件维护的列)."""

_RELATED: tuple[tuple[str, type[Any]], ...] = (
    ("identity_records", ActorIdentityRecord),
    ("field_reviews", ActorFieldReview),
    ("corrections", ActorCorrection),
    ("performer_flags", ActorPerformerFlag),
)


async def _alias_names(session: AsyncSession, actor_id: int) -> list[str]:
    rows = await session.exec(
        select(col(ActorAlias.name))
        .where(col(ActorAlias.actor_id) == actor_id)
        .order_by(col(ActorAlias.position), col(ActorAlias.id))
    )
    return [str(name) for name in rows.all()]


async def capture_actor_archive(session: AsyncSession, target_id: int, source_ids: set[int]) -> ActorMergeArchive:
    """合并前调用: 存下主实体的整行与每个被并方的整行、别名和会级联删除的关联行."""
    archive = ActorMergeArchive()
    target = await session.get(Actor, target_id)
    if target is not None:
        archive.target_row = {**target.model_dump(mode="json"), "aliases": await _alias_names(session, target_id)}
    for source_id in sorted(source_ids):
        source = await session.get(Actor, source_id)
        if source is None:
            continue
        entry = ActorSourceArchive(row=source.model_dump(mode="json"), aliases=await _alias_names(session, source_id))
        for attr, model in _RELATED:
            rows = (await session.exec(select(model).where(col(model.actor_id) == source_id))).all()
            getattr(entry, attr).extend(row.model_dump(mode="json") for row in rows)
        archive.sources.append(entry)
    return archive


async def record_target_changes(session: AsyncSession, archive: ActorMergeArchive, target_id: int) -> None:
    """合并后调用 (同一事务内): 记下合并改动了主实体的哪些字段."""
    target = await session.get(Actor, target_id)
    if target is None or not archive.target_row:
        return
    now = target.model_dump(mode="json")
    for name, after in now.items():
        if name in _NOT_PERSON_FIELDS:
            continue
        before = archive.target_row.get(name)
        if before != after:
            archive.target_changes[name] = ActorFieldChange(before=before, after=after)


async def restore_target_fields(session: AsyncSession, archive: ActorMergeArchive, target: Actor) -> list[str]:
    """撤销: 主实体被合并改动的字段还原成合并前的值. 现值已不是合并后的值 (之后又被改过) 的字段不动. 返回还原了的字段名."""
    if not archive.target_changes:
        return []
    now = target.model_dump(mode="json")
    before = Actor.model_validate({k: v for k, v in archive.target_row.items() if k != "aliases"})
    restored: list[str] = []
    for name, change in archive.target_changes.items():
        if name in _NOT_PERSON_FIELDS or now.get(name) != change.after:
            continue
        setattr(target, name, getattr(before, name))
        restored.append(name)
    if restored:
        target.updated_at = _utcnow()
        session.add(target)
        await session.flush()
    return restored


async def restore_actor_source(session: AsyncSession, entry: ActorSourceArchive) -> Actor | None:
    """撤销: 被并掉的演员按存档的整行建回 (原 id 空着就沿用), 连同别名以外的关联行. 同名实体已存在 (用户后来又建了) 时返回 ``None``, 什么都不动."""
    name = str(entry.row.get("name") or "")
    if not name:
        return None
    if (await session.exec(select(Actor).where(col(Actor.name) == name))).first() is not None:
        return None
    row = dict(entry.row)
    old_id = row.get("id")
    if not isinstance(old_id, int) or await session.get(Actor, old_id) is not None:
        row.pop("id", None)
    actor = Actor.model_validate(row)
    session.add(actor)
    await session.flush()
    assert actor.id is not None
    for attr, model in _RELATED:
        # 外键没级联删掉的残留行 (同一个 id 的旧行) 先清掉, 免得与存档的行撞唯一约束.
        await session.exec(sqla_delete(model).where(col(model.actor_id) == actor.id))
        for data in getattr(entry, attr):
            values = {k: v for k, v in data.items() if k != "id"}
            values["actor_id"] = actor.id
            session.add(model.model_validate(values))
    await session.flush()
    return actor
