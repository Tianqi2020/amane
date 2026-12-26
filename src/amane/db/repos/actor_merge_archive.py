"""演员合并的存档与还原 (Q185 ``ACTOR_DUP_MERGE``): 合并前把双方整行与会级联删除的关联行存进审核行的 ``affected``, 撤销时据此建回.

合并 (``merge_link_facets``) 会: 把被并方的人物字段填空并进主实体 (主实体的 ``provider_ids`` / ``raw`` / 资料字段 / 锁集随之改变), 删掉被并方的整行
以及它的 ``actor_identity_records`` / ``actor_field_reviews`` / ``actor_corrections`` / ``actor_performer_flags`` 行 (外键级联).
不存档的撤销只能按名字建一个空壳实体; 有存档时撤销把双方还原到合并前.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import delete as sqla_delete
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..models import (
    Actor,
    ActorAlias,
    ActorCorrection,
    ActorFieldReview,
    ActorIdentityRecord,
    ActorOverviewTranslation,
    ActorPushMark,
    ActorSiteId,
    ActorSiteRetry,
    ActorUserTag,
    UserTag,
)
from ..performer_flag_models import ActorPerformerFlag
from ..repo_types import ActorFieldChange, ActorMergeArchive, ActorSourceArchive, _utcnow

__all__ = [
    "SOURCE_DATA_GROUP",
    "TargetRestore",
    "capture_actor_archive",
    "record_target_changes",
    "restore_actor_source",
    "restore_target_fields",
    "take_back_tags",
]

_NOT_PERSON_FIELDS = frozenset({"id", "name", "match_key", "overview_hash", "created_at", "updated_at"})
"""不参与「合并改了哪些字段」比较的列 (标识列与由写入事件维护的列)."""

_RELATED: tuple[tuple[str, type[Any]], ...] = (
    ("identity_records", ActorIdentityRecord),
    ("field_reviews", ActorFieldReview),
    ("corrections", ActorCorrection),
    ("performer_flags", ActorPerformerFlag),
    ("overview_translations", ActorOverviewTranslation),  # (fork)
    ("user_tags", ActorUserTag),  # (fork)
    ("site_ids", ActorSiteId),  # (fork)
    ("push_marks", ActorPushMark),  # (fork)
    ("site_retries", ActorSiteRetry),  # (fork)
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
    have = await _tag_ids(session, target_id)  # (fork)
    brought = {int(row["user_tag_id"]) for entry in archive.sources for row in entry.user_tags}
    archive.target_added_tags = sorted(brought - have)
    return archive


async def _tag_ids(session: AsyncSession, actor_id: int) -> set[int]:
    query = select(col(ActorUserTag.user_tag_id)).where(col(ActorUserTag.actor_id) == actor_id)
    return set((await session.exec(query)).all())


async def take_back_tags(session: AsyncSession, archive: ActorMergeArchive, target_id: int) -> None:
    """(fork) 撤销: 合并带给主实体的用户标签收回."""
    if archive.target_added_tags:
        await session.exec(
            sqla_delete(ActorUserTag).where(
                col(ActorUserTag.actor_id) == target_id,
                col(ActorUserTag.user_tag_id).in_(archive.target_added_tags),
            )
        )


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


@dataclass(frozen=True)
class TargetRestore:
    """撤销时主实体字段的还原结果."""

    restored: list[str] = field(default_factory=list)
    skipped_fields: list[str] = field(default_factory=list)
    """合并改过、但之后又被改过因此没还原的单个字段."""
    skipped_groups: list[str] = field(default_factory=list)
    """整组没还原的组 (见 ``SOURCE_DATA_GROUP``)."""


SOURCE_DATA_GROUP = "source_data"
"""资料来源组的名字 (撤销结果里用它指整组)."""

_SOURCE_DATA_FIELDS: tuple[str, ...] = ("provider_ids", "raw", "source_urls", "image_urls")
"""互相牵连的四个字段: 来源 id、各站原始快照、来源链接、图片链接是一起写的, 其中任一项合并后被改过, 整组都不还原, 免得半新半旧."""

_FIELD_SOURCES = "field_sources"
"""各字段的来源记录; 不整体还原, 只跟着被还原的字段逐项还原, 免得字段与来源记录对不上."""


async def restore_target_fields(session: AsyncSession, archive: ActorMergeArchive, target: Actor) -> TargetRestore:
    """撤销: 主实体被合并改动的字段还原成合并前的值, 现值已不是合并后的值 (之后又被改过) 的字段不动.

    还原字段 X 时 ``field_sources[X]`` 同时还原成合并前的值 (合并前没有就去掉), 字段与来源记录始终成对. 资料来源组
    (``provider_ids`` / ``raw`` / ``source_urls`` / ``image_urls``) 是一个整体: 组里任一项合并后被改过, 整组都不还原.
    被跳过的字段与组都在返回值里.
    """
    if not archive.target_changes:
        return TargetRestore()
    now = target.model_dump(mode="json")
    before_row = {k: v for k, v in archive.target_row.items() if k != "aliases"}
    before = Actor.model_validate(before_row)
    changes = archive.target_changes
    result = TargetRestore()

    def untouched(name: str) -> bool:
        """现值仍是合并后的值 (合并没改它的字段, 合并后的值就是合并前的值)."""
        expected = changes[name].after if name in changes else before_row.get(name)
        return now.get(name) == expected

    group_changed = [name for name in _SOURCE_DATA_FIELDS if name in changes]
    group_blocked = bool(group_changed) and not all(untouched(name) for name in _SOURCE_DATA_FIELDS)
    if group_blocked:
        result.skipped_groups.append(SOURCE_DATA_GROUP)
    sources = dict(target.field_sources or {})
    before_sources = dict(before.field_sources or {})
    for name in changes:
        if name in _NOT_PERSON_FIELDS or name == _FIELD_SOURCES:
            continue
        if name in _SOURCE_DATA_FIELDS:
            if group_blocked:
                continue
        elif not untouched(name):
            result.skipped_fields.append(name)
            continue
        setattr(target, name, getattr(before, name))
        if name in before_sources:
            sources[name] = before_sources[name]
        else:
            sources.pop(name, None)
        result.restored.append(name)
    if result.restored:
        target.field_sources = sources
        target.updated_at = _utcnow()
        session.add(target)
        await session.flush()
    return result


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
        # 只在外键关闭 (测试) 时才会有残留行: 外键打开时被并掉的演员的关联行已级联删除. 有残留就先清掉, 免得与存档的行撞唯一约束.
        await session.exec(sqla_delete(model).where(col(model.actor_id) == actor.id))
        for data in getattr(entry, attr):
            if model is ActorUserTag and await session.get(UserTag, data["user_tag_id"]) is None:
                continue  # (fork) 标签后来删了
            values = {k: v for k, v in data.items() if k != "id"}
            values["actor_id"] = actor.id
            session.add(model.model_validate(values))
    await session.flush()
    return actor
