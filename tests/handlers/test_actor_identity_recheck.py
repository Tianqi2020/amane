"""身份核对的补强: unchecked 记待审、性别 / 影片变了自动离线重算、影片侧佐证、缓存按天数过期."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from sqlmodel import col, select

from amane.aggregate.actor_identity import FILL_ONLY
from amane.config import ActorScrapingConfig, HotSettings
from amane.crawlers.actor import ActorFetcher, ActorMetadata
from amane.db.models import (
    Actor,
    ActorFieldReviewKind,
    FacetDedupReview,
    FacetDedupSource,
    FacetDedupStatus,
    FacetKind,
    Task,
    TaskStatus,
    TaskType,
)
from amane.db.repo_types import FacetGroupDraft
from amane.db.repos.actor_field_reviews import ActorIdentityDraft
from amane.enums import ActorGender, SiteName
from amane.handlers import rule_targets
from amane.handlers.actor_scrape import ActorScrapeHandler
from amane.handlers.models import ActorScrapePayload

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


class _Crawler:
    def __init__(self, meta: ActorMetadata | None):
        self._meta = meta
        self.calls = 0

    async def fetch(self, name: str) -> ActorMetadata | None:
        self.calls += 1
        return self._meta


class _Factory:
    def __init__(self, crawlers: dict[str, _Crawler]):
        self.crawlers = crawlers

    async def get_actor_crawlers(self, names: Iterable[str]) -> dict[str, ActorFetcher]:
        return {n: self.crawlers[n] for n in names if n in self.crawlers}


def _hot(*sites: SiteName, max_age: int = 30) -> HotSettings:
    return HotSettings(
        actor_scraping=ActorScrapingConfig(
            profile_sites=list(sites),
            image_sites=[],
            download_images=False,
            javdb_mode="always",
            cache_max_age_days=max_age,
        )
    )


async def _actor(
    repo: Repository,
    name: str,
    number: str,
    *,
    gender: ActorGender,
    raw: Mapping[str, Mapping[str, object]] | None = None,
) -> int:
    await repo.upsert_metadata(
        number=number, actors=[name], release="2020-03-01", raw={k: dict(v) for k, v in (raw or {}).items()}
    )
    [actor] = await repo.get_actors_by_names([name])
    assert actor.id is not None
    if actor.gender != gender:
        actor.gender = gender
        await repo.save_actor(actor)
    return actor.id


async def _run(repo: Repository, factory: _Factory, hot: HotSettings, payload: ActorScrapePayload) -> None:
    handler = ActorScrapeHandler(repo, factory, AsyncMock(), hot, web_client=None)
    result = await handler.handle(payload)
    assert result.success, result.error


async def test_unchecked_site_gets_a_review_row(repo: Repository) -> None:
    actor_id = await _actor(repo, "甲乙", "UC-1", gender=ActorGender.UNKNOWN)
    factory = _Factory({"avbase": _Crawler(None), "minnano": _Crawler(ActorMetadata(name="丙丁"))})
    await _run(repo, factory, _hot(SiteName.AVBASE, SiteName.MINNANO), ActorScrapePayload(actor_id=actor_id))
    records = {r.site: r.status for r in await repo.list_actor_identity_records(actor_id)}
    assert records.get("minnano") == "unchecked"
    rows = await repo.list_actor_field_reviews(actor_id=actor_id)
    assert [(r.field, r.kind) for r in rows] == [("source:minnano", ActorFieldReviewKind.UNVERIFIED)]


async def test_gender_learned_queues_an_offline_recheck(repo: Repository) -> None:
    actor_id = await _actor(repo, "甲乙", "UC-2", gender=ActorGender.UNKNOWN)
    factory = _Factory({"avbase": _Crawler(None), "minnano": _Crawler(ActorMetadata(name="丙丁"))})
    await _run(repo, factory, _hot(SiteName.AVBASE, SiteName.MINNANO), ActorScrapePayload(actor_id=actor_id))
    repo.set_actor_scrape_gate(lambda: True)
    await repo.update_actor(actor_id, gender=ActorGender.FEMALE)
    async with repo._session() as session:
        tasks = (await session.exec(select(Task).where(col(Task.type) == TaskType.ACTOR_SCRAPE))).all()
    queued = [t for t in tasks if t.status == TaskStatus.QUEUED and t.payload.get("actor_id") == actor_id]
    assert [t.payload.get("offline") for t in queued] == [True]


async def test_new_film_for_an_unsettled_actor_queues_an_offline_recheck(repo: Repository) -> None:
    actor_id = await _actor(repo, "甲乙", "UC-3", gender=ActorGender.UNKNOWN)
    factory = _Factory({"avbase": _Crawler(None), "minnano": _Crawler(ActorMetadata(name="丙丁"))})
    await _run(repo, factory, _hot(SiteName.AVBASE, SiteName.MINNANO), ActorScrapePayload(actor_id=actor_id))
    repo.set_actor_scrape_gate(lambda: True)
    await repo.upsert_metadata(number="UC-4", actors=["甲乙"])
    async with repo._session() as session:
        tasks = (await session.exec(select(Task).where(col(Task.type) == TaskType.ACTOR_SCRAPE))).all()
    assert [t.payload.get("offline") for t in tasks if t.payload.get("actor_id") == actor_id] == [True]


def _cast_apart(name: str) -> dict[str, dict[str, object]]:
    """影片侧佐证要的最小形状: 一个来源写别名, 另一个来源写展示名."""
    written = {"javbus": name, "javdb": "元木小夜"}
    return {site: {"actors": [{"name": n, "gender": "female"}]} for site, n in written.items()}


async def test_offline_recheck_sends_no_request_and_recomputes_from_snapshots(repo: Repository) -> None:
    actor_id = await _actor(repo, "甲乙", "OF-1", gender=ActorGender.UNKNOWN)
    crawler = _Crawler(ActorMetadata(name="丙丁", film_numbers=["OF-1"], films_complete=True))
    factory = _Factory({"avbase": _Crawler(None), "minnano": crawler})
    hot = _hot(SiteName.AVBASE, SiteName.MINNANO)
    await _run(repo, factory, hot, ActorScrapePayload(actor_id=actor_id))
    assert crawler.calls >= 1
    before = crawler.calls
    # 作品佐证出现 (库里影片与页面作品重合): 离线重算后不再 unchecked, 且没有任何请求
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.gender = ActorGender.FEMALE
    await repo.save_actor(actor)
    await _run(repo, factory, hot, ActorScrapePayload(actor_id=actor_id, offline=True))
    assert crawler.calls == before
    assert all(c.calls == (before if c is crawler else c.calls) for c in factory.crawlers.values())
    records = {r.site: r.status for r in await repo.list_actor_identity_records(actor_id)}
    assert records["minnano"] == "accepted"


async def test_film_side_evidence_confirms_a_page_whose_list_does_not_overlap(repo: Repository) -> None:
    """库里挂着元木小夜的影片, 网上来源的出演名单写的是有本紗世: 页面主名对上, 就算作品佐证 (作品表不重合也行)."""
    cast = _cast_apart("有本紗世")
    actor_id = await _actor(repo, "元木小夜", "HUNT-783", gender=ActorGender.FEMALE, raw=cast)
    page = ActorMetadata(name="有本紗世", film_numbers=["ZZZ-001", "ZZZ-002"], birthday="1990-03-01")
    factory = _Factory({"minnano": _Crawler(page)})
    await _run(repo, factory, _hot(SiteName.MINNANO), ActorScrapePayload(actor_id=actor_id, use_cache=set()))
    [record] = await repo.list_actor_identity_records(actor_id)
    assert record.status == "accepted" and record.evidence == "confirmed"
    assert record.detail["cast_matched_numbers"] == ["hunt783"]
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.birthday == "1990-03-01"


async def test_page_name_that_is_another_actor_goes_to_merge_review(repo: Repository) -> None:
    cast = _cast_apart("有本紗世")
    actor_id = await _actor(repo, "元木小夜", "HUNT-783", gender=ActorGender.FEMALE, raw=cast)
    await _actor(repo, "有本紗世", "OTHER-1", gender=ActorGender.FEMALE)
    page = ActorMetadata(name="有本紗世", current_name="有本紗世", film_numbers=["ZZZ-001"])
    factory = _Factory({"minnano": _Crawler(page)})
    await _run(repo, factory, _hot(SiteName.MINNANO), ActorScrapePayload(actor_id=actor_id, use_cache=set()))
    async with repo._session() as session:
        rows = (await session.exec(select(FacetDedupReview))).all()
    [row] = [r for r in rows if r.source is FacetDedupSource.CAST_NAME]
    assert row.kind is FacetKind.ACTOR and set(row.names) == {"元木小夜", "有本紗世"}
    assert row.suggested_canonical == "有本紗世" and row.status.value == "pending"  # 现艺名, 不自动合并


@pytest.mark.parametrize(
    ("page", "others", "proposed"),
    [
        pytest.param(
            ActorMetadata(name="乙葉ののか", aliases=["北川えりか"], film_numbers=["ZZZ-001"]),
            {"上坂めい": ("X-2", ["北川えりか"]), "葉山めい": ("X-3", ["北川えりか"])},
            set[str](),
            id="只靠只写名的共用别名连到别人: 不提",
        ),
        pytest.param(
            ActorMetadata(name="有本紗世", current_name="有本紗世", film_numbers=["ZZZ-001"]),
            {"有本紗世": (None, [])},
            set[str](),
            id="对方在库里一部作品都没有: 不提",
        ),
        pytest.param(
            ActorMetadata(name="有本紗世", current_name="有本紗世", film_numbers=["ZZZ-001"]),
            {"有本紗世": ("X-4", [])},
            {"有本紗世"},
            id="全名互列且对方有作品: 照常提",
        ),
        pytest.param(
            ActorMetadata(name="伊藤絵里", aliases=["有本紗世", "Kaori"], film_numbers=["ZZZ-001"]),
            {"KAORI": ("X-5", []), "遥野結愛": ("X-6", ["Kaori"])},
            set[str](),
            id="只靠单独一个名的罗马字连到对方: 不提",
        ),
    ],
)
async def test_cast_name_merge_needs_a_sound_link_and_films(
    repo: Repository, page: ActorMetadata, others: dict[str, tuple[str | None, list[str]]], proposed: set[str]
) -> None:
    """(fork) 页面别名里的「北川えりか」挂在好几位演员身上: 和 sougouwiki 艺名合并同一口径, 只靠共用别名 / 短假名连上的不提待审,
    对方没有作品的也不提."""
    cast_name = page.aliases[0] if page.aliases else page.name
    assert cast_name is not None
    cast = _cast_apart(cast_name)
    actor_id = await _actor(repo, "元木小夜", "HUNT-783", gender=ActorGender.FEMALE, raw=cast)
    for name, (number, aliases) in others.items():
        if number is not None:
            await _actor(repo, name, number, gender=ActorGender.FEMALE)
        else:
            async with repo._write_session() as session:
                session.add(Actor(name=name, gender=ActorGender.FEMALE))
                await session.commit()
        [other] = await repo.get_actors_by_names([name])
        assert other.id is not None
        for alias in aliases:
            await repo.add_actor_alias(other.id, alias)
    factory = _Factory({"minnano": _Crawler(page)})
    await _run(repo, factory, _hot(SiteName.MINNANO), ActorScrapePayload(actor_id=actor_id, use_cache=set()))
    [record] = await repo.list_actor_identity_records(actor_id)
    assert record.detail.get("cast_matched_numbers") == ["hunt783"]  # 靠影片侧证据采信, 才会走到提待审
    async with repo._session() as session:
        rows = (await session.exec(select(FacetDedupReview))).all()
    got = {n for r in rows if r.source is FacetDedupSource.CAST_NAME for n in r.names} - {"元木小夜"}
    assert got == proposed


async def test_short_kana_credit_is_no_evidence_and_proposes_nothing(repo: Repository) -> None:
    """(用户 12-21 第 2 轮) 名单里只写名的短假名 (えりか) 同名的人多: 不算影片侧佐证, 页面不采用, 也不提合并."""
    cast = _cast_apart("えりか")
    actor_id = await _actor(repo, "元木小夜", "HUNT-784", gender=ActorGender.FEMALE, raw=cast)
    await _actor(repo, "えりか", "X-1", gender=ActorGender.FEMALE)
    page = ActorMetadata(name="乙葉ののか", aliases=["えりか"], film_numbers=["ZZZ-001"])
    factory = _Factory({"minnano": _Crawler(page)})
    await _run(repo, factory, _hot(SiteName.MINNANO), ActorScrapePayload(actor_id=actor_id, use_cache=set()))
    [record] = await repo.list_actor_identity_records(actor_id)
    assert record.status != "accepted" and "cast_matched_numbers" not in record.detail
    async with repo._session() as session:
        rows = (await session.exec(select(FacetDedupReview))).all()
    assert not [r for r in rows if r.source is FacetDedupSource.CAST_NAME]


async def test_no_cast_evidence_still_holds_a_page_with_a_different_name(repo: Repository) -> None:
    actor_id = await _actor(repo, "元木小夜", "HUNT-900", gender=ActorGender.FEMALE)
    page = ActorMetadata(name="有本紗世", film_numbers=["ZZZ-001", "ZZZ-002"])
    factory = _Factory({"minnano": _Crawler(page)})
    await _run(repo, factory, _hot(SiteName.MINNANO), ActorScrapePayload(actor_id=actor_id, use_cache=set()))
    [record] = await repo.list_actor_identity_records(actor_id)
    assert record.status != "accepted"


async def _cached_scrape(repo: Repository, fetched_at: str | None, *, max_age: int = 30) -> int:
    actor_id = await _actor(repo, "甲乙", "CA-1", gender=ActorGender.FEMALE)
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    snap: dict[str, object] = {"name": "甲乙"}
    if fetched_at is not None:
        snap["fetched_at"] = fetched_at
    actor.raw = {"minnano": snap}
    await repo.save_actor(actor)
    crawler = _Crawler(ActorMetadata(name="甲乙"))
    await _run(
        repo,
        _Factory({"minnano": crawler}),
        _hot(SiteName.MINNANO, max_age=max_age),
        ActorScrapePayload(actor_id=actor_id),
    )
    return crawler.calls


def _ago(days: int) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).isoformat()


async def test_fresh_cached_snapshot_is_reused(repo: Repository) -> None:
    assert await _cached_scrape(repo, _ago(3)) == 0


async def test_snapshot_older_than_the_limit_is_refetched(repo: Repository) -> None:
    assert await _cached_scrape(repo, _ago(45)) >= 1


async def test_snapshot_without_a_time_counts_as_expired(repo: Repository) -> None:
    assert await _cached_scrape(repo, None) >= 1


async def test_zero_days_disables_the_age_check(repo: Repository) -> None:
    assert await _cached_scrape(repo, _ago(400), max_age=0) == 0


async def test_recheck_not_requeued_when_inputs_are_unchanged(repo: Repository) -> None:
    """影片被重新刮削只是把同一批演员关联删掉再插回: 性别与名下影片没变, 离线复核不再重复排; 真有新影片才排."""
    actor_id = await _actor(repo, "甲乙", "UC-5", gender=ActorGender.UNKNOWN)
    factory = _Factory({"avbase": _Crawler(None), "minnano": _Crawler(ActorMetadata(name="丙丁"))})
    await _run(repo, factory, _hot(SiteName.AVBASE, SiteName.MINNANO), ActorScrapePayload(actor_id=actor_id))
    repo.set_actor_scrape_gate(lambda: True)

    async def queued() -> list[Task]:
        async with repo._session() as session:
            rows = (await session.exec(select(Task).where(col(Task.type) == TaskType.ACTOR_SCRAPE))).all()
        return [t for t in rows if t.payload.get("actor_id") == actor_id]

    await repo.upsert_metadata(number="UC-5", actors=["甲乙"], release="2020-03-01")  # 重写同一部片
    assert await queued() == []
    await repo.upsert_metadata(number="UC-6", actors=["甲乙"])  # 新挂上一部
    assert len(await queued()) == 1


async def test_namesake_page_aliases_are_withdrawn(repo: Repository) -> None:
    """(fork) 同艺名另一个人的页面写进来的别名撤掉; 核对通过的页面自己列的艺名留下."""
    actor_id = await _actor(repo, "虚構ゆりな", "ZZK-001", gender=ActorGender.FEMALE)
    for alias in ("虚叶", "虚偽ゆめ"):
        await repo.add_actor_alias(actor_id, alias)
    hers = ActorMetadata(
        name="虚構ゆりな",
        aliases=["虚叶"],
        film_numbers=["ZZK-001"],
        birthday="1990-08-19",
        height=160,
        bust=95,
        waist=63,
        hip=86,
    )
    namesake = ActorMetadata(
        name="虚叶", aliases=["虚偽ゆめ"], birthday="1988-12-24", height=154, bust=83, waist=54, hip=82
    )
    factory = _Factory({"minnano": _Crawler(hers), "wikipedia": _Crawler(hers), "javstash": _Crawler(namesake)})
    hot = _hot(SiteName.MINNANO, SiteName.WIKIPEDIA, SiteName.JAVSTASH)
    await _run(repo, factory, hot, ActorScrapePayload(actor_id=actor_id, use_cache=set()))
    records = {r.site: r.status for r in await repo.list_actor_identity_records(actor_id)}
    assert records["javstash"] == "foreign"
    aliases = await repo.get_actor_aliases(actor_id)
    assert "虚叶" in aliases and "虚偽ゆめ" not in aliases


def _credit(name: str) -> dict[str, object]:
    return {"actors": [{"name": name, "gender": "female"}]}


@pytest.mark.parametrize(
    ("other", "credits", "costar", "declined", "proposed"),
    [
        pytest.param(
            "虚奈りく",
            {"official": "虚那りく", "avbase": "虚奈りく", "avwiki": "仮名うみ"},
            False,
            False,
            True,
            id="两个来源组写成名字极像的另一位: 提",
        ),
        pytest.param(
            "別名花子",
            {"javlibrary": "別名花子", "javbus": "別名花子", "mousouzoku": "別名花子"},
            False,
            False,
            False,
            id="名字不像: 不提",
        ),
        pytest.param(
            "虚奈りく",
            {"dmm": "虚奈りく", "r18dev": "虚奈りく"},
            False,
            False,
            False,
            id="只有一个来源组: 不提",
        ),
        pytest.param("虚奈りく", {"avbase": "虚奈りく", "avwiki": "仮名うみ"}, True, False, False, id="多人片不看"),
        pytest.param(
            "虚奈りく", {"avbase": "虚奈りく", "avwiki": "仮名うみ"}, False, True, False, id="用户判过不是同一个"
        ),
    ],
)
async def test_solo_credits_under_a_lookalike_name_propose_a_merge(
    repo: Repository, other: str, credits: dict[str, str], costar: bool, declined: bool, proposed: bool
) -> None:
    raw = {site: _credit(name) for site, name in credits.items()}
    cast = ["虚那りく", *(["虚構共演"] if costar else [])]
    await repo.upsert_metadata(number="ZZK-040", actors=cast, release="2020-03-01", raw=raw)
    [mine] = await repo.get_actors_by_names(["虚那りく"])
    assert mine.id is not None
    await repo.update_actor(mine.id, gender=ActorGender.FEMALE)
    actor_id = await _actor(repo, other, "ZZK-041", gender=ActorGender.FEMALE)
    await repo.add_actor_alias(actor_id, "仮名うみ")
    if declined:
        draft = FacetGroupDraft(
            kind=FacetKind.ACTOR,
            names=["虚那りく", other],
            suggested_canonical=other,
            reason="x",
            source=FacetDedupSource.CAST_NAME,
        )
        row = await repo.add_pending_facet_dedup(draft)
        assert row is not None
        async with repo._write_session() as session:
            stored = await session.get(FacetDedupReview, row.id)
            assert stored is not None
            stored.status = FacetDedupStatus.REJECTED
            session.add(stored)
            await session.commit()
    factory = _Factory({"minnano": _Crawler(None)})
    await _run(repo, factory, _hot(SiteName.MINNANO), ActorScrapePayload(actor_id=mine.id, use_cache=set()))
    async with repo._session() as session:
        rows = (await session.exec(select(FacetDedupReview))).all()
    # 官方名单署别人的名字另有现名待审 (``rule``), 这里只看本条规则提的
    pending = [r for r in rows if r.status is FacetDedupStatus.PENDING and r.source is FacetDedupSource.CAST_NAME]
    if not proposed:
        assert not pending
        return
    [row] = pending
    assert set(row.names) == {"虚那りく", other}
    assert "ZZK-040" in row.reason and "仮名うみ" in row.reason


async def test_solo_credits_do_not_add_to_a_pair_already_waiting(repo: Repository) -> None:
    raw = {"avbase": _credit("虚奈りく"), "avwiki": _credit("虚奈りく")}
    actor_id = await _actor(repo, "虚那りく", "ZZK-042", gender=ActorGender.FEMALE, raw=raw)
    await _actor(repo, "虚奈りく", "ZZK-043", gender=ActorGender.FEMALE)
    draft = FacetGroupDraft(
        kind=FacetKind.ACTOR, names=["虚那りく", "虚奈りく"], reason="旧", source=FacetDedupSource.SITE_ID
    )
    assert await repo.add_pending_facet_dedup(draft) is not None
    factory = _Factory({"minnano": _Crawler(None)})
    await _run(repo, factory, _hot(SiteName.MINNANO), ActorScrapePayload(actor_id=actor_id, use_cache=set()))
    async with repo._session() as session:
        [row] = (await session.exec(select(FacetDedupReview))).all()
    assert row.source is FacetDedupSource.SITE_ID and row.reason == "旧"


@pytest.mark.parametrize("scraped", ["虚那りく", "虚奈りく"])
async def test_solo_credits_count_both_ways_and_suggest_the_same_name(repo: Repository, scraped: str) -> None:
    """只有影片多的那一位的单人片投票: 刮哪一位都能提, 建议名都是影片多的那一位."""
    raw = {"avbase": _credit("虚那りく"), "avwiki": _credit("虚那りく")}
    await _actor(repo, "虚那りく", "ZZK-044", gender=ActorGender.FEMALE)
    await _actor(repo, "虚奈りく", "ZZK-045", gender=ActorGender.FEMALE, raw=raw)
    await repo.upsert_metadata(number="ZZK-046", actors=["虚奈りく"])
    [person] = await repo.get_actors_by_names([scraped])
    assert person.id is not None
    factory = _Factory({"minnano": _Crawler(None)})
    await _run(repo, factory, _hot(SiteName.MINNANO), ActorScrapePayload(actor_id=person.id, use_cache=set()))
    async with repo._session() as session:
        rows = (await session.exec(select(FacetDedupReview))).all()
    [row] = [r for r in rows if r.status is FacetDedupStatus.PENDING and r.source is FacetDedupSource.CAST_NAME]
    assert row.suggested_canonical == "虚奈りく" and row.names == ["虚奈りく", "虚那りく"]


async def test_gender_settled_in_the_same_scrape_rechecks_unchecked_sites(repo: Repository) -> None:
    """(fork, Q595) 性别这次刮削里才定下: 当场离线重核没用上的站 (输入指纹记的已是新性别, 别的路径不会排)."""
    actor_id = await _actor(repo, "甲乙", "UC-9", gender=ActorGender.UNKNOWN)
    factory = _Factory(
        {
            "avbase": _Crawler(None),
            "minnano": _Crawler(ActorMetadata(name="甲乙", film_numbers=["UC-9"], films_complete=True)),
            "javdatabase": _Crawler(ActorMetadata(name="甲乙")),
        }
    )
    await _run(
        repo,
        factory,
        _hot(SiteName.AVBASE, SiteName.MINNANO, SiteName.JAVDATABASE),
        ActorScrapePayload(actor_id=actor_id),
    )
    [actor] = await repo.get_actors([actor_id])
    assert actor.gender is ActorGender.FEMALE
    records = {r.site: r.status for r in await repo.list_actor_identity_records(actor_id)}
    assert records.get("javdatabase") not in (None, "unchecked")


async def test_registry_rerun_rechecks_unchecked_sites_of_an_actor_whose_gender_is_already_known(
    repo: Repository,
) -> None:
    """(fork, Q595) 已有数据: 性别早已是 female、还有 ``unchecked`` 记录的演员, 按登记挑中后离线重刮一次就重核掉."""
    actor_id = await _actor(repo, "甲乙", "UC-8", gender=ActorGender.UNKNOWN)
    factory = _Factory(
        {
            "avbase": _Crawler(None),
            "minnano": _Crawler(ActorMetadata(name="甲乙", film_numbers=["UC-8"], films_complete=True)),
            "javdatabase": _Crawler(ActorMetadata(name="甲乙")),
        }
    )
    hot = _hot(SiteName.AVBASE, SiteName.MINNANO, SiteName.JAVDATABASE)
    await _run(repo, factory, hot, ActorScrapePayload(actor_id=actor_id))
    draft = ActorIdentityDraft("javdatabase", "none", "unchecked", 0, 0, "性别未知, 没有作品佐证", {}, None)
    await repo.replace_actor_identity_records(actor_id, [draft])
    await repo.update_actor(actor_id, gender=ActorGender.FEMALE)
    assert actor_id in await rule_targets.actor_targets(["actor-q595-gender-settled"], repo, [actor_id])
    await _run(repo, factory, hot, ActorScrapePayload(actor_id=actor_id, offline=True, no_organize=True))
    records = {r.site: r.status for r in await repo.list_actor_identity_records(actor_id)}
    assert records["javdatabase"] != "unchecked"


async def test_new_old_name_credit_rechecks_a_fill_only_actor(repo: Repository) -> None:
    """(fork, Q601) 影片补问到署她旧名的站时, 有只填空站的演员排一次离线复核; 名单没有新名字就不排."""
    actor_id = await _actor(repo, "甲乙", "UC-601", gender=ActorGender.FEMALE)
    draft = ActorIdentityDraft("stashdb", "name_only", "adopted", 0, 0, "", {FILL_ONLY: True}, None)
    await repo.replace_actor_identity_records(actor_id, [draft])
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.raw = {"stashdb": {"name": "甲乙", "aliases": ["旧名花子"]}}
    await repo.save_actor(actor)
    repo.set_actor_scrape_gate(lambda: True)

    async def queued() -> list[object]:
        async with repo._session() as session:
            tasks = (await session.exec(select(Task).where(col(Task.type) == TaskType.ACTOR_SCRAPE))).all()
        return [t.payload.get("offline") for t in tasks if t.payload.get("actor_id") == actor_id]

    await repo.upsert_metadata(number="UC-601", actors=["甲乙"], raw={"javbus": {"actors": [{"name": "甲乙"}]}})
    assert await queued() == []
    await repo.upsert_metadata(number="UC-601", actors=["甲乙"], raw={"javlibrary": {"actors": [{"name": "旧名花子"}]}})
    assert await queued() == [True]


async def test_q595_rerun_leaves_actors_whose_gender_is_still_unknown(repo: Repository) -> None:
    """(fork, Q595) 性别还没定下的, 重核了也还是 ``unchecked``: 登记挑人不挑."""
    unknown = await _actor(repo, "甲丙", "UC-21", gender=ActorGender.UNKNOWN)
    known = await _actor(repo, "甲丁", "UC-22", gender=ActorGender.FEMALE)
    draft = ActorIdentityDraft("javdatabase", "none", "unchecked", 0, 0, "性别未知, 没有作品佐证", {}, None)
    for actor_id in (unknown, known):
        await repo.replace_actor_identity_records(actor_id, [draft])
    picked = await rule_targets.actor_targets(["actor-q595-gender-settled"], repo, [unknown, known])
    assert set(picked) == {known}


async def test_q319_rerun_picks_pages_released_despite_an_official_conflict(repo: Repository) -> None:
    """(fork, Q319) 已有数据: 有官方名单冲突却靠作品号重合放回的, 按登记挑中重判."""
    released = await _actor(repo, "甲戊", "UC-31", gender=ActorGender.FEMALE)
    plain = await _actor(repo, "甲己", "UC-32", gender=ActorGender.FEMALE)
    for actor_id, detail in ((released, {"official_conflict_count": 3, "cross_site_with": "javdb"}), (plain, {})):
        draft = ActorIdentityDraft("avwiki_perfect", "none", "accepted", 0, 2, "放回", detail, None)
        await repo.replace_actor_identity_records(actor_id, [draft])
    picked = await rule_targets.actor_targets(["actor-q319-conflict-release"], repo, [released, plain])
    assert set(picked) == {released}


async def test_q319_rerun_picks_pages_whose_numbers_carry_series_digits(repo: Repository) -> None:
    """(fork, Q319) 已有数据: 页面番号带系列数字段、现在对出官方名单冲突的演员 (2044) 也按登记挑中."""
    for number in ("EEE-001", "EEE-002"):
        raw = {"dmm": {"title": "単体", "tags": ["単体作品"], "actors": [{"name": "乙野桃子", "gender": "female"}]}}
        await repo.upsert_metadata(number=number, actors=["乙野桃子"], release="2021-01-01", raw=raw)
    hit = await _actor(repo, "甲庚", "UC-41", gender=ActorGender.FEMALE)
    plain = await _actor(repo, "甲辛", "UC-42", gender=ActorGender.FEMALE)
    for actor_id, numbers in ((hit, ["071EEE-001", "263EEE-002"]), (plain, ["EEE-001"])):
        [actor] = await repo.get_actors([actor_id])
        actor.raw = {"avwiki_perfect": {"name": actor.name, "film_numbers": numbers}}
        await repo.save_actor(actor)
    picked = await rule_targets.actor_targets(["actor-q319-conflict-release"], repo, [hit, plain])
    assert set(picked) == {hit}
