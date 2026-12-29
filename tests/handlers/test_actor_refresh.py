"""每月更新演员资料 (fork): 核对模式下「来源没变就不更新」「站点下架保留旧快照」, 以及例行任务选人与入队."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from sqlmodel import col, update

from amane.config import ActorScrapingConfig, HotSettings, MediaServerConfig
from amane.crawlers.actor import ActorFetcher, ActorMetadata
from amane.db.actor_overview import source_hash
from amane.db.models import Actor, ActorTaglineTranslation, FacetKind, OverviewTranslationStatus, TaskType
from amane.enums import ActorGender, SiteName
from amane.handlers.actor_refresh import ActorRefreshPayload, queue_actor_refresh, snapshot_unchanged
from amane.handlers.actor_scrape import ActorScrapeHandler
from amane.handlers.models import ActorScrapePayload, CacheKind

if TYPE_CHECKING:
    from amane.db.repository import Repository


class _Crawler:
    def __init__(self, hit: ActorMetadata | None):
        self.hit = hit
        self.calls = 0

    async def fetch(self, name: str) -> ActorMetadata | None:
        self.calls += 1
        return self.hit.model_copy(deep=True) if self.hit is not None else None


class _Factory:
    def __init__(self, crawlers: dict[str, _Crawler]):
        self._crawlers = crawlers

    async def get_actor_crawlers(self, names: Iterable[str]) -> dict[str, ActorFetcher]:
        return {n: self._crawlers[n] for n in names if n in self._crawlers}


@pytest.fixture
def hot() -> HotSettings:
    cfg = HotSettings(
        actor_scraping=ActorScrapingConfig(
            profile_sites=[SiteName.MINNANO], image_sites=[SiteName.GFRIENDS], download_images=False, auto_push=True
        )
    )
    cfg.media_server = MediaServerConfig(url="http://media.local:8096", api_key="key")
    return cfg


def _profile(overview: str = "デビュー bio", aliases: list[str] | None = None) -> ActorMetadata:
    return ActorMetadata(
        name="Alice", overview=overview, birthday="1990-03-01", aliases=aliases or ["ありす"], fetched_at="2026-01-01"
    )


def _avatar(url: str = "https://img.example/a.jpg") -> ActorMetadata:
    return ActorMetadata(name="Alice", image_urls=[url], fetched_at="2026-01-01")


async def _actor(repo: Repository, name: str = "Alice") -> int:
    await repo.upsert_metadata(number=f"RF-{name}", actors=[name])
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    actor_id = next(a.id for a in actors if a.name == name)
    assert actor_id is not None
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.gender = ActorGender.FEMALE
    await repo.save_actor(actor)
    return actor_id


async def _actor_without_works(repo: Repository, name: str) -> int:
    async with repo._write_session() as session:
        actor = Actor(name=name)
        session.add(actor)
        await session.commit()
        assert actor.id is not None
        return actor.id


def _handler(repo: Repository, hot: HotSettings, minnano: _Crawler, gfriends: _Crawler) -> ActorScrapeHandler:
    return ActorScrapeHandler(
        repo, _Factory({"minnano": minnano, "gfriends": gfriends}), AsyncMock(), hot, web_client=None
    )


async def _first_scrape(handler: ActorScrapeHandler, actor_id: int) -> None:
    result = await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))
    assert result.success
    assert result.followups  # 首次抓取照常有推送后继


def _check(actor_id: int) -> ActorScrapePayload:
    return ActorScrapePayload(actor_id=actor_id, use_cache={CacheKind.metadata, CacheKind.trans}, only_changed=True)


@pytest.mark.asyncio(loop_scope="function")
async def test_nothing_changed_writes_nothing_and_queues_no_followups(repo: Repository, hot: HotSettings) -> None:
    actor_id = await _actor(repo)
    minnano, gfriends = _Crawler(_profile()), _Crawler(_avatar())
    handler = _handler(repo, hot, minnano, gfriends)
    await _first_scrape(handler, actor_id)
    before = await repo.get_actor(actor_id)
    assert before is not None
    # 站点只是抓取时间变了 (内容相同): 视为没变.
    minnano.hit = _profile().model_copy(update={"fetched_at": "2026-02-01"})

    result = await handler.handle(_check(actor_id))

    assert result.success and result.result is not None
    assert (minnano.calls, gfriends.calls) == (2, 2)  # 核对模式照常向各站请求
    assert result.result.unchanged is True
    assert result.followups == []  # 不翻译、不推送
    after = await repo.get_actor(actor_id)
    assert after is not None
    assert after.raw == before.raw  # 快照连抓取时间都不动
    assert after.updated_at == before.updated_at
    assert after.overview == before.overview


@pytest.mark.asyncio(loop_scope="function")
async def test_nothing_changed_still_records_first_layer_sources(
    repo: Repository, hot: HotSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """全部没变提前结束时, 本次真请求的来源记录 (第一层) 仍要写."""
    actor_id = await _actor(repo)
    minnano, gfriends = _Crawler(_profile()), _Crawler(_avatar())
    handler = _handler(repo, hot, minnano, gfriends)
    await _first_scrape(handler, actor_id)
    recorder = AsyncMock()
    monkeypatch.setattr(ActorScrapeHandler, "_record_sources", recorder)

    result = await handler.handle(_check(actor_id))

    assert result.result is not None and result.result.unchanged is True
    assert recorder.await_count == 2  # 每站取到就写一次
    assert {o.key for call in recorder.await_args_list for o in call.args[1]} == {"minnano", "gfriends"}


@pytest.mark.asyncio(loop_scope="function")
async def test_unsettled_identity_forces_full_flow_even_when_nothing_changed(
    repo: Repository, hot: HotSettings
) -> None:
    """库里有 identity_unchecked 的站时, 内容没变也不提前结束 (要重新核对身份)."""
    actor_id = await _actor(repo)
    minnano, gfriends = _Crawler(_profile()), _Crawler(_avatar())
    handler = _handler(repo, hot, minnano, gfriends)
    await _first_scrape(handler, actor_id)
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.raw = {**actor.raw, "minnano": {**actor.raw["minnano"], "identity_unchecked": True}}
    await repo.save_actor(actor)

    result = await handler.handle(_check(actor_id))

    assert result.success and result.result is not None
    assert result.result.unchanged is False


@pytest.mark.asyncio(loop_scope="function")
async def test_changed_site_only_updates_that_site(repo: Repository, hot: HotSettings) -> None:
    actor_id = await _actor(repo)
    minnano, gfriends = _Crawler(_profile()), _Crawler(_avatar())
    handler = _handler(repo, hot, minnano, gfriends)
    await _first_scrape(handler, actor_id)
    before = await repo.get_actor(actor_id)
    assert before is not None
    minnano.hit = _profile(overview="デビュー 新简介")

    result = await handler.handle(_check(actor_id))

    assert result.success and result.result is not None
    assert result.result.unchanged is False
    assert result.followups  # 有变化照常推送
    after = await repo.get_actor(actor_id)
    assert after is not None
    assert after.overview == "デビュー 新简介"
    assert after.raw["minnano"]["overview"] == "デビュー 新简介"
    assert after.raw["gfriends"] == before.raw["gfriends"]  # 没变的站快照原样不动


@pytest.mark.asyncio(loop_scope="function")
async def test_taken_down_site_keeps_last_version(repo: Repository, hot: HotSettings) -> None:
    actor_id = await _actor(repo)
    minnano, gfriends = _Crawler(_profile()), _Crawler(_avatar())
    handler = _handler(repo, hot, minnano, gfriends)
    await _first_scrape(handler, actor_id)
    before = await repo.get_actor(actor_id)
    assert before is not None
    # 资料站下架 (查无此人), 头像站换了图: 资料站的旧快照与字段保留.
    minnano.hit = None
    gfriends.hit = _avatar("https://img.example/b.jpg")

    result = await handler.handle(_check(actor_id))

    assert result.success and result.result is not None
    assert "minnano" in result.result.stale_sites
    after = await repo.get_actor(actor_id)
    assert after is not None
    assert after.overview == "デビュー bio"
    assert after.birthday == "1990-03-01"
    assert after.image_urls == ["https://img.example/b.jpg"]
    kept = {k: v for k, v in after.raw["minnano"].items() if k != "_stale"}
    assert kept == {k: v for k, v in before.raw["minnano"].items() if k != "_stale"}
    assert "_stale" in after.raw["minnano"]


@pytest.mark.asyncio(loop_scope="function")
async def test_all_sites_gone_keeps_everything_and_writes_nothing(repo: Repository, hot: HotSettings) -> None:
    actor_id = await _actor(repo)
    minnano, gfriends = _Crawler(_profile()), _Crawler(_avatar())
    handler = _handler(repo, hot, minnano, gfriends)
    await _first_scrape(handler, actor_id)
    before = await repo.get_actor(actor_id)
    assert before is not None
    minnano.hit = None
    gfriends.hit = None

    result = await handler.handle(_check(actor_id))

    assert result.success and result.result is not None
    assert result.result.unchanged is True
    assert set(result.result.stale_fallback_sites) == {"minnano", "gfriends"}
    assert result.followups == []
    after = await repo.get_actor(actor_id)
    assert after is not None
    assert after.raw == before.raw
    assert (after.overview, after.birthday, after.image_urls) == (before.overview, before.birthday, before.image_urls)


@pytest.mark.asyncio(loop_scope="function")
async def test_stale_snapshot_that_is_fetched_again_counts_as_changed(repo: Repository, hot: HotSettings) -> None:
    """上次下架标了 _stale 的站这次又取到了 (内容相同): 要清掉标记, 不能算没变."""
    actor_id = await _actor(repo)
    minnano, gfriends = _Crawler(_profile()), _Crawler(_avatar())
    handler = _handler(repo, hot, minnano, gfriends)
    await _first_scrape(handler, actor_id)
    minnano.hit = None
    gfriends.hit = _avatar("https://img.example/b.jpg")
    await handler.handle(_check(actor_id))
    # 下架标记在冷却期内不重新请求; 把 tried_at 拨到很久以前, 站点这次又取到了 (内容相同).
    stale = await repo.get_actor(actor_id)
    assert stale is not None
    mark = stale.raw["minnano"]["_stale"]
    stale.raw = {
        **stale.raw,
        "minnano": {**stale.raw["minnano"], "_stale": {**mark, "tried_at": "2026-01-01T00:00:00+00:00"}},
    }
    await repo.save_actor(stale)
    minnano.hit = _profile()

    result = await handler.handle(_check(actor_id))

    assert result.result is not None and result.result.unchanged is False
    after = await repo.get_actor(actor_id)
    assert after is not None
    assert "_stale" not in after.raw["minnano"]


@pytest.mark.parametrize(
    ("fresh", "expected"),
    [
        (_profile().model_copy(update={"fetched_at": "2030-01-01", "identity_unchecked": True}), True),
        (_profile(aliases=["ありす"]).model_copy(update={"overview": " デビュー bio "}), True),
        (_profile().model_copy(update={"overview": "デビュー ｂｉｏ"}), True),
        (_profile(overview="other"), False),
        (_profile(aliases=["ありす", "アリス"]), False),
        (_profile().model_copy(update={"height": 160}), False),
    ],
)
def test_snapshot_unchanged_table(fresh: ActorMetadata, expected: bool) -> None:
    stored = _profile().model_dump(mode="json", exclude_none=False)
    assert snapshot_unchanged(stored, fresh) is expected


@pytest.mark.parametrize(
    "stored",
    [
        None,
        "garbage",
        {"overview": ["not", "a", "string"]},
        {**_profile().model_dump(mode="json"), "_stale": {"at": "x", "reason": "timeout"}},
        {**_profile().model_dump(mode="json"), "_identity": {"state": "excluded"}},
    ],
)
def test_snapshot_unchanged_rejects_unusable_or_marked_snapshots(stored: object) -> None:
    assert snapshot_unchanged(stored, _profile()) is False


@pytest.mark.asyncio(loop_scope="function")
async def test_queue_actor_refresh_picks_actors_with_works_and_skips_queued(repo: Repository) -> None:
    with_work = await _actor(repo, "WithWork")
    other = await _actor(repo, "Other")
    orphan = await _actor_without_works(repo, "Orphan")  # 没有任何作品
    # 已有一条排队中的演员刮削: 不再另建.
    await repo.create_task(TaskType.ACTOR_SCRAPE, ActorScrapePayload(actor_id=with_work))
    before = len(await repo.list_tasks(task_types=[TaskType.ACTOR_SCRAPE]))

    count = await queue_actor_refresh(repo, ActorRefreshPayload(only_with_works=True), group_id=None)

    tasks = await repo.list_tasks(task_types=[TaskType.ACTOR_SCRAPE])
    ids = sorted(ActorScrapePayload.model_validate(t.payload).actor_id for t in tasks)
    assert count >= 2
    assert len(tasks) == before + (count - 1)  # with_work 复用了排队中的那条
    assert ids.count(with_work) == 1
    assert other in ids
    assert orphan not in ids
    new = [t for t in tasks if ActorScrapePayload.model_validate(t.payload).only_changed]
    assert new
    assert all(t.priority == -1 for t in new)


@pytest.mark.parametrize(
    ("last_scraped", "unchanged"),
    [
        pytest.param(None, False, id="never-recorded"),
        pytest.param(datetime(2026, 12, 1, tzinfo=UTC), False, id="before-the-latest-actor-rule"),
        pytest.param(datetime(2099, 1, 1, tzinfo=UTC), True, id="after-the-latest-actor-rule"),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_actor_processed_under_older_rules_is_recomputed_even_when_nothing_changed(
    repo: Repository, hot: HotSettings, last_scraped: datetime | None, unchanged: bool
) -> None:
    """(fork) 上次处理早于最新的演员规则变更 (``lineage/rule_changes.py``): 来源都没变也不提前结束, 按当前规则重算一遍."""
    actor_id = await _actor(repo)
    minnano, gfriends = _Crawler(_profile()), _Crawler(_avatar())
    handler = _handler(repo, hot, minnano, gfriends)
    await _first_scrape(handler, actor_id)
    async with repo._write_session() as session:
        await session.exec(update(Actor).where(col(Actor.id) == actor_id).values(last_scraped_at=last_scraped))
        await session.commit()

    result = await handler.handle(_check(actor_id))

    assert result.success and result.result is not None
    assert result.result.unchanged is unchanged


@pytest.mark.asyncio(loop_scope="function")
async def test_offline_recompute_queues_offline_scrapes_for_every_actor(repo: Repository) -> None:
    """(fork) 按当前规则离线重算: 每位 (默认含没作品的) 排一条离线演员刮削, 不联网、不补排整理."""
    with_work = await _actor(repo, "WithWork")
    orphan = await _actor_without_works(repo, "Orphan")

    count = await queue_actor_refresh(repo, ActorRefreshPayload(only_with_works=False), group_id=None, offline=True)

    payloads = [
        ActorScrapePayload.model_validate(t.payload) for t in await repo.list_tasks(task_types=[TaskType.ACTOR_SCRAPE])
    ]
    assert count == 2 and sorted(p.actor_id for p in payloads) == sorted([with_work, orphan])
    assert all(p.offline and p.no_organize and not p.only_changed for p in payloads)


@pytest.mark.parametrize(
    ("stored", "kept"),
    [
        pytest.param("RIMA", None, id="only-a-name"),
        pytest.param("2014", None, id="only-a-year"),
        pytest.param("2017–", None, id="open-year-range"),
        pytest.param("日本のAV女優", "日本のAV女優", id="introduction"),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_recompute_drops_a_stored_tagline_that_is_only_a_name_and_its_translation(
    repo: Repository, hot: HotSettings, stored: str, kept: str | None
) -> None:
    """(fork) 库里以前写进去的只有名字或年份的一句话介绍, 重算时清掉 (来源快照不动), 它的译文记录一起删."""
    actor_id = await _actor(repo)
    handler = _handler(repo, hot, _Crawler(_profile()), _Crawler(_avatar()))
    await _first_scrape(handler, actor_id)
    async with repo._write_session() as session:
        await session.exec(update(Actor).where(col(Actor.id) == actor_id).values(tagline=stored))
        await session.commit()
    await repo.save_tagline_translation(
        ActorTaglineTranslation(
            source_hash=source_hash(stored), source_text=stored, status=OverviewTranslationStatus.FAILED
        )
    )

    result = await handler.handle(ActorScrapePayload(actor_id=actor_id, offline=True, no_organize=True))

    actor = await repo.get_actor(actor_id)
    assert result.success and actor is not None
    assert actor.tagline == kept
    assert bool(await repo.tagline_translations([stored])) is (kept is not None)


@pytest.mark.asyncio(loop_scope="function")
async def test_translation_of_a_tagline_someone_else_still_uses_is_kept(repo: Repository) -> None:
    other = await _actor(repo, "Other")
    async with repo._write_session() as session:
        await session.exec(update(Actor).where(col(Actor.id) == other).values(tagline="RIMA"))
        await session.commit()
    await repo.save_tagline_translation(
        ActorTaglineTranslation(
            source_hash=source_hash("RIMA"), source_text="RIMA", status=OverviewTranslationStatus.SKIPPED
        )
    )

    await repo.drop_unused_tagline_translation("RIMA")

    assert await repo.tagline_translations(["RIMA"])
