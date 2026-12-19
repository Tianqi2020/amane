"""同号多部片: 站点各自按片长挑片后, 聚合层按跨站一致性核对 (ABF-083 / ABF-084 形状)."""

from collections import defaultdict

import pytest

from amane.aggregate import aggregate, cache_only_sites, frozen_snapshots, rejudge_identity_marks
from amane.aggregate.identity import FileWitness
from amane.aggregate.same_number_cache import same_number_states
from amane.aggregate.same_number_consensus import (
    consensus_hint,
    current_refetch_deferred,
    judge_consensus,
    refetch_deferred_scope,
)
from amane.crawlers.hint import hint_matches
from amane.crawlers.models import FileDuration, MediaMetadata, SearchQuery
from tests.aggregate.test_engine import MockCrawler

NUMBER = "ABF-083"
OLD = ("変態女 献身フェラ", "甲子", "映天")
NEW = ("絶対忠実秘書", "鈴村あいり", "プレステージ")


def _film(year: int, runtime: int, title: str, actor: str, studio: str, site: str) -> MediaMetadata:
    return MediaMetadata.model_validate(
        {
            "number": NUMBER,
            "title": title,
            "release": f"{year}-03-08",
            "runtime": runtime,
            "actors": [actor],
            "studio": studio,
            "source_url": f"http://{site}/x",
            "external_id": f"id-{site}",
        }
    )


class PickingCrawler(MockCrawler):
    """同号有几部片的来源: 默认按片长挑出的那部 (``default``), 带 ``decisive`` 线索时选与线索吻合的 (同真实来源)."""

    picks_by_file_evidence = True

    def __init__(self, default: MediaMetadata, others: list[MediaMetadata]) -> None:
        super().__init__(default)
        self.all = [default, *others]
        self.queries: list[SearchQuery] = []

    async def fetch(self, query, options=None):
        self.queries.append(query)
        if query.hint is not None and query.hint.decisive:
            for film in self.all:
                if hint_matches(film, query.hint):
                    return film
        return await super().fetch(query, options)


def _fd(minutes: float) -> FileDuration:
    return FileDuration(minutes * 60, 15.0, 10.0)


async def _run(sites: dict[str, MockCrawler], minutes: float):
    order = list(sites)
    return await aggregate(
        SearchQuery(NUMBER, file_duration=_fd(minutes)),
        sites,
        defaultdict(lambda: order),
        witness=FileWitness(file_duration=_fd(minutes)),
    )


def _abf083_sites() -> dict[str, MockCrawler]:
    """文件 153.3 分是 2024 年那部的 MGS 加长版; DMM / r18dev 只有它 120 分的版本, 按片长会选 150 分的 2015 年旧片."""
    return {
        "dmm": PickingCrawler(_film(2015, 150, *OLD, "dmm"), [_film(2024, 120, *NEW, "dmm")]),
        "r18dev": PickingCrawler(_film(2015, 150, *OLD, "r18dev"), [_film(2024, 120, *NEW, "r18dev")]),
        "mgstage": MockCrawler(_film(2024, 150, *NEW, "mgstage")),
        "javbus": MockCrawler(_film(2024, 150, *NEW, "javbus")),
        "javdb": MockCrawler(_film(2024, 150, *NEW, "javdb")),
        "prestige": MockCrawler(_film(2024, 120, *NEW, "prestige")),
        "javlibrary": MockCrawler(_film(2015, 150, *OLD, "javlibrary")),
    }


@pytest.mark.asyncio
async def test_abf083_takes_the_2024_film_and_the_mgs_runtime() -> None:
    sites = _abf083_sites()
    result = await _run(sites, 153.3)
    meta = result.metadata
    assert meta.title == NEW[0] and meta.release == "2024-03-08"
    assert meta.runtime == 150  # 与文件对上的 MGS 加长版
    assert meta.field_sources["runtime"] in {"mgstage", "javbus", "javdb"}
    # 选错片的 DMM / r18dev 带着多数站的线索重取了一次
    for site in ("dmm", "r18dev"):
        assert sites[site].queries[-1].hint is not None and sites[site].queries[-1].hint.decisive


@pytest.mark.asyncio
async def test_offline_recompute_never_refetches_and_marks_needs_rescrape() -> None:
    """离线重算 (所有站只读缓存): 选错片的站不能带线索重取 (不联网), 只记成「需要定向重刮」并带出站名单."""
    # 库里已有的快照: DMM / r18dev 是旧片, 其余站是 2024 年那部 (旧代码刮出来的状态)
    first = await _run(
        {
            **{s: MockCrawler(_film(2015, 150, *OLD, s)) for s in ("dmm", "r18dev", "javlibrary")},
            **{s: MockCrawler(_film(2024, 150, *NEW, s)) for s in ("mgstage", "javbus", "javdb")},
            "prestige": MockCrawler(_film(2024, 120, *NEW, "prestige")),
        },
        153.3,
    )
    stored = {**first.raw, **first.identity_raw}  # 被排除的站的快照带 _identity 标记, 一并留在库里
    sites = _abf083_sites()
    order = list(sites)
    with (
        refetch_deferred_scope(),
        cache_only_sites(list(sites)),
        frozen_snapshots(stored),
        rejudge_identity_marks(True),
    ):
        await aggregate(
            SearchQuery(NUMBER, file_duration=_fd(153.3)),
            sites,
            defaultdict(lambda: order),
            cache=stored,
            witness=FileWitness(file_duration=_fd(153.3)),
        )
        deferred = current_refetch_deferred()
    for site in ("dmm", "r18dev"):
        assert sites[site].queries == []  # 没有发任何请求, 连带线索的重取也没有
    assert set(deferred) == {"dmm", "r18dev"}
    assert "mgstage" in deferred["dmm"]
    states = same_number_states({"dmm": {}, "r18dev:jp": {}, "mgstage": {}}, [], deferred)
    assert states["dmm"] == {"status": "needs_rescrape", "winner_sites": deferred["dmm"]}
    assert states["r18dev:jp"]["status"] == "needs_rescrape" and "mgstage" not in states


@pytest.mark.asyncio
async def test_tie_between_two_films_is_not_decided() -> None:
    """两部片被同样多的独立站点组列出: 不重取、不硬选 (交给原有的冲突审核)."""
    sites = {
        "dmm": PickingCrawler(_film(2015, 150, *OLD, "dmm"), [_film(2024, 120, *NEW, "dmm")]),
        "mgstage": MockCrawler(_film(2024, 150, *NEW, "mgstage")),
    }
    result = await _run(sites, 153.3)
    assert len(sites["dmm"].queries) == 1  # 没有重取
    assert result.held_sources or result.identity_disputes


@pytest.mark.asyncio
async def test_single_film_matching_the_file_is_untouched() -> None:
    """TEN-019 形状: 只有一部片的片长对得上文件、另一部差很远: 照旧取对得上的那部, 不重取."""
    sites = {
        "dmm": PickingCrawler(_film(2015, 150, *OLD, "dmm"), [_film(2024, 60, *NEW, "dmm")]),
        "mgstage": MockCrawler(_film(2024, 60, *NEW, "mgstage")),
        "javbus": MockCrawler(_film(2024, 60, *NEW, "javbus")),
    }
    result = await _run(sites, 153.3)
    assert len(sites["dmm"].queries) == 1
    assert result.metadata.release == "2015-03-08"


@pytest.mark.asyncio
@pytest.mark.parametrize("dmm_picks_2024", [True, False])
async def test_abf084_extended_file_goes_with_the_2024_film(dmm_picks_2024: bool) -> None:
    """文件 155.8 分 (MGS 加长版): 2015 年旧片 120 分, 2024 年那部通販 140 分 + MGS 加长版 156 分. 无论 DMM / r18dev 选了哪一部, 结果都是 2024 年那部."""
    old = _film(2015, 120, *OLD, "x")
    new = _film(2024, 140, *NEW, "x")

    def crawler(site: str) -> PickingCrawler:
        o, n = (
            old.model_copy(update={"source_url": f"http://{site}/x"}),
            new.model_copy(update={"source_url": f"http://{site}/x"}),
        )
        return PickingCrawler(n, [o]) if dmm_picks_2024 else PickingCrawler(o, [n])

    sites = {
        "dmm": crawler("dmm"),
        "r18dev": crawler("r18dev"),
        "mgstage": MockCrawler(_film(2024, 156, *NEW, "mgstage")),
        "javbus": MockCrawler(_film(2024, 156, *NEW, "javbus")),
        "javlibrary": MockCrawler(_film(2015, 120, *OLD, "javlibrary")),
    }
    result = await _run(sites, 155.8)
    assert result.metadata.release == "2024-03-08" and result.metadata.title == NEW[0]
    assert result.metadata.runtime == 156


def test_judge_consensus_counts_independent_site_groups() -> None:
    from amane.aggregate.identity import build_views

    sites = _abf083_sites()
    metas = [(s, c._result) for s, c in sites.items()]
    consensus = judge_consensus(build_views(metas), _fd(153.3))
    assert consensus is not None
    assert set(consensus.winner) == {"mgstage", "javbus", "javdb", "prestige"}
    assert set(consensus.losers) == {"dmm", "r18dev", "javlibrary"}
    hint = consensus_hint([m for s, m in metas if s in consensus.winner and m is not None])
    assert hint is not None and hint.decisive and hint.year == 2024 and hint.studio == "プレステージ"
