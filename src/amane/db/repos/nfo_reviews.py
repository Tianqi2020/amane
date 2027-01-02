from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import NamedTuple

from sqlalchemy import and_, or_
from sqlmodel import col, func, select, update
from sqlmodel.ext.asyncio.session import AsyncSession

from ...enum_text import enum_text  # (fork)
from ...enums import BLOCKED_FAILURE_REASON, FAILURE_REASON_PREFIX, QUOTA_FAILURE_REASONS, MetadataField
from ...parsing import ContentType
from ...undo.capture import staged
from ..models import (
    LOCKED_FIELD_NOTE,
    RULE_REASON_PREFIX,
    RULE_REVIEW_EDITION,
    RULE_REVIEW_LEGACY_ONLY,
    RULE_REVIEW_MALE,
    RULE_REVIEW_RELEASE,
    RULE_REVIEW_SERIES_FIRST,
    RULE_REVIEW_SERIES_LETTER,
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
    SortOrder,
)
from ..review_sort import NfoReviewSortField, order_clauses
from .base import RepositoryMixinBase, acquire_write_lock, chunks
from .review_record import keep_conclusion


@dataclass(frozen=True)
class NfoReviewRow:
    review: NfoFieldReview
    number: str
    title: str | None


NO_LONGER_CONFLICT = "重算后不再有冲突"
REPLACED_BY_NEW = "被新一条替代"
CLEARED_ON_REIMPORT = "重新导入旧 NFO, 上一轮审核结案"
_CONTENT = ("status", "choice", "nfo_value", "online_value")


_CURRENT_MACHINE = (NfoReviewStatus.PENDING, NfoReviewStatus.LLM)


def _supersede(row: NfoFieldReview, why: str) -> None:
    """(fork) 不删行: 转历史, 理由里写明原因、时间、原状态与原理由."""
    now = datetime.now(UTC)
    was = f"原状态 {enum_text(row.status)}" + (f", 原理由: {row.reason}" if row.reason else "")
    row.reason = f"{why} ({now:%Y-%m-%d %H:%M} UTC); {was}"
    row.status = NfoReviewStatus.SUPERSEDED
    row.updated_at = now


async def _replace_rows(session: AsyncSession, old: Sequence[NfoFieldReview], new: Sequence[NfoFieldReview]) -> None:
    """(fork) ``old`` (本次重算的当前行) 换成 ``new``: 内容没变的原行更新, 其余旧行转历史."""
    pending = {row.field: row for row in new}
    for row in old:
        draft = pending.get(row.field)
        if draft is not None and all(getattr(row, c) == getattr(draft, c) for c in _CONTENT):
            del pending[row.field]
            if (row.reason, row.evidence, row.confidence) != (draft.reason, draft.evidence, draft.confidence):
                row.reason, row.evidence, row.confidence = draft.reason, draft.evidence, draft.confidence
                row.updated_at = datetime.now(UTC)
        else:
            _supersede(row, NO_LONGER_CONFLICT if draft is None else REPLACED_BY_NEW)
        session.add(row)
    await session.flush()  # 旧行先转历史, 部分唯一索引才放得下新行
    session.add_all(pending.values())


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
        - 字段审核: ``PENDING`` 且 ``confidence`` 为空且 ``reason`` 为空或以「裁决请求失败：」开头. 裁决器缺失 (理由空) 或请求失败 / 答复无法解析
          (理由写失败类别) 时都是这样的记录 (``apply_import``); 大模型答 undecided 时 ``reason`` 通常有内容, 把握低时 ``confidence`` 有值;
        - 身份审核: ``PENDING`` 且 verdict 为 ``UNAVAILABLE`` (没有裁决器, 或请求失败: 理由以「裁决请求失败：」开头), 或为 ``UNDECIDED`` 且 ``confidence`` 与 ``reason`` 都空.
        """
        field_stmt = (
            select(MediaFile, Metadata)
            .join(Metadata, col(Metadata.id) == col(MediaFile.metadata_id))
            .where(
                col(MediaFile.metadata_id).in_(
                    select(col(NfoFieldReview.metadata_id)).where(
                        col(NfoFieldReview.status) == NfoReviewStatus.PENDING,
                        col(NfoFieldReview.confidence).is_(None),
                        or_(
                            col(NfoFieldReview.reason) == "",
                            col(NfoFieldReview.reason).startswith(FAILURE_REASON_PREFIX),
                        ),
                        col(NfoFieldReview.reason) != BLOCKED_FAILURE_REASON,  # (fork)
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
                        col(IdentityReview.reason) != BLOCKED_FAILURE_REASON,  # (fork)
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

    async def list_quota_failed_reviews(self) -> tuple[list[int], list[int]]:
        """因额度 (冷却中 / 用尽) 没裁决成的待审条目: (字段审核 id, 身份审核 id), 各按 id 升序.

        只挑失败原因属于额度的: 字段审核 ``PENDING`` 且没有把握度、理由以 ``QUOTA_FAILURE_REASONS`` 之一开头 (允许带后缀);
        身份审核 ``PENDING`` 的 NFO 类、判定为 ``UNAVAILABLE`` 且理由同上. 其它原因 (找不到 claude、内容审核拦截、
        答复无法解析) 与大模型自己的结论都不算, 它们重问不会有变化.
        """
        async with self._session() as session:
            fields = (
                await session.exec(
                    select(col(NfoFieldReview.id))
                    .where(
                        col(NfoFieldReview.status) == NfoReviewStatus.PENDING,
                        col(NfoFieldReview.confidence).is_(None),
                        or_(*(col(NfoFieldReview.reason).startswith(r) for r in QUOTA_FAILURE_REASONS)),
                    )
                    .order_by(col(NfoFieldReview.id))
                )
            ).all()
            identities = (
                await session.exec(
                    select(col(IdentityReview.id))
                    .where(
                        col(IdentityReview.status) == IdentityReviewStatus.PENDING,
                        col(IdentityReview.kind) == IdentityReviewKind.NFO,
                        col(IdentityReview.verdict) == IdentityVerdict.UNAVAILABLE,
                        or_(*(col(IdentityReview.reason).startswith(r) for r in QUOTA_FAILURE_REASONS)),
                    )
                    .order_by(col(IdentityReview.id))
                )
            ).all()
        return [i for i in fields if i is not None], [i for i in identities if i is not None]

    async def actor_ids_by_match_key(self, keys: Collection[str]) -> dict[str, frozenset[int]]:
        """比对键 (``utils.name_key.match_key``: 繁简、全半角、标点不计) -> 展示名或别名的比对键与它相同的演员 id 集合. 只读."""
        wanted = sorted({k for k in keys if k})
        found: dict[str, set[int]] = {}
        if not wanted:
            return {}
        async with self._session() as session:
            for batch in chunks(wanted):
                for key, actor_id in (
                    await session.exec(
                        select(col(Actor.match_key), col(Actor.id)).where(col(Actor.match_key).in_(batch))
                    )
                ).all():
                    if actor_id is not None:
                        found.setdefault(key, set()).add(actor_id)
                for key, actor_id in (
                    await session.exec(
                        select(col(ActorAlias.match_key), col(ActorAlias.actor_id)).where(
                            col(ActorAlias.match_key).in_(batch)
                        )
                    )
                ).all():
                    found.setdefault(key, set()).add(actor_id)
        return {key: frozenset(ids) for key, ids in found.items()}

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

    async def replace_nfo_reviews(
        self,
        metadata_id: int,
        reviews: Sequence[NfoFieldReview],
        *,
        keep: Collection[MetadataField] = (),
        preserve: Collection[MetadataField] = (),
    ) -> None:
        """替换该条目的判定记录: 重新导入后, 上次判过而这次不再冲突的字段不留旧行.

        ``keep`` 里的字段 (本次规则要定值、但锁保持着的字段) 的旧行原样保留, 同字段的新行不再插入.

        ``preserve`` 里的字段 (重导限定了字段范围, 这些是范围外被锁的) 只保留旧行、不插新行, 且不改旧行的任何字段 (含 reason),
        与 ``keep`` 的区别是 ``keep`` 还会给没写原因的待审行补「已锁定」说明.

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
            preserved = set(preserve) - kept
            stmt = select(NfoFieldReview).where(
                col(NfoFieldReview.metadata_id) == metadata_id,
                col(NfoFieldReview.status).in_(_CURRENT_MACHINE),
            )
            if preserved:
                stmt = stmt.where(col(NfoFieldReview.field).not_in(preserved))
            if kept:
                stmt = stmt.where(col(NfoFieldReview.field).not_in(kept))
                # 保留的待审行写明原因: 没有它「重新裁决」会把它当成没经过大模型的行反复选中.
                await session.exec(
                    update(NfoFieldReview)
                    .where(
                        col(NfoFieldReview.metadata_id) == metadata_id,
                        col(NfoFieldReview.field).in_(kept),
                        col(NfoFieldReview.status) == NfoReviewStatus.PENDING,
                        or_(
                            col(NfoFieldReview.reason) == "",
                            col(NfoFieldReview.reason).startswith(FAILURE_REASON_PREFIX),
                        ),
                    )
                    .values(reason=LOCKED_FIELD_NOTE)
                )
            old = (await session.exec(stmt)).all()
            drafts = [r for r in reviews if r.field not in manual and r.field not in kept and r.field not in preserved]
            for review in drafts:
                review.metadata_id = metadata_id
            await _replace_rows(session, old, drafts)
            await session.commit()

    async def sync_rule_reviews(
        self,
        metadata_id: int,
        reviews: Sequence[NfoFieldReview],
        *,
        managed: Collection[MetadataField],
        skip: Collection[MetadataField] = (),
    ) -> None:
        """(fork) 聚合规则直接转人工的待审行 (发售日单一来源 / 版次待定; 没有旧 NFO 也建).

        只动 ``managed`` 字段里 ``PENDING`` 且理由以 ``规则: <标记>`` 开头的行: 先删掉旧的, 再插入这次的; 同字段已有别的行
        (人工处理过的 / 旧 NFO 判定) 时不另插. ``skip`` 里的字段 (被锁 / 不在本次重刮范围) 一概不碰.
        """
        tags = (
            RULE_REVIEW_RELEASE,
            RULE_REVIEW_EDITION,
            RULE_REVIEW_MALE,
            RULE_REVIEW_LEGACY_ONLY,
            RULE_REVIEW_SERIES_FIRST,
            RULE_REVIEW_SERIES_LETTER,
        )
        fields = set(managed) - set(skip)
        if not fields:
            return
        async with self._write_session() as session, staged(session) as records:
            await acquire_write_lock(session)
            reopened = []  # (fork, Q627) 判过的行并回待审前的记录
            rows = (
                await session.exec(
                    select(NfoFieldReview).where(
                        col(NfoFieldReview.metadata_id) == metadata_id,
                        col(NfoFieldReview.field).in_(fields),
                        col(NfoFieldReview.status) != NfoReviewStatus.SUPERSEDED,
                    )
                )
            ).all()
            occupied: dict[MetadataField, NfoFieldReview] = {}
            stale: list[NfoFieldReview] = []
            for row in rows:
                ours = row.status is NfoReviewStatus.PENDING and any(
                    row.reason.startswith(f"{RULE_REASON_PREFIX} {tag}") for tag in tags
                )
                if ours:
                    stale.append(row)
                else:
                    occupied[row.field] = row
            fresh = [r for r in reviews if r.field in fields and r.field not in occupied]
            for review in fresh:
                review.metadata_id = metadata_id
            await _replace_rows(session, stale, fresh)
            for review in reviews:
                if review.field not in fields:
                    continue
                other = occupied.get(review.field)
                if other is None:
                    continue
                if review.field is MetadataField.ACTORS and other.status is not NfoReviewStatus.MANUAL:
                    # 男演员 / 变性题材的说明不能因为演员字段已有别的判定行就丢掉 (用户要能在界面上看到): 并进那一行的理由与证据并转待审.
                    # 选值照原行 (名单取值已定); 人工处理过的行不动.
                    if other.status is not NfoReviewStatus.PENDING or other.choice is not None:  # (fork, Q627)
                        assert other.id is not None
                        reopened.append(
                            await keep_conclusion(records, "nfo_field_reviews", other.id, str(review.field))
                        )
                    other.status = NfoReviewStatus.PENDING
                    other.choice = None
                    other.confidence = None
                    if review.reason not in other.reason:
                        other.reason = f"{other.reason} [{review.reason}]" if other.reason else review.reason
                    other.evidence = {**other.evidence, **{f"_male: {k}": v for k, v in review.evidence.items()}}
                    session.add(other)
            for entry in reopened:
                await entry.stage()
            await records.commit()

    async def drop_pending_edition_reviews(self, metadata_id: int) -> None:
        """(fork) 用户已经回答了版次 (手动选了版本): 删掉还在待审的「版次待定」规则行."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            rows = (
                await session.exec(
                    select(NfoFieldReview).where(
                        col(NfoFieldReview.metadata_id) == metadata_id,
                        col(NfoFieldReview.field) == MetadataField.TITLE,
                        col(NfoFieldReview.status) == NfoReviewStatus.PENDING,
                    )
                )
            ).all()
            stale = [r for r in rows if r.reason.startswith(f"{RULE_REASON_PREFIX} {RULE_REVIEW_EDITION}")]
            if stale:
                await _replace_rows(session, stale, [])
                await session.commit()

    async def clear_stale_field_reviews(
        self,
        metadata_ids: Collection[int],
        *,
        fields: Collection[MetadataField] | None = None,
        skip_fields: Collection[MetadataField] = (),
    ) -> int:
        """旧 NFO 导入成功、写库之前清掉上一轮的字段审核, 返回结案的条数; 同一事务提交 (``ScrapeHandler`` 在 ``reimport_reset`` 时调用).

        - 只把 ``PENDING`` / ``LLM`` 转历史 (不删) (大模型的判定也可能是错的); ``MANUAL`` 行保留.
        - 不动锁: 旧 NFO 导入不加锁, 导入留下的旧锁由刮削在写库时按用户证据解开 (``untouched_context.plan_lock_release``).
        - ``fields`` 给了 (非空) 时只处理这些字段的行, 其余字段的审核行原样保留; ``None`` 或空 = 全部字段.
        - ``skip_fields`` 里的字段不处理 (规划时判为用户锁着的字段: 删了行锁还在, 会出现「锁着但没有审核行」).
        - 身份审核不动: 暂扣保持到重刮经 ``record_identity`` 重新判定.
        不动条目字段值、``raw`` 旧 NFO 快照、评分 / 标签 / 译文缓存.
        """
        cleared = 0
        scope = set(fields) if fields else None
        skipped = set(skip_fields)
        async with self._write_session() as session:
            await acquire_write_lock(session)
            for chunk in chunks(sorted(set(metadata_ids))):
                stmt = select(NfoFieldReview).where(
                    col(NfoFieldReview.metadata_id).in_(chunk),
                    col(NfoFieldReview.status).in_([NfoReviewStatus.PENDING, NfoReviewStatus.LLM]),
                )
                if scope is not None:
                    stmt = stmt.where(col(NfoFieldReview.field).in_(scope))
                if skipped:
                    stmt = stmt.where(col(NfoFieldReview.field).not_in(skipped))
                rows = (await session.exec(stmt)).all()
                if not rows:
                    continue
                for row in rows:
                    _supersede(row, CLEARED_ON_REIMPORT)
                    session.add(row)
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
        sort: NfoReviewSortField | None = None,
        order: SortOrder | None = None,
    ) -> tuple[list[NfoReviewRow], int]:
        """默认按条目、字段排序, ``sort`` 给定时按所选字段; 返回本页与总数."""
        async with self._session() as session:
            base = select(NfoFieldReview, Metadata.number, Metadata.title).join(
                Metadata, col(Metadata.id) == col(NfoFieldReview.metadata_id)
            )
            count_stmt = select(func.count()).select_from(NfoFieldReview)
            if status is not None:
                base = base.where(col(NfoFieldReview.status) == status)
                count_stmt = count_stmt.where(col(NfoFieldReview.status) == status)
            else:  # (fork) 历史行只在按状态点名查时返回
                base = base.where(col(NfoFieldReview.status) != NfoReviewStatus.SUPERSEDED)
                count_stmt = count_stmt.where(col(NfoFieldReview.status) != NfoReviewStatus.SUPERSEDED)
            if metadata_id is not None:
                base = base.where(col(NfoFieldReview.metadata_id) == metadata_id)
                count_stmt = count_stmt.where(col(NfoFieldReview.metadata_id) == metadata_id)
            clauses = order_clauses(
                {
                    NfoReviewSortField.NUMBER: [col(Metadata.number)],
                    NfoReviewSortField.FIELD: [col(NfoFieldReview.field)],
                    NfoReviewSortField.VERDICT: [col(NfoFieldReview.status), col(NfoFieldReview.choice)],
                    NfoReviewSortField.CONFIDENCE: [col(NfoFieldReview.confidence)],
                    NfoReviewSortField.UPDATED_AT: [col(NfoFieldReview.updated_at)],
                },
                sort,
                order,
                [col(NfoFieldReview.metadata_id), col(NfoFieldReview.id)],
            )
            stmt = base.order_by(*clauses).offset(offset).limit(limit)
            rows = (await session.exec(stmt)).all()
            total = (await session.exec(count_stmt)).one()
            return [NfoReviewRow(review=r, number=number, title=title) for r, number, title in rows], total

    async def list_tag_review_candidates(self) -> list[TagReviewCandidates]:
        """全部标签字段判定记录 (历史行除外) 存下的两边候选值, 连同条目番号; 值不是列表的不返回."""
        stmt = (
            select(NfoFieldReview, col(Metadata.number))
            .join(Metadata, col(Metadata.id) == col(NfoFieldReview.metadata_id))
            .where(col(NfoFieldReview.field) == MetadataField.TAGS)
            .where(col(NfoFieldReview.status) != NfoReviewStatus.SUPERSEDED)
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
