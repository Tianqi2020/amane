from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from typing import NamedTuple

from sqlalchemy import and_, or_
from sqlmodel import col, delete, func, select, update

from ...enums import MetadataField
from ...parsing import ContentType
from ..models import (
    LOCKED_FIELD_NOTE,
    RULE_REASON_PREFIX,
    Actor,
    ActorAlias,
    IdentityReview,
    IdentityReviewKind,
    IdentityReviewStatus,
    IdentityVerdict,
    MediaFile,
    Metadata,
    NfoFieldReview,
    NfoReviewStatus,
)
from .base import RepositoryMixinBase, acquire_write_lock, chunks


def _is_rule_decided(review: NfoFieldReview) -> bool:
    """规则定值的行 (``legacy_nfo.apply_import`` 的 ``RULED`` 分支): 导入时没有加锁, 清行时也不解锁."""
    return (
        review.status is NfoReviewStatus.LLM
        and review.confidence is None
        and review.reason.startswith(RULE_REASON_PREFIX)
    )


@dataclass(frozen=True)
class NfoReviewRow:
    review: NfoFieldReview
    number: str
    title: str | None


class TagReviewCandidates(NamedTuple):
    id: int
    number: str
    nfo_value: list[str] | None
    online_value: list[str] | None


class ReadjudicateFile(NamedTuple):
    media_id: int
    library_id: int
    number: str
    content_type: ContentType


class NfoReviewsRepoMixin(RepositoryMixinBase):
    async def list_unadjudicated_files(self, *, library_id: int | None = None) -> list[ReadjudicateFile]:
        """待审记录里「没有经过大模型」的条目所关联的文件, 每个文件一行, 按文件 id 升序.

        「没有经过大模型」按记录本身判定, 大模型给出过结论 (哪怕把握低或判无法判断并写了理由) 的不算, 人工已处理的不算:
        - 字段审核: ``PENDING`` 且 ``confidence`` 为空且 ``reason`` 为空. 裁决器缺失或请求失败 / 答复无法解析时
          都是这样的记录 (``apply_import``); 大模型答 undecided 时 ``reason`` 通常有内容, 把握低时 ``confidence`` 有值;
        - 身份审核: ``PENDING`` 且 verdict 为 ``UNAVAILABLE`` (没有裁决器), 或为 ``UNDECIDED`` 且 ``confidence`` 与 ``reason`` 都空.
        """
        field_stmt = (
            select(MediaFile, Metadata)
            .join(Metadata, col(Metadata.id) == col(MediaFile.metadata_id))
            .where(
                col(MediaFile.metadata_id).in_(
                    select(col(NfoFieldReview.metadata_id)).where(
                        col(NfoFieldReview.status) == NfoReviewStatus.PENDING,
                        col(NfoFieldReview.confidence).is_(None),
                        col(NfoFieldReview.reason) == "",
                    )
                )
            )
        )
        identity_stmt = (
            select(MediaFile, Metadata)
            .join(Metadata, col(Metadata.id) == col(MediaFile.metadata_id))
            .where(
                col(MediaFile.id).in_(
                    select(col(IdentityReview.media_file_id)).where(
                        col(IdentityReview.status) == IdentityReviewStatus.PENDING,
                        or_(
                            col(IdentityReview.verdict) == IdentityVerdict.UNAVAILABLE,
                            and_(
                                col(IdentityReview.verdict) == IdentityVerdict.UNDECIDED,
                                col(IdentityReview.confidence).is_(None),
                                col(IdentityReview.reason) == "",
                            ),
                        ),
                    )
                )
            )
        )
        found: dict[int, ReadjudicateFile] = {}
        async with self._session() as session:
            for stmt in (field_stmt, identity_stmt):
                if library_id is not None:
                    stmt = stmt.where(col(MediaFile.library_id) == library_id)
                for media, meta in (await session.exec(stmt)).all():
                    if media.id is not None:
                        found[media.id] = ReadjudicateFile(media.id, media.library_id, meta.number, meta.content_type)
        return [found[key] for key in sorted(found)]

    async def actor_ids_by_name(self, names: Collection[str]) -> dict[str, int]:
        """名字 → 演员 id: 展示名精确命中优先, 否则别名精确命中且只指向一个演员; 歧义与无命中的名字不在结果里.

        供旧 NFO 冲突裁决判断「两边写法不同的演员是不是同一人」, 只读, 不创建实体.
        """
        wanted = sorted({n for n in names if n})
        out: dict[str, int] = {}
        if not wanted:
            return out
        by_name: dict[str, set[int]] = {}
        async with self._session() as session:
            for batch in chunks(wanted):
                found = (
                    await session.exec(select(col(Actor.id), col(Actor.name)).where(col(Actor.name).in_(batch)))
                ).all()
                for actor_id, name in found:
                    if actor_id is not None:
                        by_name.setdefault(name, set()).add(actor_id)
            out.update({n: next(iter(ids)) for n, ids in by_name.items() if len(ids) == 1})
            # 展示名重名 (歧义) 的名字不再按别名去猜.
            rest = [n for n in wanted if n not in by_name]
            for batch in chunks(rest):
                hits: dict[str, set[int]] = {}
                for alias, actor_id in (
                    await session.exec(
                        select(col(ActorAlias.name), col(ActorAlias.actor_id)).where(col(ActorAlias.name).in_(batch))
                    )
                ).all():
                    hits.setdefault(alias, set()).add(actor_id)
                out.update({alias: next(iter(ids)) for alias, ids in hits.items() if len(ids) == 1})
        return out

    async def plan_import_lock_release(
        self,
        metadata_id: int,
        fields: Collection[MetadataField],
        *,
        may_unlock: Callable[[Metadata, NfoFieldReview], bool],
    ) -> tuple[set[MetadataField], set[MetadataField]]:
        """本次由规则定值的字段 ``fields`` 里, 库里仍锁着的: 锁来自旧导入的可解开, 其余要保持; 返回 (可解开, 仍锁着). 只读.

        可解开的条件: 该字段没有 ``MANUAL`` 行, 有 ``PENDING`` / ``LLM`` 行, 这些行都不是规则定值的行 (规则行当初没加锁,
        锁是用户加的), 且 ``may_unlock`` (``legacy_nfo.import_untouched``) 对每一行为真. 没有行 / 拿不准一律保持锁定.
        解锁本身由 ``upsert_metadata(release_locks=...)`` 与写值同一个事务完成.
        """
        released: set[MetadataField] = set()
        kept: set[MetadataField] = set()
        async with self._session() as session:
            meta = await session.get(Metadata, metadata_id)
            if meta is None:
                return released, kept
            locked = set(meta.locked_fields or [])
            rows = (
                await session.exec(select(NfoFieldReview).where(col(NfoFieldReview.metadata_id) == metadata_id))
            ).all()
            for field in fields:
                if str(field) not in locked:
                    continue
                mine = [row for row in rows if row.field == field]
                if (
                    mine
                    and all(row.status is not NfoReviewStatus.MANUAL for row in mine)
                    and not any(_is_rule_decided(row) for row in mine)
                    and all(may_unlock(meta, row) for row in mine)
                ):
                    released.add(field)
                else:
                    kept.add(field)
        return released, kept

    async def replace_nfo_reviews(
        self, metadata_id: int, reviews: Sequence[NfoFieldReview], *, keep: Collection[MetadataField] = ()
    ) -> None:
        """替换该条目的判定记录: 重新导入后, 上次判过而这次不再冲突的字段不留旧行.

        ``keep`` 里的字段 (本次规则要定值、但锁保持着的字段) 的旧行原样保留, 同字段的新行不再插入.

        人工处理过的行 (``MANUAL``, 含已不再冲突的字段) 原样保留, 同字段的新行不再插入: 用户选定的取值不被重刮改写.
        用户事后手动解锁该字段时, 重刮会写入新值, 但不再出待审行.
        """
        async with self._write_session() as session:
            await acquire_write_lock(session)
            manual = set(
                (
                    await session.exec(
                        select(col(NfoFieldReview.field)).where(
                            col(NfoFieldReview.metadata_id) == metadata_id,
                            col(NfoFieldReview.status) == NfoReviewStatus.MANUAL,
                        )
                    )
                ).all()
            )
            kept = set(keep)
            stmt = delete(NfoFieldReview).where(
                col(NfoFieldReview.metadata_id) == metadata_id,
                col(NfoFieldReview.status) != NfoReviewStatus.MANUAL,
            )
            if kept:
                stmt = stmt.where(col(NfoFieldReview.field).not_in(kept))
                # 保留的待审行写明原因: 没有它「重新裁决」会把它当成没经过大模型的行反复选中.
                await session.exec(
                    update(NfoFieldReview)
                    .where(
                        col(NfoFieldReview.metadata_id) == metadata_id,
                        col(NfoFieldReview.field).in_(kept),
                        col(NfoFieldReview.status) == NfoReviewStatus.PENDING,
                        col(NfoFieldReview.reason) == "",
                    )
                    .values(reason=LOCKED_FIELD_NOTE)
                )
            await session.exec(stmt)
            for review in reviews:
                if review.field in manual or review.field in kept:
                    continue
                review.metadata_id = metadata_id
                session.add(review)
            await session.commit()

    async def clear_stale_field_reviews(
        self, metadata_ids: Collection[int], *, may_unlock: Callable[[Metadata, NfoFieldReview], bool]
    ) -> int:
        """旧 NFO 导入成功、写库之前清掉上一轮的字段审核, 返回清掉的条数; 同一事务提交 (``ScrapeHandler`` 在 ``reimport_reset`` 时调用).

        - 只删 ``PENDING`` / ``LLM`` (大模型的判定也可能是错的); ``MANUAL`` 行保留.
        - 解锁: 旧 NFO 导入会给冲突字段加锁, 不解锁新一轮判定就写不进去. 被清行的字段, 在该片同字段没有 ``MANUAL`` 行、
          且 ``may_unlock`` (``legacy_nfo.import_untouched``: 值与来源仍是导入写下的样子) 为真时从 ``locked_fields`` 去掉; 拿不准的保持锁定.
          规则定值的行 (``_is_rule_decided``) 当初没加锁, 只删行不解锁 (用户后来加的锁保留).
        - 身份审核不动: 暂扣保持到重刮经 ``record_identity`` 重新判定.
        不动条目字段值、``raw`` 旧 NFO 快照、评分 / 标签 / 译文缓存.
        """
        cleared = 0
        async with self._write_session() as session:
            await acquire_write_lock(session)
            for chunk in chunks(sorted(set(metadata_ids))):
                rows = (
                    await session.exec(
                        select(NfoFieldReview).where(
                            col(NfoFieldReview.metadata_id).in_(chunk),
                            col(NfoFieldReview.status).in_([NfoReviewStatus.PENDING, NfoReviewStatus.LLM]),
                        )
                    )
                ).all()
                if not rows:
                    continue
                manual = set(
                    (
                        await session.exec(
                            select(col(NfoFieldReview.metadata_id), col(NfoFieldReview.field)).where(
                                col(NfoFieldReview.metadata_id).in_(chunk),
                                col(NfoFieldReview.status) == NfoReviewStatus.MANUAL,
                            )
                        )
                    ).all()
                )
                metas = {
                    meta.id: meta
                    for meta in (
                        await session.exec(
                            select(Metadata).where(col(Metadata.id).in_({row.metadata_id for row in rows}))
                        )
                    ).all()
                }
                for row in rows:
                    meta = metas.get(row.metadata_id)
                    if (
                        meta is not None
                        and (row.metadata_id, row.field) not in manual
                        and str(row.field) in (meta.locked_fields or [])
                        and not _is_rule_decided(row)
                        and may_unlock(meta, row)
                    ):
                        meta.locked_fields = [f for f in meta.locked_fields if f != str(row.field)]
                        session.add(meta)
                    await session.delete(row)
                    cleared += 1
            await session.commit()
        return cleared

    async def list_nfo_reviews(
        self,
        *,
        status: NfoReviewStatus | None = None,
        metadata_id: int | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> tuple[list[NfoReviewRow], int]:
        """按条目、字段排序; 返回本页与总数."""
        async with self._session() as session:
            base = select(NfoFieldReview, Metadata.number, Metadata.title).join(
                Metadata, col(Metadata.id) == col(NfoFieldReview.metadata_id)
            )
            count_stmt = select(func.count()).select_from(NfoFieldReview)
            if status is not None:
                base = base.where(col(NfoFieldReview.status) == status)
                count_stmt = count_stmt.where(col(NfoFieldReview.status) == status)
            if metadata_id is not None:
                base = base.where(col(NfoFieldReview.metadata_id) == metadata_id)
                count_stmt = count_stmt.where(col(NfoFieldReview.metadata_id) == metadata_id)
            stmt = base.order_by(col(NfoFieldReview.metadata_id), col(NfoFieldReview.id)).offset(offset).limit(limit)
            rows = (await session.exec(stmt)).all()
            total = (await session.exec(count_stmt)).one()
            return [NfoReviewRow(review=r, number=number, title=title) for r, number, title in rows], total

    async def list_tag_review_candidates(self) -> list[TagReviewCandidates]:
        """全部标签字段判定记录 (任何状态) 存下的两边候选值, 连同条目番号; 值不是列表的不返回."""
        stmt = (
            select(NfoFieldReview, col(Metadata.number))
            .join(Metadata, col(Metadata.id) == col(NfoFieldReview.metadata_id))
            .where(col(NfoFieldReview.field) == MetadataField.TAGS)
            .order_by(col(NfoFieldReview.id))
        )
        async with self._session() as session:
            rows = (await session.exec(stmt)).all()
        return [
            TagReviewCandidates(
                id=review.id,
                number=number,
                nfo_value=review.nfo_value if isinstance(review.nfo_value, list) else None,
                online_value=review.online_value if isinstance(review.online_value, list) else None,
            )
            for review, number in rows
            if review.id is not None
        ]

    async def set_tag_review_candidates(self, updates: Sequence[TagReviewCandidates]) -> int:
        """改写标签字段判定记录的候选值 (只改记录, 不动影片), 返回实际改动的条数; 记录已不存在的跳过."""
        changed = 0
        async with self._write_session() as session:
            await acquire_write_lock(session)
            for update in updates:
                review = await session.get(NfoFieldReview, update.id)
                if review is None:
                    continue
                touched = False
                if update.nfo_value is not None and review.nfo_value != update.nfo_value:
                    review.nfo_value = update.nfo_value
                    touched = True
                if update.online_value is not None and review.online_value != update.online_value:
                    review.online_value = update.online_value
                    touched = True
                changed += touched
            await session.commit()
        return changed

    async def get_nfo_review(self, review_id: int) -> NfoFieldReview | None:
        async with self._session() as session:
            return await session.get(NfoFieldReview, review_id)

    async def list_pending_nfo_reviews(self, review_ids: Collection[int] | None = None) -> list[NfoFieldReview]:
        """待审的字段判定记录, 按条目、id 排序; ``review_ids`` 给出时只取其中仍待审的."""
        stmt = select(NfoFieldReview).where(col(NfoFieldReview.status) == NfoReviewStatus.PENDING)
        if review_ids is not None:
            stmt = stmt.where(col(NfoFieldReview.id).in_(list(review_ids)))
        stmt = stmt.order_by(col(NfoFieldReview.metadata_id), col(NfoFieldReview.id))
        async with self._session() as session:
            return list((await session.exec(stmt)).all())

    async def list_pending_identity_reviews(self, review_ids: Collection[int] | None = None) -> list[IdentityReview]:
        """待确认的身份审核, 按 id 排序; ``review_ids`` 给出时只取其中仍待确认的."""
        stmt = select(IdentityReview).where(
            col(IdentityReview.status) == IdentityReviewStatus.PENDING,
            col(IdentityReview.kind) == IdentityReviewKind.NFO,  # 片长不符不是大模型判的, 没有可重试的判定
        )
        if review_ids is not None:
            stmt = stmt.where(col(IdentityReview.id).in_(list(review_ids)))
        stmt = stmt.order_by(col(IdentityReview.id))
        async with self._session() as session:
            return list((await session.exec(stmt)).all())
