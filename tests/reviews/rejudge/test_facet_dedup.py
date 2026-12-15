"""分类重名待审重审: sougouwiki 佐证够了自动合并 (可撤销、不排 NFO 同步)、名字没了 / 用户判过撤回、无快照需重刮."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from sqlmodel import select

from amane.config import ActorScrapingConfig, HotSettings
from amane.crawlers.actor import ActorFetcher, ActorMetadata
from amane.db.models import Actor, FacetDedupSource, FacetDedupStatus, FacetKind
from amane.db.repo_types import FacetGroupDraft
from amane.enums import ActorGender, SiteName
from amane.handlers.actor_scrape import ActorScrapeHandler
from amane.handlers.models import ActorScrapePayload
from amane.reviews.rejudge.protocol import RejudgeKind, RejudgeOutcome

from .helpers import assert_no_forbidden_tasks, outcome_of, preview, run

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio


class _Crawler:
    def __init__(self, meta: ActorMetadata | None) -> None:
        self._meta = meta

    async def fetch(self, name: str) -> ActorMetadata | None:
        return self._meta


class _Factory:
    def __init__(self, crawlers: dict[str, ActorFetcher]) -> None:
        self._crawlers = crawlers

    async def get_actor_crawlers(self, names: Iterable[str]) -> dict[str, ActorFetcher]:
        return {n: self._crawlers[n] for n in names if n in self._crawlers}


def _hot() -> HotSettings:
    return HotSettings(
        actor_scraping=ActorScrapingConfig(
            profile_sites=[SiteName.SOUGOUWIKI], image_sites=[], download_images=False, auto_push=False
        )
    )


async def _female(repo: Repository, name: str) -> int:
    [actor] = await repo.get_actors_by_names([name])
    assert actor.id is not None
    actor.gender = ActorGender.FEMALE
    await repo.save_actor(actor)
    return actor.id


async def _pending_pair(repo: Repository) -> tuple[int, int, int]:
    """甲 (页面所属) 与乙: 页面列了乙名下还没有的作品, 刮削时佐证 0 部 -> 待审. 返回 (甲, 乙, 待审行 id)."""
    await repo.upsert_metadata("MY-1", actors=["甲"])
    await repo.upsert_metadata("ELSE-1", actors=["乙"])
    a, b = await _female(repo, "甲"), await _female(repo, "乙")
    meta = ActorMetadata(name="甲", aliases=["甲", "乙"], film_numbers=["MY-1", "B-1", "B-2"])
    handler = ActorScrapeHandler(repo, _Factory({"sougouwiki": _Crawler(meta)}), AsyncMock(), _hot(), web_client=None)
    result = await handler.handle(ActorScrapePayload(actor_id=a))
    assert result.success
    rows, total = await repo.list_facet_dedup_reviews()
    assert total == 1 and rows[0].status is FacetDedupStatus.PENDING and rows[0].source is FacetDedupSource.SOUGOUWIKI
    assert rows[0].id is not None
    return a, b, rows[0].id


async def test_pending_becomes_auto_merge_when_evidence_grows_and_can_be_undone(repo: Repository) -> None:
    hot = _hot()
    _a, b, row = await _pending_pair(repo)
    p = await preview(repo, RejudgeKind.FACET_DEDUP, hot)
    assert outcome_of(p, row) is RejudgeOutcome.KEEP  # 现在佐证 0 部
    # 乙后来补上了页面列的两部独立作品
    await repo.upsert_metadata("B-1", actors=["乙"])
    await repo.upsert_metadata("B-2", actors=["乙"])
    p = await preview(repo, RejudgeKind.FACET_DEDUP, hot)
    assert outcome_of(p, row) is RejudgeOutcome.AUTO
    assert (await repo.list_facet_dedup_reviews())[0][0].status is FacetDedupStatus.PENDING  # 预估不写库

    result = await run(repo, RejudgeKind.FACET_DEDUP, hot, token=p.token)
    assert result.applied == {"auto": 1}
    review = (await repo.list_facet_dedup_reviews())[0][0]
    assert review.status is FacetDedupStatus.AUTO_MERGED and review.decided_canonical == "甲"
    assert await repo.get_actor(b) is None  # 乙并入甲
    await assert_no_forbidden_tasks(repo)  # 默认不排 NFO 同步
    [entry] = (await repo.list_rejudge_log(kind="facet_dedup"))[0]
    assert entry.outcome == "auto" and entry.follow_ups[0]["undo"] == "facet_group"
    undone = await repo.undo_facet_group(entry.row_id)
    assert undone is not None
    await repo.mark_rejudge_undone(entry.id, "已撤销合并")  # type: ignore[arg-type]
    assert await repo.get_actors_by_names(["乙"])


async def test_sync_nfo_only_when_asked(repo: Repository) -> None:
    from amane.db.models import TaskType

    hot = _hot()
    await _pending_pair(repo)
    await repo.upsert_metadata("B-1", actors=["乙"])
    await repo.upsert_metadata("B-2", actors=["乙"])
    await run(repo, RejudgeKind.FACET_DEDUP, hot, sync_nfo=True)
    assert await repo.list_tasks(task_types=[TaskType.NFO_FIELD_SYNC], limit=5)


async def test_missing_name_and_declined_are_withdrawn_not_deleted(repo: Repository) -> None:
    hot = _hot()
    _a, _b, row = await _pending_pair(repo)
    await repo.upsert_metadata("MY-2", actors=["丙"])
    p = await preview(repo, RejudgeKind.FACET_DEDUP, hot)
    assert outcome_of(p, row) is RejudgeOutcome.KEEP
    # 用户判过不是同一个 (另一行记 REJECTED): 这行撤回
    rejected = await repo.add_pending_facet_dedup(
        FacetGroupDraft(
            kind=FacetKind.ACTOR,
            names=["乙", "甲", "丙"],
            suggested_canonical="甲",
            reason="x",
            source=FacetDedupSource.MANUAL,
        )
    )
    assert rejected is not None and rejected.id is not None
    await repo.reject_facet_dedup(rejected.id)
    p = await preview(repo, RejudgeKind.FACET_DEDUP, hot)
    assert outcome_of(p, row) is RejudgeOutcome.WITHDRAW
    await run(repo, RejudgeKind.FACET_DEDUP, hot)
    kept_row = next(r for r in (await repo.list_facet_dedup_reviews())[0] if r.id == row)
    assert kept_row.status is FacetDedupStatus.WITHDRAWN and kept_row.reason.startswith("重审撤回")
    # 撤回的不算「用户判过不是同一个」: 之后仍可再提
    assert frozenset({"甲", "乙"}) not in await repo.list_facet_dedup_declined(FacetKind.ACTOR)
    [entry] = [e for e in (await repo.list_rejudge_log(kind="facet_dedup"))[0] if e.row_id == row]
    await repo.undo_rejudge_columns(entry.id)  # type: ignore[arg-type]
    back = next(r for r in (await repo.list_facet_dedup_reviews())[0] if r.id == row)
    assert back.status is FacetDedupStatus.PENDING and not back.reason.startswith("重审撤回")


async def test_no_snapshot_needs_rescrape_and_gone_name_withdraws(repo: Repository) -> None:
    await repo.upsert_metadata("X-1", actors=["戊"])
    await repo.upsert_metadata("X-2", actors=["己"])
    draft = FacetGroupDraft(
        kind=FacetKind.ACTOR,
        names=["戊", "己"],
        suggested_canonical="戊",
        reason="r",
        source=FacetDedupSource.SOUGOUWIKI,
    )
    added = await repo.add_pending_facet_dedup(draft)
    assert added is not None and added.id is not None
    p = await preview(repo, RejudgeKind.FACET_DEDUP)
    assert outcome_of(p, added.id) is RejudgeOutcome.NEEDS_RESCRAPE
    # 名字之一被改掉: 撤回
    async with repo._session() as session:  # 绕过仓库方法直接改名 (模拟名字对不上现状)
        actor = (await session.exec(select(Actor).where(Actor.name == "己"))).one()
        actor.name = "己改"
        session.add(actor)
        await session.commit()
    p = await preview(repo, RejudgeKind.FACET_DEDUP)
    assert outcome_of(p, added.id) is RejudgeOutcome.WITHDRAW
