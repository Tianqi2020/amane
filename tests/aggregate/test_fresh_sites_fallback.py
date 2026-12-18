"""点名重刮 (``fresh_sites``) 的站: 请求成功才换掉旧快照, 请求失败退回旧快照 (记 stale_fallback), 不让这个站整票缺席."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

import pytest

from amane.aggregate import aggregate, fresh_sites
from amane.crawlers.models import FilmActor, MediaMetadata, SearchQuery
from amane.net.errors import FailureReason, SourceError
from tests.aggregate.test_engine import _full_metadata

SITE = "kx"
OTHER = "ky"


class _Crawler:
    def __init__(self, title: str | None = None, error: bool = False) -> None:
        self.title, self.error, self.calls = title, error, 0

    async def fetch(self, query: Any, options: Any = None) -> MediaMetadata:
        self.calls += 1
        if self.error:
            raise SourceError(FailureReason.TIMEOUT)
        return _full_metadata(number=query.number, title=self.title or "new")


def _old(title: str = "old", **extra: Any) -> dict[str, Any]:
    return {**_full_metadata(number="X", title=title).model_dump(), **extra}


async def _run(crawler: _Crawler, snapshot: dict[str, Any], *, fresh: bool = True):
    with fresh_sites((SITE,) if fresh else ()):
        return await aggregate(SearchQuery("X"), {SITE: crawler}, defaultdict(lambda: [SITE]), cache={SITE: snapshot})


@pytest.mark.asyncio
async def test_failed_refresh_falls_back_to_the_old_snapshot() -> None:
    crawler = _Crawler(error=True)
    result = await _run(crawler, _old("old"))
    assert crawler.calls == 1
    assert result.metadata.title == "old"
    assert SITE in result.stale_fallback_sites  # 库里保留旧快照并打失败标记 (带时间与原因)


@pytest.mark.asyncio
async def test_successful_refresh_replaces_the_old_snapshot() -> None:
    crawler = _Crawler(title="new")
    result = await _run(crawler, _old("old"))
    assert result.metadata.title == "new"
    assert SITE not in result.stale_fallback_sites


@pytest.mark.asyncio
async def test_without_fresh_sites_a_good_cache_is_still_reused_without_a_request() -> None:
    crawler = _Crawler(title="new")
    result = await _run(crawler, _old("old"), fresh=False)
    assert crawler.calls == 0 and result.metadata.title == "old"


@pytest.mark.asyncio
async def test_old_snapshot_judged_another_film_is_not_used_as_fallback() -> None:
    """旧快照带 ``_identity`` (被判成别的片): 照现有规则, 重新请求失败也不退回."""
    mark = {"state": "excluded", "at": "2026-12-12T00:00:00+00:00", "details": {}}
    result = await _run(_Crawler(error=True), _old("other film", _identity=mark))
    assert result.metadata.title in (None, "") and SITE not in result.stale_fallback_sites


@pytest.mark.asyncio
async def test_stale_fallback_snapshot_ranks_after_freshly_fetched_sources_in_field_selection() -> None:
    """退回的旧快照排在同字段新取到的来源之后: 链上它在前也不压过新的; 只有没有新来源给值时才用它."""
    old = _old("old title", runtime=None)
    new = _Crawler(title="new title")
    with fresh_sites((SITE,)):
        result = await aggregate(
            SearchQuery("X"),
            {SITE: _Crawler(error=True), OTHER: new},
            defaultdict(lambda: [SITE, OTHER]),
            cache={SITE: old},
        )
    assert SITE in result.stale_fallback_sites
    assert result.metadata.title == "new title" and result.field_sources["title"] == OTHER
    # 没有新来源时旧快照照常供值
    with fresh_sites((SITE,)):
        only = await aggregate(
            SearchQuery("X"), {SITE: _Crawler(error=True)}, defaultdict(lambda: [SITE]), cache={SITE: old}
        )
    assert only.metadata.title == "old title"


class _Same:
    """同一部片的公共字段, 演员按需给."""

    @staticmethod
    def film(actors: list[str], **kw: Any) -> MediaMetadata:
        return MediaMetadata(
            number="X",
            title="朝の散歩と夏の約束",
            release="2018-08-19",
            runtime=148,
            actors=[FilmActor(name=n) for n in actors],
            **kw,
        )


@pytest.mark.asyncio
async def test_actors_only_from_a_stale_fallback_snapshot_still_trigger_the_rescue_round() -> None:
    """演员名单只来自刷新失败后退回的旧快照: 当作没有新值, 第三段兜底照常请求; 兜底取回的新名单让位在前, 没取到才继续用旧的."""
    old = _Same.film(["甲", "乙", "丙", "丁", "戊", "己"]).model_dump()
    rescue_site = "wayback_dmm"
    new_five = ["甲", "乙", "丙", "丁", "戊"]

    class _Rescue:
        calls = 0

        def __init__(self, found: MediaMetadata | None) -> None:
            self.found = found

        async def fetch(self, query: Any, options: Any = None) -> MediaMetadata | None:
            _Rescue.calls += 1
            return self.found

    async def run(found: MediaMetadata | None):
        _Rescue.calls = 0
        with fresh_sites((SITE,)):
            return await aggregate(
                SearchQuery("X"),
                {SITE: _Crawler(error=True), rescue_site: _Rescue(found)},
                defaultdict(lambda: [SITE, rescue_site]),
                cache={SITE: old},
                rescue_sites=frozenset({rescue_site}),
            )

    got = await run(_Same.film(new_five))
    assert SITE in got.stale_fallback_sites and _Rescue.calls == 1
    assert [a.name for a in got.metadata.actors] == new_five
    assert got.field_sources["actors"] == rescue_site
    # 兜底也没取到: 继续用旧快照的名单
    kept = await run(None)
    assert [a.name for a in kept.metadata.actors] == ["甲", "乙", "丙", "丁", "戊", "己"]
    assert kept.field_sources["actors"] == SITE


@pytest.mark.asyncio
async def test_a_good_cache_reuse_never_triggers_the_extra_rescue_for_actors() -> None:
    """正常的缓存复用 (没点名重刷) 不受影响: 名单来自缓存命中, 不是退回的旧快照, 不多请求兜底站."""
    old = _Same.film(
        ["甲", "乙"],
        plot="p",
        poster_urls=["http://x/p.jpg"],
        thumb_urls=["http://x/t.jpg"],
        extrafanart=["http://x/e.jpg"],
    ).model_dump()
    asked: list[str] = []

    class _Rescue:
        async def fetch(self, query: Any, options: Any = None) -> MediaMetadata | None:
            asked.append("r")
            return None

    result = await aggregate(
        SearchQuery("X"),
        {SITE: _Crawler(), "wayback_dmm": _Rescue()},
        defaultdict(lambda: [SITE, "wayback_dmm"]),
        cache={SITE: old},
        rescue_sites=frozenset({"wayback_dmm"}),
    )
    assert not asked and [a.name for a in result.metadata.actors] == ["甲", "乙"]


def _rescue_run(
    found: MediaMetadata | None, old: dict[str, Any], *, fresh: tuple[str, ...] = (SITE,), error: bool = True
):
    class _Rescue:
        async def fetch(self, query: Any, options: Any = None) -> MediaMetadata | None:
            return found

    async def go():
        with fresh_sites(fresh):
            return await aggregate(
                SearchQuery("X"),
                {SITE: _Crawler(error=error, title="new"), "wayback_dmm": _Rescue()},
                defaultdict(lambda: [SITE, "wayback_dmm"]),
                cache={SITE: old},
                rescue_sites=frozenset({"wayback_dmm"}),
            )

    return go()


@pytest.mark.asyncio
async def test_replacing_the_stale_actor_list_updates_all_actor_state_and_notes_the_dropped_names() -> None:
    """兜底 5 人换掉退回的旧 6 人名单: 逐项来源 / 合并补入 / 主选名单一起换新, 旧名单里被丢掉的名字写进 rescue_note."""
    old = _Same.film(["甲", "乙", "丙", "丁", "戊", "己"]).model_dump()
    got = await _rescue_run(_Same.film(["甲", "乙", "丙", "丁", "戊"]), old)
    assert [a.name for a in got.metadata.actors] == ["甲", "乙", "丙", "丁", "戊"]
    assert not set(got.metadata.item_sources.get("actors", {})) & {"己"}  # 旧名单的逐项来源已清, 没有残留「己」
    assert "己" not in got.actor_sources and "己" not in got.primary_actors
    notes = [n for n in got.rescue_notes if n["kind"] == "actors_replaced"]
    assert notes and notes[0]["values"] == {SITE: ["己"]}


@pytest.mark.asyncio
async def test_no_rescue_adoption_restores_the_whole_stale_actor_state() -> None:
    """兜底一个人都没采用: 名单、逐项来源、主选名单原样恢复, 也没有 actors_replaced 提示."""
    old = _Same.film(["甲", "乙", "丙", "丁", "戊", "己"]).model_dump()
    kept = await _rescue_run(None, old)
    assert [a.name for a in kept.metadata.actors] == ["甲", "乙", "丙", "丁", "戊", "己"]
    assert set(kept.metadata.item_sources["actors"]) == {"甲", "乙", "丙", "丁", "戊", "己"}
    assert kept.primary_actors == ["甲", "乙", "丙", "丁", "戊", "己"]
    assert not [n for n in kept.rescue_notes if n["kind"] == "actors_replaced"]


@pytest.mark.asyncio
async def test_stale_actors_of_a_site_that_was_not_asked_to_refresh_do_not_trigger_the_rescue() -> None:
    """不是点名重刷的站 (冷却期过后再请求失败退回旧快照): 演员不触发兜底."""
    old = _Same.film(
        ["甲", "乙"],
        plot="p",
        poster_urls=["http://x/p.jpg"],
        thumb_urls=["http://x/t.jpg"],
        extrafanart=["http://x/e.jpg"],
    ).model_dump()
    old["_stale"] = {
        "reason": "timeout",
        "tried_at": "2026-01-01T00:00:00+00:00",
    }  # 冷却已过: 先重新请求, 失败退回旧快照
    got = await _rescue_run(_Same.film(["子", "丑"]), old, fresh=())
    assert SITE in got.stale_fallback_sites
    assert [a.name for a in got.metadata.actors] == ["甲", "乙"]
