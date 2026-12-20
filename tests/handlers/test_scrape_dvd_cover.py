"""``ScrapeHandler._add_dvd_cover``: 图床直取封面的接入 (锁定、DMM 被搁置、异常退化、放置与来源标签)."""

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from amane.aggregate import AggregatedMetadata
from amane.handlers import scrape as scrape_module
from amane.handlers.scrape import ScrapeHandler
from amane.media.dmm_dvd_cover import PROBED_SOURCE, Alive, Probe

AWS = "https://awsimgsrc.dmm.co.jp/pics_dig/mono/movie/{cid}/{cid}pl.jpg"
RAW = {"r18dev:jp": {"edition": {"kind": "special", "product_id": "1sdde00733v", "basis": "file_duration"}}}


def _alive(existing: set[str]) -> Alive:
    async def alive(url: str) -> Probe:
        return "alive" if any(url == AWS.format(cid=c) for c in existing) else "gone"

    return alive


async def _add(handler: ScrapeHandler, result: Any, number: str, locked: set[str]) -> None:
    client: Any = object()
    await handler._add_dvd_cover(result, number, client, locked)


def _handler(tmp_path: Path, maker_urls=None) -> ScrapeHandler:
    handler = object.__new__(ScrapeHandler)

    async def list_urls(_letters: str) -> list[str]:
        return list(maker_urls or [])

    handler._repo = SimpleNamespace(list_dmm_cover_urls_by_maker=list_urls)
    handler._resource_store = SimpleNamespace(data_dir=tmp_path)
    return handler


def _result(thumbs=None, **extra):
    metadata = AggregatedMetadata(number="SDDE-733")
    metadata.thumb_urls = list(thumbs or ["https://www.javbus.com/pics/cover/x_b.jpg"])
    metadata.item_sources = {"thumb_urls": dict.fromkeys(metadata.thumb_urls, "javbus")}
    base = {
        "metadata": metadata,
        "raw": RAW,
        "excluded_sources": [],
        "held_sources": [],
        "demoted_sources": [],
        "field_notes": {},
    }
    return SimpleNamespace(**{**base, **extra})


@pytest.fixture
def probe(monkeypatch: pytest.MonkeyPatch):
    state = {"existing": {"1sdde733v"}, "calls": 0}

    def fake_head_alive(_client, _egress=None):
        async def alive(url: str) -> str:
            state["calls"] += 1
            return await _alive(state["existing"])(url)

        return alive

    monkeypatch.setattr(scrape_module, "head_alive", fake_head_alive)
    return state


@pytest.mark.asyncio
async def test_probed_cover_goes_first_with_probed_source_and_trace(tmp_path: Path, probe) -> None:
    result = _result()
    await _add(_handler(tmp_path), result, "SDDE-733", set())
    assert result.metadata.thumb_urls[0] == AWS.format(cid="1sdde733v")
    assert result.metadata.item_sources["thumb_urls"][result.metadata.thumb_urls[0]] == PROBED_SOURCE
    assert result.field_notes["thumb_urls"][0].endswith(":verified")


@pytest.mark.asyncio
async def test_locked_thumb_urls_are_left_alone(tmp_path: Path, probe) -> None:
    result = _result()
    await _add(_handler(tmp_path), result, "SDDE-733", {"thumb_urls"})
    assert result.metadata.thumb_urls == ["https://www.javbus.com/pics/cover/x_b.jpg"]
    assert probe["calls"] == 0


@pytest.mark.asyncio
async def test_held_or_excluded_dmm_means_no_probe(tmp_path: Path, probe) -> None:
    result = _result(held_sources=[{"site": "dmm"}])
    await _add(_handler(tmp_path), result, "SDDE-733", set())
    assert probe["calls"] == 0 and len(result.metadata.thumb_urls) == 1


@pytest.mark.asyncio
async def test_barred_source_is_not_evidence(tmp_path: Path, probe) -> None:
    result = _result(excluded_sources=[{"site": "r18dev:jp"}])
    await _add(_handler(tmp_path), result, "SDDE-733", set())
    assert probe["calls"] == 0 and len(result.metadata.thumb_urls) == 1


@pytest.mark.asyncio
async def test_failures_degrade_to_no_change(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a, **_k):
        raise RuntimeError("probe broke")

    monkeypatch.setattr(scrape_module, "head_alive", boom)
    result = _result()
    await _add(_handler(tmp_path), result, "SDDE-733", set())  # 不抛
    assert result.metadata.thumb_urls == ["https://www.javbus.com/pics/cover/x_b.jpg"]
    assert result.field_notes == {}


@pytest.mark.asyncio
async def test_second_scrape_reuses_the_remembered_result(tmp_path: Path, probe) -> None:
    handler = _handler(tmp_path)
    await _add(handler, _result(), "SDDE-733", set())
    calls = probe["calls"]
    again = _result()
    await _add(handler, again, "SDDE-733", set())
    assert probe["calls"] == calls and again.metadata.thumb_urls[0] == AWS.format(cid="1sdde733v")


def test_offline_scrapes_never_reach_the_probe() -> None:
    """离线采用不联网: 调用点在 ``not payload.offline`` 与 ``web_client is not None`` 的条件里."""
    source = Path(scrape_module.__file__).read_text(encoding="utf-8")
    guard = "if web_client is not None and scope.images and not payload.offline:"
    assert (
        source.index(guard)
        < source.index("await self._add_dvd_cover(")
        < source.index("materialized = await materialize(materialize_thumbs)")
    )
