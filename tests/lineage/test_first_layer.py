"""复用的快照: 第二层记第一层原来那份的哈希."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio

from amane.aggregate.models import SiteObservation
from amane.config import HotSettings
from amane.db.raw_archive import comparable_payload, payload_sha256
from amane.handlers import RecomputeHandler, RecomputePayload, ScrapeHandler, ScrapePayload
from amane.handlers.models import CacheKind
from amane.handlers.recompute import _stale_hashes
from amane.lineage import runtime as lineage_runtime
from amane.lineage.first_layer import FirstLayer, match_snapshots
from amane.lineage.store import VALUES, VERDICTS, LineageStore
from amane.observability.recorder import _recorder_ctx
from amane.parsing import ContentType
from amane.sources import runtime as sources_runtime
from amane.sources.store import SnapshotVersion, SourcesStore, encode_payload
from tests.aggregate.moon_data import NUMBER, with_extras, yonaka
from tests.handlers.sandbox_support import Factory, hot

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore


@pytest_asyncio.fixture
async def stores(tmp_path: Path) -> AsyncGenerator[tuple[LineageStore, SourcesStore]]:
    lineage = LineageStore(tmp_path / "lineage.db")
    sources = SourcesStore(tmp_path / "sources.db")
    lineage_runtime.set_store(lineage)
    sources_runtime.set_store(sources)
    token = _recorder_ctx.set(None)
    yield lineage, sources
    _recorder_ctx.reset(token)
    lineage_runtime.set_store(None)
    sources_runtime.set_store(None)
    await lineage.close()
    await sources.close()


def _version(rid: int, payload: dict[str, Any], site: str = "dmm", *, current: bool = True) -> SnapshotVersion:
    sha, blob = encode_payload(payload)
    return SnapshotVersion(rid, site, sha, current, blob)


BASE = {"number": "X-1", "title": "原题", "runtime": 120, "actors": [{"name": "甲"}], "source_url": "http://d/x"}


@pytest.mark.parametrize(
    "raw_extra",
    [
        pytest.param({"maker_id": None, "ajax_id": None, "genre_codes": []}, id="多了后来加的空字段"),
        pytest.param({"same_number_check": {"file_minutes": 120.0}}, id="只差核对记号"),
        pytest.param({"title": "改写过的题", "actors": []}, id="聚合改写了标题与占位演员"),
    ],
)
def test_reused_snapshot_maps_to_the_first_layer_hash(raw_extra: dict[str, Any]) -> None:
    version = _version(1, BASE)
    snapshot = {**BASE, **raw_extra}
    found = match_snapshots({"dmm": snapshot}, [version])
    assert found.resolved == {"dmm": version.payload_sha256}
    assert found.aliases == {payload_sha256(snapshot): version.payload_sha256}
    assert not found.unmatched


def test_an_exact_hash_is_never_replaced_and_other_films_do_not_match() -> None:
    old = _version(1, {**BASE, "maker_id": None}, current=False)
    new = _version(2, BASE)
    found = match_snapshots({"dmm": {**BASE, "maker_id": None}}, [old, new])
    assert not found.aliases and found.resolved == {"dmm": old.payload_sha256}
    other = match_snapshots({"dmm": {**BASE, "runtime": 90}}, [new])
    assert not other.aliases and other.unmatched == ["dmm"]
    assert comparable_payload({**BASE, "same_number_check": {"file_minutes": 1.0}}) == comparable_payload(BASE)


@pytest.mark.asyncio
async def test_cached_rescrape_keeps_referencing_the_first_layer_snapshot(
    repo: Repository, resource_store: ResourceStore, stores: tuple[LineageStore, SourcesStore]
) -> None:
    lineage, sources = stores
    handler = ScrapeHandler(
        repo=repo,
        factory=Factory({"dmm": with_extras(yonaka(), "dmm")}),
        resource_store=resource_store,
        pipeline_config=hot(["dmm"]),
    )
    # 旧版本写下的快照: 后来才加的空字段一个都没有
    old = {
        key: value
        for key, value in with_extras(yonaka(), "dmm").model_dump().items()
        if value not in (None, "", [], {})
    }
    meta = await repo.upsert_metadata(number=NUMBER, raw={"dmm": old})
    await sources.record_observations(
        subject_kind="movie",
        subject_key=NUMBER,
        observations=[
            SiteObservation(
                key="dmm", payload=old, detail_url=old["source_url"], fetched_at=datetime.now(UTC), pages=[]
            )
        ],
        attempts=[],
        metadata_id=meta.id,
    )
    first = {v.payload_sha256 for v in await sources.movie_snapshot_versions(meta.id, NUMBER)}
    cached = ScrapePayload(
        number=NUMBER, content_type=ContentType.CENSORED, no_organize=True, use_cache={CacheKind.metadata}
    )
    assert (await handler.handle(cached)).success
    after = await repo.get_metadata_by_number(NUMBER, "")
    assert after is not None and payload_sha256(after.raw["dmm"]) not in first  # raw 按现在的字段重写过
    for table in (VALUES, VERDICTS):
        rows = await lineage.rows(table, {"number": NUMBER})
        shas = {r["payload_sha256"] for r in rows if r["payload_sha256"]}
        assert shas == first


@pytest.mark.asyncio
async def test_stale_hashes_converge_after_adoption(
    repo: Repository, resource_store: ResourceStore, stores: tuple[LineageStore, SourcesStore]
) -> None:
    """现行记录里对不上第一层的哈希要报出来; 采用 (带别名写一次) 之后, 只追加的旧逐站结论不再让它一直「有差异」."""
    lineage, sources = stores
    handler = ScrapeHandler(
        repo=repo,
        factory=Factory({"dmm": yonaka()}),
        resource_store=resource_store,
        pipeline_config=hot(["dmm"]),
    )
    cached = ScrapePayload(
        number=NUMBER, content_type=ContentType.CENSORED, no_organize=True, use_cache={CacheKind.metadata}
    )
    old = {key: value for key, value in yonaka().model_dump().items() if value not in (None, "", [], {})}
    meta = await repo.upsert_metadata(number=NUMBER, raw={"dmm": old})
    await sources.record_observations(
        subject_kind="movie",
        subject_key=NUMBER,
        observations=[
            SiteObservation(
                key="dmm",
                payload=old,
                detail_url=old.get("source_url") or "http://d/x",
                fetched_at=datetime.now(UTC),
                pages=[],
            )
        ],
        attempts=[],
        metadata_id=meta.id,
    )
    original = handler._first_layer

    async def no_alias(meta: object) -> FirstLayer:  # 旧版本的写法: 第二层记按 raw 现算的哈希
        return FirstLayer()

    handler._first_layer = no_alias  # type: ignore[method-assign]
    assert (await handler.handle(cached)).success
    after = await repo.get_metadata_by_number(NUMBER, "")
    assert after is not None
    assert await _stale_hashes(repo, after, sources) == [payload_sha256(after.raw["dmm"])]

    handler._first_layer = original  # type: ignore[method-assign]
    assert (await handler.handle(cached)).success
    after = await repo.get_metadata_by_number(NUMBER, "")
    assert after is not None and after.id is not None
    stale = payload_sha256(after.raw["dmm"])
    assert stale in {r["payload_sha256"] for r in await lineage.rows(VERDICTS, {"number": NUMBER})}
    assert await _stale_hashes(repo, after, sources) == []
    recompute = RecomputeHandler(repo, handler, lambda: HotSettings().rating)
    outcome = await recompute.handle(
        RecomputePayload(scope="metadata_ids", metadata_ids=[after.id], max_per_second=200)
    )
    assert outcome.success and outcome.result is not None
    assert (outcome.result.same, outcome.result.differs) == (1, 0)


@pytest.mark.parametrize(
    ("cleaned", "key"),
    [
        pytest.param({"actors_rewritten": ["甲（乙、丙）→甲（乙＆丙）"]}, None, id="改写记录"),
        pytest.param({"directors": ["003"]}, "directors", id="滤掉占位导演"),
    ],
)
def test_cleaning_record_does_not_hide_the_first_layer_snapshot(cleaned: dict[str, Any], key: str | None) -> None:
    stored = {**BASE, **({key: cleaned[key]} if key else {})}
    version = _version(1, stored)
    found = match_snapshots({"dmm": {**BASE, "placeholder_values": cleaned}}, [version])
    assert found.resolved == {"dmm": version.payload_sha256}
