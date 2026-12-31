"""PR 225 审核整改: 分类重名的撤回口径与生成口径一致 (多人共用的别名不当身份连接)、两个方向都算、标准名按现行规则、
共演不以旧 NFO 名单为依据、整批撤销与撤销自动合并后回到待审."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from sqlmodel import select

from amane.crawlers.actor import ActorMetadata
from amane.db.models import (
    Actor,
    ActorIdentityRecord,
    CostarStatus,
    FacetDedupSource,
    FacetDedupStatus,
    FacetKind,
)
from amane.db.repo_types import FacetGroupDraft
from amane.enums import ActorGender, SiteName
from amane.handlers.actor_scrape import ActorScrapeHandler
from amane.handlers.models import ActorScrapePayload
from amane.reviews.rejudge.protocol import RejudgeKind, RejudgeOutcome

from .helpers import outcome_of, preview, run
from .test_facet_dedup import _Crawler, _Factory, _hot

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio

_SW = str(SiteName.SOUGOUWIKI)


async def _actor(repo: Repository, name: str, *, aliases: list[str] | None = None) -> int:
    await repo.upsert_metadata(f"FX-{name}", actors=[name])
    [actor] = await repo.get_actors_by_names([name])
    assert actor.id is not None
    actor.gender = ActorGender.FEMALE
    await repo.save_actor(actor, aliases=aliases)
    return actor.id


async def _snapshot(repo: Repository, actor_id: int, meta: ActorMetadata, status: str | None) -> None:
    async with repo._write_session() as session:
        actor = await session.get(Actor, actor_id)
        assert actor is not None
        actor.raw = {**(actor.raw or {}), _SW: meta.model_dump(mode="json")}
        session.add(actor)
        if status is not None:
            session.add(ActorIdentityRecord(actor_id=actor_id, site=_SW, evidence="x", status=status))
        await session.commit()


async def _pending(repo: Repository, a: str, b: str) -> int:
    row = await repo.add_pending_facet_dedup(
        FacetGroupDraft(
            kind=FacetKind.ACTOR, names=[a, b], suggested_canonical=a, reason="t", source=FacetDedupSource.SOUGOUWIKI
        )
    )
    assert row is not None and row.id is not None
    return row.id


async def test_shared_alias_is_withdrawn_and_no_longer_generated(repo: Repository) -> None:
    """139 条那类: 页面别名 さやか 有三位演员共挂, 没有全名互列也没有佐证作品 -> 撤回, 生成侧也不再提."""
    hot = _hot()
    owner = await _actor(repo, "紗綾香", aliases=["さやか"])
    await _actor(repo, "沙耶香", aliases=["さやか"])
    await _actor(repo, "彩香", aliases=["さやか"])
    meta = ActorMetadata(name="紗綾香", aliases=["さやか"], film_numbers=["ZZ-1"])
    await _snapshot(repo, owner, meta, "accepted")
    row = await _pending(repo, "紗綾香", "沙耶香")
    p = await preview(repo, RejudgeKind.FACET_DEDUP, hot)
    assert outcome_of(p, row) is RejudgeOutcome.WITHDRAW
    assert "共用" in p.samples["withdraw"][0].reason
    await run(repo, RejudgeKind.FACET_DEDUP, hot)
    assert (
        next(r for r in (await repo.list_facet_dedup_reviews())[0] if r.id == row).status is FacetDedupStatus.WITHDRAWN
    )
    # 生成侧: 同样的页面不再产生新的待审行
    handler = ActorScrapeHandler(repo, _Factory({"sougouwiki": _Crawler(meta)}), AsyncMock(), hot, web_client=None)
    for name in ("沙耶香", "彩香"):
        assert await repo.add_pending_facet_dedup(  # 已撤回的不挡着重新提 (判过不是同一个才挡)
            FacetGroupDraft(
                kind=FacetKind.ACTOR,
                names=["紗綾香", name],
                suggested_canonical="紗綾香",
                reason="t",
                source=FacetDedupSource.SOUGOUWIKI,
            )
        )
    before = (await repo.list_facet_dedup_reviews())[1]
    await handler.handle(ActorScrapePayload(actor_id=owner))
    assert (await repo.list_facet_dedup_reviews())[1] == before


async def test_generation_skips_shared_alias_only(repo: Repository) -> None:
    owner = await _actor(repo, "甲子")
    await _actor(repo, "乙子", aliases=["みお"])
    await _actor(repo, "丙子", aliases=["みお"])
    meta = ActorMetadata(name="甲子", aliases=["みお"], film_numbers=["ZZ-1"])
    handler = ActorScrapeHandler(repo, _Factory({"sougouwiki": _Crawler(meta)}), AsyncMock(), _hot(), web_client=None)
    result = await handler.handle(ActorScrapePayload(actor_id=owner))
    assert (await repo.list_facet_dedup_reviews())[1] == 0
    assert result.result is not None and result.result.shared_alias_skipped == 2  # 挡掉的两对计入任务结果


async def test_full_name_listed_alias_stays_pending(repo: Repository) -> None:
    """#20: 乙葉つむぎ 挂着别名 角名つむぎ, 页面互列全名 -> 仍待审."""
    hot = _hot()
    await _actor(repo, "角名つむぎ")
    a = await _actor(repo, "乙葉つむぎ", aliases=["角名つむぎ"])
    meta = ActorMetadata(name="乙葉つむぎ", aliases=["角名つむぎ"], film_numbers=[])
    await _snapshot(repo, a, meta, "accepted")
    row = await _pending(repo, "乙葉つむぎ", "角名つむぎ")
    p = await preview(repo, RejudgeKind.FACET_DEDUP, hot)
    assert outcome_of(p, row) is RejudgeOutcome.KEEP


async def test_either_direction_adopted_decides(repo: Repository) -> None:
    """#156: 一方 held、另一方 accepted 且列出对方 -> 保持待审; #19: 两边都 held -> 保持交人工, 不撤回."""
    hot = _hot()
    a = await _actor(repo, "幾田まち")
    b = await _actor(repo, "幾野まち")
    await _snapshot(repo, a, ActorMetadata(name="幾田まち", aliases=["幾野まち"], film_numbers=[]), "held")
    await _snapshot(repo, b, ActorMetadata(name="幾野まち", aliases=["幾田まち"], film_numbers=[]), "accepted")
    r156 = await _pending(repo, "幾田まち", "幾野まち")
    c = await _actor(repo, "立花優花")
    d = await _actor(repo, "愛花みちる")
    await _snapshot(repo, c, ActorMetadata(name="立花優花", aliases=["愛花みちる"], film_numbers=[]), "held")
    await _snapshot(repo, d, ActorMetadata(name="愛花みちる", aliases=["立花優花"], film_numbers=[]), "held")
    r19 = await _pending(repo, "立花優花", "愛花みちる")
    p = await preview(repo, RejudgeKind.FACET_DEDUP, hot)
    assert outcome_of(p, r156) is RejudgeOutcome.KEEP
    assert outcome_of(p, r19) is RejudgeOutcome.KEEP
    assert "未被采信" in next(s for s in p.samples["keep"] if s.row_id == r19).reason


async def test_auto_merge_uses_current_name_and_undo_returns_to_pending(repo: Repository) -> None:
    """#153: 页面现名不在这一对里 -> 合并成现名; 撤销自动合并后审核行回到待审, 连带撤回的行一并回来."""
    hot = _hot()
    a = await _actor(repo, "川北めいさ")
    b = await _actor(repo, "川北メイサ旧")
    for n in ("B-1", "B-2"):
        await repo.upsert_metadata(n, actors=["川北メイサ旧"])
    await repo.upsert_metadata("A-9", actors=["川北めいさ"])  # 页面列着她自己的片: 页面确是她的
    meta = ActorMetadata(
        name="川北めいさ", aliases=["川北メイサ旧"], current_name="川北メイサ", film_numbers=["A-9", "B-1", "B-2"]
    )
    await _snapshot(repo, a, meta, "accepted")
    row = await _pending(repo, "川北めいさ", "川北メイサ旧")
    p = await preview(repo, RejudgeKind.FACET_DEDUP, hot)
    assert outcome_of(p, row) is RejudgeOutcome.AUTO
    assert p.samples["auto"][0].detail["canonical"] == "川北メイサ"
    result = await run(repo, RejudgeKind.FACET_DEDUP, hot, token=p.token)
    assert result.applied == {"auto": 1}
    assert await repo.get_actors_by_names(["川北メイサ"])
    [entry] = (await repo.list_rejudge_log(kind="facet_dedup"))[0]
    assert await repo.undo_facet_group(entry.row_id, rejudge_log_id=entry.id) is not None
    back = next(r for r in (await repo.list_facet_dedup_reviews())[0] if r.id == row)
    assert back.status is FacetDedupStatus.PENDING
    assert (await repo.get_rejudge_log(entry.id)).undone_at is not None  # type: ignore[union-attr, arg-type]
    assert await repo.get_actors_by_names(["川北めいさ"])
    assert await repo.get_actors_by_names(["川北メイサ旧"])
    _ = b


async def test_costar_old_nfo_list_is_not_evidence(repo: Repository) -> None:
    """名单里已有他、两个站点组也列了他就撤回, 名单来自旧 NFO 还是网上来源都一样; 原因文字写明区别."""
    nfo = await repo.upsert_metadata("HUNT-797", actors=["永井みひな"], field_sources={"actors": "local_nfo"})
    web = await repo.upsert_metadata("STSK-078", actors=["永井みひな"], field_sources={"actors": "javbus"})
    assert nfo.id is not None and web.id is not None
    entry = {
        "name": "永井みひな",
        "status": "pending",
        "reason": "single_source",
        "sources": ["javbus", "avbase"],
        "groups": ["javbus", "avbase"],
        "written": {"javbus": "永井みひな", "avbase": "永井みひな"},
    }
    await repo.replace_costar_records(nfo.id, [entry])
    await repo.replace_costar_records(web.id, [entry])
    p = await preview(repo, RejudgeKind.COSTAR)
    by_subject = {s.subject.split(" · ")[0]: s for ss in p.samples.values() for s in ss}
    assert "旧 NFO 导入并进名单" in by_subject["HUNT-797"].reason
    assert {s.subject.split(" · ")[0] for s in p.samples["withdraw"]} == {"HUNT-797", "STSK-078"}
    await run(repo, RejudgeKind.COSTAR)
    records = await repo.list_costar_records(nfo.id)
    assert all(r.status is CostarStatus.WITHDRAWN for r in records)
    _ = select


async def test_combined_rejudge_skips_a_group_that_changed_since_the_preview(repo: Repository) -> None:
    from amane.db.models import ImageReviewKind, ImageReviewStatus
    from amane.db.repos import ImageFinding

    meta = await repo.upsert_metadata("GRP-1", thumb_urls=["http://x/a.jpg"])
    assert meta.id is not None
    cand = {"url": "http://x/a.jpg", "site": "s", "role": "primary", "width": 800, "height": 500, "distance": 0}
    await repo.replace_image_reviews(
        meta.id, [ImageFinding(ImageReviewKind.LOW_RESOLUTION, "r", [cand])], checked=[ImageReviewKind.LOW_RESOLUTION]
    )
    p = await preview(repo, RejudgeKind.UNRESOLVED)
    digest, _, parts = p.token.partition(".")
    assert "5=" in parts  # 封面是第 6 个子类别
    result = await run(repo, RejudgeKind.UNRESOLVED, token=f"{digest}.5=0000")
    assert result.applied == {} and result.skipped_changed == 1
    assert result.skipped_groups == ["5"]  # 整组跳过的子类别记在结果里, 界面据此提示重新预估
    rows, _ = await repo.page_image_reviews(metadata_id=meta.id)
    assert rows[0].review.status is ImageReviewStatus.PENDING
    ok = await run(repo, RejudgeKind.UNRESOLVED, token=p.token)
    assert ok.applied == {"withdraw": 1}


async def test_metadata_scope_limits_rows_and_excludes_filmless_kinds(repo: Repository) -> None:
    from amane.db.models import ImageReviewKind
    from amane.db.repos import ImageFinding
    from amane.reviews.rejudge import service
    from amane.reviews.rejudge.protocol import RejudgeScope
    from amane.reviews.rejudge.registry import build_rejudger

    ids = []
    for n in ("SC-1", "SC-2"):
        meta = await repo.upsert_metadata(n, thumb_urls=["http://x/a.jpg"])
        assert meta.id is not None
        ids.append(meta.id)
        cand = {"url": "http://x/a.jpg", "site": "s", "role": "primary", "width": 800, "height": 500, "distance": 0}
        await repo.replace_image_reviews(
            meta.id,
            [ImageFinding(ImageReviewKind.LOW_RESOLUTION, "r", [cand])],
            checked=[ImageReviewKind.LOW_RESOLUTION],
        )
    from amane.config import HotSettings

    hot = HotSettings()
    image = build_rejudger(RejudgeKind.IMAGE, repo, hot)
    facet = build_rejudger(RejudgeKind.FACET_DEDUP, repo, hot)
    assert image is not None and facet is not None
    assert (await service.preview(image, RejudgeScope(metadata_ids=[ids[0]]))).total == 1
    assert (await service.preview(image, RejudgeScope())).total == 2
    assert (await service.preview(facet, RejudgeScope(metadata_ids=[ids[0]]))).total == 0
