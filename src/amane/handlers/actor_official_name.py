"""演员展示名统一成官方现名 (用户 12-16 定「署名用现艺名」): 官方出演者栏 (DMM 带女优编号) 的署名与库里的展示名写法不同时, 改成官方现名, 旧名留作别名.

只在有作品证据时改, 不靠名字相似 (规则见 ``aggregate/official_cast.decide_official_name``). 改名走 ``rename_actor_with_review``: 影片出演者批量改写、
旧名进别名、记一条已自动合并的审核行 (可在审核页撤销). 新名已是另一个演员的展示名时不动, 记一条待审 (可能是同一人的两个实体).
演员的别名被锁、名字被钉住、用户驳回或撤销过这一组名字时不动. 存量: 演员刮削任务每次都会过一遍; 全库补跑用 ``重算演员 (离线)`` 任务.

(fork) ``drop_year_marker``: 展示名末尾的年份括号 (``佐々木玲奈(2013)``, sougouwiki 用出道年份区分同名的人) 在库里没有同名的另一位演员时去掉,
同样走 ``rename_actor_with_review``, 也在演员刮削时过一遍.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime

import structlog

from ..aggregate.actor_second_evidence import trusted_snapshots
from ..aggregate.latest_stage_name import name_usage
from ..aggregate.official_cast import FilmOfficialView, OfficialName, decide_official_name
from ..config.manager import HotSettings
from ..crawlers.actor import ActorMetadata
from ..crawlers.parsing import fold_number
from ..db.actor_person import locked_fields_of
from ..db.models import Actor, FacetDedupSource, FacetKind
from ..db.repo_types import FacetGroupDraft
from ..db.repository import Repository
from ..enums import ActorField, SiteName
from ..parsing.actor_name import split_actor_aliases, year_marked_base
from ..utils.name_key import match_key
from .actor_stage_name import StageNameUpdater
from .actor_work_index import names_unjudgeable, work_index
from .nfo_follow import follow_nfo

logger = structlog.get_logger()

__all__ = ["drop_year_marker", "official_name_of", "official_spelling", "unify_official_name"]


async def official_name_of(repo: Repository, actor_id: int, *, min_films: int = 2) -> OfficialName | None:
    """官方出演者栏给这位演员的现名 (规则见 ``decide_official_name``); 没有或与展示名写法相同时为 ``None``."""
    name, aliases, views = await repo.get_actor_official_views(actor_id)
    known_ids = await repo.get_actor_dmm_ids(actor_id)
    return decide_official_name(name, aliases, views, min_films=min_films, known_ids=known_ids)


def official_spelling(current: str, views: Iterable[FilmOfficialView]) -> OfficialName | None:
    """展示名和她影片官方署名只差字形 (繁简异体、大小写、全半角) 时用官方写法; 官方各片写法不一则不改. 原写法由改名留作别名."""
    found: dict[str, list[str]] = {}
    for view in views:
        for credit, _pid in view.official:
            head = split_actor_aliases(credit)[0] or credit
            if match_key(head) == match_key(current):
                found.setdefault(head, []).append(view.number)
    if len(found) != 1 or current in found:
        return None
    name, films = next(iter(found.items()))
    return OfficialName(name, None, tuple(films), "spelling_variant")


async def _used_later(repo: Repository, actor_id: int, decision: OfficialName) -> bool:
    """(fork, 清单 B-07) 别的名字在更晚的作品上署过: 官方署名不是最近一部的署名, 不能拿它把现名改回旧名 (再版、预售不算)."""
    actor = await repo.get_actor(actor_id)
    if actor is None:
        return False
    if await names_unjudgeable(actor_id=actor_id):
        return True  # 分不出哪个署名最新: 当作别的名字更晚, 不改
    index = await work_index(repo)
    wanted = match_key(decision.name)
    until = datetime.now(tz=UTC).date().isoformat()
    films = {fold_number(number) for number in decision.films}
    ours = max(
        (
            str(release)[:10]
            for number, release, _, _ in await repo.get_library_works()
            if release and fold_number(number) in films and index.reissue(number) is None
        ),
        default="",
    )
    records = await repo.list_actor_identity_records(actor_id)
    snapshots = trusted_snapshots(actor.raw, {r.site: r.status for r in records})
    snapshots.pop(str(SiteName.SOUGOUWIKI), None)
    credits = await repo.get_actor_name_credits(actor_id)
    periods = name_usage(snapshots, None, actor.name, credits, index)
    others = [p.last for p in periods if match_key(p.name) != wanted]
    others += [
        c.release.isoformat()
        for c in credits
        if c.name and match_key(c.name) != wanted and index.reissue(c.number) is None
    ]
    latest = max((day for day in others if day <= until), default="")
    return latest > ours


async def _reverted_by_stage_name(repo: Repository, actor: Actor, new: str) -> bool:
    """(fork, Q289) 改成 ``new`` 之后, 定现名规则 (``StageNameUpdater.latest_name``, 同一次刮削里接着跑) 会不会又改成别的名字."""
    stored = (actor.raw or {}).get(str(SiteName.SOUGOUWIKI))
    try:
        sougouwiki = ActorMetadata.model_validate(stored) if isinstance(stored, dict) else None
    except ValueError:
        sougouwiki = None
    renamed = actor.model_copy(update={"name": new})
    decided = await StageNameUpdater(repo, HotSettings()).latest_name(renamed, sougouwiki)
    return decided is not None and match_key(decided.name) != match_key(new) and year_marked_base(decided.name) != new


async def unify_official_name(
    repo: Repository, actor_id: int, *, min_films: int = 2, sync_nfo: bool = False, enabled: bool = False
) -> OfficialName | None:
    """返回已改成的官方现名 (没改返回 ``None``). ``sync_nfo`` / ``enabled`` 见 ``follow_nfo``."""
    actor = await repo.get_actor(actor_id)
    if actor is None or ActorField.ALIASES in locked_fields_of(actor):
        return None
    name = actor.name
    decision = await official_name_of(repo, actor_id, min_films=min_films)
    if decision is None:  # (fork) 只差字形的用官方写法
        decision = official_spelling(name, (await repo.get_actor_official_views(actor_id))[2])
    if decision is None or await repo.facet_name_pinned(FacetKind.ACTOR, name):
        return None
    if match_key(decision.name) != match_key(name) and await _used_later(repo, actor_id, decision):
        logger.info("official name skipped: not the latest credit", actor_id=actor_id, old=name, new=decision.name)
        return None
    # 用户驳回过、或合并后又撤销的「旧名 + 新名」: 不再改回去 (与 ``add_pending_facet_dedup`` 同一口径)
    wanted = frozenset({name, decision.name})
    if any(wanted <= known for known in await repo.list_facet_dedup_declined(FacetKind.ACTOR)):
        logger.info("official name skipped: declined by user", actor_id=actor_id, old=name, new=decision.name)
        return None
    if match_key(decision.name) != match_key(name) and await _reverted_by_stage_name(repo, actor, decision.name):
        logger.info("official name skipped: stage name rule reverts it", actor_id=actor_id, old=name, new=decision.name)
        return None
    reason = f"官方出演者栏署名为「{decision.name}」({decision.basis}; 影片 {', '.join(decision.films[:5])})"
    draft = FacetGroupDraft(
        kind=FacetKind.ACTOR,
        names=[name, decision.name],
        suggested_canonical=decision.name,
        reason=reason,
        source=FacetDedupSource.RULE,
    )
    renamed = await repo.rename_actor_with_review(actor_id, decision.name, draft)
    if renamed is None:
        await repo.add_pending_facet_dedup(draft)
        logger.info("official name held for review", actor_id=actor_id, old=name, new=decision.name)
        return None
    await follow_nfo(repo, renamed.change, sync_nfo=sync_nfo, enabled=enabled)
    logger.info("actor renamed to official name", actor_id=actor_id, old=name, new=decision.name, basis=decision.basis)
    return decision


async def drop_year_marker(
    repo: Repository, actor_id: int, *, sync_nfo: bool = False, enabled: bool = False
) -> str | None:
    """(fork) 去掉展示名末尾的年份括号, 返回改成的名字 (没改返回 ``None``).

    年份只在库里另有人叫这个名字时才用得上: 括号外的名字已是别的演员的展示名 / 别名 (或比对键相同) 时不动.
    别名被锁、名字被钉住、用户驳回或撤销过这一组名字时也不动. 原写法进别名, 之后带年份的署名仍按别名归到她.
    """
    actor = await repo.get_actor(actor_id)
    if actor is None or ActorField.ALIASES in locked_fields_of(actor):
        return None
    base = year_marked_base(actor.name)
    if base is None or await repo.facet_name_pinned(FacetKind.ACTOR, actor.name):
        return None
    if await repo.find_actors_like_name(base, exclude_id=actor_id):
        return None
    wanted = frozenset({actor.name, base})
    if any(wanted <= known for known in await repo.list_facet_dedup_declined(FacetKind.ACTOR)):
        return None
    draft = FacetGroupDraft(
        kind=FacetKind.ACTOR,
        names=[actor.name, base],
        suggested_canonical=base,
        reason="名字末尾的年份是 sougouwiki 区分同名演员的标记, 库里没有同名的另一位演员, 去掉年份, 原写法留作别名",
        source=FacetDedupSource.RULE,
    )
    renamed = await repo.rename_actor_with_review(actor_id, base, draft)
    if renamed is None:
        return None
    await follow_nfo(repo, renamed.change, sync_nfo=sync_nfo, enabled=enabled)
    logger.info("actor year marker dropped", actor_id=actor_id, old=actor.name, new=base)
    return base
