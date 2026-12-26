"""``ActorScrapePayload.refresh_sites``: 点名的站即使库里快照有效也先请求一次 (请求不到退回旧快照), 入队合并时不被吞掉; avbase 署名补齐按演员记完成."""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlmodel import col, select

from amane.aggregate.models import SiteObservation
from amane.config import ActorScrapingConfig, HotSettings
from amane.crawlers.actor import ActorFetcher, ActorMetadata
from amane.crawlers.actor.base import known_site_ids
from amane.crawlers.block import FailureReason
from amane.crawlers.http import CapturedPage
from amane.db.models import ActorAlias, ActorIdentityRecord, FacetKind, Task, TaskStatus, TaskType
from amane.enums import ActorGender, SiteName
from amane.handlers.actor_scrape import ActorScrapeHandler
from amane.handlers.actor_site_backfill import (
    avbase_credit_mark,
    avbase_renamed_mark,
    page_mark,
    queue_avbase_credit_backfill,
    queue_avbase_renamed_backfill,
    queue_page_backfill,
)
from amane.handlers.actor_stored_credit import refresh_stored_credit
from amane.handlers.models import ActorScrapePayload
from amane.net.errors import SourceError
from amane.sources import RAW_PAGES_DB_NAME, SOURCES_DB_NAME, RawPageStore, SourcesStore
from amane.sources import runtime as sources_runtime

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")

_OLD = {"name": "甲", "aliases": ["乙"]}


class _Crawler:
    def __init__(self, meta: ActorMetadata | None = None, *, fail: bool = False) -> None:
        self._meta = meta
        self._fail = fail
        self.calls: list[str] = []

    async def fetch(self, name: str) -> ActorMetadata | None:
        self.calls.append(name)
        if self._fail:
            raise SourceError(FailureReason.NETWORK, detail="scripted")
        return self._meta


class _Factory:
    def __init__(self, crawlers: dict[str, ActorFetcher]) -> None:
        self._crawlers = crawlers

    async def get_actor_crawlers(self, names: Iterable[str]) -> dict[str, ActorFetcher]:
        return {n: self._crawlers[n] for n in names if n in self._crawlers}


def _hot() -> HotSettings:
    return HotSettings(
        actor_scraping=ActorScrapingConfig(
            profile_sites=[SiteName.AVBASE], image_sites=[], download_images=False, cache_max_age_days=0
        )
    )


async def _actor(repo: Repository, name: str = "甲") -> int:
    await repo.upsert_metadata(number=f"RS-{name}", actors=[name])
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    actor_id = next(a.id for a in actors if a.name == name)
    assert actor_id is not None
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.gender = ActorGender.FEMALE
    actor.raw = {"avbase": dict(_OLD)}
    await repo.save_actor(actor)
    return actor_id


async def _run(repo: Repository, crawler: _Crawler, payload: ActorScrapePayload) -> None:
    handler = ActorScrapeHandler(repo, _Factory({"avbase": crawler}), AsyncMock(), _hot(), web_client=None)
    assert (await handler.handle(payload)).success


async def test_refresh_site_requests_even_when_the_snapshot_is_valid(repo: Repository) -> None:
    actor_id = await _actor(repo)
    fresh = ActorMetadata(name="甲", aliases=["乙"], current_name="乙", current_name_basis="依据")
    crawler = _Crawler(fresh)
    await _run(repo, crawler, ActorScrapePayload(actor_id=actor_id, only_sites=["avbase"], refresh_sites=["avbase"]))
    assert crawler.calls  # 缓存有效也请求了
    saved = await repo.get_actor(actor_id)
    assert saved is not None
    assert saved.raw["avbase"]["current_name_basis"] == "依据"
    assert avbase_credit_mark(actor_id) in await repo.list_backfilled_sites()  # 补齐了才记


async def test_without_refresh_sites_a_valid_snapshot_is_reused(repo: Repository) -> None:
    actor_id = await _actor(repo)
    crawler = _Crawler(ActorMetadata(name="甲", current_name_basis="依据"))
    await _run(repo, crawler, ActorScrapePayload(actor_id=actor_id, only_sites=["avbase"]))
    assert crawler.calls == []


async def test_refresh_failure_falls_back_to_the_old_snapshot_and_is_not_marked(repo: Repository) -> None:
    actor_id = await _actor(repo)
    crawler = _Crawler(fail=True)
    await _run(repo, crawler, ActorScrapePayload(actor_id=actor_id, only_sites=["avbase"], refresh_sites=["avbase"]))
    assert crawler.calls
    saved = await repo.get_actor(actor_id)
    assert saved is not None
    assert saved.raw["avbase"]["name"] == "甲"  # 旧快照没丢
    assert "current_name_basis" not in saved.raw["avbase"]
    assert avbase_credit_mark(actor_id) not in await repo.list_backfilled_sites()  # 失败的下次启动还会再排


class _Missing(_Crawler):
    """演员页已经 404: 各查找名都确定查无此人 (抛 NOT_FOUND, 或直接返回空)."""

    def __init__(self, *, raise_not_found: bool) -> None:
        super().__init__(None)
        self._raise = raise_not_found

    async def fetch(self, name: str) -> ActorMetadata | None:
        self.calls.append(name)
        if self._raise:
            raise SourceError(FailureReason.NOT_FOUND, detail="scripted")
        return None


@pytest.mark.parametrize("raise_not_found", [True, False], ids=["not-found-error", "empty-result"])
async def test_refresh_definite_miss_keeps_the_old_snapshot_and_is_marked(
    repo: Repository, raise_not_found: bool
) -> None:
    """审核第 3 轮 S2: avbase 演员页已经 404 (确定查无此人, 不是网络或限速错误): 旧快照留着, 但记已补, 下次启动不再排 (再请求也一样)."""
    actor_id = await _actor(repo)
    crawler = _Missing(raise_not_found=raise_not_found)
    await _run(repo, crawler, ActorScrapePayload(actor_id=actor_id, only_sites=["avbase"], refresh_sites=["avbase"]))
    assert crawler.calls
    saved = await repo.get_actor(actor_id)
    assert saved is not None
    assert saved.raw["avbase"]["name"] == "甲"  # 旧快照没丢
    assert avbase_credit_mark(actor_id) in await repo.list_backfilled_sites()


async def test_refresh_merged_into_a_monthly_check_is_marked_even_when_nothing_changed(repo: Repository) -> None:
    """S1 之后 avbase 补齐会并进排队中的月度核对: 取到的 avbase 页与库里相同 (核对模式提前返回) 也记已补, 不再每次启动重排."""
    actor_id = await _actor(repo)
    crawler = _Crawler(ActorMetadata(name=_OLD["name"], aliases=list(_OLD["aliases"])))
    await _run(repo, crawler, ActorScrapePayload(actor_id=actor_id, only_changed=True, refresh_sites=["avbase"]))
    assert crawler.calls
    assert avbase_credit_mark(actor_id) in await repo.list_backfilled_sites()


async def _queued(repo: Repository) -> list[Task]:
    async with repo._session() as session:
        return list((await session.exec(select(Task).where(col(Task.type) == TaskType.ACTOR_SCRAPE))).all())


async def test_refresh_sites_survive_merging_with_a_queued_named_site_task(repo: Repository) -> None:
    actor_id = await _actor(repo)
    await repo.create_tasks(
        TaskType.ACTOR_SCRAPE, [ActorScrapePayload(actor_id=actor_id, only_sites=["av_league"], no_organize=True)]
    )
    await repo.create_tasks(
        TaskType.ACTOR_SCRAPE,
        [ActorScrapePayload(actor_id=actor_id, only_sites=["avbase"], refresh_sites=["avbase"], no_organize=True)],
    )
    [task] = await _queued(repo)
    assert set(task.payload["only_sites"]) == {"av_league", "avbase"}
    assert task.payload["refresh_sites"] == ["avbase"]


async def test_refresh_sites_are_added_to_a_queued_full_scrape(repo: Repository) -> None:
    actor_id = await _actor(repo)
    await repo.create_tasks(TaskType.ACTOR_SCRAPE, [ActorScrapePayload(actor_id=actor_id)])
    await repo.create_tasks(
        TaskType.ACTOR_SCRAPE,
        [ActorScrapePayload(actor_id=actor_id, only_sites=["avbase"], refresh_sites=["avbase"], no_organize=True)],
    )
    [task] = await _queued(repo)
    assert not task.payload.get("only_sites")  # 完整刮削不降级
    assert task.payload["refresh_sites"] == ["avbase"]


async def test_point_site_backfill_does_not_replace_a_queued_monthly_check(repo: Repository) -> None:
    """审核第 3 轮 S1: 排队中的月度核对遇上点名站的补抓 (avbase 署名补齐 / 新站补抓) 不被整个替换 (否则这位演员本月的核对丢了);
    月度核对本来就逐站先请求, refresh_sites 并进去, avbase 照样先联网."""
    actor_id = await _actor(repo)
    await repo.create_tasks(TaskType.ACTOR_SCRAPE, [ActorScrapePayload(actor_id=actor_id, only_changed=True)])
    await repo.create_tasks(
        TaskType.ACTOR_SCRAPE,
        [ActorScrapePayload(actor_id=actor_id, only_sites=["avbase"], refresh_sites=["avbase"], no_organize=True)],
    )
    [task] = await _queued(repo)
    assert task.payload["refresh_sites"] == ["avbase"]
    assert task.payload["only_changed"] is True
    assert not task.payload.get("only_sites")


async def test_full_scrape_still_replaces_a_queued_monthly_check(repo: Repository) -> None:
    """反方向不变: 不点名站的完整刮削 (用户手动) 仍以新载荷为准, 去掉 only_changed."""
    actor_id = await _actor(repo)
    await repo.create_tasks(TaskType.ACTOR_SCRAPE, [ActorScrapePayload(actor_id=actor_id, only_changed=True)])
    await repo.create_tasks(TaskType.ACTOR_SCRAPE, [ActorScrapePayload(actor_id=actor_id)])
    [task] = await _queued(repo)
    assert not task.payload.get("only_changed")


async def test_credit_backfill_queues_refresh_and_skips_done_and_single_name_actors(repo: Repository) -> None:
    changed = await _actor(repo, "甲")  # 有别名
    hot = _hot()
    await _single(repo, "丙")  # 只有一个名義, 展示名就是主名: 补了也不会改名
    ids = await queue_avbase_credit_backfill(repo, hot)
    assert ids == 1
    [task] = await _queued(repo)
    assert task.payload["actor_id"] == changed
    assert task.payload["only_sites"] == ["avbase"] and task.payload["refresh_sites"] == ["avbase"]
    assert not await repo.list_backfilled_sites()  # 排队不记
    # 补齐前每次启动都会再排 (合并为同一条); 补齐后才不再排
    assert await queue_avbase_credit_backfill(repo, hot) == 1
    await repo.record_site_backfill(avbase_credit_mark(changed), origin="backfill", actors=1, now=datetime.now(UTC))
    assert await queue_avbase_credit_backfill(repo, hot) == 0


async def test_actor_renamed_after_the_avbase_page_was_taken_is_fetched_once_by_the_new_name(repo: Repository) -> None:
    """库里的 avbase 页没有现在的展示名 (改名前取的): 按新名重取一次; 页面列着展示名的、已按这个名字请求过的不排."""
    renamed = await _actor(repo, "丁")  # 快照是「甲、乙」那一页
    listed = await _actor(repo, "乙")
    hot = _hot()
    assert await queue_avbase_renamed_backfill(repo, hot) == 1
    [task] = await _queued(repo)
    assert task.payload["actor_id"] == renamed != listed
    assert task.payload["only_sites"] == ["avbase"] and task.payload["refresh_sites"] == ["avbase"]
    crawler = _Crawler(ActorMetadata(name="甲", aliases=["乙"]))  # 站点没有新名字的页, 仍给旧名那一页
    await _run(repo, crawler, ActorScrapePayload.model_validate(task.payload))
    assert crawler.calls[0] == "丁"
    assert avbase_renamed_mark(renamed, "丁") in await repo.list_backfilled_sites()
    assert await queue_avbase_renamed_backfill(repo, hot) == 0


async def test_renamed_backfill_is_off_when_the_site_is_not_used(repo: Repository) -> None:
    await _actor(repo, "丁")
    hot = _hot()
    hot.actor_scraping = hot.actor_scraping.model_copy(update={"auto_scrape": False})
    assert await queue_avbase_renamed_backfill(repo, hot) == 0


@pytest_asyncio.fixture(loop_scope="function")
async def sources(tmp_path: Path) -> AsyncIterator[SourcesStore]:
    pages = RawPageStore(tmp_path / RAW_PAGES_DB_NAME)
    store = SourcesStore(tmp_path / SOURCES_DB_NAME, pages)
    sources_runtime.set_store(store)
    yield store
    sources_runtime.set_store(None)
    await store.close()
    await pages.close()


def _minnano_page(actor_id: int, *, with_body: bool) -> SiteObservation:
    url = f"https://www.minnano-av.com/actress{actor_id}.html"
    now = datetime.now(UTC)
    page = CapturedPage(
        method="GET",
        url=url,
        final_url=None,
        http_status=200,
        content_type="text/html; charset=utf-8",
        fetched_at=now,
        rendered=False,
        truncated=not with_body,
        body=b"<html>profile</html>" if with_body else b"",
    )
    payload = {"name": f"actor {actor_id}", "source_url": url}
    return SiteObservation(key="minnano", payload=payload, detail_url=url, fetched_at=now, pages=[page])


async def _minnano_actor(repo: Repository, name: str) -> int:
    actor_id = await _actor(repo, name)
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    url = f"https://www.minnano-av.com/actress{actor_id}.html"
    actor.raw = {"minnano": {"name": name, "source_url": url}}
    await repo.save_actor(actor)
    return actor_id


def _minnano_hot(**changes: object) -> HotSettings:
    base = ActorScrapingConfig(profile_sites=[SiteName.MINNANO], image_sites=[], download_images=False)
    return HotSettings(actor_scraping=base.model_copy(update=changes))


async def test_minnano_page_backfill_queues_only_actors_without_a_stored_page(
    repo: Repository, sources: SourcesStore
) -> None:
    """有 minnano 快照而第一层没有页面正文的才排; 存着正文的、没有 minnano 快照的、请求过的不排."""
    stored, hash_only, no_row = [await _minnano_actor(repo, n) for n in ("甲", "乙", "丙")]
    other_site = await _actor(repo, "丁")
    for actor_id, with_body in ((stored, True), (hash_only, False)):
        await sources.record_observations(
            subject_kind="actor",
            subject_key=str(actor_id),
            observations=[_minnano_page(actor_id, with_body=with_body)],
            actor_id=actor_id,
        )
    assert await queue_page_backfill(repo, _minnano_hot(), "minnano", tried=set()) == 2
    tasks = await _queued(repo)
    assert {t.payload["actor_id"] for t in tasks} == {hash_only, no_row}
    assert other_site not in {t.payload["actor_id"] for t in tasks}
    for task in tasks:
        assert task.payload["only_sites"] == ["minnano"] and task.payload["refresh_sites"] == ["minnano"]
        assert task.payload["no_organize"] is True
    assert await queue_page_backfill(repo, _minnano_hot(), "minnano", tried=set()) == 0  # 已有排队的不并进去


async def test_minnano_page_backfill_goes_in_batches_and_tries_each_actor_once(
    repo: Repository, sources: SourcesStore
) -> None:
    first, second, fetched = [await _minnano_actor(repo, n) for n in ("甲", "乙", "丙")]
    await repo.record_site_backfill(page_mark("minnano", fetched), origin="backfill", actors=1, now=datetime.now(UTC))
    tried: set[int] = set()
    for expected in (first, second):
        assert await queue_page_backfill(repo, _minnano_hot(), "minnano", tried=tried, limit=1) == 1
        [task] = [t for t in await _queued(repo) if t.status is TaskStatus.QUEUED]
        assert task.payload["actor_id"] == expected
        assert await queue_page_backfill(repo, _minnano_hot(), "minnano", tried=tried, limit=1) == 0  # 上一批没做完
        async with repo._session() as session:
            task.status = TaskStatus.FAILED
            session.add(task)
            await session.commit()
    assert tried == {first, second}
    assert await queue_page_backfill(repo, _minnano_hot(), "minnano", tried=tried) == 0


async def test_refetching_an_unchanged_page_stores_the_missing_body(repo: Repository, sources: SourcesStore) -> None:
    """快照内容没变也要存下正文: 当前快照从没存过正文时, 重取的那一次照样存."""
    actor_id = await _minnano_actor(repo, "甲")
    for with_body in (False, True):
        await sources.record_observations(
            subject_kind="actor",
            subject_key=str(actor_id),
            observations=[_minnano_page(actor_id, with_body=with_body)],
            actor_id=actor_id,
        )
    assert await sources.subjects_with_stored_page(subject_kind="actor", site_key="minnano") == {str(actor_id)}
    assert await queue_page_backfill(repo, _minnano_hot(), "minnano", tried=set()) == 0


@pytest.mark.parametrize(("fail", "marked"), [(False, True), (True, False)])
async def test_minnano_page_mark_is_recorded_only_after_a_settled_request(
    repo: Repository, sources: SourcesStore, fail: bool, marked: bool
) -> None:
    actor_id = await _minnano_actor(repo, "甲")
    crawler = _Crawler(None if fail else ActorMetadata(name="甲"), fail=fail)
    handler = ActorScrapeHandler(repo, _Factory({"minnano": crawler}), AsyncMock(), _minnano_hot(), web_client=None)
    payload = ActorScrapePayload(actor_id=actor_id, only_sites=["minnano"], refresh_sites=["minnano"])
    await handler.handle(payload)
    assert crawler.calls
    assert (page_mark("minnano", actor_id) in await repo.list_backfilled_sites()) is marked


@pytest.mark.parametrize("changes", [{"auto_scrape": False}, {"profile_sites": [SiteName.AVBASE]}])
async def test_minnano_page_backfill_is_off_when_the_site_is_not_used(
    repo: Repository, sources: SourcesStore, changes: dict[str, object]
) -> None:
    await _minnano_actor(repo, "甲")
    assert await queue_page_backfill(repo, _minnano_hot(**changes), "minnano", tried=set()) == 0


async def test_minnano_page_backfill_waits_when_the_sources_store_is_missing(repo: Repository) -> None:
    await _minnano_actor(repo, "甲")
    assert await queue_page_backfill(repo, _minnano_hot(), "minnano", tried=set()) == 0


async def test_avbase_page_backfill_skips_actors_whose_name_cannot_change(
    repo: Repository, sources: SourcesStore
) -> None:
    """只有一个名義、展示名就是主名的不排; 有别名的、主名与展示名不同的才排."""
    for name, page in (
        ("甲", {"name": "甲", "aliases": []}),
        ("乙", {"name": "乙", "aliases": ["丙"]}),
        ("丁", {"name": "戊", "aliases": []}),
    ):
        actor = await repo.get_actor(await _actor(repo, name))
        assert actor is not None
        actor.raw = {"avbase": page}
        await repo.save_actor(actor)
    hot = _minnano_hot(profile_sites=[SiteName.AVBASE])
    assert await queue_page_backfill(repo, hot, "avbase", tried=set()) == 2
    assert {t.payload["only_sites"][0] for t in await _queued(repo)} == {"avbase"}


@pytest.mark.parametrize(
    ("page_works", "expected"),
    [
        pytest.param([("NEW-1", "2025"), ("NEW-2", "2024")], "新しい名", id="按留存页重算"),
        pytest.param(None, "古い名", id="没有留存页: 维持快照"),
        pytest.param([], None, id="作品表里没有她的作品"),
    ],
)
async def test_offline_recompute_reads_the_avbase_credit_from_the_stored_page(
    repo: Repository, sources: SourcesStore, page_works: list[tuple[str, str]] | None, expected: str | None
) -> None:
    actor_id = await _actor(repo, "甲")
    url = "https://www.avbase.net/talents/甲"
    snapshot = ActorMetadata(name="甲", source_url=url, current_name="古い名", current_name_basis="旧规则的依据")
    if page_works is not None:
        works = [
            {
                "work_id": number,
                "title": "単体作品",
                "min_date": f"Wed Jan 01 {year} 09:00:00 GMT+0900 (Japan Standard Time)",
                "actors": [{"name": "新しい名", "talent": {"id": 7}}],
                "relworks": {
                    "children": [],
                    "parents": [{"work_id": "BEST-1", "min_date": "Fri Mar 05 2027 09:00:00"}],
                },
            }
            for number, year in page_works
        ] or [{"work_id": "X-1", "actors": []}]
        props = {"props": {"pageProps": {"talent": {"id": 7, "primary": {"name": "甲"}}, "works": works}}}
        body = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(props)}</script>'.encode()
        page = replace(_minnano_page(actor_id, with_body=True).pages[0], url=url, body=body)
        await sources.record_observations(
            subject_kind="actor",
            subject_key=str(actor_id),
            observations=[
                SiteObservation(
                    key="avbase",
                    payload=snapshot.model_dump(),
                    detail_url=url,
                    fetched_at=datetime.now(UTC),
                    pages=[page],
                )
            ],
            actor_id=actor_id,
        )
    results: dict[SiteName, ActorMetadata | None] = {SiteName.AVBASE: snapshot}
    await refresh_stored_credit(results, actor_id)
    found = results[SiteName.AVBASE]
    assert found is not None and found.current_name == expected
    assert found.current_name_basis


async def _single(repo: Repository, name: str) -> int:
    await repo.upsert_metadata(number=f"RS-{name}", actors=[name])
    [actor] = await repo.get_actors_by_names([name])
    actor.raw = {"avbase": {"name": name}}
    saved = await repo.save_actor(actor)
    assert saved is not None and saved.id is not None
    return saved.id


async def test_scrape_naming_one_site_still_passes_the_known_ids(repo: Repository) -> None:
    """只点名按编号查人的站 (补抓、失败重试) 时, 库里已知的编号照样交给爬虫, 否则它一次都不请求."""
    actor_id = await _actor(repo)
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.provider_ids = {"fanza": "1034355"}
    await repo.save_actor(actor)
    seen: list[object] = []

    class _ById(_Crawler):
        async def fetch(self, name: str) -> ActorMetadata | None:
            seen.append(known_site_ids.get())
            return await super().fetch(name)

    hot = _hot()
    hot.actor_scraping.profile_sites = [SiteName.AVBASE, SiteName.DMM]
    handler = ActorScrapeHandler(
        repo, _Factory({"dmm": _ById(ActorMetadata(name="甲", height=161))}), AsyncMock(), hot, web_client=None
    )
    assert (await handler.handle(ActorScrapePayload(actor_id=actor_id, only_sites=["dmm"], no_organize=True))).success
    assert seen == [{"fanza": "1034355"}]


@pytest.mark.parametrize(
    ("stored_overview", "listed", "why"),
    [
        (None, "天月叶菜", "展示名只出现在页面别名里"),
        ("原有的简介", "天月叶菜", "展示名只出现在页面别名里"),
        (None, "和美", "页面名字里没有展示名"),
    ],
)
async def test_old_name_page_fills_the_empty_overview_only(
    repo: Repository, stored_overview: str | None, listed: str, why: str
) -> None:
    """离线重算认回旧名页面: 空着的简介补上, 已有的不换; 范围函数只挑给得出空字段的人."""
    day = "1994-06-19"
    await repo.upsert_metadata(number="RS-001", actors=["天月叶菜"])
    [actor] = await repo.get_actors_by_names(["天月叶菜"])
    assert actor.id is not None
    actor.gender = ActorGender.FEMALE
    actor.overview = stored_overview
    actor.raw = {
        "avbase": {"name": "天月叶菜", "birthday": day, "film_numbers": ["RS-001"]},
        "minnano": {"name": "天月叶菜", "birthday": day, "film_numbers": ["RS-001"]},
        "wikipedia": {"name": "なごみ", "aliases": [listed], "birthday": day, "overview": "维基简介"},
    }
    await repo.save_actor(actor)
    async with repo._write_session() as session:
        session.add(ActorAlias(actor_id=actor.id, name="なごみ"))
        session.add(
            ActorIdentityRecord(
                actor_id=actor.id,
                site="wikipedia",
                evidence="none",
                status="unused",
                reason=f"页面主名不是这个演员, {why}",
            )
        )
        session.add(ActorIdentityRecord(actor_id=actor.id, site="minnano", evidence="confirmed", status="accepted"))
        await session.commit()
    picked = await repo.actors_with_fillable_alias_pages([actor.id])
    assert picked == ({actor.id} if stored_overview is None else set())

    hot = HotSettings(
        actor_scraping=ActorScrapingConfig(
            profile_sites=[SiteName.WIKIPEDIA, SiteName.MINNANO, SiteName.AVBASE],
            image_sites=[],
            download_images=False,
        )
    )
    handler = ActorScrapeHandler(repo, _Factory({}), AsyncMock(), hot, web_client=None)
    assert (await handler.handle(ActorScrapePayload(actor_id=actor.id, offline=True, no_organize=True))).success

    saved = await repo.get_actor(actor.id)
    assert saved is not None
    assert (saved.name, saved.overview) == ("天月叶菜", stored_overview or "维基简介")

    assert (await handler.handle(ActorScrapePayload(actor_id=actor.id, offline=True, no_organize=True))).success
    again = await repo.get_actor(actor.id)
    assert again is not None
    assert (again.name, again.overview, again.field_sources) == (saved.name, saved.overview, saved.field_sources)
