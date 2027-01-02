"""演员最新艺名: 来源 (sougouwiki) 页面标题里同一人的全部艺名与作品番号, 用来确认同一人、切换展示名、并掉重复的演员.

演员刮削与 ``FACET_DEDUP`` 的存量核对共用. 不调大模型; 一切改动都在 ``facet_dedup_reviews`` 留一条记录:
展示名切换与有足够独立作品佐证的合并记 ``auto_merged`` (可在审核页撤销), 佐证不足的记 ``pending`` 交人工.

佐证只数「独立作品」: 页面列出的作品里, 该演员出演、且页面那位 (本演员, 或展示名 / 别名命中页面标题艺名的其它实体) 没有出演的影片.
多人共演的作品不算, 否则只共演过一部的另一个人也会被认成同一人.

独立作品不足 (``MIN_MERGE_FILMS``) 时再看**第二条独立证据** (``aggregate/actor_second_evidence.py``): 库里已存的、与 sougouwiki 不同站点组的站点快照里,
页面同时列出两边的名字 / 两边在同一个站里站点 id 一致 / 页面作品表列出对方独有的影片, 任一成立且没有反证 (同站 id 不同) 就同样自动合并
(依据写进待审记录的原因, 可在审核页撤销); 没有第二条证据、或有反证的仍交人工.
"""

from collections.abc import Collection, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass

import structlog

from ..aggregate.actor_dup import is_short_kana, is_weak_name, profile_evidence
from ..aggregate.actor_identity import FILL_ONLY, RIVAL_PAGE, SiteStatus  # (fork)
from ..aggregate.actor_identity_rules import has_real_profile
from ..aggregate.actor_pair_settle import (  # (fork)
    PageList,
    PairSide,
    common_names,
    pages_listing_both,
    pages_sharing_id,
    profiles_apart,
    settle_pair,
)
from ..aggregate.actor_second_evidence import (
    PairCast,
    SecondEvidence,
    Side,
    find_second_evidence,
    fold_all,
    gender_contradiction,
    trusted_snapshots,
)
from ..aggregate.actor_split import is_mixed_page
from ..aggregate.latest_stage_name import (  # (fork)
    SOUGOUWIKI_BASIS,
    CurrentName,
    rename_unsupported,
    same_name,
    settle_current_name,
)
from ..aggregate.name_strength import (
    is_generic_name,  # (fork)
    is_given_only,  # (fork)
)
from ..config import HotSettings
from ..crawlers.actor import ActorMetadata
from ..crawlers.parsing import fold_number
from ..db.actor_person import locked_fields_of
from ..db.models import Actor, FacetDedupSource, FacetDedupStatus, FacetKind
from ..db.repo_types import FacetChange, FacetGroupDraft
from ..db.repository import Repository
from ..enums import ActorField, SiteName
from ..parsing.actor_name import split_actor_aliases, year_marked_base
from ..utils.jp_variants import to_standard
from ..utils.name_key import match_key
from .actor_work_index import names_unjudgeable, work_index  # (fork)
from .nfo_follow import follow_nfo

logger = structlog.get_logger()

__all__ = [
    "MIN_MERGE_FILMS",
    "StageNameOutcome",
    "StageNameUpdater",
    "body_of",
    "common_film_count",
    "is_actor_scraped",
]

MIN_MERGE_FILMS = 2
"""自动并入另一个演员至少要有的独立作品数; 不足的进待审."""

UNBACKED_PAGE = "本演员的影片与这一页的作品表对不上 (或页面没列作品、主名又不是她的全名展示名)"
"""(fork) 本演员自己对 sougouwiki 页没有身份证据时记进待审的冲突说明 (``StageNameUpdater.page_backs``; 重审同口径)."""


def common_film_count(library: Iterable[str], listed: Iterable[str]) -> int:
    """两份番号 (按番号规范化后) 的交集大小."""
    return len({fold_number(n) for n in library} & {fold_number(n) for n in listed})


def body_of(actor: Actor) -> dict[str, int]:
    """演员的身高 / 三围 (有值的才给), 比对内容用."""
    values = {"height": actor.height, "bust": actor.bust, "waist": actor.waist, "hip": actor.hip}
    return {key: value for key, value in values.items() if value}


def _with_pages(actor: Actor, pages: Mapping[str, ActorMetadata | None] | None) -> tuple[Actor, Collection[str]]:
    """(fork) ``actor`` 的快照盖上这次取到、还没存库的站点结果, 以及这些站."""
    fresh = {s: meta.model_dump(exclude_none=False) for s, meta in (pages or {}).items() if meta is not None}
    return (actor.model_copy(update={"raw": {**(actor.raw or {}), **fresh}}) if fresh else actor), fresh.keys()


def is_actor_scraped(raw: Mapping[str, object] | None) -> bool:
    """演员的站点快照里有 sougouwiki 以外的站点才算刮削过: 艺名核对只会留下 sougouwiki 快照 (含没找到的), 不顶替档案刮削."""
    return any(site != SiteName.SOUGOUWIKI for site in raw or {})


async def alias_is_shared(repo: Repository, name: str, *, ignore: Collection[str] = ()) -> bool:
    """``name`` 靠别名 (不是展示名) 命中 >=2 个不同演员实体: 多人共用的短名, 单独不能证明是同一人.

    (fork) 重审、艺名合并与「不可信来源回撤」(``handlers/actor_withdraw.py``) 共用这一个口径."""
    key = match_key(name)
    skip = set(ignore)  # 正在比对的这一对本身不算「别人」(甲的别名里收着乙的名字是这一对的事)
    via_alias = [
        a
        for a in await repo.find_actors_like_name(name)
        if a.name != name and match_key(a.name) != key and a.name not in skip
    ]
    return len({a.id for a in via_alias}) >= 2


@dataclass(frozen=True)
class PairCheck:
    """``StageNameUpdater.pair_check`` 的结果."""

    second: SecondEvidence
    hard: list[str]
    """硬冲突 (性别不同 / 名单分列没被推翻); 非空就不自动合并."""
    settled: str | None = None
    """(fork) 库里的材料已说明这一对不构成同一人的证据 (``aggregate/actor_pair_settle.py``): 不提待审, 已有的重审时撤回."""
    listed_apart: str | None = None
    """(fork) ``hard`` 里「出演名单把两人分开列」那一条; 按来源组数另判同片的调用方把它排除."""
    same_page: tuple[str, ...] = ()
    """(fork) 站点把两人列在同一页的站 (``pages_listing_both``); 有就没有 ``settled``."""
    apart_settled: str | None = None
    """(fork) 不看 ``same_page`` 时的 ``settled``: 判这类共有页本身是谁的 (``actor_mixed_pages``) 用, 这一页不能给自己作证."""

    @property
    def note(self) -> str:
        """名单分列被多站别名推翻时的说明 (写进合并理由); 没有分列或没被推翻为空."""
        return self.second.note


@dataclass
class StageNameOutcome:
    renamed: int = 0
    merged: int = 0
    pending: int = 0
    shared_alias_skipped: int = 0
    """页面标题里的艺名只靠多人共用的别名连到另一个演员 (没有全名互列也没有佐证作品), 现行规则不提出待审的对数."""
    no_films_skipped: int = 0
    """一方在库里没有作品 (合并不影响片库), 因而没提出待审的对数 (只作用于 sougouwiki 来源的待审; 资料站 id 核对 ``site_id`` 不走这条)."""
    actor_id: int | None = None
    """处理之后这个人对应的演员 id: 被并进别的演员时是那个演员的 id, 演员不存在时为 ``None``."""


_WITHDRAWN = "撤回自动改名"


class StageNameUpdater:
    def __init__(self, repo: Repository, hot: HotSettings) -> None:
        self._repo = repo
        self._config = hot.facet_dedup

    @property
    def merge_min_films(self) -> int:
        """自动并入至少要有的独立作品数: 默认 ``MIN_MERGE_FILMS``; ``facet_dedup.actor_single_source_min`` 设成更小的正数时取它
        (单一信息源有作品可对照、没有别的来源冲突就可用, 用户 2026-12-18 定; 0 = 关闭, 仍按 ``MIN_MERGE_FILMS``)."""
        single = self._config.actor_single_source_min
        return single if 0 < single < MIN_MERGE_FILMS else MIN_MERGE_FILMS

    def profile_backs(self, meta: ActorMetadata, evidence: int) -> bool:
        """(fork) 单一信息源放宽 (``actor_single_source_min`` 开着) 时, 页面不是占位 (有资料项或头像) 就不再要求独立作品数 (用户 12-18 #9:
        「只有一个信息源, 不是只有名字、没资料没头像查不到作品的占位, 都可以使用, 除非跟其他信息源冲突」); 连接强弱与冲突 (性别 / 名单分列) 照旧要查.
        (审查第 3 轮) 页面列了作品却没有一部是对方的 (``evidence`` 为 0): 资料再全也不算, 照旧要第二条证据."""
        if meta.film_numbers and evidence == 0:
            return False
        return 0 < self._config.actor_single_source_min < MIN_MERGE_FILMS and has_real_profile(meta)

    def single_source_note(self, evidence: int, *, profile: bool = False) -> str:
        """靠单一信息源 (独立作品数低于 ``MIN_MERGE_FILMS``) 合并时写进记录的依据; 够两部的返回空串. ``profile``: 靠页面有资料 / 头像 (不是占位) 放宽的."""
        if evidence >= MIN_MERGE_FILMS:
            return ""
        if profile and evidence < self.merge_min_films:
            return f"单一信息源 sougouwiki: 独立作品 {evidence} 部可对照, 但页面有资料或头像、不是占位, 没有别的来源矛盾 (性别 / 名单分列 / 同站 id)"
        return f"单一信息源 sougouwiki: 独立作品 {evidence} 部可对照 (设置要求至少 {self.merge_min_films} 部), 没有别的来源矛盾 (性别 / 名单分列 / 同站 id)"

    async def films_match(self, actor_id: int, meta: ActorMetadata) -> bool:
        """来源页面的作品与库里该演员的独立作品是否至少有一部相同; 来源没给番号或库里该演员没有影片时无从判断, 视为一致."""
        if not meta.film_numbers:
            return True
        if not await self._repo.get_actor_film_numbers(actor_id):
            return True
        return await self._evidence(actor_id, await self._page_entity_ids(meta), meta.film_numbers) >= 1

    async def apply(self, actor_id: int, meta: ActorMetadata, *, sync_nfo: bool = False) -> StageNameOutcome:
        """切换展示名为最新艺名, 并处理标题里其它艺名对应的别的演员 (独立作品够多并入, 否则待审).

        演员的别名被锁时一概不动 (切换展示名会改别名行). ``sync_nfo``: 用户发起的, 改名 / 合并后同步媒体库的 NFO (``nfo_follow.py``).
        """
        actor = await self._repo.get_actor(actor_id)
        if actor is None:
            return StageNameOutcome()
        outcome = StageNameOutcome(actor_id=actor_id)
        if ActorField.ALIASES in locked_fields_of(actor):
            return outcome
        marks = await self._repo.mixed_actor_pages(actor_id)  # (fork) 拆分时认定的混页不提供名字
        if is_mixed_page(marks, str(SiteName.SOUGOUWIKI), meta.model_dump()):
            return outcome
        listed = meta.film_numbers
        page_ids = await self._page_entity_ids(meta)
        declined = await self._repo.list_facet_dedup_declined(FacetKind.ACTOR)
        # (fork) 自动合并还要本演员自己对这一页有身份证据, 否则只提待审 (3130 Alice 经通用名页的别名链并掉 鈴木ありす)
        unbacked = [] if await self.page_backs(actor, meta) else [UNBACKED_PAGE]
        if (back := await self._withdraw_rename(actor, meta, sync_nfo)) is not None:  # (fork, B-07)
            outcome.renamed += 1
            actor = back
        final = actor.name
        handled: set[int] = set()

        # (fork) 最新艺名先看 avbase 原创作品的署名与资料站主名, 再看 sougouwiki 跳转 (``aggregate/latest_stage_name.py``)
        decided = await self.latest_name(actor, meta)
        current = decided.name if decided is not None else ""
        basis = decided.basis if decided is not None else SOUGOUWIKI_BASIS
        if (
            year_marked_base(current) == actor.name
        ):  # (fork) 跳转到带年份的页面: 年份已在展示名上去掉 (``drop_year_marker``), 不改回去
            current = actor.name
        if (
            current
            and current != actor.name
            and match_key(current) != match_key(actor.name)
            # 只是新旧字体 / 异体字写法不同 (异体字变体命中的页面标题): 不是改名, 不据此切换展示名.
            and to_standard(current) != to_standard(actor.name)
            and not self._declined([actor.name, current], declined)
            and not await self._repo.facet_name_pinned(FacetKind.ACTOR, actor.name)
        ):
            holders = await self._repo.find_actors_like_name(current, exclude_id=actor_id)
            holder = next((a for a in holders if a.name == current), holders[0] if holders else None)
            if holder is None and unbacked and basis == SOUGOUWIKI_BASIS:
                # (fork) 只凭 sougouwiki 改名也要本演员自己对这一页有身份证据 (通用展示名的页面常是同名的另一个人)
                logger.info("actor stage name rename skipped: page not backed", actor_id=actor_id, current=current)
            elif holder is None:
                renamed = await self._repo.rename_actor_with_review(
                    actor_id, current, self._draft([actor.name, current], basis, current)
                )
                if renamed is not None:
                    final = current
                    outcome.renamed += 1
                    await self._follow_nfo(renamed.change, sync_nfo)
            else:
                assert holder.id is not None
                handled.add(holder.id)
                if not self._declined([actor.name, holder.name], declined):
                    reason = f"{basis}已是另一个演员的名字"
                    own_evidence = await self._evidence(holder.id, page_ids, listed, self._title_names(meta))
                    check = await self.pair_check(actor_id, holder.id)
                    conflict = [*check.hard, *([] if check.second.strong else unbacked)]
                    # 先看连接强弱 (与重审同口径: 弱连接不提也不并), 再看冲突
                    need = self.merge_min_films
                    backed = self.profile_backs(meta, own_evidence)
                    skip = (  # 弱连接 (多人共用的短别名) 照旧不提也不并: 单一信息源放宽的只是作品数, 不是连接强弱
                        own_evidence < MIN_MERGE_FILMS
                        and await self._link_weakness(holder, meta, own_evidence, actor.name) is not None
                    ) or (unbacked and is_generic_name(actor.name) and not check.second.strong)  # (fork)
                    # (fork, Q273) 规则定出的现名就是另一位的展示名 (全名): 不能因为没有 sougouwiki 页可作连接就什么都不记, 提待审交人
                    held_by_rule = (
                        skip
                        and basis != SOUGOUWIKI_BASIS
                        and match_key(holder.name) == match_key(current)
                        and not is_generic_name(current)
                        and not is_short_kana(current)
                    )
                    if skip:
                        reason = ""
                    elif conflict:
                        reason = ""  # 有冲突 (性别不同 / 名单分开列): 不自动合并, 提待审交人工
                    elif own_evidence < need and not backed:
                        second = check.second
                        reason = f"{reason}; 第二条独立证据: {second.summary()}" if second.ok else ""
                    elif note := check.note:
                        reason = f"{reason}; {note}"
                        if single := self.single_source_note(own_evidence, profile=backed):
                            reason = f"{reason}; {single}"
                    elif single := self.single_source_note(own_evidence, profile=backed):
                        reason = f"{reason}; {single}"
                    if skip and not held_by_rule:
                        outcome.shared_alias_skipped += 1
                    elif reason:
                        merged = await self._repo.merge_facet_group(
                            FacetKind.ACTOR,
                            [actor.name, holder.name],
                            current,
                            review=(
                                self._draft([actor.name, holder.name], reason, current),
                                FacetDedupStatus.AUTO_MERGED,
                            ),
                        )
                        if merged is not None:
                            final = current
                            outcome.merged += 1
                            # (fork) 本演员影片更多时留下的是本演员那一行 (改名), 不一定是 ``holder``: 按标准名查现存的 id
                            [survivor] = await self._repo.get_actors_by_names([current])
                            assert survivor.id is not None
                            outcome.actor_id = survivor.id
                            if not page_ids.isdisjoint((actor_id, holder.id)):  # 页面那位合并后的 id 仍算页面那位
                                page_ids.add(survivor.id)
                            await self._follow_nfo(merged.change, sync_nfo)
                    else:
                        await self._add_pending(
                            outcome, [actor.name, holder.name], check.hard if held_by_rule else conflict
                        )

        for name in dict.fromkeys([meta.name or "", *meta.aliases]):
            if not name:
                continue
            for other in await self._repo.find_actors_like_name(name, exclude_id=outcome.actor_id):
                assert other.id is not None
                if other.id in handled or other.id == actor_id:
                    continue
                handled.add(other.id)
                if self._declined([final, other.name], declined):
                    continue
                evidence = await self._evidence(other.id, page_ids, listed, self._title_names(meta))
                # (fork) 本演员可能已并进别人、原 id 那一行删掉了: 硬反证要对现存的那一条查
                assert outcome.actor_id is not None
                check = await self.pair_check(outcome.actor_id, other.id)
                conflict = [*check.hard, *([] if check.second.strong else unbacked)]
                if conflict:  # 有冲突 (性别不同 / 名单分开列): 不自动合并, 提待审交人工 (连接可靠时才提)
                    # (fork) 通用名搜到、又没有她的片的页面多半是同名的另一个人: 不提
                    generic = bool(unbacked) and is_generic_name(actor.name) and not check.second.strong
                    if not generic and await self._link_is_sound(other, meta, evidence, final):
                        await self._add_pending(outcome, [final, other.name], conflict)
                    else:
                        outcome.shared_alias_skipped += 1
                    continue
                backed = self.profile_backs(meta, evidence)
                reason = (
                    "sougouwiki 标题里的另一个艺名, 两边有足够的独立作品相同"
                    if evidence >= self.merge_min_films or backed
                    else ""
                )
                if reason and (note := check.note):
                    reason = f"{reason}; {note}"
                if reason and (single := self.single_source_note(evidence, profile=backed)):
                    # 单一信息源放宽的只是作品数: 多人共用的短别名连接仍不算身份连接
                    reason = f"{reason}; {single}" if await self._link_is_sound(other, meta, evidence) else ""
                sound = bool(reason) or await self._link_is_sound(
                    other, meta, evidence
                )  # (fork) 多人共用的短别名单独不算身份连接
                if sound and not reason:
                    second = check.second
                    if second.ok:
                        reason = f"sougouwiki 标题里的另一个艺名, 独立作品 {evidence} 部, 另有第二条独立证据: {second.summary()}"
                if reason:
                    canonical = self._merged_name(final, other.name, meta)
                    merged = await self._repo.merge_facet_group(
                        FacetKind.ACTOR,
                        [final, other.name],
                        canonical,
                        review=(
                            self._draft([final, other.name], reason, canonical),
                            FacetDedupStatus.AUTO_MERGED,
                        ),
                    )
                    if merged is not None:
                        outcome.merged += 1
                        if canonical != final:  # 并进了对方 (它的名字留下), 之后这个人就是对方那条
                            final, outcome.actor_id = canonical, other.id
                        await self._follow_nfo(merged.change, sync_nfo)
                elif sound:
                    await self._add_pending(outcome, [final, other.name])
                else:
                    outcome.shared_alias_skipped += 1
                    logger.debug(
                        "stage name pair skipped: only linked by a shared alias",
                        actor_id=actor_id,
                        other=other.name,
                        evidence=evidence,
                    )
        logger.info(
            "actor stage name applied",
            actor_id=actor_id,
            final=final,
            renamed=outcome.renamed,
            merged=outcome.merged,
            pending=outcome.pending,
            shared_alias_skipped=outcome.shared_alias_skipped,
            no_films_skipped=outcome.no_films_skipped,  # (fork) 一方没有作品而没进待审的配对, 不记的话日志看着像什么都没做
        )
        return outcome

    async def _withdraw_rename(self, actor: Actor, meta: ActorMetadata, sync_nfo: bool) -> Actor | None:
        """(fork, B-07) 程序按单人作品时间自动改过的现名, 从改名前的名字用现行完整规则重算算不到它、
        且说得出它错在哪 (``rename_unsupported``) 时改回原名.
        撤回过一次的不再撤 (含用户撤销了撤回的); 原名被别的演员占着、名字被钉住、作品索引读不到的不动."""
        assert actor.id is not None
        rows = await self._repo.list_actor_renames(actor.name)
        renames = [
            r
            for r in rows
            if r.status is FacetDedupStatus.AUTO_MERGED
            and r.decided_canonical == actor.name
            and len(r.names) == 2
            and r.names[1] == actor.name != r.names[0]
            and "单人作品 (含素人)" in r.reason  # 只撤按单人作品时间改的
        ]
        if (
            not renames
            or any(r.reason.startswith(_WITHDRAWN) for r in rows)
            or await self._repo.facet_name_pinned(FacetKind.ACTOR, actor.name)
            or await names_unjudgeable(actor_id=actor.id)
        ):
            return None
        old = max(renames, key=lambda r: r.id or 0).names[0]
        settled = await self._settle_from(actor, meta, old)
        if settled is not None and same_name(settled.name, actor.name):
            return None
        if await self._repo.find_actors_like_name(old, exclude_id=actor.id):
            return None
        records = await self._repo.list_actor_identity_records(actor.id)
        why = rename_unsupported(
            actor.name,
            old,
            trusted_snapshots(actor.raw, {r.site: r.status for r in records}),
            meta,
            await self._repo.get_actor_name_credits(actor.id),
            await work_index(self._repo),
            {r.site for r in records if r.detail.get(FILL_ONLY)},
        )
        if why is None:
            return None
        draft = self._draft([actor.name, old], f"{_WITHDRAWN}: {why}", old)
        renamed = await self._repo.rename_actor_with_review(actor.id, old, draft)
        if renamed is None:
            return None
        logger.info("actor stage name rename withdrawn", actor_id=actor.id, name=actor.name, restored=old)
        await self._follow_nfo(renamed.change, sync_nfo)
        return await self._repo.get_actor(actor.id)

    async def latest_name(self, actor: Actor, meta: ActorMetadata | None) -> CurrentName | None:
        """(fork) 这位演员的最新艺名与依据: 库里身份可信的站点快照 (与第二条独立证据同一口径, ``trusted_snapshots``) 加这次的 sougouwiki 结果,
        按 ``aggregate/latest_stage_name.py`` 的顺序定, 算到不动为止 (含官方出演者栏署名的护栏与库里影片的署名).
        作品索引读不到时不定 (``None``, 保持现名)."""
        assert actor.id is not None
        if await names_unjudgeable(actor_id=actor.id):
            return None
        return await self._settle_from(actor, meta, actor.name)

    async def _settle_from(self, actor: Actor, meta: ActorMetadata | None, display: str) -> CurrentName | None:
        """(fork) 以 ``display`` 为展示名按现行规则算到不动的最新艺名."""
        assert actor.id is not None
        records = await self._repo.list_actor_identity_records(actor.id)
        _, _, views = await self._repo.get_actor_official_views(actor.id)
        credited = [
            name
            for view in views
            for official, _ in view.official
            for name in (official, *split_actor_aliases(official)[1])
        ]
        return settle_current_name(
            trusted_snapshots(actor.raw, {r.site: r.status for r in records}),
            meta,
            display,
            credited,
            await self._repo.get_actor_name_credits(actor.id),
            {r.site for r in records if r.detail.get(FILL_ONLY)},
            await work_index(self._repo),
        )

    async def page_backs(self, actor: Actor, meta: ActorMetadata) -> bool:
        """(fork) 本演员自己对这一页有身份证据: 页面作品与她的影片至少重合一部; 页面没列作品时, 主名就是她的展示名且不是通用名 (``is_generic_name``) 也算.
        没有时这一页带出的合并只提待审 (``UNBACKED_PAGE``). (审查第 3 轮) 页面列了作品却与她零重合, 主名是全名也不算: 可能是同名的另一个人."""
        assert actor.id is not None
        if meta.film_numbers:
            films = await self._repo.get_actor_film_numbers(actor.id)
            return common_film_count(films, meta.film_numbers) >= 1
        return bool(meta.name) and match_key(meta.name) == match_key(actor.name) and not is_generic_name(actor.name)

    def _merged_name(self, final: str, other: str, meta: ActorMetadata) -> str:
        """(fork) 合并后的展示名: 本演员的名字是通用名、而对方的名字是页面标题里的全名时取对方的, 否则取本演员的."""
        titled = {match_key(n) for n in self._title_names(meta)}
        if is_generic_name(final) and not is_generic_name(other) and match_key(other) in titled:
            return other
        return final

    @staticmethod
    def _declined(names: list[str], declined: Iterable[frozenset[str]]) -> bool:
        """用户判过不是同一个、或合并后又撤销的名字集合: 不再改名也不再合并 (与 ``add_pending_facet_dedup`` 同一口径)."""
        wanted = frozenset(names)
        return any(wanted <= known for known in declined)

    @staticmethod
    def _title_names(meta: ActorMetadata) -> list[str]:
        return list(dict.fromkeys(n.strip() for n in (meta.name, *meta.aliases, meta.current_name) if n and n.strip()))

    async def entity_ids_named(self, names: Iterable[str]) -> set[int]:
        """库里展示名或别名命中 ``names`` 里任一名字的演员实体 (选名字的规则见 ``aggregate.actor_identity.page_entity_names``)."""
        ids: set[int] = set()
        for name in names:
            ids.update(a.id for a in await self._repo.find_actors_like_name(name) if a.id is not None)
        return ids

    async def _page_entity_ids(self, meta: ActorMetadata) -> set[int]:
        """库里与页面那位对应的演员实体: 展示名或别名命中标题里任一艺名的."""
        ids: set[int] = set()
        for name in self._title_names(meta):
            ids.update(a.id for a in await self._repo.find_actors_like_name(name) if a.id is not None)
        return ids

    async def _evidence(
        self, actor_id: int, page_ids: Collection[int], listed: Iterable[str], titles: Collection[str] = ()
    ) -> int:
        """页面列出的作品里, 该演员出演而页面那位 (``page_ids`` 里别的实体) 没出演的影片数.
        (fork) ``titles``: 页面标题里的艺名. 给了时, 来源只署这些名字、不署该演员任何名字的片不算 (错挂在她名下的)."""
        solo = await self._repo.get_actor_solo_film_numbers(actor_id, [*page_ids])
        if titles:
            wrong = await self._repo.films_naming_only(actor_id, titles)
            solo = [n for n in solo if fold_number(n) not in wrong]
        return common_film_count(solo, listed)

    async def two_official_records(self, names: Sequence[str]) -> str | None:
        """(fork) 见 ``Repository.two_official_records`` (演员重复核对任务用)."""
        return await self._repo.two_official_records(names)

    async def _side(self, actor: Actor, fresh: Collection[str] = (), *, other: Actor | None = None) -> Side:
        """第二条证据用的一方材料: 可信的其它站快照、库里影片、有作品重合的站. ``fresh``: 这次刚取到的站, 还没有判定记录的先算可信."""
        assert actor.id is not None
        records = await self._repo.list_actor_identity_records(actor.id)
        statuses = dict.fromkeys(fresh, SiteStatus.ACCEPTED.value) | {r.site: r.status for r in records}
        confirmed = frozenset(r.site for r in records if r.common_films >= 1)
        films = fold_all(await self._repo.get_actor_film_numbers(actor.id))
        if other is not None:  # (fork) 挂在她名下、来源只署对方名字的片不算她的
            assert other.id is not None
            names = [other.name, *await self._repo.get_actor_aliases(other.id)]
            films -= fold_all(await self._repo.films_naming_only(actor.id, names))
        fill = {r.site for r in records if r.detail.get(FILL_ONLY)}  # 只填空的页不当同一人的证据
        pages = trusted_snapshots(actor.raw, statuses, fill)
        return Side(actor.name, pages, films, confirmed, str(actor.gender.value))

    async def pair_context(self, first_id: int, second_id: int) -> PairCast:
        """出演名单把两人分开列的番号 / 库里挂多名演员的番号 / 多个来源都分开列的番号; 一次取好, 反证与第二条证据共用."""
        return await self._repo.get_pair_cast_context(first_id, second_id)

    async def pair_check(
        self, first_id: int, second_id: int, *, pages: Mapping[str, ActorMetadata | None] | None = None
    ) -> PairCheck:
        """一对演员的第二条证据与硬反证 (性别 / 名单分列), 只取一次出演名单、只算一次第二条证据, 调用方按需取用.
        ``pages``: 前一位正在刮削时, 这次取到、还没存库的站点结果 (盖在库里的快照上)."""
        first, second = await self._repo.get_actor(first_id), await self._repo.get_actor(second_id)
        if first is None or second is None:
            return PairCheck(SecondEvidence(), [])
        first, fresh = _with_pages(first, pages)
        ctx = await self.pair_context(first_id, second_id)
        side_a = await self._side(first, fresh, other=second)  # (fork) 错挂片不当证据
        side_b = await self._side(second, other=first)
        weak = await self.weak_names(first.name, second.name)
        close, far = profile_evidence(None, body_of(first), None, body_of(second))
        evidence = find_second_evidence(
            side_a,
            side_b,
            weak_names=weak,
            apart=ctx.apart,
            multi_cast=ctx.multi,
            apart_hard=ctx.hard,
            far=far,
            close=close,
        )
        hard: list[str] = []
        if (g := gender_contradiction(side_a, side_b)) is not None:
            hard.append(g)
        apart: str | None = None
        if ctx.apart and not evidence.note:  # 名单分列是软反证, 被多站别名推翻 (note) 才放行; 多个来源都分列则推翻不了
            apart = f"出演名单把两人分开列 ({len(ctx.apart)} 部, 例 {min(ctx.apart)})"
            hard.append(apart)
        # (fork) 两条官方记录 (DMM 女优编号不同、资料站各有条目) 只进待审, 不自动合并
        if (two := await self._repo.two_official_records([first.name, second.name])) is not None:
            hard.append(two)
        held = (await self._held_pages(first), await self._held_pages(second))
        same = tuple(pages_listing_both(side_a, side_b, held, weak_names=weak))
        settled, apart_settled = await self._settled(first, second, side_a, side_b, evidence, weak, far, same)
        return PairCheck(evidence, hard, settled, apart, same_page=same, apart_settled=apart_settled)

    async def _held_pages(self, actor: Actor) -> dict[str, ActorMetadata]:
        """(fork) 她手里的站点快照 (``Actor.raw``), 作品比对判定不是她的 (``foreign``) 不算."""
        assert actor.id is not None
        foreign = {r.site for r in await self._repo.list_actor_identity_records(actor.id) if r.status == "foreign"}
        found: dict[str, ActorMetadata] = {}
        for site, payload in (actor.raw or {}).items():
            if site not in foreign and isinstance(payload, dict):
                with suppress(ValueError):  # 旧快照解析不出就当没有
                    found[site] = ActorMetadata.model_validate(payload)
        return found

    async def weak_names(self, first: str, second: str) -> list[str]:
        """(fork) 一对展示名里的弱名 (短假名 / 多人共用 / 太短或不含汉字假名)."""
        pair = (first, second)
        return [
            n for n in pair if is_weak_name(n) or is_short_kana(n) or await alias_is_shared(self._repo, n, ignore=pair)
        ]

    @property
    def auto_merge(self) -> bool:
        """(fork) 「自动合并」设置开着."""
        return self._config.auto_merge

    async def _settled(
        self,
        first: Actor,
        second: Actor,
        side_a: Side,
        side_b: Side,
        evidence: SecondEvidence,
        weak: Collection[str],
        far: Collection[str],
        same_page: Collection[str] = (),
    ) -> tuple[str | None, str | None]:
        """(fork) 按库里已有的材料看这一对是不是不构成同一人的证据 (``settle_pair``); 返回看 ``same_page`` 与不看它的两个结论."""
        if why := profiles_apart((await self._held_pages(first), await self._held_pages(second))):  # (fork, Q569)
            return why, why
        a, b = await self._pair_side(first, side_a), await self._pair_side(second, side_b)
        pair = (a.name, b.name)
        shared = [n for n in common_names(a, b) if await alias_is_shared(self._repo, n, ignore=pair)]
        apart = settle_pair(a, b, evidence, shared=shared, far=far, weak_names=weak)
        return settle_pair(a, b, evidence, shared=shared, far=far, weak_names=weak, same_page=same_page), apart

    async def _pair_side(self, actor: Actor, side: Side) -> PairSide:
        assert actor.id is not None
        pages = dict(side.snapshots)
        records = await self._repo.list_actor_identity_records(actor.id)
        site = str(SiteName.SOUGOUWIKI)
        if any(r.site == site and r.status == SiteStatus.ACCEPTED and not r.detail.get(FILL_ONLY) for r in records):
            with suppress(ValueError):  # 旧快照解析不出就当没有
                pages[site] = ActorMetadata.model_validate((actor.raw or {}).get(site))
        listed = [n for m in pages.values() for n in (m.name, m.current_name, *m.aliases) if n]
        return PairSide(
            actor.name,
            tuple(dict.fromkeys([*await self._repo.get_actor_aliases(actor.id), *listed])),
            side.films,
            tuple(
                PageList(
                    key,
                    frozenset(match_key(n) for n in (m.name, m.current_name, *m.aliases) if n),
                    fold_all(m.film_numbers),
                    m.source_url or "",
                )
                for key, m in pages.items()
            ),
        )

    async def known_films(
        self, actor_id: int, *, skip: str, pages: Mapping[str, ActorMetadata | None] | None = None
    ) -> frozenset[str]:
        """(fork) 库里影片与各站采信页面 (``skip`` 除外) 的作品表合起来 (折叠后的番号). ``pages`` 同 ``pair_check``."""
        actor = await self._repo.get_actor(actor_id)
        if actor is None:
            return frozenset()
        actor, fresh = _with_pages(actor, pages)
        side = await self._pair_side(actor, await self._side(actor, fresh))
        return side.films.union(*(page.films for page in side.pages if page.site != skip))

    async def settled_names(self, names: Sequence[str]) -> str | None:
        """(fork) ``pair_check`` 的 ``settled``, 按两个展示名查; 不是正好两位在库的演员时为 ``None``. 提待审的各处写之前先问这里."""
        ids = [a.id for a in await self._repo.get_actors_by_names(list(names)) if a.id is not None]
        return (await self.pair_check(ids[0], ids[1])).settled if len(ids) == 2 else None

    async def shared_id_sites(self, names: Sequence[str]) -> list[str]:
        """(fork, Q328) 两位在库的演员手里的快照给着同一个站点编号 (``pages_sharing_id``)、且一方那页因合并审核未结而挂起
        (身份记录 ``held`` 带 ``RIVAL_PAGE``) 的站; 不是正好两位时为空. 因别的原因没用上的页 (已判给对方) 不算."""
        actors = await self._repo.get_actors_by_names(list(names))
        if len(actors) != 2:
            return []
        held = (await self._held_pages(actors[0]), await self._held_pages(actors[1]))
        waiting = {
            r.site
            for a in actors
            if a.id is not None
            for r in await self._repo.list_actor_identity_records(a.id)
            if r.status == SiteStatus.HELD and r.detail.get(RIVAL_PAGE)
        }
        return [site for site in pages_sharing_id(held) if site in waiting]

    async def second_evidence(self, first_id: int, second_id: int) -> SecondEvidence:
        """两个演员之间的第二条独立证据 (只读库里已存的快照, 不联网); 演员不存在时为空."""
        return (await self.pair_check(first_id, second_id)).second

    async def hard_contradictions(self, first_id: int, second_id: int) -> list[str]:
        """不论独立作品够不够都不能自动合并的冲突 (交人工): 性别不同; 某个来源的出演名单把两人分开列且没被多站别名推翻
        (名单分列是软反证, 见 ``find_second_evidence``)."""
        return (await self.pair_check(first_id, second_id)).hard

    @staticmethod
    def _draft(names: list[str], reason: str, canonical: str) -> FacetGroupDraft:
        return FacetGroupDraft(
            kind=FacetKind.ACTOR,
            names=names,
            suggested_canonical=canonical,
            reason=reason,
            source=FacetDedupSource.SOUGOUWIKI,
        )

    async def has_no_films(self, names: list[str]) -> list[str]:
        """名字对应的演员里在库里一部作品都没有的 (合并对片库没有影响, 不值得请人看); 查不到演员的名字不算."""
        return [
            actor.name
            for actor in await self._repo.get_actors_by_names(names)
            if actor.id is not None and not await self._repo.get_actor_film_numbers(actor.id)
        ]

    async def _add_pending(self, outcome: StageNameOutcome, names: list[str], conflict: Sequence[str] = ()) -> None:
        if empty := await self.has_no_films(names):  # 第六批 D 路: 一方在库里 0 部作品, 合并不影响片库
            outcome.no_films_skipped += 1
            logger.info("actor facet dedup skipped: no films", names=names, no_films=empty)
            return
        if (settled := await self.settled_names(names)) is not None:  # (fork)
            logger.info("actor facet dedup skipped: settled", names=names, reason=settled)
            return
        why = f"有冲突: {'; '.join(conflict)}" if conflict else "独立作品不足以确认是同一人"
        draft = self._draft(names, f"sougouwiki 标题里的另一个艺名, 但{why}, 需要人工确认", names[0])
        if await self._repo.add_pending_facet_dedup(draft) is not None:
            outcome.pending += 1

    async def _follow_nfo(self, change: FacetChange, sync_nfo: bool) -> None:
        await follow_nfo(self._repo, change, sync_nfo=sync_nfo, enabled=self._config.sync_nfo)

    async def _alias_is_shared(self, name: str, ignore: Collection[str] = ()) -> bool:
        return await alias_is_shared(self._repo, name, ignore=ignore)

    async def _link_is_sound(
        self, other: Actor, meta: ActorMetadata, evidence: int, owner_name: str | None = None
    ) -> bool:
        """页面标题与 ``other`` 之间有可靠的身份连接 (生成待审与重审共用同一口径); 理由见 ``link_weakness``."""
        return await self._link_weakness(other, meta, evidence, owner_name) is None

    async def _link_weakness(
        self, other: Actor, meta: ActorMetadata, evidence: int, owner_name: str | None = None
    ) -> str | None:
        """连接不可靠的理由 (可靠时为 ``None``).

        先看连到 ``other`` 的标题艺名本身 (第六批 D 路): 靠别名命中且全是只有名没有姓的短假名 (``is_short_kana``; 标题艺名就是展示名本身的不适用), 或是多人共用的别名
        (``alias_is_shared``) 时, 即使有一部独立作品也不算同一人的证据. 否则: 连接 = 独立作品佐证至少一部; 或页面标题里列的某个艺名就是
        ``other`` 的展示名 (全名互列); 或命中 ``other`` 的别名不是多人共用的. 只靠多人共用的别名 (例: さやか 有十位演员挂着) 且没有佐证作品时不算.
        """
        pair = [
            n for n in (other.name, owner_name) if n
        ]  # 这一对本身互相挂着对方的别名, 不算「多人共用」; 别的实体照算
        hit = [
            name
            for name in self._title_names(meta)
            if any(a.id == other.id for a in await self._repo.find_actors_like_name(name))
        ]
        if hit:
            pair_keys = {match_key(x) for x in pair}
            # 只有「名字就是这一对的展示名」时才排除这一对 (互相挂着对方的名字); 页面里别的别名照常按多人共用算
            shared = [n for n in hit if await self._alias_is_shared(n, pair if match_key(n) in pair_keys else ())]
            own = match_key(other.name)
            # 页面主名 / 现名就是 other 的展示名 (つぼみ、みひろ 这类展示名本身就是短假名的演员): 不是靠别名命中, 短假名规则不适用
            # (页面只把它列在别名里的仍按别名算)
            mains = {match_key(n) for n in (meta.name, meta.current_name) if n}
            by_display = [n for n in hit if match_key(n) == own and match_key(n) in mains and n not in shared]
            if not by_display:
                if all(n in shared for n in hit):
                    return f"只靠多人共用的别名 ({'、'.join(hit)}) 连到 {other.name}, 不算同一人的证据"
                if all(n in shared or is_short_kana(n) for n in hit):
                    return f"只靠只有名没有姓的短假名 ({'、'.join(hit)}) 连到 {other.name}, 不算同一人的证据"
        if evidence >= 1:
            return None
        for name in self._title_names(meta):
            if other.name == name or match_key(other.name) == match_key(name):
                return None
            holders = {a.id for a in await self._repo.find_actors_like_name(name)}
            if other.id in holders and not await self._alias_is_shared(
                name, pair if match_key(name) in {match_key(x) for x in pair} else ()
            ):
                return None
        return f"只靠多人共用的别名连到 {other.name}, 没有全名互列 / 佐证作品, 现行规则不会据此提出合并"

    async def cast_link_weakness(self, other: Actor, meta: ActorMetadata, owner_name: str) -> str | None:
        """(fork) 影片侧证据采信的页面 (``cast_name`` 待审) 连到 ``other`` 的连接不可靠的理由.

        比 ``link_weakness`` 多一条: 连到对方的全是单独一个名的写法, 罗马字也算 (``is_given_only``: 页面别名栏里的 ``Kaori`` 撞上展示名 KAORI 的
        另一位). 百科标题是编者写明「又名」的, 不套这一条. 页面主名 / 现名就是对方展示名的不算靠别名连上."""
        mains = {match_key(n) for n in (meta.name, meta.current_name) if n}
        if match_key(other.name) not in mains:
            hit = [
                n
                for n in self._title_names(meta)
                if any(a.id == other.id for a in await self._repo.find_actors_like_name(n))
            ]
            pair = (other.name, owner_name)
            keys = {match_key(n) for n in pair}
            strong = [
                n
                for n in hit
                if not is_given_only(n) and not await self._alias_is_shared(n, pair if match_key(n) in keys else ())
            ]
            if hit and not strong:
                return f"只靠单独一个名或多人共用的写法 ({'、'.join(hit)}) 连到 {other.name}, 不算同一人的证据"
        return await self._link_weakness(other, meta, 0, owner_name)

    # (fork) 重审 (``reviews.rejudge``) 复用的判定口径: 公开别名, 不另写一份规则.
    page_entity_ids = _page_entity_ids
    evidence = _evidence
    is_declined = _declined
    link_is_sound = _link_is_sound
    link_weakness = _link_weakness
    title_names = _title_names
