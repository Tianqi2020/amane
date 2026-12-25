"""复用的快照: 第二层记第一层原来那份的哈希."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio

from amane.aggregate.models import SiteObservation
from amane.db.raw_archive import comparable_payload, payload_sha256
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.handlers.models import CacheKind
from amane.lineage import runtime as lineage_runtime
from amane.lineage.first_layer import match_snapshots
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
