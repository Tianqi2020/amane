"""演员刮削多来源取值无法定论的待审记录."""

import hashlib
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING

import structlog
from sqlalchemy import or_
from sqlmodel import col, select

from ...aggregate.actor_dup import normalize_id
from ...aggregate.actor_unverified import AUTO_UNVERIFIED
from ...enums import LIBRARY_SITE, ActorField, ActorGender
from ...reviews.rejudge import rows as rejudge_rows  # (fork)
from ...reviews.rejudge.rows import capture  # (fork)
from ...utils.name_key import match_key
from ..actor_overview import source_hash
from ..actor_page_index import TITLES, actor_page_index
from ..actor_person import locked_fields_of
from ..actor_recheck import in_recheck_scope, note_partner_recheck, pending_partner_ids
from ..actor_trust_models import ActorTrustedSite
from ..alias_films import ALIAS_FILMS_KIND, ALIAS_REVIEW_PREFIX
from ..models import (
    Actor,
    ActorAlias,
    ActorCorrection,
    ActorFieldReview,
    ActorFieldReviewKind,
    ActorFieldReviewStatus,
    ActorIdentityRecord,
    ActorOverviewTranslation,
    MetadataActor,
)
from ..repo_types import _utcnow
from ..review_rejudge_models import ReviewRejudgeLog  # (fork)
from .actor_protections import MANUAL_ID_KIND, manual_ids_of
from .base import RepositoryMixinBase, acquire_write_lock

if TYPE_CHECKING:
    from sqlmodel.ext.asyncio.session import AsyncSession

logger = structlog.get_logger()

AUTO_MAJORITY = "auto_majority"
"""``ActorFieldReview.resolution``: 按独立来源票数严格多的一方自动定了 (重审执行时采用, 可在审核页改判)."""
AUTO_PRIORITY = "auto_priority"
"""``ActorFieldReview.resolution``: 身体数据票数打平, 按演员资料来源顺序取优先站的值定了 (可在审核页改判)."""


def is_manual_resolution(resolution: str | None) -> bool:
    """用户人工结案 (如 ``kept``): 不是程序按规则自动定的 (``auto_*``) 也不是重审撤回的 (``rejudge_*``)."""
    return bool(resolution) and not str(resolution).startswith(("auto_", "rejudge_"))


NO_LONGER_CONFLICT = "auto_no_conflict"
"""(fork) ``resolution``: 重算后不再有冲突, 行留着只结案."""

SPLIT_REVIEW_FIELD = "identity:split"
"""(fork) 「名下可能混了两个人」的待审行: 只由拆分那条路写; 结案的是用户, 或拆分那条路自己 (拆开了、按规则认定是同一人)."""

NAME_OVERLAP_FIELD = "name:overlap"
"""(fork) 「几个名字的使用时间重叠」的待审行 (清单 B-07): 只由定现名那条路写 (``handlers/actor_name_overlap.py``)."""

FANZA_REVIEW_FIELD = "id:fanza"
"""(fork, Q529) 「库里的 DMM 女优编号可能不是她的」待审行 (``handlers/actor_scrape._fanza_doubt``): 随每次演员刮削重出, 不自动换号;
用户改了编号 (或查明那一页是她) 后重算不再有这一行, 照常按「重算后不再有冲突」结案."""

UNMERGE_REVIEW_PREFIX = "identity:unmerge:"
"""(fork) 「自动合并依据不成立, 但没有自动撤回 (撤回会动用户认过的页面, 或撤不了)」的待审行, 后面是被并的名字: 只由撤回合并那条路写, 结案的是用户."""

_OWN_PATH_FIELDS = frozenset({SPLIT_REVIEW_FIELD, NAME_OVERLAP_FIELD})
"""(fork) 不随演员刮削的待审整组替换结案的行."""

_CLOSE_COLUMNS = ("status", "resolution", "fingerprint", "reason", "resolved_at", "updated_at")


async def _close_undone(session: AsyncSession, review_id: int, fingerprint: str) -> bool:
    """(fork) 用户撤销过同样依据的自动结案."""
    logs = await session.exec(
        select(ReviewRejudgeLog).where(
            col(ReviewRejudgeLog.row_table) == "actor_field_reviews",
            col(ReviewRejudgeLog.row_id) == review_id,
            col(ReviewRejudgeLog.outcome) != _REOPEN,
            col(ReviewRejudgeLog.undone_at).is_not(None),
        )
    )
    return any(entry.after.get("fingerprint") == fingerprint for entry in logs.all())


_REOPEN = "reopen"
"""(fork, Q627) ``ReviewRejudgeLog.outcome``: 用户定过的演员待审因候选变了被改回待审, ``before`` 是当时的结论."""
_REOPEN_COLUMNS = (*_CLOSE_COLUMNS, "candidates", "kept_value", "kind")
_RETURNED = "候选改回, 原结论恢复"


async def _reopen_logs(session: AsyncSession, review_id: int) -> Sequence[ReviewRejudgeLog]:
    stmt = (
        select(ReviewRejudgeLog)
        .where(
            col(ReviewRejudgeLog.row_table) == "actor_field_reviews",
            col(ReviewRejudgeLog.row_id) == review_id,
            col(ReviewRejudgeLog.outcome) == _REOPEN,
        )
        .order_by(col(ReviewRejudgeLog.id).desc())
    )
    return (await session.exec(stmt)).all()


def _base(fingerprint: str) -> str:
    return fingerprint.partition("+")[0]


async def _recall_decision(
    session: AsyncSession, row: ActorFieldReview, draft: ActorFieldReviewDraft, fingerprint: str
) -> bool:
    """(fork, Q627) 这一行要按新候选改写之前: 用户以前的结论还适用就保住它, 返回 ``True`` (本行已处理好, 不用再改写).

    - 用户撤销过同样候选的那次改回: 维持现在 (用户要回来) 的结论.
    - 候选与库值改回了用户定过的那一次: 放回当时的结论."""
    if row.id is None:
        return False
    base = draft_fingerprint(draft)
    logs = await _reopen_logs(session, row.id)
    if row.status is ActorFieldReviewStatus.RESOLVED and is_manual_resolution(row.resolution):
        return any(
            log.undone_at is not None and log.undo_note != _RETURNED and _base(log.after.get("fingerprint", "")) == base
            for log in logs
        )
    if draft.resolution:
        return False
    for log in logs:
        before = log.before
        if log.undone_at is None and _base(before["fingerprint"]) == base and before["kept_value"] == draft.kept_value:
            if row.status is ActorFieldReviewStatus.RESOLVED and is_manual_resolution(row.resolution):
                return False
            rejudge_rows.restore(row, before)
            row.fingerprint, row.candidates, row.updated_at = fingerprint, draft.candidates, _utcnow()
            session.add(row)
            log.undone_at, log.undo_note = _utcnow(), _RETURNED
            session.add(log)
            return True
    return False


def _user_decision(row: ActorFieldReview | None) -> dict[str, object] | None:
    """(fork, Q627) 行上现在是用户的结论时取它的列值, 改写之后交给 ``_log_reopen``."""
    if row is None or row.status is not ActorFieldReviewStatus.RESOLVED or not is_manual_resolution(row.resolution):
        return None
    return capture(row, _REOPEN_COLUMNS)


async def _log_reopen(session: AsyncSession, row: ActorFieldReview, before: dict[str, object] | None) -> None:
    """(fork, Q627) 用户的结论被这次改写换掉了: 原结论记进重审日志 (审核页可「恢复待审」撤回这次改回)."""
    if before is None:
        return
    await session.flush()
    assert row.id is not None
    session.add(
        ReviewRejudgeLog(
            kind="actor_field",
            row_table="actor_field_reviews",
            row_id=row.id,
            outcome=_REOPEN,
            reason=f"候选变了, 重新待审; 原结论: {before['resolution']}",
            before=before,
            after=capture(row, _REOPEN_COLUMNS),
        )
    )


IDENTITY_INPUTS_KEY = "_inputs_fp"
"""``ActorIdentityRecord.detail`` 里记「这次核对时输入是什么」的指纹 (见 ``actor_inputs_fingerprints``); 下划线开头不属于核对依据本身."""


async def actor_inputs_fingerprints(session: AsyncSession, actor_ids: Collection[int]) -> dict[int, str]:
    """演员 id -> 身份核对输入的指纹: 性别 + 挂在这个演员名下的影片 id 集合.

    离线身份复核 (``ActorScrapePayload.offline``, 用已存快照重算) 的输入只有这两样会变 (快照变了要联网刮, 走完整的演员刮削): 新挂上影片、性别刚定下来.
    只是重写了同一批关联 (刮削把影片的演员行删掉再插回) 不改指纹, 据此不重复排复核.
    """
    ids = sorted({int(i) for i in actor_ids})
    if not ids:
        return {}
    from .base import chunks

    out: dict[int, str] = {}
    for chunk in chunks(ids):
        genders = {
            int(i): str(g)
            for i, g in (
                await session.exec(select(col(Actor.id), col(Actor.gender)).where(col(Actor.id).in_(chunk)))
            ).all()
            if i is not None
        }
        films: dict[int, list[int]] = {i: [] for i in chunk}
        for actor_id, metadata_id in (
            await session.exec(
                select(col(MetadataActor.actor_id), col(MetadataActor.metadata_id))
                .where(col(MetadataActor.actor_id).in_(chunk))
                .order_by(col(MetadataActor.actor_id), col(MetadataActor.metadata_id))
            )
        ).all():
            films[int(actor_id)].append(int(metadata_id))
        for actor_id in chunk:
            raw = f"{genders.get(actor_id, '')}|{','.join(map(str, films[actor_id]))}"
            out[actor_id] = hashlib.sha256(raw.encode()).hexdigest()[:16]
    return out


@dataclass(frozen=True)
class ActorFieldReviewDraft:
    field: str
    kind: ActorFieldReviewKind
    candidates: dict[str, list[str]]
    kept_value: str | int | None
    reason: str
    resolution: str | None = None
    """非空表示这一条程序已按规则定了 (如 ``auto_priority``), 直接记为已结案 (候选保留, 用户可在审核页看到并改判)."""
    evidence_digest: str = ""
    """(fork) 程序结案时依据的指纹 (接在行指纹后面): 依据变了, 结案行按新结论改写."""


@dataclass(frozen=True)
class ActorIdentityDraft:
    site: str
    evidence: str
    status: str
    common_films: int
    listed_films: int
    reason: str
    detail: dict[str, object]
    snapshot_fetched_at: str | None


@dataclass(frozen=True)
class ActorCorrectionDraft:
    kind: str  # "alias" | "field" | "provider_id" (fork: 外部编号, target 是键)
    actor_id: int
    target: str
    new_value: str | int | list[str] | None
    reason: str
    evidence: dict[str, object]
    new_source: str | None = None
    sync_source: bool = False
    """(fork) 为真时 ``field_sources`` 也跟着改: 有 ``new_source`` 就指向它, 没有就删掉该字段的来源记录 (回撤不可信站点用)."""
    new_names: tuple[str, ...] = ()
    """(fork) 别名纠正: 原写法改写成的写法 (记进 ``new_value``; 行本身由调用方写回). 空 = 整条移出."""


SCALAR_CORRECTION_FIELDS = frozenset({"birthday", "height", "bust", "waist", "hip"})
"""``actor_corrections`` 能回退的演员标量字段."""

CORRECTION_FIELDS = SCALAR_CORRECTION_FIELDS | frozenset(
    {"cup", "birthplace", "overview", "tagline", "gender", "image_urls"}
)
"""(fork) 回撤不可信站点 (``aggregate/actor_withdraw.py``) 另能回退的字段; 性别按枚举写回, 头像是整份地址列表."""


def _coerce_correction_value(target: str, value: object) -> object:
    """``gender`` 的 JSON 值还原成枚举, 其它原样."""
    if target == "gender" and isinstance(value, str):
        return ActorGender(value.lower())
    return value


RESTORED_BY_TRUST_KEY = "restored_by_trust"
"""(fork, 审查第 5 轮) ``ActorCorrection.evidence`` 里的键: 这条是认定某站可信时连带还原的 (值是站名), 取消认定后不再算用户还原."""
REWRITTEN_KEY = "rewritten"
"""(fork) ``evidence`` 里的记号: 这条撤销记录因为程序后来又写回同一个值而作废, 不是用户还原."""


@dataclass
class RestoredValues:
    """(fork, 审查第 3 轮) 用户还原过的「目标 + 值」与手工写的外部编号 (``restored_actor_values``)."""

    aliases: set[str] = field(default_factory=set)
    fields: dict[str, list[object]] = field(default_factory=dict)
    provider_ids: set[tuple[str, str]] = field(default_factory=set)
    """(键, 归一后的值)."""
    manual_ids: dict[str, str] = field(default_factory=dict)
    """现行的手填编号: 键 -> 原样的值."""
    source_urls: set[tuple[str, str]] = field(default_factory=set)
    """(fork) 用户还原过的来源链接 (站, 网址)."""

    def holds_field(self, name: str, value: object) -> bool:
        plain = value.value if isinstance(value, Enum) else value
        return plain is not None and plain in self.fields.get(name, ())


@dataclass
class ActorCorrectionResult:
    done: int = 0
    skipped: list[str] = field(default_factory=list)
    """没有执行 (或没有还原) 的项及原因."""
    ids: list[int] = field(default_factory=list)
    """(fork) 本次新记的纠正行 id (按批次还原时可只还原这些)."""
    targets: list[str] = field(default_factory=list)
    """(fork) 本次实际执行的纠正的对象 (别名 / 字段名), 与 ``ids`` 同序."""


def draft_fingerprint(draft: ActorFieldReviewDraft) -> str:
    """候选取值集合 (不含站点归属与库里现值) 的摘要: 候选变了才算新的待审.

    只有「库内」一方给出的取值不算候选 (Q207 起库内值也作为一票记进候选, 但它不是新来源给出的取值; 不排除的话,
    本改动前用户已结案 (kept) 的行指纹会对不上而被重开)."""
    values = sorted(
        str(v) for v, sites in draft.candidates.items() if not sites or any(s != LIBRARY_SITE for s in sites)
    )
    return hashlib.sha256((f"{draft.kind.value}\n{draft.field}\n" + "\n".join(values)).encode()).hexdigest()[:16]


def _outdated(row: ActorFieldReview, actor: Actor | None) -> bool:
    """(fork) 按规则结案的取值行, 保留值和演员现在的值对不上了. 用户结的案不算."""
    return (
        actor is not None
        and row.field in SCALAR_CORRECTION_FIELDS
        and row.status is ActorFieldReviewStatus.RESOLVED
        and row.resolution in (AUTO_PRIORITY, AUTO_MAJORITY)
        and row.kept_value != getattr(actor, row.field)
    )


class ActorFieldReviewsRepoMixin(RepositoryMixinBase):
    async def actor_field_close_undone(self, review_id: int, fingerprint: str) -> bool:
        async with self._session() as session:
            return await _close_undone(session, review_id, fingerprint)

    async def _close_gone(self, session: AsyncSession, row: ActorFieldReview, *, why: str = "重算后不再有冲突") -> None:
        """(fork) 本次结论里没有这一项: 不删行, 结案并记日志 (可撤销; 撤销过的不再自动结)."""
        assert row.id is not None
        if await _close_undone(session, row.id, row.fingerprint):
            return
        before = capture(row, _CLOSE_COLUMNS)
        now = _utcnow()
        row.status = ActorFieldReviewStatus.RESOLVED
        row.resolution = NO_LONGER_CONFLICT
        row.reason = f"{why} ({now:%Y-%m-%d %H:%M} UTC); 原理由: {row.reason}"
        row.resolved_at = row.updated_at = now
        session.add(row)
        session.add(
            ReviewRejudgeLog(
                kind="actor_field",
                row_table="actor_field_reviews",
                row_id=row.id,
                outcome="auto",
                reason=row.reason,
                before=before,
                after=capture(row, _CLOSE_COLUMNS),
            )
        )

    async def replace_actor_field_reviews(self, actor_id: int, drafts: Sequence[ActorFieldReviewDraft]) -> int:
        """以这次刮削的结论整组替换该演员的待审行: 不在本次结论里的待审行结案留记录 (用户结过的行不动), 其余新建或更新. 返回待审行数 (程序已按规则结案的草稿 ``resolution`` 非空, 不计入)."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            rows = (
                await session.exec(select(ActorFieldReview).where(col(ActorFieldReview.actor_id) == actor_id))
            ).all()
            by_field = {row.field: row for row in rows}
            wanted = {draft.field for draft in drafts}
            actor = await session.get(Actor, actor_id)
            for row in rows:
                stale = row.status is ActorFieldReviewStatus.PENDING or row.resolution in AUTO_UNVERIFIED  # (fork)
                standing = row.field in _OWN_PATH_FIELDS or row.field.startswith(  # (fork)
                    (ALIAS_REVIEW_PREFIX, UNMERGE_REVIEW_PREFIX)
                )
                if stale and row.field not in wanted and not standing:
                    await self._close_gone(session, row)
                elif row.field not in wanted and _outdated(row, actor):  # (fork) 库值已改, 本次又没有结论
                    assert actor is not None
                    row.kept_value = getattr(actor, row.field)
                    await self._close_gone(session, row, why="库里的值已改, 原结论不再对应现值")
            for draft in drafts:
                row = by_field.get(draft.field)
                base = draft_fingerprint(draft)
                fingerprint = f"{base}+{draft.evidence_digest}" if draft.evidence_digest else base
                if (
                    row is not None
                    and row.status is ActorFieldReviewStatus.RESOLVED
                    and row.resolution != NO_LONGER_CONFLICT  # (fork) 冲突又出现: 重开
                    # (fork) 用户结的案只看候选变没变; 程序结的案连依据指纹一起看
                    and (
                        row.fingerprint.partition("+")[0] in ("", base)
                        if is_manual_resolution(row.resolution)
                        else row.fingerprint in ("", fingerprint)
                    )
                    # (fork) 程序结的案、库值已改、这次的结论要人来定: 候选没变也重开
                    and not (not draft.resolution and row.kept_value != draft.kept_value and _outdated(row, actor))
                ):
                    if (
                        not is_manual_resolution(row.resolution)
                        and draft.resolution
                        and row.kept_value != draft.kept_value
                    ):
                        # (fork) 程序结的案、候选没变, 但库值随这次重算变了 (例如生日实改): 结论跟上, 不重开
                        row.kept_value, row.resolution, row.reason = draft.kept_value, draft.resolution, draft.reason
                        row.updated_at = _utcnow()
                        session.add(row)
                    continue  # 用户已处理且候选没变 (旧行没有指纹: 不重开)
                if row is not None and await _recall_decision(session, row, draft, fingerprint):  # (fork, Q627)
                    continue
                decided = _user_decision(row)
                if row is None:
                    row = ActorFieldReview(
                        actor_id=actor_id, field=draft.field, kind=draft.kind, status=ActorFieldReviewStatus.PENDING
                    )
                    by_field[draft.field] = row  # 同一字段本次有多条草稿时, 后一条改同一行, 不再新建 (唯一约束)
                row.status = ActorFieldReviewStatus.PENDING  # 候选变了: 重开
                row.resolution = None
                row.resolved_at = None
                row.fingerprint = fingerprint
                row.kind = draft.kind
                row.candidates = draft.candidates
                row.kept_value = draft.kept_value
                row.reason = draft.reason
                row.updated_at = _utcnow()
                session.add(row)
                if not draft.resolution:
                    await _log_reopen(session, row, decided)  # (fork, Q627)
                    continue
                # (fork) 程序已按规则定了: 结案并记下结论 (候选保留). 来源页面的结案写重审日志 (可撤销); 撤销过的同样依据不再结
                logged = draft.resolution in AUTO_UNVERIFIED
                if logged:
                    await session.flush()
                    assert row.id is not None
                    if await _close_undone(session, row.id, fingerprint):
                        await _log_reopen(session, row, decided)
                        continue
                before = capture(row, _CLOSE_COLUMNS)
                row.status = ActorFieldReviewStatus.RESOLVED
                row.resolution = draft.resolution
                row.resolved_at = _utcnow()
                session.add(row)
                if logged:
                    assert row.id is not None
                    session.add(
                        ReviewRejudgeLog(
                            kind="actor_field",
                            row_table="actor_field_reviews",
                            row_id=row.id,
                            outcome="auto",
                            reason=draft.reason,
                            before=before,
                            after=capture(row, _CLOSE_COLUMNS),
                        )
                    )
                await _log_reopen(session, row, decided)
            await session.commit()
            return sum(1 for draft in drafts if not draft.resolution)

    async def save_actor_name_overlap_review(self, actor_id: int, draft: ActorFieldReviewDraft | None) -> None:
        """(fork) 记 / 撤「名字使用时间重叠」的待审行. ``draft`` 为 ``None``: 现在不重叠了, 待审行结案. 用户结过、名字组没变的不重开."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            row = (
                await session.exec(
                    select(ActorFieldReview).where(
                        col(ActorFieldReview.actor_id) == actor_id, col(ActorFieldReview.field) == NAME_OVERLAP_FIELD
                    )
                )
            ).first()
            if draft is None:
                if row is not None and row.status is ActorFieldReviewStatus.PENDING:
                    await self._close_gone(session, row)
                    await session.commit()
                return
            fingerprint = draft_fingerprint(draft)
            if (
                row is not None
                and row.status is ActorFieldReviewStatus.RESOLVED
                and row.resolution != NO_LONGER_CONFLICT
                and row.fingerprint == fingerprint
            ):
                return
            if row is not None and await _recall_decision(session, row, draft, fingerprint):  # (fork, Q627)
                await session.commit()
                return
            decided = _user_decision(row)
            row = row or ActorFieldReview(
                actor_id=actor_id, field=draft.field, kind=draft.kind, status=ActorFieldReviewStatus.PENDING
            )
            row.status = ActorFieldReviewStatus.PENDING
            row.resolution = None
            row.resolved_at = None
            row.fingerprint = fingerprint
            row.candidates = draft.candidates
            row.kept_value = draft.kept_value
            row.reason = draft.reason
            row.updated_at = _utcnow()
            session.add(row)
            await _log_reopen(session, row, decided)  # (fork, Q627)
            await session.commit()

    async def get_actor_field_review(self, review_id: int) -> ActorFieldReview | None:
        async with self._session() as session:
            return await session.get(ActorFieldReview, review_id)

    async def list_actor_field_reviews(
        self, *, status: ActorFieldReviewStatus | None = None, actor_id: int | None = None
    ) -> list[ActorFieldReview]:
        async with self._session() as session:
            stmt = select(ActorFieldReview).order_by(col(ActorFieldReview.actor_id), col(ActorFieldReview.field))
            if status is not None:
                stmt = stmt.where(col(ActorFieldReview.status) == status)
            if actor_id is not None:
                stmt = stmt.where(col(ActorFieldReview.actor_id) == actor_id)
            return list((await session.exec(stmt)).all())

    async def replace_actor_identity_records(
        self, actor_id: int, drafts: Sequence[ActorIdentityDraft], *, keep_sites: Collection[str] = ()
    ) -> None:
        """第二层: 按这次的核对结论整组替换该演员各站的身份判定 (依据可由原始结果与影片重算).

        ``keep_sites`` 是这次没核对、快照仍留在 ``raw`` 里的站 (没取到, 带 ``_stale``): 它们的旧判定原样留着,
        下次它们仍不在场时靠它认上次的锚 (``prior_anchor_sites``).
        """
        async with self._write_session() as session:
            await acquire_write_lock(session)
            rows = (
                await session.exec(select(ActorIdentityRecord).where(col(ActorIdentityRecord.actor_id) == actor_id))
            ).all()
            by_site = {row.site: row for row in rows}
            wanted = {draft.site for draft in drafts} | set(keep_sites)
            for row in rows:
                if row.site not in wanted:
                    await session.delete(row)
            # (审查第 3 轮) 合并要看两人的判定: 她的判定变了, 与她同在「可能同一人」待审里的另一位要重核
            before = {(row.site, str(row.status), row.common_films >= 1) for row in rows}
            after = {(draft.site, str(draft.status), draft.common_films >= 1) for draft in drafts}
            drafted = {draft.site for draft in drafts}
            after |= {item for item in before if item[0] in keep_sites and item[0] not in drafted}
            if before != after and (me := await session.get(Actor, actor_id)) is not None:
                note_partner_recheck(session, await pending_partner_ids(session, me.name))
            now = _utcnow()
            fingerprint = (await actor_inputs_fingerprints(session, [actor_id])).get(actor_id)
            for draft in drafts:
                row = by_site.get(draft.site) or ActorIdentityRecord(
                    actor_id=actor_id, site=draft.site, evidence="", status=""
                )
                row.evidence = draft.evidence
                row.status = draft.status
                row.common_films = draft.common_films
                row.listed_films = draft.listed_films
                row.reason = draft.reason
                row.detail = {**draft.detail, **({IDENTITY_INPUTS_KEY: fingerprint} if fingerprint else {})}
                row.snapshot_fetched_at = draft.snapshot_fetched_at
                row.assessed_at = now
                session.add(row)
            await session.commit()

    async def list_actor_identity_records(self, actor_id: int | None = None) -> list[ActorIdentityRecord]:
        async with self._session() as session:
            stmt = select(ActorIdentityRecord).order_by(
                col(ActorIdentityRecord.actor_id), col(ActorIdentityRecord.site)
            )
            if actor_id is not None:
                stmt = stmt.where(col(ActorIdentityRecord.actor_id) == actor_id)
            records = list((await session.exec(stmt)).all())
        for record in records:  # 输入指纹是内部标记, 不是核对依据: 对外 (接口 / 归档) 不带 (对象已脱离会话, 不会写回)
            if IDENTITY_INPUTS_KEY in (record.detail or {}):
                record.detail = {k: v for k, v in record.detail.items() if k != IDENTITY_INPUTS_KEY}
        return records

    async def confirmed_page_owner(self, actor_id: int, site: str, url: str) -> bool:
        """(fork) 另一位演员对这个网址的页有作品证据且采用着."""
        stmt = (
            select(Actor.source_urls)
            .join(ActorIdentityRecord, col(ActorIdentityRecord.actor_id) == col(Actor.id))
            .where(
                col(Actor.id) != actor_id,
                col(ActorIdentityRecord.site) == site,
                col(ActorIdentityRecord.status) == "accepted",
                col(ActorIdentityRecord.evidence) == "confirmed",
            )
        )
        async with self._session() as session:
            return any((urls or {}).get(site) == url for urls in (await session.exec(stmt)).all())

    async def supersede_removals(self, actor_id: int, urls: Mapping[str, str], ids: Mapping[str, str]) -> None:
        """(fork) 撤过的来源网址、外部编号又写回来了: 把那条撤销记录标成已撤回 (``REWRITTEN_KEY``: 不当作用户还原过的值)."""

        def written(row: ActorCorrection) -> bool:
            old = row.old_value.get("value") if isinstance(row.old_value, dict) else None
            if old is None:
                return False
            if row.kind == "source_url":
                return urls.get(row.target) == old
            norm = normalize_id(row.target, old)
            return norm is not None and normalize_id(row.target, ids.get(row.target)) == norm

        stmt = select(ActorCorrection).where(
            col(ActorCorrection.actor_id) == actor_id,
            col(ActorCorrection.kind).in_(("source_url", "provider_id")),
            col(ActorCorrection.reverted_at).is_(None),
        )
        async with self._session() as session:
            stale = [row.id for row in (await session.exec(stmt)).all() if written(row)]
        if not stale:
            return
        async with self._write_session() as session:
            await acquire_write_lock(session)
            for row in (await session.exec(select(ActorCorrection).where(col(ActorCorrection.id).in_(stale)))).all():
                # 写锁内复核: 读到之后、写入之前被还原过的记录 (用户的还原) 不能再标成「已写回」
                if row.reverted_at is not None:
                    logger.info(
                        "actor correction reverted elsewhere, not marked as rewritten",
                        actor_id=actor_id,
                        correction_id=row.id,
                        kind=row.kind,
                        target=row.target,
                    )
                    continue
                row.reverted_at = _utcnow()
                row.evidence = {**(row.evidence or {}), REWRITTEN_KEY: True}
                session.add(row)
            await session.commit()

    async def apply_actor_corrections(
        self, batch_id: str, drafts: Sequence[ActorCorrectionDraft], *, applied_by: str
    ) -> ActorCorrectionResult:
        """第二层纠正: 别名行移出 / 标量字段回退, 逐项记原值与依据到 ``actor_corrections`` (原始结果 ``Actor.raw`` 不动).

        字段已锁、别名已锁、行已不在、值已是目标值的项跳过并报告; 可重复执行.
        """
        async with self._write_session() as session:
            await acquire_write_lock(session)
            result = await apply_corrections_in_session(session, batch_id, drafts, applied_by=applied_by)
            await session.commit()
        return result

    async def restored_actor_values(self, actor_id: int) -> RestoredValues:
        """(fork) 这位演员被程序移出 / 改掉、之后又被用户还原的值 (不限哪一道动的), 与用户手工写的外部编号: 自动清洗与回撤都不再动它们."""
        async with self._session() as session:
            rows = await session.exec(
                select(ActorCorrection)
                .where(
                    col(ActorCorrection.actor_id) == actor_id,
                    or_(col(ActorCorrection.reverted_at).is_not(None), col(ActorCorrection.kind) == MANUAL_ID_KIND),
                )
                .order_by(col(ActorCorrection.id))
            )
            found = rows.all()
            trusted = set(
                (
                    await session.exec(select(ActorTrustedSite.site).where(col(ActorTrustedSite.actor_id) == actor_id))
                ).all()
            )
            out = RestoredValues(manual_ids=manual_ids_of(found))
            for row in found:
                if row.evidence.get(REWRITTEN_KEY):
                    continue
                by_trust = row.evidence.get(RESTORED_BY_TRUST_KEY)
                if by_trust is not None and by_trust not in trusted:
                    continue
                old = row.old_value.get("value") if isinstance(row.old_value, dict) else row.old_value
                if row.kind == "alias":
                    out.aliases.add(str(old))
                elif row.kind == "field":
                    out.fields.setdefault(row.target, []).append(old)
                elif row.kind == "source_url":
                    out.source_urls.add((row.target, str(old)))
                elif row.kind == "provider_id" and (norm := normalize_id(row.target, old)):
                    out.provider_ids.add((row.target, norm))
            out.provider_ids |= {(k, norm) for k, v in out.manual_ids.items() if (norm := normalize_id(k, v))}
            return out

    async def revert_actor_corrections(
        self, batch_id: str, *, only_ids: Collection[int] | None = None, trusted_site: str | None = None
    ) -> ActorCorrectionResult:
        """按批次还原 (后做的先还原). 字段当前值不再是当时写入的值、别名名字已被占用的项跳过并报告, 不覆盖之后的改动.

        ``only_ids`` (fork): 只还原这批里这些纠正行 (按站还原用). ``trusted_site`` (fork): 因认定这个站可信而还原."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            result = await revert_corrections_in_session(
                session, batch_id, only_ids=only_ids, trusted_site=trusted_site
            )
            await session.commit()
        return result


def reopen_review(session: AsyncSession, row: ActorFieldReview) -> None:
    """(fork) 撤销了用户在这条待审上做的事: 回到待审."""
    row.status = ActorFieldReviewStatus.PENDING
    row.resolution = None
    row.resolved_at = None
    row.updated_at = _utcnow()
    session.add(row)


def record_manual_ids(session: AsyncSession, actor: Actor, wanted: Mapping[str, str] | None) -> None:
    """(fork, 审查第 3 轮) 用户手工改外部编号: 改了的键各记一条 (编号没有锁, 靠它认出手填的). 与写入同一事务; 在改 ``actor`` 之前调用."""
    current, wanted = dict(actor.provider_ids or {}), wanted or {}
    now = _utcnow()
    for key in sorted({*current, *wanted}):
        if actor.id is None or normalize_id(key, current.get(key)) == normalize_id(key, wanted.get(key)):
            continue
        session.add(
            ActorCorrection(
                batch_id=f"manual-{actor.id}-{now:%Y%m%d%H%M%S}",
                actor_id=actor.id,
                kind=MANUAL_ID_KIND,
                target=key,
                old_value={"value": current.get(key)},
                new_value={"value": wanted.get(key)},
                reason="用户手工写的外部编号",
                applied_by="manual",
            )
        )


async def _record_once(session: AsyncSession, fix: ActorCorrection) -> ActorCorrection:
    """(fork, Q320) 同一位、同一项、同一原值的撤销记录还生效时不另写一条: 原记录换成这一次的批次与依据."""
    stmt = select(ActorCorrection).where(
        col(ActorCorrection.actor_id) == fix.actor_id,
        col(ActorCorrection.kind) == fix.kind,
        col(ActorCorrection.target) == fix.target,
        col(ActorCorrection.reverted_at).is_(None),
    )
    for row in (await session.exec(stmt)).all():
        if row.old_value == fix.old_value and row.old_position == fix.old_position:
            row.batch_id, row.new_value, row.applied_by = fix.batch_id, fix.new_value, fix.applied_by
            row.reason, row.evidence = fix.reason, {**(row.evidence or {}), **(fix.evidence or {})}
            session.add(row)
            return row
    session.add(fix)
    return fix


async def apply_corrections_in_session(
    session: AsyncSession, batch_id: str, drafts: Sequence[ActorCorrectionDraft], *, applied_by: str
) -> ActorCorrectionResult:
    """``apply_actor_corrections`` 的核心: 在调用方已持写锁的会话里改并记纠正行, 不提交 (调用方与别的写入同一事务)."""
    result = ActorCorrectionResult()
    for draft in drafts:
        actor = await session.get(Actor, draft.actor_id)
        label = f"{draft.actor_id}:{draft.kind}:{draft.target}"
        if actor is None:
            result.skipped.append(f"{label} 演员不存在")
            continue
        locked = locked_fields_of(actor)
        if draft.kind == "alias":
            if ActorField.ALIASES in locked:
                result.skipped.append(f"{label} 别名已锁")
                continue
            row = (
                await session.exec(
                    select(ActorAlias).where(
                        col(ActorAlias.actor_id) == draft.actor_id, col(ActorAlias.name) == draft.target
                    )
                )
            ).first()
            if row is None:
                result.skipped.append(f"{label} 别名已不在")
                continue
            alias_fix = ActorCorrection(
                batch_id=batch_id,
                actor_id=draft.actor_id,
                kind="alias",
                target=draft.target,
                old_value=row.name,
                old_position=row.position,
                new_value=list(draft.new_names) or None,
                reason=draft.reason,
                evidence=draft.evidence,
                applied_by=applied_by,
            )
            alias_fix = await _record_once(session, alias_fix)
            await session.delete(row)
            await session.flush()
            # (审查第 3 轮) 这个名字少了一位持有者, 可能不再是「多人共用」: 页面标题列着它的人, 与别人的艺名配对要重看
            if in_recheck_scope() and (name_key := match_key(draft.target)):
                listing = await actor_page_index(session).owners(session, TITLES, {"name": name_key})
                note_partner_recheck(session, listing)
            if alias_fix.id is not None:
                result.ids.append(alias_fix.id)
                result.targets.append(draft.target)
        elif draft.kind == "provider_id":  # (fork) 外部编号没有锁, 只在值仍是当时那个时撤
            ids = dict(actor.provider_ids or {})
            current_id = ids.get(draft.target)
            if current_id is None or current_id != draft.evidence.get("value"):
                result.skipped.append(f"{label} 编号已不是当时的值")
                continue
            id_fix = ActorCorrection(
                batch_id=batch_id,
                actor_id=draft.actor_id,
                kind="provider_id",
                target=draft.target,
                old_value={"value": current_id},
                new_value=None,
                reason=draft.reason,
                evidence=draft.evidence,
                applied_by=applied_by,
            )
            id_fix = await _record_once(session, id_fix)
            await session.flush()
            if id_fix.id is not None:
                result.ids.append(id_fix.id)
                result.targets.append(draft.target)
            ids.pop(draft.target, None)
            actor.provider_ids = ids
            actor.updated_at = _utcnow()
            session.add(actor)
            # (审查第 3 轮) 被错占的编号让出来了: 自己的页面给着它、以前因此写不进的演员重核
            if norm := normalize_id(draft.target, current_id):
                note_partner_recheck(
                    session, await actor_page_index(session).owners_anywhere(session, draft.target, norm)
                )
        elif draft.kind == "source_url":  # (fork) 来源链接
            urls = dict(actor.source_urls or {})
            url = urls.pop(draft.target, None)
            if url is None or url != draft.evidence.get("value"):
                result.skipped.append(f"{label} 链接已不是当时的值")
                continue
            url_fix = ActorCorrection(
                batch_id=batch_id,
                actor_id=draft.actor_id,
                kind="source_url",
                target=draft.target,
                old_value={"value": url},
                new_value=None,
                reason=draft.reason,
                evidence=draft.evidence,
                applied_by=applied_by,
            )
            url_fix = await _record_once(session, url_fix)
            await session.flush()
            if url_fix.id is not None:
                result.ids.append(url_fix.id)
                result.targets.append(draft.target)
            actor.source_urls = urls
            actor.updated_at = _utcnow()
            session.add(actor)
        elif draft.kind == "field" and draft.target in CORRECTION_FIELDS:
            if ActorField(draft.target) in locked:
                result.skipped.append(f"{label} 字段已锁")
                continue
            current = getattr(actor, draft.target)
            sources = dict(actor.field_sources or {})
            new_value = _coerce_correction_value(draft.target, draft.new_value)
            if current == new_value and not (
                draft.sync_source and sources.get(draft.target) != draft.new_source
            ):  # (fork) 值已是目标值, 来源也对
                result.skipped.append(f"{label} 已是目标值")
                continue
            correction = ActorCorrection(
                batch_id=batch_id,
                actor_id=draft.actor_id,
                kind="field",
                target=draft.target,
                old_value={"value": current, "source": sources.get(draft.target)},
                new_value=draft.new_value,
                reason=draft.reason,
                evidence=draft.evidence,
                applied_by=applied_by,
            )
            correction = await _record_once(session, correction)
            await session.flush()
            if correction.id is not None:
                result.ids.append(correction.id)
                result.targets.append(draft.target)
            if draft.target == "overview" and draft.sync_source and isinstance(current, str):
                # (fork) 撤回简介: 对应原文的译文一并清掉 (译文按原文哈希存, 留着会在撤回后仍被当成这位演员的内容)
                stale = await session.get(ActorOverviewTranslation, (draft.actor_id, source_hash(current)))
                if stale is not None:
                    await session.delete(stale)
            setattr(actor, draft.target, new_value)
            if draft.new_source:
                sources[draft.target] = draft.new_source
            elif draft.sync_source:  # (fork)
                sources.pop(draft.target, None)
            actor.field_sources = sources
            actor.updated_at = _utcnow()
            session.add(actor)
        else:
            result.skipped.append(f"{label} 不支持")
            continue
        result.done += 1
    return result


def _mark_reverted(row: ActorCorrection, trusted_site: str | None) -> None:
    row.reverted_at = _utcnow()
    if trusted_site is not None:
        row.evidence = {**(row.evidence or {}), RESTORED_BY_TRUST_KEY: trusted_site}


async def revert_corrections_in_session(
    session: AsyncSession,
    batch_id: str,
    *,
    only_ids: Collection[int] | None = None,
    trusted_site: str | None = None,
) -> ActorCorrectionResult:
    """``revert_actor_corrections`` 的核心: 在调用方已持写锁的会话里还原, 不提交 (调用方与别的写入同一事务)."""
    result = ActorCorrectionResult()
    stmt = (
        select(ActorCorrection)
        .where(col(ActorCorrection.batch_id) == batch_id, col(ActorCorrection.reverted_at).is_(None))
        .order_by(col(ActorCorrection.id).desc())
    )
    if only_ids is not None:
        stmt = stmt.where(col(ActorCorrection.id).in_(list(only_ids)))
    rows = (await session.exec(stmt)).all()
    for row in rows:
        label = f"{row.actor_id}:{row.kind}:{row.target}"
        actor = await session.get(Actor, row.actor_id)
        if actor is None:
            result.skipped.append(f"{label} 演员已不存在")
            continue
        if row.kind == "split":  # (fork)
            from .actor_split import revert_split_in_session

            why, kept = await revert_split_in_session(session, row, actor)
            if why:
                result.skipped.append(f"{label} {why}")
                continue
            if kept:
                result.skipped.append(f"{label} 拆分后改过或锁定的没有放回: {', '.join(kept)}")
        elif row.kind == "unmerge":  # (fork) 撤回合并时撤下的资料页: 放回, 还原即解除「不再采用」
            from .actor_unmerge import revert_unmerge_in_session

            if kept := await revert_unmerge_in_session(session, row, actor):
                result.skipped.append(f"{label} 撤下后改过或锁定的没有放回: {', '.join(kept)}")
        elif row.kind == "relink":  # (fork) 撤别名后改挂的片挂回原处
            from .actor_unmerge import revert_relink_in_session

            if why := await revert_relink_in_session(session, row, actor):
                result.skipped.append(f"{label} {why}")
                continue
        elif row.kind == ALIAS_FILMS_KIND:  # (fork)
            from .alias_reassign import revert_alias_films_in_session

            why, missed = await revert_alias_films_in_session(session, row, actor)
            if why:
                result.skipped.append(f"{label} {why}")
                continue
            if missed:
                result.skipped.append(f"{label} 改认到的那位名下已经没有、没放回: {', '.join(missed)}")
        elif row.kind == "alias":
            name = str(row.old_value)
            taken = (
                await session.exec(
                    select(ActorAlias.id).where(col(ActorAlias.actor_id) == row.actor_id, col(ActorAlias.name) == name)
                )
            ).first()
            if ActorField.ALIASES in locked_fields_of(actor):
                result.skipped.append(f"{label} 别名已锁定")
                continue
            if taken is not None or name == actor.name:
                # 名字已经在了, 等同已还原: 标记处理过, 不再每次重报.
                _mark_reverted(row, trusted_site)
                session.add(row)
                result.skipped.append(f"{label} 名字已存在, 视为已还原")
                continue
            session.add(
                ActorAlias(actor_id=row.actor_id, name=name, position=row.old_position or 0, match_key=match_key(name))
            )
        elif row.kind == "provider_id" and isinstance(row.old_value, dict):  # (fork)
            ids = dict(actor.provider_ids or {})
            if ids.get(row.target) not in (None, row.old_value.get("value")):
                result.skipped.append(f"{label} 编号已被改成别的值")
                continue
            ids[row.target] = str(row.old_value.get("value"))
            actor.provider_ids = ids
            actor.updated_at = _utcnow()
            session.add(actor)
        elif row.kind == "source_url" and isinstance(row.old_value, dict):  # (fork)
            urls = dict(actor.source_urls or {})
            if urls.get(row.target) not in (None, row.old_value.get("value")):
                result.skipped.append(f"{label} 链接已被改成别的值")
                continue
            urls[row.target] = str(row.old_value.get("value"))
            actor.source_urls = urls
            actor.updated_at = _utcnow()
            session.add(actor)
        elif row.kind == "field" and row.target in CORRECTION_FIELDS and isinstance(row.old_value, dict):
            if getattr(actor, row.target) != _coerce_correction_value(row.target, row.new_value):
                result.skipped.append(f"{label} 当前值已不是当时写入的值")
                continue
            old = row.old_value
            setattr(actor, row.target, _coerce_correction_value(row.target, old.get("value")))
            sources = dict(actor.field_sources or {})
            if old.get("source"):
                sources[row.target] = old["source"]
            else:
                sources.pop(row.target, None)
            actor.field_sources = sources
            actor.updated_at = _utcnow()
            session.add(actor)
        else:
            result.skipped.append(f"{label} 不支持")
            continue
        _mark_reverted(row, trusted_site)
        session.add(row)
        result.done += 1
    return result
