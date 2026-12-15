"""演员刮削 (fork): 声明 ``needs_romaji_name`` 的来源 (javdatabase) 的查找名追加 r18dev 本地库的罗马字读音, 其它来源输入不变.

用假爬虫与假读音来源 (不连库、不发请求); r18dev 的 ``ReadingSource`` 接口形态见 ``crawlers/r18dev/readings.py``.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from amane.config import ActorScrapingConfig, HotSettings
from amane.crawlers.actor import ActorFetcher, ActorMetadata
from amane.db.models import FacetKind
from amane.enums import ActorGender, SiteName
from amane.handlers.actor_scrape import ActorScrapeHandler, _ascii_fold
from amane.handlers.models import ActorScrapePayload
from amane.utils.name_variants import Reading

if TYPE_CHECKING:
    from amane.db.repository import Repository


class _Crawler:
    def __init__(self, *, needs_romaji: bool = False) -> None:
        self.needs_romaji_name = needs_romaji
        self.calls: list[str] = []

    async def fetch(self, name: str) -> ActorMetadata | None:
        self.calls.append(name)
        return None


class _Factory:
    def __init__(self, crawlers: dict[str, ActorFetcher]) -> None:
        self._crawlers = crawlers

    async def get_actor_crawlers(self, names: Iterable[str]) -> dict[str, ActorFetcher]:
        return {n: self._crawlers[n] for n in names if n in self._crawlers}


class _Readings:
    def __init__(self, table: dict[str, list[Reading]], *, fail: bool = False) -> None:
        self._table = table
        self._fail = fail
        self.asked: list[tuple[list[str], str | None]] = []

    async def readings(self, names: Collection[str], *, kind: str | None = None) -> Mapping[str, Sequence[Reading]]:
        self.asked.append((list(names), kind))
        if self._fail:
            raise RuntimeError("db down")
        return {n: self._table[n] for n in names if n in self._table}


@pytest.fixture
def hot() -> HotSettings:
    return HotSettings(
        actor_scraping=ActorScrapingConfig(
            profile_sites=[SiteName.MINNANO, SiteName.JAVDATABASE], image_sites=[], download_images=False
        )
    )


async def _actor_id(repo: Repository, name: str) -> int:
    await repo.upsert_metadata(number=f"RM-{name}", actors=[name])
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    actor = await repo.get_actor(next(a.id for a in actors if a.name == name))
    assert actor is not None
    actor.gender = ActorGender.FEMALE
    await repo.save_actor(actor)
    assert actor.id is not None
    return actor.id


async def _run(
    repo: Repository, hot: HotSettings, readings: _Readings | None, name: str = "三上悠亜"
) -> tuple[_Crawler, _Crawler]:
    actor_id = await _actor_id(repo, name)
    minnano, javdatabase = _Crawler(), _Crawler(needs_romaji=True)
    factory = _Factory({"minnano": minnano, "javdatabase": javdatabase})
    handler = ActorScrapeHandler(repo, factory, AsyncMock(), hot, web_client=None, reading_source=readings)
    await handler.handle(ActorScrapePayload(actor_id=actor_id))
    return minnano, javdatabase


@pytest.mark.asyncio(loop_scope="function")
async def test_romaji_appended_for_declaring_source_only(repo: Repository, hot: HotSettings) -> None:
    readings = _Readings({"三上悠亜": [Reading("三上悠亜", "r18dev", kana="みかみゆあ", romaji="Yua Mikami")]})
    minnano, javdatabase = await _run(repo, hot, readings)
    assert minnano.calls == ["三上悠亜"]  # 其它来源输入不变
    assert javdatabase.calls == ["三上悠亜", "Yua Mikami"]  # 原查找名在前, 罗马字名追加
    assert readings.asked == [(["三上悠亜"], "actor")]  # 只查一次, 按演员类


@pytest.mark.asyncio(loop_scope="function")
async def test_no_romaji_behaves_as_before(repo: Repository, hot: HotSettings) -> None:
    minnano, javdatabase = await _run(repo, hot, _Readings({}))
    assert minnano.calls == javdatabase.calls == ["三上悠亜"]


@pytest.mark.asyncio(loop_scope="function")
async def test_no_reading_source_or_failure_behaves_as_before(repo: Repository, hot: HotSettings) -> None:
    _, none_source = await _run(repo, hot, None)
    assert none_source.calls == ["三上悠亜"]
    _, failing = await _run(repo, hot, _Readings({}, fail=True), name="橋本ありな")
    assert failing.calls == ["橋本ありな"]


@pytest.mark.asyncio(loop_scope="function")
async def test_romaji_not_looked_up_without_declaring_source(repo: Repository) -> None:
    """本轮没有声明需要罗马字的来源时不查读音库."""
    hot = HotSettings(
        actor_scraping=ActorScrapingConfig(profile_sites=[SiteName.MINNANO], image_sites=[], download_images=False)
    )
    readings = _Readings({"三上悠亜": [Reading("三上悠亜", "r18dev", romaji="Yua Mikami")]})
    minnano, _ = await _run(repo, hot, readings)
    assert minnano.calls == ["三上悠亜"]
    assert readings.asked == []


def test_ascii_fold() -> None:
    assert _ascii_fold("Ōtsuki Hibiki") == "Otsuki Hibiki"
    assert _ascii_fold("Yua Mikami") == "Yua Mikami"
    assert _ascii_fold("みかみ") == ""
