"""(fork) 素人百科「补取一次」的接线: 从排任务到真的发请求 (以前答过「没有」、还在有效期内的片也要问). 名字全是编的."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock

import pytest

from amane.aggregate.costar_gate import COMPLETE_CAST_SITES
from amane.aggregate.models import FetchAttempt
from amane.config.manager import HotSettings, SiteConfig
from amane.crawlers.http import CapturedPage
from amane.crawlers.models import MediaMetadata, SeriesWork
from amane.crawlers.sites.avwiki_perfect import AvWikiPerfectFilmCrawler
from amane.crawlers.sites.minnano_film import MinnanoFilmCrawler
from amane.db.models import Metadata, TaskStatus, TaskType
from amane.db.repos.rescue_failures import NAMED_ASK, RescueOutcome
from amane.db.repos.rule_reruns import RERUN_ALREADY_QUEUED, RuleRecompute
from amane.handlers import ScrapePayload
from amane.handlers.facet_rule_rerun import ACTOR_RERUN_SOURCE, REFETCH_SOURCE, FacetRuleRerun, _ActorStep
from amane.handlers.rescue_backoff import schedule_backoff_retries
from amane.handlers.rescue_failures import schedule_recovered_retries
from amane.handlers.rule_rerun import pending_movie_rules
from amane.lineage.rule_changes import RULE_CHANGES, RuleChange
from amane.net.errors import FailureReason, SourceError
from amane.parsing import ContentType
from amane.sources.answered import SiteAnswer, invalid_before
from amane.sources.pages import RawPageStore
from amane.sources.store import SourcesStore

from ..db.test_series_catalogs import _link
from .test_scrape_parts import _env, _new_task, _recorder, _Site

if TYPE_CHECKING:
    from pathlib import Path

    from amane.crawlers.http import HttpClient
    from amane.db.repository import Repository
    from amane.media import ResourceStore

__all__ = ["_recorder"]


@pytest.mark.asyncio(loop_scope="function")
async def test_queued_refetch_really_asks_the_site_that_once_said_no(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    wiki = _Site("wiki title")
    env = _env(repo, resource_store, monkeypatch, javdb=_Site("javdb title"))
    await env.run()
    env.factory.sites["sougouwiki_film"] = wiki  # 第一次刮削时没问到它, 库里没有它的快照
    meta = await repo.get_metadata_by_number("MIDV-123")
    assert meta is not None and meta.id is not None
    entry = {"name": "山川三奈", "status": "pending", "reason": "mirror_unchecked"}
    await repo.replace_costar_records(meta.id, [entry | {"sources": [], "groups": [], "written": {}}])

    async def remembered(payload: ScrapePayload, release: str | None) -> frozenset[str]:
        return frozenset({"sougouwiki_film"})

    monkeypatch.setattr("amane.handlers.scrape.remembered_misses", remembered)
    create = AsyncMock(return_value=1)
    monkeypatch.setattr(repo, "create_rerun_group", create)
    monkeypatch.setattr(repo, "rerun_groups", AsyncMock(return_value=[]))
    await FacetRuleRerun(repo, lambda: None)._queue_refetch({"PR425-cast2"})
    assert create.await_args is not None
    ((task_type, data),) = create.await_args.args[2]
    assert task_type is TaskType.SCRAPE
    env.reset()
    _new_task()

    await env.handler.handle(ScrapePayload.model_validate(data))

    assert wiki.calls == 1


def test_old_answers_of_the_site_no_longer_count() -> None:
    change = next(c for c in RULE_CHANGES if c.id == "PR425-cast2")
    assert invalid_before("sougouwiki_film") >= change.effective_at


@pytest.mark.asyncio(loop_scope="function")
async def test_refetch_is_queued_before_the_rule_is_marked_done(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """排补取时中断: 登记不算做完, 下次接着排."""
    recompute = RuleRecompute(1, TaskStatus.DONE, frozenset({"PR425-cast2"}), "run", None)
    monkeypatch.setattr(repo, "rule_recomputes", AsyncMock(return_value=[recompute]))
    hook = FacetRuleRerun(repo, lambda: None)
    mark = AsyncMock()
    monkeypatch.setattr(hook, "_mark", mark)
    monkeypatch.setattr(hook, "_queue_refetch", AsyncMock(side_effect=RuntimeError("中断")))

    with pytest.raises(RuntimeError):
        store: Any = SimpleNamespace(path="unused")
        await hook._advance_movies(store, {c.id for c in RULE_CHANGES if c.id != "PR425-cast2"})

    mark.assert_not_awaited()


@pytest.mark.asyncio(loop_scope="function")
async def test_refetch_is_not_queued_twice(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    """排完补取、记完成之前中断: 再走到时不重复排 (前一组做没做完都一样)."""
    films = [("MIDV-123", ContentType.CENSORED, "")]
    monkeypatch.setattr(repo, "films_waiting_for_cast_list", AsyncMock(return_value=films))
    hook = FacetRuleRerun(repo, lambda: None)

    await hook._queue_refetch({"PR425-cast2"})
    for task in await repo.rerun_tasks(REFETCH_SOURCE):
        assert task.status is TaskStatus.QUEUED
    monkeypatch.setattr(repo, "rerun_active", AsyncMock(return_value=False))
    await hook._queue_refetch({"PR425-cast2"})

    assert len(await repo.rerun_tasks(REFETCH_SOURCE)) == 1
    assert len(await repo.rerun_groups(REFETCH_SOURCE, ["PR425-cast2"])) == 1


def test_cast_rules_wait_for_the_actor_page_reparse() -> None:
    """出演名单的重算与补取读演员页重解析出的结果: 排在它之后."""
    assert "PR425-cast2" not in pending_movie_rules(set())
    assert "PR425-cast2" in pending_movie_rules({"PR425-actor-costars"})


@pytest.mark.asyncio(loop_scope="function")
async def test_archive_refetch_asks_films_whose_archived_page_was_not_this_film(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """存档站: 取到过原始页却记成没有的片重问一次; 没取到页的、已有快照的不问."""
    sources = SourcesStore(tmp_path / "sources.db", RawPageStore(tmp_path / "raw-pages.db"))
    try:
        for number, url in (
            ("MIDV-001", "https://web.archive.org/web/20210101000000id_/https://example.test/works/detail/midv001"),
            ("MIDV-002", "https://web.archive.org/cdx/search/cdx?url=midv002"),
        ):
            await repo.upsert_metadata(number=number, title="t")
            page = CapturedPage("GET", url, url, 200, "text/html", datetime(2026, 1, 1, tzinfo=UTC), False, False, b"x")
            attempt = FetchAttempt("wayback_official", "miss", page.fetched_at, reason="not_found", pages=[page])
            await sources.record_observations(
                subject_kind="movie", subject_key=number, observations=[], attempts=[attempt]
            )
        hook = FacetRuleRerun(repo, lambda: None, get_sources=lambda: sources)

        films = await hook._films_to_refetch("wayback_official")

        assert films == [("MIDV-001", ContentType.CENSORED, "")]
    finally:
        await sources.close()


def test_archive_rule_refetches_both_archive_sites() -> None:
    change = next(c for c in RULE_CHANGES if c.id == "wayback-snapshots")
    assert set(change.refetch) == {"wayback_official", "wayback_dmm"}


async def _waiting_films(repo: Repository, sources: SourcesStore) -> None:
    """MIDV-001 既等素人百科的名单又缺 DMM 存档页, MIDV-002 缺官网存档页."""
    stamp = datetime(2026, 1, 1, tzinfo=UTC)
    for number, site in (("MIDV-001", "wayback_dmm"), ("MIDV-002", "wayback_official")):
        await repo.upsert_metadata(number=number, title="t")
        url = f"https://web.archive.org/web/20210101000000id_/https://example.test/{number}"
        page = CapturedPage("GET", url, url, 200, "text/html", stamp, False, False, b"x")
        attempt = FetchAttempt(site, "miss", stamp, reason="not_found", pages=[page])
        await sources.record_observations(subject_kind="movie", subject_key=number, observations=[], attempts=[attempt])
    meta = await repo.get_metadata_by_number("MIDV-001")
    assert meta is not None and meta.id is not None
    entry = {"name": "山川三奈", "status": "pending", "reason": "mirror_unchecked"}
    await repo.replace_costar_records(meta.id, [entry | {"sources": [], "groups": [], "written": {}}])


async def _queued_sites(repo: Repository) -> dict[str, set[str]]:
    return {t.payload["number"]: set(t.payload["only_sites"]) for t in await repo.rerun_tasks(REFETCH_SOURCE)}


_BOTH = {"PR425-cast2", "wayback-snapshots"}
_EXPECTED = {"MIDV-001": {"sougouwiki_film", "wayback_dmm"}, "MIDV-002": {"wayback_official"}}


@pytest.mark.asyncio(loop_scope="function")
async def test_two_rules_and_their_sites_are_queued_together_once(repo: Repository, tmp_path: Path) -> None:
    """两条登记、几个站一次建成一组; 记完成之前中断重启, 不重排也不漏站."""
    sources = SourcesStore(tmp_path / "sources.db", RawPageStore(tmp_path / "raw-pages.db"))
    try:
        await _waiting_films(repo, sources)
        recompute = RuleRecompute(1, TaskStatus.DONE, frozenset(_BOTH), "run", None)
        done = {c.id for c in RULE_CHANGES} - _BOTH
        store: Any = SimpleNamespace(path="unused")
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(repo, "rule_recomputes", AsyncMock(return_value=[recompute]))
            first = FacetRuleRerun(repo, lambda: None, get_sources=lambda: sources)
            patch.setattr(first, "_mark", AsyncMock(side_effect=RuntimeError("中断")))
            with pytest.raises(RuntimeError):
                await first._advance_movies(store, set(done))
            assert await _queued_sites(repo) == _EXPECTED

            again = FacetRuleRerun(repo, lambda: None, get_sources=lambda: sources)
            mark = AsyncMock()
            patch.setattr(again, "_mark", mark)
            assert await again._advance_movies(store, set(done)) == _BOTH
        assert await _queued_sites(repo) == _EXPECTED
        assert len(await repo.rerun_tasks(REFETCH_SOURCE)) == 2
    finally:
        await sources.close()


@pytest.mark.asyncio(loop_scope="function")
async def test_rule_is_not_done_while_its_refetch_cannot_be_queued(repo: Repository, tmp_path: Path) -> None:
    """上一组补取还没做完: 这次排不上, 登记不算做完; 做完后再走到就排上."""
    sources = SourcesStore(tmp_path / "sources.db", RawPageStore(tmp_path / "raw-pages.db"))
    try:
        await _waiting_films(repo, sources)
        hook = FacetRuleRerun(repo, lambda: None, get_sources=lambda: sources)
        assert await hook._queue_refetch({"PR425-cast2"})
        recompute = RuleRecompute(1, TaskStatus.DONE, frozenset({"wayback-snapshots"}), "run", None)
        done = {c.id for c in RULE_CHANGES} - {"wayback-snapshots"}
        store: Any = SimpleNamespace(path="unused")
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(repo, "rule_recomputes", AsyncMock(return_value=[recompute]))
            mark = AsyncMock()
            patch.setattr(hook, "_mark", mark)
            assert await hook._advance_movies(store, set(done)) == set()
            mark.assert_not_awaited()

            patch.setattr(repo, "rerun_active", AsyncMock(return_value=False))  # 上一组做完了
            patch.setattr(repo, "create_rerun_group", AsyncMock(return_value=2))
            assert await hook._advance_movies(store, set(done)) == {"wayback-snapshots"}
    finally:
        await sources.close()


@pytest.mark.asyncio(loop_scope="function")
async def test_still_underway_while_a_rule_refetch_is_active(repo: Repository, tmp_path: Path) -> None:
    """补取还在做: 等整串走完的钩子要继续等, 登记都记完了也一样; 补取做完才不再等."""
    sources = SourcesStore(tmp_path / "sources.db", RawPageStore(tmp_path / "raw-pages.db"))
    try:
        await _waiting_films(repo, sources)
        store: Any = SimpleNamespace(path="unused")
        hook = FacetRuleRerun(repo, lambda: store, get_sources=lambda: sources)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(hook, "_advance", AsyncMock())  # 这一步排不出别的东西
            assert not await hook.underway()
            assert await hook._queue_refetch({"PR425-cast2"})
            assert await hook.underway()
            hook._finished = True
            assert await hook.underway()  # 登记都记完、补取还在做, 也算没走完
            patch.setattr(repo, "rerun_active", AsyncMock(return_value=False))  # 补取做完了
            assert not await hook.underway()
    finally:
        await sources.close()


class _Down(_Site):
    """请求一直网络出错."""

    async def fetch(self, query: Any, options: Any = None) -> MediaMetadata | None:
        self.calls += 1
        raise SourceError(FailureReason.NETWORK)


class _Full(_Site):
    """权威来源, 资料齐全: 平时不会为缺字段请求兜底站."""

    async def fetch(self, query: Any, options: Any = None) -> MediaMetadata | None:
        self.calls += 1
        return MediaMetadata.model_validate(
            {
                "number": "MIDV-123",
                "title": "title",
                "actors": ["Actor A"],
                "studio": "S",
                "publisher": "P",
                "series": "R",
                "plot": "plot",
                "release": "2020-01-01",
                "runtime": 120,
                "tags": ["ドラマ"],
                "directors": ["D"],
                "poster_urls": ["http://dmm/p.jpg"],
                "thumb_urls": ["http://dmm/t.jpg"],
                "extrafanart": ["http://dmm/e.jpg"],
            }
        )


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("site", ["wayback_dmm", "sougouwiki_film"])
@pytest.mark.parametrize("entrance", ["backoff", "recovered"])
@pytest.mark.parametrize("named", [True, False])
async def test_retry_of_a_named_question_is_still_named(
    repo: Repository,
    resource_store: ResourceStore,
    monkeypatch: pytest.MonkeyPatch,
    site: str,
    entrance: str,
    named: bool,
) -> None:
    """点名问的站请求失败: 两个自动补抓入口排出的任务照样点名, 资料齐的片也真的再请求一次; 没点名的行照旧."""
    env = _env(repo, resource_store, monkeypatch, dmm=_Full("unused"))
    await env.run()
    down = _Down("unused")
    env.factory.sites[site] = down
    meta = await repo.get_metadata_by_number("MIDV-123")
    assert meta is not None and meta.id is not None
    if named:
        env.reset()
        _new_task()
        await env.handler.handle(
            ScrapePayload(number="MIDV-123", only_sites=[site], fresh_sites=[site], ask_named=True, no_organize=True)
        )
        assert down.calls == 1
    else:  # 平时的共演失败行: 只因共演缺口, 没有记号
        await repo.record_rescue_outcomes(
            meta.id, 1, [RescueOutcome(site, "failed", "network", costar_only=True)], fault_threshold=99
        )
    [row] = await repo.unresolved_rescue_failures(site)
    assert (NAMED_ASK in row.wanted, row.costar_only) == (named, not named)

    created: list[ScrapePayload] = []

    async def capture(task_type: TaskType, payloads: list[ScrapePayload], **_: Any) -> list[Any]:
        created.extend(payloads)
        return []

    monkeypatch.setattr(repo, "create_tasks", capture)
    if entrance == "backoff":
        later = datetime.now(UTC) + timedelta(days=2)
        await schedule_backoff_retries(repo, HotSettings(), now=later)
    else:
        await schedule_recovered_retries(repo, HotSettings(), site)
    if not named and entrance == "recovered":
        assert created == []  # 只因共演缺口的行恢复时不补抓 (原样)
        return
    [payload] = created
    assert payload.ask_named is named
    if not named:  # 任务与以前一样, 不带点名
        return
    env.reset()
    _new_task()
    await env.handler.handle(payload)
    assert down.calls == 1
    [row] = await repo.unresolved_rescue_failures(site)  # 又失败了: 记号还在, 下次照样点名
    assert NAMED_ASK in row.wanted


@pytest.mark.asyncio(loop_scope="function")
async def test_named_mark_stays_until_the_site_answers(repo: Repository) -> None:
    """点名问的站没答复之前: 别的任务「字段齐了没去问」不结案, 别的任务又失败也不丢记号; 答复后结案, 再失败从头记."""
    meta_id = (await repo.upsert_metadata("ABC-001", title="t")).id
    assert meta_id is not None

    async def record(status: str, reason: str | None, *, wanted: tuple[str, ...] = ()) -> None:
        outcome = RescueOutcome("sougouwiki_film", status, reason, wanted=wanted)
        await repo.record_rescue_outcomes(meta_id, 1, [outcome], fault_threshold=99)

    await record("failed", "network", wanted=(NAMED_ASK,))
    await record("skipped", "nothing_to_fill")
    await record("failed", "timeout", wanted=("plot",))
    [row] = await repo.unresolved_rescue_failures("sougouwiki_film")
    assert row.wanted == ["plot", NAMED_ASK]
    await record("not_found", None)
    assert await repo.unresolved_rescue_failures("sougouwiki_film") == []
    await record("failed", "network", wanted=("plot",))
    [row] = await repo.unresolved_rescue_failures("sougouwiki_film")
    assert row.wanted == ["plot"]


_LIST_AND_DATE = {"PR425-cast2", "PR425-nagae-rental"}


def _list_and_date_films(monkeypatch: pytest.MonkeyPatch, repo: Repository) -> None:
    """MIDV-001 既等素人百科的名单、实体发售日又取自 nagae; MIDV-002 只缺发售日."""
    one, two = (("MIDV-001", ContentType.CENSORED, ""), ("MIDV-002", ContentType.CENSORED, ""))
    monkeypatch.setattr(repo, "films_waiting_for_cast_list", AsyncMock(return_value=[one]))
    monkeypatch.setattr(repo, "films_dated_by", AsyncMock(return_value=[one, two]))


def _change(rule_id: str) -> RuleChange:
    return next(c for c in RULE_CHANGES if c.id == rule_id)


@pytest.mark.asyncio(loop_scope="function")
async def test_list_and_date_rules_are_queued_together_once(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    """两条登记、几个站一次建成一组; 记完成之前中断重启, 不重排也不漏站."""
    _list_and_date_films(monkeypatch, repo)
    expected = {
        "MIDV-001": {*_change("PR425-cast2").refetch, *_change("PR425-nagae-rental").refetch},
        "MIDV-002": set(_change("PR425-nagae-rental").refetch),
    }
    recompute = RuleRecompute(1, TaskStatus.DONE, frozenset(_LIST_AND_DATE), "run", None)
    done = {c.id for c in RULE_CHANGES} - _LIST_AND_DATE
    store: Any = SimpleNamespace(path="unused")
    monkeypatch.setattr(repo, "rule_recomputes", AsyncMock(return_value=[recompute]))

    first = FacetRuleRerun(repo, lambda: None)
    monkeypatch.setattr(first, "_mark", AsyncMock(side_effect=RuntimeError("中断")))
    with pytest.raises(RuntimeError):
        await first._advance_movies(store, set(done))
    again = FacetRuleRerun(repo, lambda: None)
    monkeypatch.setattr(again, "_mark", AsyncMock())

    assert await again._advance_movies(store, set(done)) == _LIST_AND_DATE
    tasks = await repo.rerun_tasks(REFETCH_SOURCE)
    assert {t.payload["number"]: set(t.payload["only_sites"]) for t in tasks} == expected
    assert len(tasks) == 2


@pytest.mark.asyncio(loop_scope="function")
async def test_date_rule_is_not_done_while_the_list_refetch_is_active(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """上一组补取还没做完: 这次排不上, 登记不算做完; 做完后再走到就排上."""
    _list_and_date_films(monkeypatch, repo)
    hook = FacetRuleRerun(repo, lambda: None)
    assert await hook._queue_refetch({"PR425-cast2"})
    recompute = RuleRecompute(1, TaskStatus.DONE, frozenset({"PR425-nagae-rental"}), "run", None)
    done = {c.id for c in RULE_CHANGES} - {"PR425-nagae-rental"}
    store: Any = SimpleNamespace(path="unused")
    monkeypatch.setattr(repo, "rule_recomputes", AsyncMock(return_value=[recompute]))
    mark = AsyncMock()
    monkeypatch.setattr(hook, "_mark", mark)

    assert await hook._advance_movies(store, set(done)) == set()
    mark.assert_not_awaited()

    monkeypatch.setattr(repo, "rerun_active", AsyncMock(return_value=False))  # 上一组做完了
    monkeypatch.setattr(repo, "create_rerun_group", AsyncMock(return_value=2))
    assert await hook._advance_movies(store, set(done)) == {"PR425-nagae-rental"}


@pytest.mark.asyncio(loop_scope="function")
async def test_rerun_group_tells_already_queued_from_previous_still_running(repo: Repository) -> None:
    """任务全部复用了别处已排的: 返回 ``RERUN_ALREADY_QUEUED``, 当已排上; 上一组没做完: 仍返回 ``None``."""
    payload = {"actor_id": 7, "offline": True}
    await repo.create_task(TaskType.ACTOR_SCRAPE, payload)
    again = [(TaskType.ACTOR_SCRAPE, dict(payload))]

    assert await repo.create_rerun_group("actor_rule_rerun", ["r1"], again) == RERUN_ALREADY_QUEUED
    assert await repo.rerun_groups("actor_rule_rerun", ["r1"]) == []  # 不留空组
    assert await repo.create_rerun_group("x", ["r1"], [(TaskType.ACTOR_SCRAPE, {"actor_id": 8})]) is not None
    assert await repo.create_rerun_group("x", ["r2"], again) is None


@pytest.mark.asyncio(loop_scope="function")
async def test_rerun_is_not_over_while_the_refetch_is_running(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """联网补取没做完: ``settled`` 假、``underway`` 真 (登记全记下之后也一样); 往下排演员登记不等它; 补取失败了也走得下去."""
    changes = (_change("PR425-actor-costars"),)
    done: set[str] = set()
    monkeypatch.setattr("amane.handlers.facet_rule_rerun.rerun_rule_ids", AsyncMock(side_effect=lambda _: set(done)))
    store: Any = SimpleNamespace(path="unused")
    hook = FacetRuleRerun(repo, lambda: store, changes)
    scrape = ScrapePayload(number="MIDV-001", content_type=ContentType.CENSORED, no_organize=True)
    await repo.create_rerun_group(REFETCH_SOURCE, ["r1"], [(TaskType.SCRAPE, scrape.model_dump(mode="json"))])
    actors = AsyncMock(return_value=_ActorStep(blocks=True))
    monkeypatch.setattr(hook, "_advance_actors", actors)
    await hook.on_groups([1])
    actors.assert_awaited()  # 补取在跑也照常往下排

    done.add("PR425-actor-costars")
    assert not await hook.settled()
    assert await hook.underway()
    await hook.on_groups([1])  # 全部记下: 之后不再往下排
    assert await hook.underway()

    task = await repo.claim_next_task()
    assert task is not None and task.id is not None
    await repo.fail_task(task.id, "x")
    assert await hook.settled()
    assert not await hook.underway()


def _cast(*names: str) -> dict[str, object]:
    return {"number": "ZZW", "actors": [{"name": n, "gender": "female"} for n in names]}


@pytest.mark.asyncio(loop_scope="function")
async def test_weakly_backed_casts_are_asked_once_without_forcing(repo: Repository) -> None:
    """补问的片按「名单两人以上、有人只有一个独立站点组支持、没有官方名单、还没问过完整演员表的站」挑; 不强制重取, 两站一致就停."""
    films = {
        "ZZW-001": (["甲", "乙"], {"javdb": _cast("甲"), "javbus": _cast("甲", "乙")}),  # 要问
        "ZZW-002": (["甲", "乙"], {"dmm": _cast("甲", "乙"), "javdb": _cast("甲")}),  # 有官方名单
        "ZZW-003": (["甲", "乙"], {"javdb": _cast("甲"), "javbus": _cast("甲", "乙"), "avbase": _cast("甲")}),  # 问过了
        "ZZW-004": (["甲", "乙"], {"javdb": _cast("甲", "乙")}),  # 只有一组来源: 原来的规则就会问
        "ZZW-005": (["甲", "乙"], {"javdb": _cast("甲", "乙"), "javbus": _cast("甲", "乙")}),  # 每人两组
        "ZZW-006": (["甲"], {"javdb": _cast("甲"), "javbus": _cast("丙")}),  # 只有一人
    }
    for number, (actors, raw) in films.items():
        await repo.upsert_metadata(number=number, actors=actors, raw=raw)
    change = _change("weak-cast")
    assert change.subject == "movie" and "avbase" in change.refetch

    rerun = FacetRuleRerun(repo, lambda: None)
    assert await rerun._queue_refetch({"weak-cast"})
    assert await rerun._queue_refetch({"weak-cast"})  # 排过的不重排

    tasks = await repo.rerun_tasks(REFETCH_SOURCE)
    assert [t.payload["number"] for t in tasks] == ["ZZW-001"]
    payload = tasks[0].payload
    assert set(payload["only_sites"]) == set(change.refetch) == COMPLETE_CAST_SITES
    assert payload["no_organize"] is True
    assert not payload.get("fresh_sites") and not payload.get("ask_named")


@pytest.mark.asyncio(loop_scope="function")
async def test_only_truncated_film_lists_may_be_refetched(repo: Repository) -> None:
    """演员页作品表放宽: 都从存着的原文重新解析; 没存原文时只有被旧上限截断的才允许联网补抓那一个站."""
    capped = {"film_numbers": [f"AAA-{i:03d}" for i in range(205)], "films_complete": False}  # 存的时候拆号会多出几条
    await repo.upsert_metadata(number="ZZW-101", actors=["甲", "乙", "丙"])
    found = {a.name: a.id for a in await repo.get_actors_by_names(["甲", "乙", "丙"])}
    ids = [i for name in ("甲", "乙", "丙") if (i := found[name]) is not None]
    await repo.update_actor(ids[0], raw={"sougouwiki": capped, "avbase": {"film_numbers": ["B-1"]}})
    await repo.update_actor(ids[1], raw={"sougouwiki": {**capped, "films_complete": True}})
    await repo.update_actor(ids[2], raw={"avbase": capped, "avwiki_perfect": {**capped, "film_numbers": ["C-1"]}})
    change = _change("actor-films-cap")
    assert change.reparse == change.refetch_truncated == ("sougouwiki", "avwiki_perfect") and not change.refetch

    rerun = FacetRuleRerun(repo, lambda: None)
    await rerun._queue_actors([change.id], ids)

    payloads = {t.payload["actor_id"]: t.payload for t in await repo.rerun_tasks(ACTOR_RERUN_SOURCE)}
    assert all(
        p["offline"] is True and p["reparse_sites"] == ["sougouwiki", "avwiki_perfect"] for p in payloads.values()
    )
    assert [payloads[i].get("refetch_sites") for i in ids] == [["sougouwiki"], None, None]


async def _pending_film(repo: Repository, number: str) -> Any:
    meta = await repo.upsert_metadata(number=number, title="t", content_type=ContentType.CENSORED)
    assert meta.id is not None
    entry = {"name": "山川三奈", "status": "pending", "reason": "single_source"}
    await repo.replace_costar_records(meta.id, [entry | {"sources": [], "groups": [], "written": {}}])
    return meta


@pytest.mark.asyncio(loop_scope="function")
async def test_unasked_cast_followup_names_only_sites_that_can_answer(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _env(repo, resource_store, monkeypatch, sougouwiki_film=_Site("w"), avbase=_Site("a"))
    meta = await _pending_film(repo, "MIDV-123")
    payload = ScrapePayload(number="MIDV-123", content_type=ContentType.CENSORED)

    async def remembered(*_: Any) -> Any:
        return {"MIDV-123": {"avbase": SiteAnswer(miss_at=datetime.now(UTC))}}

    monkeypatch.setattr("amane.handlers.online_check.load_movie_answers", remembered)

    [task] = await env.handler._unasked_cast_followups(payload, "", meta, partial=False)

    assert task.payload["only_sites"] == ["sougouwiki_film"]  # avbase 答过没有; 其余没有爬虫
    env.factory.sites.clear()
    assert await env.handler._unasked_cast_followups(payload, "", meta, partial=False) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_unasked_cast_followup_judges_with_the_library_cast(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(fork) 按演员名检索的两个站 (用真爬虫的 ``accepts``): 库里有女优时点名问, 没有演员名时不问."""
    env = _env(repo, resource_store, monkeypatch)
    for cls in (MinnanoFilmCrawler, AvWikiPerfectFilmCrawler):
        env.factory.sites[str(cls.profile().name)] = cast(
            "Any", cls(client=cast("HttpClient", None), config=SiteConfig())
        )
    # 厂牌表里没有的番号: avwiki_perfect 只能经演员名找
    cases: list[tuple[str, list[str], list[str] | None]] = [
        ("ZZW-901", ["山川三奈"], ["avwiki_perfect", "minnano_film"]),
        ("ZZW-902", [], None),
    ]
    for number, actors, expected in cases:
        meta = await repo.upsert_metadata(number=number, title="t", actors=actors, content_type=ContentType.CENSORED)
        assert meta.id is not None
        entry = {"name": "甲", "status": "pending", "reason": "single_source"}
        await repo.replace_costar_records(meta.id, [entry | {"sources": [], "groups": [], "written": {}}])
        payload = ScrapePayload(number=number, content_type=ContentType.CENSORED)
        tasks = await env.handler._unasked_cast_followups(payload, "", meta, partial=False)
        assert ([sorted(t.payload["only_sites"]) for t in tasks] or [None]) == [expected]


@pytest.mark.asyncio(loop_scope="function")
async def test_pending_refetch_skips_discarded_films(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    await _pending_film(repo, "XQ-001")
    gone = await _pending_film(repo, "XQ-003")
    async with repo._write_session() as session:
        row = await session.get(Metadata, gone.id)
        assert row is not None
        row.discarded_at = datetime.now(UTC)
        session.add(row)
        await session.commit()
    create = AsyncMock(return_value=1)
    monkeypatch.setattr(repo, "create_rerun_group", create)
    monkeypatch.setattr(repo, "rerun_groups", AsyncMock(return_value=[]))

    await FacetRuleRerun(repo, lambda: None, get_hot=HotSettings)._queue_refetch({"costar-own-rows"})

    assert create.await_args is not None
    [(task_type, data)] = create.await_args.args[2]
    assert task_type is TaskType.SCRAPE and data["number"] == "XQ-001"
    assert data["only_sites"] and set(data["only_sites"]) <= COMPLETE_CAST_SITES


@pytest.mark.asyncio(loop_scope="function")
async def test_dmm_catalog_rule_refetches_missed_films_with_a_listed_dvd(repo: Repository, tmp_path: Path) -> None:
    """DMM 最近一次没搜到、清单里有 DVD 编号的片只问 dmm 一次; 租赁封面的编号、没进清单的片不排."""
    _, catalog_id = await _link(repo, "系列甲")
    cover = "https://pics.dmm.co.jp/mono/movie/adult/24vdd001/24vdd001pl.jpg"
    rental = "https://pics.dmm.co.jp/mono/movie/24vdd002r/24vdd002rpl.jpg"
    await repo.apply_series_works(
        catalog_id,
        [
            SeriesWork(number="VDD-001", content_id="24vdd001", cover_url=cover),
            SeriesWork(number="VDD-002", content_id="24vdd002r", cover_url=rental),
        ],
    )
    sources = SourcesStore(tmp_path / "sources.db", RawPageStore(tmp_path / "raw-pages.db"))
    try:
        for number in ("VDD-001", "VDD-002", "VDD-003"):
            await repo.upsert_metadata(number=number, title="t")
            attempt = FetchAttempt("dmm", "miss", datetime(2026, 1, 1, tzinfo=UTC))
            await sources.record_observations(
                subject_kind="movie", subject_key=number, observations=[], attempts=[attempt]
            )
        hook = FacetRuleRerun(repo, lambda: object(), get_sources=lambda: sources)  # type: ignore[arg-type, return-value]

        assert await hook._queue_refetch({"dmm-catalog-dvd-cid"})

        [task] = await repo.rerun_tasks(REFETCH_SOURCE)
        payload = ScrapePayload.model_validate(task.payload)
        assert (payload.number, payload.only_sites, payload.fresh_sites) == ("VDD-001", ["dmm"], ["dmm"])
    finally:
        await sources.close()


@pytest.mark.asyncio(loop_scope="function")
async def test_pending_refetch_does_not_name_sites_the_crawler_would_skip(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(fork, Q625) 爬虫不收这个番号的站点名问也不发请求: 补取任务里不点它的名."""
    await _pending_film(repo, "XQ-001")
    create = AsyncMock(return_value=1)
    monkeypatch.setattr(repo, "create_rerun_group", create)
    monkeypatch.setattr(repo, "rerun_groups", AsyncMock(return_value=[]))

    async def named() -> set[str]:
        await FacetRuleRerun(repo, lambda: None, get_hot=HotSettings)._queue_refetch({"costar-own-rows"})
        assert create.await_args is not None
        [(_task_type, data)] = create.await_args.args[2]
        return set(data["only_sites"])

    listed = await named()  # 片上没有演员名: 按演员名找作品的两个站会跳过这个番号
    monkeypatch.setattr("amane.handlers.online_check._accepts", lambda _hot, _site, _query: True)

    assert listed and await named() - listed == {"minnano_film", "avwiki_perfect"}


@pytest.mark.asyncio(loop_scope="function")
async def test_avwikidb_registration_names_unconfirmed_pending_films(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(fork) 缺第二来源的待审片点名问 avwikidb 一次; 别的原因的、已有它快照的不问."""
    await _pending_film(repo, "XQ-001")
    other = await _pending_film(repo, "XQ-002")
    entry = {"name": "山川三奈", "status": "pending", "reason": "count_mismatch"}
    await repo.replace_costar_records(other.id, [entry | {"sources": [], "groups": [], "written": {}}])
    create = AsyncMock(return_value=1)
    monkeypatch.setattr(repo, "create_rerun_group", create)
    monkeypatch.setattr(repo, "rerun_groups", AsyncMock(return_value=[]))

    await FacetRuleRerun(repo, lambda: None, get_hot=HotSettings)._queue_refetch({"avwikidb-source"})

    assert create.await_args is not None
    [(_, data)] = create.await_args.args[2]
    assert (data["number"], data["only_sites"], data["ask_named"], data["fresh_sites"]) == (
        "XQ-001",
        ["avwikidb"],
        True,
        [],
    )
