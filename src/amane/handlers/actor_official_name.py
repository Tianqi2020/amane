"""演员展示名统一成官方现名 (用户 12-16 定「署名用现艺名」): 官方出演者栏 (DMM 带女优编号) 的署名与库里的展示名写法不同时, 改成官方现名, 旧名留作别名.

只在有作品证据时改, 不靠名字相似 (规则见 ``aggregate/official_cast.decide_official_name``). 改名走 ``rename_actor_with_review``: 影片出演者批量改写、
旧名进别名、记一条已自动合并的审核行 (可在审核页撤销). 新名已是另一个演员的展示名时不动, 记一条待审 (可能是同一人的两个实体).
演员的别名被锁、名字被钉住、用户驳回或撤销过这一组名字时不动. 存量: 演员刮削任务每次都会过一遍; 全库补跑用 ``重算演员 (离线)`` 任务.

(fork) ``drop_year_marker``: 展示名末尾的年份括号 (``佐々木玲奈(2013)``, sougouwiki 用出道年份区分同名的人) 在库里没有同名的另一位演员时去掉,
同样走 ``rename_actor_with_review``, 也在演员刮削时过一遍.
"""

from __future__ import annotations

import structlog

from ..aggregate.current_name import CurrentName, PageNames, decide_current_name
from ..aggregate.official_cast import OfficialName, decide_official_name
from ..db.actor_person import locked_fields_of
from ..db.models import FacetDedupSource, FacetKind
from ..db.repo_types import FacetGroupDraft
from ..db.repository import Repository
from ..enums import ActorField
from ..parsing.actor_name import split_actor_aliases, year_marked_base

logger = structlog.get_logger()

__all__ = ["drop_year_marker", "unify_current_name", "unify_official_name"]


async def unify_official_name(repo: Repository, actor_id: int, *, min_films: int = 2) -> OfficialName | None:
    """返回已改成的官方现名 (没改返回 ``None``)."""
    actor = await repo.get_actor(actor_id)
    if actor is None or ActorField.ALIASES in locked_fields_of(actor):
        return None
    name, aliases, views = await repo.get_actor_official_views(actor_id)
    known_ids = (await repo.get_actor_site_ids(actor_id)).get("dmm", set())
    decision = decide_official_name(name, aliases, views, min_films=min_films, known_ids=known_ids)
    if decision is None or await repo.facet_name_pinned(FacetKind.ACTOR, name):
        return None
    # 用户驳回过、或合并后又撤销的「旧名 + 新名」: 不再改回去 (与 ``add_pending_facet_dedup`` 同一口径)
    wanted = frozenset({name, decision.name})
    if any(wanted <= known for known in await repo.list_facet_dedup_declined(FacetKind.ACTOR)):
        logger.info("official name skipped: declined by user", actor_id=actor_id, old=name, new=decision.name)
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
    logger.info("actor renamed to official name", actor_id=actor_id, old=name, new=decision.name, basis=decision.basis)
    return decision


async def unify_current_name(repo: Repository, actor_id: int) -> CurrentName | None:
    """(fork, 用户 12-20) 展示名是旧艺名、两个人物资料站 (minnano / avbase) 页面都写着现名时改成现名 (``aggregate/current_name.py``). 返回改成的现名, 没改返回 ``None``.

    走 ``rename_actor_with_review``, 与官方现名同一套: 旧名进别名、影片出演者批量改写、记一条已自动合并的审核行 (可在审核页撤销); 别名被锁、名字被钉住、
    用户驳回或撤销过这一组名字时不动; 新名已是另一个演员的展示名时记待审 (可能是同一人的两个实体). 存量: 演员刮削每次都过一遍, 全库用「重算演员 (离线)」任务补跑.
    """
    actor = await repo.get_actor(actor_id)
    if actor is None or ActorField.ALIASES in locked_fields_of(actor):
        return None
    pages = {
        site: PageNames(str(snapshot.get("name") or ""), tuple(str(a) for a in snapshot.get("aliases") or ()))
        for site, snapshot in (actor.raw or {}).items()
        if isinstance(snapshot, dict)
    }
    if not pages:
        return None
    records = await repo.list_actor_identity_records(actor_id)
    accepted = {record.site for record in records if record.status == "accepted"}
    _, _, views = await repo.get_actor_official_views(actor_id)
    credited = [
        name
        for view in views
        for official, _ in view.official
        for name in (official, *split_actor_aliases(official)[1])
    ]
    decision = decide_current_name(actor.name, pages, accepted, credited)
    if decision is None or await repo.facet_name_pinned(FacetKind.ACTOR, actor.name):
        return None
    wanted = frozenset({actor.name, decision.name})
    if any(wanted <= known for known in await repo.list_facet_dedup_declined(FacetKind.ACTOR)):
        logger.info("current name skipped: declined by user", actor_id=actor_id, old=actor.name, new=decision.name)
        return None
    draft = FacetGroupDraft(
        kind=FacetKind.ACTOR,
        names=[actor.name, decision.name],
        suggested_canonical=decision.name,
        reason=f"人物资料站的现艺名为「{decision.name}」({decision.basis}; 官方出演者栏没有署原展示名)",
        source=FacetDedupSource.RULE,
    )
    if await repo.rename_actor_with_review(actor_id, decision.name, draft) is None:
        await repo.add_pending_facet_dedup(draft)
        logger.info("current name held for review", actor_id=actor_id, old=actor.name, new=decision.name)
        return None
    logger.info("actor renamed to current name", actor_id=actor_id, old=actor.name, new=decision.name)
    return decision


async def drop_year_marker(repo: Repository, actor_id: int) -> str | None:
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
    if await repo.rename_actor_with_review(actor_id, base, draft) is None:
        return None
    logger.info("actor year marker dropped", actor_id=actor_id, old=actor.name, new=base)
    return base
