"""(fork, 审查第 3 轮) 演员重算的安全边界: 不凭零重合的页面合并, 不凭通用名 / 库里别名判冲突, 不删手填编号与还原过的别名."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
import structlog
from sqlmodel import select

from amane.aggregate.models import SiteObservation
from amane.crawlers.actor import ActorMetadata
from amane.db.actor_page_index import MERGED, actor_page_index
from amane.db.actor_recheck import MAX_RECHECK_DEPTH, actor_recheck_scope, note_partner_recheck
from amane.db.models import (
    Actor,
    ActorCorrection,
    FacetDedupReview,
    FacetDedupStatus,
    FacetKind,
    Task,
    TaskStatus,
    TaskType,
)
from amane.db.repo_types import FacetDedupSource, FacetGroupDraft, WriteMode
from amane.db.repos import ActorCorrectionDraft
from amane.enums import ActorGender, SiteName
from amane.handlers.actor_alias_clean import APPLIED_BY as ALIAS_CLEAN_APPLIED_BY
from amane.handlers.actor_scrape import ActorScrapeHandler
from amane.handlers.models import ActorScrapePayload
from amane.reviews.rejudge.protocol import RejudgeKind
from amane.sources import RawPageStore, SourcesStore
from amane.sources import runtime as sources_runtime
from tests.handlers.test_actor_identity_recheck import _actor, _Crawler, _Factory, _hot, _run
from tests.handlers.test_actor_rerun_converges import drain_rechecks, queued_rechecks
from tests.reviews.rejudge.helpers import preview as rejudge_preview

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


@pytest.mark.parametrize("current", [None, "乙野みく"], ids=["title-alias", "current-name"])
@pytest.mark.parametrize("listed", [["ZZ-1", "ZZ-2"], ["ZZ-1", "RT-101", "RT-102"]], ids=["nobody", "her-films"])
async def test_namesake_page_without_common_films_never_merges(
    repo: Repository, current: str | None, listed: list[str]
) -> None:
    """同名另一人的 sougouwiki 页 (主名就是她的全名, 列了作品却零重合) 带出的另一位只提待审, 不自动合并."""
    me = await _actor(repo, "甲野はなこ", "RT-001", gender=ActorGender.FEMALE)
    other = await _actor(repo, "乙野みく", "RT-101", gender=ActorGender.FEMALE)
    await repo.upsert_metadata(number="RT-102", actors=["乙野みく"], release="2020-01-01")
    page = ActorMetadata(
        name="甲野はなこ",
        aliases=["乙野みく"],
        current_name=current,
        film_numbers=listed,
        birthday="1990-05-05",
        image_urls=["https://img.example/a.jpg"],
    )
    hot = _hot(SiteName.SOUGOUWIKI)
    await _run(repo, _Factory({"sougouwiki": _Crawler(page)}), hot, ActorScrapePayload(actor_id=me))
    mine, hers = await repo.get_actor(me), await repo.get_actor(other)
    assert mine is not None and mine.name == "甲野はなこ"
    assert hers is not None and hers.name == "乙野みく"
    assert await repo.find_pending_facet_dedup(FacetKind.ACTOR, ["甲野はなこ", "乙野みく"]) is not None


async def test_manual_provider_id_survives_while_a_leftover_site_id_is_cleared(
    repo: Repository, tmp_path: Path
) -> None:
    """手填的外部编号没有快照支持也不动; 归档的旧快照给过的才是站点残留, 清掉."""
    me = await _actor(repo, "甲野はなこ", "RT-001", gender=ActorGender.FEMALE)
    await repo.update_actor(me, provider_ids={"tmdb": "123"})  # 程序写进来的
    await repo.update_actor(me, mode=WriteMode.MANUAL, provider_ids={"imdb": "nm7777777", "tmdb": "123"})
    pages = {
        "minnano": ActorMetadata(name="甲野はなこ", film_numbers=["RT-001"]),
        "wikipedia": ActorMetadata(name="別人", film_numbers=["ZZ-1"]),
    }
    hot = _hot(SiteName.MINNANO, SiteName.WIKIPEDIA)
    raw_pages = RawPageStore(tmp_path / "raw-pages.db")
    store = SourcesStore(tmp_path / "sources.db", raw_pages)
    sources_runtime.set_store(store)
    try:
        await store.record_observations(
            subject_kind="actor",
            subject_key=str(me),
            actor_id=me,
            observations=[
                SiteObservation(
                    key="wikipedia",
                    payload={"name": "別人", "provider_ids": {"tmdb": "123"}},
                    detail_url=None,
                    fetched_at=datetime(2026, 1, 1, tzinfo=UTC),
                )
            ],
        )
        assert await store.actor_snapshot_ids(me) == [("wikipedia", {"tmdb": "123"})]
        await _run(repo, _Factory({s: _Crawler(m) for s, m in pages.items()}), hot, ActorScrapePayload(actor_id=me))
    finally:
        sources_runtime.set_store(None)
        await store.close()
        await raw_pages.close()
    actor = await repo.get_actor(me)
    assert actor is not None
    assert actor.provider_ids == {"imdb": "nm7777777"}


async def _alias_of_another(repo: Repository, *, confirmed: bool) -> int:
    """一位的站点页面把另一位的展示名列成别名, 库里也已有这个别名."""
    me = await _actor(repo, "甲野はなこ", "RT-001", gender=ActorGender.FEMALE)
    await _actor(repo, "乙野みく", "RT-101", gender=ActorGender.FEMALE)
    page = ActorMetadata(name="甲野はなこ", aliases=["乙野みく"], film_numbers=["RT-001"] if confirmed else [])
    actor = await repo.get_actor(me)
    assert actor is not None
    actor.raw = {"minnano": page.model_dump(mode="json")}
    await repo.save_actor(actor, aliases=["乙野みく"])
    return me


async def test_restored_alias_is_not_withdrawn_again(repo: Repository) -> None:
    me = await _alias_of_another(repo, confirmed=False)
    hot, again = _hot(SiteName.MINNANO), ActorScrapePayload(actor_id=me, offline=True)
    await _run(repo, _Factory({}), hot, again)
    assert await repo.get_actor_aliases(me) == []
    async with repo._session() as session:
        [batch] = (await session.exec(select(ActorCorrection.batch_id))).all()
    assert (await repo.revert_actor_corrections(batch)).done == 1
    assert (await repo.restored_actor_values(me)).aliases == {"乙野みく"}
    await _run(repo, _Factory({}), hot, again)
    assert await repo.get_actor_aliases(me) == ["乙野みく"]


async def test_alias_on_a_user_trusted_site_is_not_withdrawn(repo: Repository) -> None:
    me = await _alias_of_another(repo, confirmed=False)
    await repo.trust_actor_site(me, "minnano")
    await _run(repo, _Factory({}), _hot(SiteName.MINNANO), ActorScrapePayload(actor_id=me, offline=True))
    assert await repo.get_actor_aliases(me) == ["乙野みく"]


async def test_alias_on_a_confirmed_page_goes_to_review_instead(repo: Repository) -> None:
    """页面作品核对通过又列着另一位的展示名: 可能是同一人, 别名留着, 提待审; 第二遍不变."""
    me = await _alias_of_another(repo, confirmed=True)
    for _ in range(2):
        await _run(repo, _Factory({}), _hot(SiteName.MINNANO), ActorScrapePayload(actor_id=me, offline=True))
        assert await repo.get_actor_aliases(me) == ["乙野みく"]
        assert await repo.find_pending_facet_dedup(FacetKind.ACTOR, ["甲野はなこ", "乙野みく"]) is not None


@pytest.mark.parametrize("owner_first", [True, False], ids=["owner-first", "taker-first"])
async def test_id_held_by_the_wrong_actor_goes_back_in_one_pass(repo: Repository, owner_first: bool) -> None:
    """编号被错页错占: 主人先处理也好、后处理也好, 一遍 (含连带重核) 之后都在主人那里."""
    owner = await _actor(repo, "甲野はなこ", "RT-001", gender=ActorGender.FEMALE)
    taker = await _actor(repo, "乙野みく", "RT-101", gender=ActorGender.FEMALE)
    page = ActorMetadata(name="甲野はなこ", film_numbers=["RT-001"], provider_ids={"minnano": "4242"})
    good = ActorMetadata(name="乙野みく", film_numbers=["RT-101"])
    for actor_id, raw, ids in (
        (owner, {"minnano": page}, {}),
        (taker, {"minnano": page, "javdb": good}, {"minnano": "4242"}),
    ):
        actor = await repo.get_actor(actor_id)
        assert actor is not None
        actor.raw = {site: meta.model_dump(mode="json") for site, meta in raw.items()}
        actor.provider_ids = ids
        await repo.save_actor(actor)
    hot = _hot(SiteName.MINNANO, SiteName.JAVDB)
    handler = ActorScrapeHandler(repo, _Factory({}), AsyncMock(), hot, web_client=None)
    for actor_id in (owner, taker) if owner_first else (taker, owner):
        assert (await handler.handle(ActorScrapePayload(actor_id=actor_id, offline=True))).success
    await drain_rechecks(repo, handler)
    mine, hers = await repo.get_actor(owner), await repo.get_actor(taker)
    assert mine is not None and hers is not None
    assert (mine.provider_ids, hers.provider_ids) == ({"minnano": "4242"}, {})


async def test_merge_queues_the_survivor_in_the_same_transaction(repo: Repository) -> None:
    """刮削中并进了另一位: 那一位的重核与合并同一个事务排上; 界面上的合并 (不在刮削里) 不排."""
    names = ["甲野はなこ", "乙野みく", "丙野うめ"]
    ids = [await _actor(repo, n, f"RT-{i}01", gender=ActorGender.FEMALE) for i, n in enumerate(names)]

    async def merge(source: str) -> None:
        draft = FacetGroupDraft(kind=FacetKind.ACTOR, names=[source, names[0]], source=FacetDedupSource.SOUGOUWIKI)
        review = (draft, FacetDedupStatus.AUTO_MERGED)
        assert await repo.merge_facet_group(FacetKind.ACTOR, draft.names, names[0], review=review) is not None

    await merge(names[1])
    assert await queued_rechecks(repo) == []
    with actor_recheck_scope(ids[2], depth=0, sync_nfo=True):
        await merge(names[2])
    [payload] = await queued_rechecks(repo)
    assert payload == {
        "actor_id": ids[0],
        "offline": True,
        "no_organize": True,
        "recheck": 1,
        "sync_nfo": True,
    }


async def test_recheck_waits_behind_a_running_task_and_stops_at_the_limit(repo: Repository) -> None:
    """那一位的任务正在跑 (可能已读过旧数据): 重核另排一条, 不并进去; 到层数上限不再往下排."""
    other = await _actor(repo, "乙野みく", "RT-101", gender=ActorGender.FEMALE)
    running = await repo.create_task(TaskType.ACTOR_SCRAPE, ActorScrapePayload(actor_id=other))
    async with repo._write_session() as session:
        task = await session.get(Task, running.id)
        assert task is not None
        task.status = TaskStatus.RUNNING
        session.add(task)
        await session.commit()

    async def note(depth: int) -> int:
        with actor_recheck_scope(999, depth=depth, sync_nfo=False):
            async with repo._write_session() as session:
                note_partner_recheck(session, [other, 999, 12345])
                await session.commit()
        return len(await queued_rechecks(repo))

    assert await note(MAX_RECHECK_DEPTH) == 0
    assert await note(0) == 1
    assert await note(0) == 1  # 已排着的复用


@pytest.mark.parametrize("wrong_first", [True, False], ids=["wrong-alias-first", "page-owner-first"])
async def test_pending_pair_linked_by_a_withdrawn_alias_does_not_stay(repo: Repository, wrong_first: bool) -> None:
    """甲身上有个混进来的别名, 正是乙的页面标题里的名字: 先处理乙会提一条待审, 甲的错别名撤掉后它失去依据, 一并撤回; 两种顺序都不留."""
    wrong = await _actor(repo, "甲野はなこ", "RT-001", gender=ActorGender.FEMALE)
    owner = await _actor(repo, "乙野みく", "RT-101", gender=ActorGender.FEMALE)
    await _actor(repo, "丙野うめ", "RT-201", gender=ActorGender.FEMALE)
    pages: dict[int, dict[str, ActorMetadata]] = {
        wrong: {"minnano": ActorMetadata(name="甲野はなこ", aliases=["丙野うめ"])},
        owner: {"sougouwiki": ActorMetadata(name="乙野みく", aliases=["丙野うめ"], film_numbers=["RT-777"])},
    }
    for actor_id, raw in pages.items():
        actor = await repo.get_actor(actor_id)
        assert actor is not None
        actor.raw = {site: meta.model_dump(mode="json") for site, meta in raw.items()}
        await repo.save_actor(actor, aliases=["丙野うめ"] if actor_id == wrong else [])
    hot = _hot(SiteName.MINNANO, SiteName.SOUGOUWIKI)
    for actor_id in (wrong, owner) if wrong_first else (owner, wrong):
        await _run(repo, _Factory({}), hot, ActorScrapePayload(actor_id=actor_id, offline=True))
    assert await repo.get_actor_aliases(wrong) == []
    assert await repo.find_pending_facet_dedup(FacetKind.ACTOR, ["甲野はなこ", "乙野みく"]) is None
    assert await repo.find_pending_facet_dedup(FacetKind.ACTOR, ["乙野みく", "丙野うめ"]) is not None  # 仍连着的不动


async def test_withdrawn_alias_rechecks_the_pages_listing_that_name(repo: Repository) -> None:
    """一个名字多人共用时, 只靠它连到别人的页面标题不提待审; 混进来的那几位撤掉它之后不再共用, 当遍就提, 不等下一遍."""
    owner = await _actor(repo, "乙野みく", "RT-101", gender=ActorGender.FEMALE)
    holders = [
        await _actor(repo, n, f"RT-2{i}1", gender=ActorGender.FEMALE) for i, n in enumerate(("甲野はな", "戊野さき"))
    ]
    real = await _actor(repo, "己野ゆき", "RT-301", gender=ActorGender.FEMALE)
    await _actor(repo, "丙野うめ", "RT-401", gender=ActorGender.FEMALE)
    pages: dict[int, tuple[str, ActorMetadata]] = {
        owner: ("sougouwiki", ActorMetadata(name="乙野みく", aliases=["丙野うめ"], film_numbers=["RT-777"])),
        real: ("minnano", ActorMetadata(name="己野ゆき", aliases=["丙野うめ"], film_numbers=["RT-301"])),
    }
    names = dict(zip(holders, ("甲野はな", "戊野さき"), strict=True))
    pages |= {i: ("minnano", ActorMetadata(name=n, aliases=["丙野うめ"])) for i, n in names.items()}
    for actor_id, (site, page) in pages.items():
        actor = await repo.get_actor(actor_id)
        assert actor is not None
        actor.raw = {site: page.model_dump(mode="json")}
        await repo.save_actor(actor, aliases=[] if actor_id == owner else ["丙野うめ"])
    hot = _hot(SiteName.MINNANO, SiteName.SOUGOUWIKI)
    handler = ActorScrapeHandler(repo, _Factory({}), AsyncMock(), hot, web_client=None)

    async def pairs() -> set[frozenset[str]]:
        rows, _ = await repo.list_facet_dedup_reviews()
        return {frozenset(r.names) for r in rows if r.status is FacetDedupStatus.PENDING}

    everyone = [owner, *holders, real]
    for actor_id in everyone:
        assert (await handler.handle(ActorScrapePayload(actor_id=actor_id, offline=True))).success
    assert owner in await drain_rechecks(repo, handler)
    once = await pairs()
    assert frozenset({"乙野みく", "己野ゆき"}) in once
    for actor_id in everyone:
        assert (await handler.handle(ActorScrapePayload(actor_id=actor_id, offline=True))).success
    await drain_rechecks(repo, handler)
    assert await pairs() == once


async def _set_pages(repo: Repository, actor_id: int, pages: dict[str, ActorMetadata]) -> None:
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.raw = {site: page.model_dump(mode="json") for site, page in pages.items()}
    await repo.save_actor(actor)


@pytest.mark.parametrize("restored", [False, True], ids=["typed-in", "restored"])
async def test_id_the_user_put_back_survives_the_archive_proof(
    repo: Repository, tmp_path: Path, restored: bool
) -> None:
    """用户手工写的、或还原回来的编号正好等于归档里的旧值: 重算多少遍都不删."""
    me = await _actor(repo, "甲野はなこ", "RT-001", gender=ActorGender.FEMALE)
    pages = {
        "minnano": ActorMetadata(name="甲野はなこ", film_numbers=["RT-001"]),
        "wikipedia": ActorMetadata(name="別人", film_numbers=["ZZ-1"]),
    }
    await _set_pages(repo, me, pages)
    old = SiteObservation(
        key="wikipedia",
        payload={"name": "別人", "provider_ids": {"tmdb": "123"}},
        detail_url=None,
        fetched_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    raw_pages = RawPageStore(tmp_path / "raw-pages.db")
    store = SourcesStore(tmp_path / "sources.db", raw_pages)
    sources_runtime.set_store(store)
    hot, again = _hot(SiteName.MINNANO, SiteName.WIKIPEDIA), ActorScrapePayload(actor_id=me, offline=True)
    try:
        await store.record_observations(subject_kind="actor", subject_key=str(me), actor_id=me, observations=[old])
        if restored:
            await repo.update_actor(me, provider_ids={"tmdb": "123"})  # 程序写进来的
            await _run(repo, _Factory({}), hot, again)
            async with repo._session() as session:
                [batch] = (await session.exec(select(ActorCorrection.batch_id))).all()
            assert (await repo.revert_actor_corrections(batch)).done == 1
        else:
            await repo.update_actor(me, mode=WriteMode.MANUAL, provider_ids={"tmdb": "123"})
        for _ in range(2):
            await _run(repo, _Factory({}), hot, again)
            actor = await repo.get_actor(me)
            assert actor is not None and actor.provider_ids == {"tmdb": "123"}
    finally:
        sources_runtime.set_store(None)
        await store.close()
        await raw_pages.close()


async def test_manual_id_record_follows_the_last_manual_write(repo: Repository) -> None:
    me = await _actor(repo, "甲野はなこ", "RT-001", gender=ActorGender.FEMALE)
    await repo.update_actor(me, provider_ids={"imdb": "nm1"})
    await repo.update_actor(me, mode=WriteMode.MANUAL, provider_ids={"imdb": "nm1", "tmdb": "123"})
    assert (await repo.restored_actor_values(me)).provider_ids == {("tmdb", "123")}  # 没改的那个不算手工写的
    await repo.update_actor(me, mode=WriteMode.MANUAL, provider_ids={"imdb": "nm1"})
    assert (await repo.restored_actor_values(me)).provider_ids == set()
    await repo.update_actor(me, mode=WriteMode.MANUAL, provider_ids={"tmdb": "9"})
    await repo.clear_actor_person(me)
    assert (await repo.restored_actor_values(me)).provider_ids == set()


async def test_restored_field_is_not_withdrawn_again(repo: Repository) -> None:
    me = await _actor(repo, "甲野はなこ", "RT-001", gender=ActorGender.FEMALE)
    pages = {
        "minnano": ActorMetadata(name="甲野はなこ", film_numbers=["RT-001"]),
        "wikipedia": ActorMetadata(name="別人", film_numbers=["ZZ-1"]),
    }
    await _set_pages(repo, me, pages)
    await repo.update_actor(me, birthplace="虚构县", field_sources={"birthplace": "wikipedia"})
    hot, again = _hot(SiteName.MINNANO, SiteName.WIKIPEDIA), ActorScrapePayload(actor_id=me, offline=True)
    await _run(repo, _Factory({}), hot, again)
    actor = await repo.get_actor(me)
    assert actor is not None and actor.birthplace is None
    async with repo._session() as session:
        [batch] = (await session.exec(select(ActorCorrection.batch_id))).all()
    assert (await repo.revert_actor_corrections(batch)).done == 1
    await _run(repo, _Factory({}), hot, again)
    actor = await repo.get_actor(me)
    assert actor is not None
    assert (actor.birthplace, (actor.field_sources or {}).get("birthplace")) == ("虚构县", "wikipedia")


async def test_alias_restored_from_another_step_is_not_withdrawn(repo: Repository) -> None:
    """别名是「别名清洗」撤的, 用户还原后回撤那一道也不动; 反过来清洗也认回撤的还原."""
    me = await _alias_of_another(repo, confirmed=False)
    draft = ActorCorrectionDraft(
        kind="alias", actor_id=me, target="乙野みく", new_value=None, reason="", evidence={"sites": ["minnano"]}
    )
    assert (await repo.apply_actor_corrections("clean-1", [draft], applied_by=ALIAS_CLEAN_APPLIED_BY)).done == 1
    assert (await repo.revert_actor_corrections("clean-1")).done == 1
    await _run(repo, _Factory({}), _hot(SiteName.MINNANO), ActorScrapePayload(actor_id=me, offline=True))
    assert await repo.get_actor_aliases(me) == ["乙野みく"]


async def test_alias_of_a_pair_the_user_rejected_is_withdrawn(repo: Repository) -> None:
    """作品核对通过的页面列着另一位的展示名, 但用户判过两人不是同一个: 别名照撤, 也不再提."""
    me = await _alias_of_another(repo, confirmed=True)
    hot, again = _hot(SiteName.MINNANO), ActorScrapePayload(actor_id=me, offline=True)
    await _run(repo, _Factory({}), hot, again)
    row = await repo.find_pending_facet_dedup(FacetKind.ACTOR, ["甲野はなこ", "乙野みく"])
    assert row is not None and row.id is not None
    async with repo._write_session() as session:
        stored = await session.get(FacetDedupReview, row.id)
        assert stored is not None
        stored.status = FacetDedupStatus.REJECTED
        session.add(stored)
        await session.commit()
    await _run(repo, _Factory({}), hot, again)
    assert await repo.get_actor_aliases(me) == []
    assert await repo.find_pending_facet_dedup(FacetKind.ACTOR, ["甲野はなこ", "乙野みく"]) is None


@pytest.mark.parametrize("sougouwiki_first", [True, False])
async def test_other_evidence_keeps_the_pair_when_the_page_link_is_gone(
    repo: Repository, sougouwiki_first: bool
) -> None:
    """同一对先后有两种来源的证据: 并在一行里; 页面标题那条失去依据后只去掉它, 另一条还在, 不撤; 与到来的先后无关."""
    wrong = await _actor(repo, "甲野はなこ", "RT-001", gender=ActorGender.FEMALE)
    owner = await _actor(repo, "乙野みく", "RT-101", gender=ActorGender.FEMALE)
    page = ActorMetadata(name="乙野みく", aliases=["丙野うめ"], film_numbers=["RT-777"])
    await _set_pages(repo, owner, {"sougouwiki": page})
    drafts = [
        FacetGroupDraft(kind=FacetKind.ACTOR, names=["甲野はなこ", "乙野みく"], reason=reason, source=source)
        for reason, source in (("标题", FacetDedupSource.SOUGOUWIKI), ("编号一致", FacetDedupSource.SITE_ID))
    ]
    ordered = drafts if sougouwiki_first else drafts[::-1]
    for draft in [*ordered, *ordered]:  # 重复到来不重复追加
        await repo.add_pending_facet_dedup(draft)
    row = await repo.find_pending_facet_dedup(FacetKind.ACTOR, ["甲野はなこ", "乙野みく"])
    assert row is not None and row.id is not None and row.source is ordered[0].source
    assert (row.reason or "").count("编号一致") == (row.reason or "").count("标题") == 1
    preview = await rejudge_preview(repo, RejudgeKind.FACET_DEDUP, _hot(SiteName.SOUGOUWIKI))
    assert "withdraw" not in {k for k, n in preview.counts.items() if n}
    assert await repo.withdraw_unlinked_actor_pending(wrong, ["丙野うめ"]) == 0
    row = await repo.find_pending_facet_dedup(FacetKind.ACTOR, ["甲野はなこ", "乙野みく"])
    assert row is not None and (row.source, row.reason) == (FacetDedupSource.SITE_ID, "编号一致")


@pytest.mark.parametrize("built", [True, False], ids=["index-built", "first-build"])
async def test_index_forgets_values_that_were_rolled_back(repo: Repository, built: bool) -> None:
    """写事务里改了编号、又在同一事务里查过索引, 之后回滚: 索引不留没提交的值."""
    me = await _actor(repo, "甲野はなこ", "RT-001", gender=ActorGender.FEMALE)
    await repo.update_actor(me, provider_ids={"tmdb": "1"})
    if built:
        assert await repo.taken_provider_ids(me + 1000, {"tmdb": "1"}) == {"tmdb": [me]}
        await repo.update_actor(me, provider_ids={"tmdb": "1"}, height=160)  # 索引里有待更新的, 下次查询会重读
    async with repo._write_session() as session:
        actor = await session.get(Actor, me)
        assert actor is not None
        actor.provider_ids = {"tmdb": "2"}
        session.add(actor)
        await session.flush()
        index = actor_page_index(session)
        assert await index.owners(session, MERGED, {"tmdb": "2"}) == {me}
        await session.rollback()
    async with repo._session() as session:
        assert await index.owners(session, MERGED, {"tmdb": "2"}) == set()
        assert await index.owners(session, MERGED, {"tmdb": "1"}) == {me}


async def test_reaching_the_recheck_depth_limit_is_logged(repo: Repository) -> None:
    other = await _actor(repo, "乙野みく", "RT-101", gender=ActorGender.FEMALE)
    with structlog.testing.capture_logs() as logs, actor_recheck_scope(999, depth=MAX_RECHECK_DEPTH, sync_nfo=False):
        async with repo._write_session() as session:
            note_partner_recheck(session, [other])
            await session.commit()
    [entry] = [e for e in logs if e["log_level"] == "warning"]
    assert entry["actor_id"] == 999 and entry["not_rechecked"] == [other]


async def test_recheck_merged_into_a_queued_task_is_still_waited_for(repo: Repository) -> None:
    other = await _actor(repo, "乙野みく", "RT-101", gender=ActorGender.FEMALE)
    await repo.create_task(TaskType.ACTOR_SCRAPE, ActorScrapePayload(actor_id=other))
    assert not await repo.actor_rechecks_active()
    with actor_recheck_scope(999, depth=0, sync_nfo=False):
        async with repo._write_session() as session:
            note_partner_recheck(session, [other])
            await session.commit()
    async with repo._session() as session:
        [task] = (await session.exec(select(Task).where(Task.type == TaskType.ACTOR_SCRAPE))).all()
    assert await repo.actor_rechecks_active() and not task.payload.get("offline")  # 完整刮削没被降级
