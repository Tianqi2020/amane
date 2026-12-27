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
from amane.handlers.rule_targets import movie_targets
from amane.lineage import runtime as lineage_runtime
from amane.lineage.first_layer import FirstLayer, match_snapshots
from amane.lineage.rows import value_row
from amane.lineage.store import VALUES, VERDICTS, LineageStore
from amane.lineage.trace import selfcheck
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


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        pytest.param({"field": "title", "value": '"原题"', "source_key": "dmm"}, "new", id="当前快照里有"),
        pytest.param({"field": "title", "value": '"旧题"', "source_key": "dmm"}, "old", id="只在旧快照里有"),
        pytest.param({"field": "title", "value": '"没见过"', "source_key": "dmm"}, None, id="哪份都没有"),
        pytest.param(
            {"field": "extrafanart_urls", "value": '"http://d/e.jpg"', "item_group": "dmm"}, "new", id="剧照按组认站"
        ),
        pytest.param(
            {
                "field": "poster_urls",
                "value": '"/api/resources/1"',
                "resource_url": "http://d/p.jpg",
                "source_key": "dmm",
            },
            "new",
            id="本地裁切图按原网址",
        ),
        pytest.param(
            {
                "field": "poster_urls",
                "value": '"/api/resources/2"',
                "resource_url": "http://d/cover.jpg",
                "source_key": "dmm",
            },
            "new",
            id="海报从大封面裁",
        ),
        pytest.param(
            {"field": "thumb_urls", "value": '"http://d/p.jpg"', "source_key": "dmm"}, None, id="封面不认海报网址"
        ),
        pytest.param({"field": "scores", "value": "8.0", "item_group": "dmm"}, "new", id="评分换成十分制"),
        pytest.param({"field": "source_urls", "value": '"http://d/x"', "item_group": "dmm"}, "new", id="来源网址"),
        pytest.param({"field": "title", "value": '"原题"', "source_key": "javdb"}, None, id="别的站的快照不算"),
    ],
)
def test_unknown_hash_is_replaced_by_the_snapshot_that_holds_the_value(
    row: dict[str, Any], expected: str | None
) -> None:
    old = _version(1, {**BASE, "title": "旧题"}, current=False)
    new = _version(
        2,
        {
            **BASE,
            "extrafanart": ["http://d/e.jpg"],
            "poster_urls": ["http://d/p.jpg"],
            "thumb_urls": ["http://d/cover.jpg"],
            "score": 4.0,
            "score_max": 5.0,
        },
    )
    found = match_snapshots({}, [old, new])
    want = {"new": new.payload_sha256, "old": old.payload_sha256, None: None}[expected]
    assert found.replacement({**row, "payload_sha256": "0" * 64}) == want
    assert found.replacement({**row, "payload_sha256": old.payload_sha256}) is None  # 第一层认得的不换


@pytest.mark.asyncio
async def test_inherited_image_rows_move_off_a_hash_the_first_layer_never_had(
    repo: Repository, resource_store: ResourceStore, stores: tuple[LineageStore, SourcesStore]
) -> None:
    """重新解析换了 ``raw`` 之后, 沿用下来的图片行记着旧的现算哈希: 重算要报差异, 采用后改记新快照并收敛."""
    lineage, sources = stores
    data = with_extras(yonaka(), "dmm").model_copy(update={"score": None, "score_max": None})
    handler = ScrapeHandler(
        repo=repo, factory=Factory({"dmm": data}), resource_store=resource_store, pipeline_config=hot(["dmm"])
    )
    cached = ScrapePayload(
        number=NUMBER, content_type=ContentType.CENSORED, no_organize=True, use_cache={CacheKind.metadata}
    )
    old = {key: value for key, value in data.model_dump().items() if value not in (None, "", [], {})}
    meta = await repo.upsert_metadata(number=NUMBER, raw={"dmm": old})

    async def observe(payload: dict[str, Any]) -> None:
        observation = SiteObservation(
            key="dmm", payload=payload, detail_url=data.source_url, fetched_at=datetime.now(UTC), pages=[]
        )
        await sources.record_observations(
            subject_kind="movie", subject_key=NUMBER, observations=[observation], attempts=[], metadata_id=meta.id
        )

    await observe(old)
    original = handler._first_layer

    async def no_alias(meta: object) -> FirstLayer:
        return FirstLayer()

    handler._first_layer = no_alias  # type: ignore[method-assign]
    assert (await handler.handle(cached)).success
    handler._first_layer = original  # type: ignore[method-assign]
    before = await repo.get_metadata_by_number(NUMBER, "")
    assert before is not None and before.id is not None
    stale = payload_sha256(before.raw["dmm"])

    reparsed = {**before.raw["dmm"], "runtime": 148}
    await observe(reparsed)
    await repo.upsert_metadata(number=NUMBER, raw={"dmm": reparsed})
    after = await repo.get_metadata_by_number(NUMBER, "")
    assert after is not None
    assert stale in await _stale_hashes(repo, after, sources)

    known = {v.payload_sha256 for v in await sources.movie_snapshot_versions(meta.id, NUMBER)}
    current = [{**after.model_dump(), "variant": ""}]
    issues = await selfcheck(lineage, current, snapshot_hashes=known)
    assert "missing_snapshot" in {issue.kind for issue in issues}

    recompute = RecomputeHandler(repo, handler, lambda: HotSettings().rating)
    payload = RecomputePayload(scope="metadata_ids", metadata_ids=[before.id], adopt_differs=True, max_per_second=200)
    outcome = await recompute.handle(payload)
    assert outcome.success and outcome.followups
    for followup in outcome.followups:  # 采用是排出来的离线刮削
        assert (await handler.handle(ScrapePayload.model_validate(followup.payload))).success
    rows = await lineage.rows(VALUES, {"number": NUMBER})
    assert {r["payload_sha256"] for r in rows if r["payload_sha256"]} <= known
    done = await repo.get_metadata_by_number(NUMBER, "")
    assert done is not None
    assert await _stale_hashes(repo, done, sources) == []
    second = await recompute.handle(
        RecomputePayload(scope="metadata_ids", metadata_ids=[before.id], max_per_second=200)
    )
    assert second.result is not None and (second.result.same, second.result.differs) == (1, 0)
    assert "missing_snapshot" not in {i.kind for i in await selfcheck(lineage, current, snapshot_hashes=known)}


@pytest.mark.asyncio
async def test_an_unsourced_borrowed_poster_is_reported_until_adopted(
    repo: Repository, resource_store: ResourceStore, stores: tuple[LineageStore, SourcesStore]
) -> None:
    lineage, sources = stores
    still = "http://dmm/e1.jpg"
    data = with_extras(yonaka(), "dmm").model_copy(update={"poster_urls": []})
    handler = ScrapeHandler(
        repo=repo, factory=Factory({"dmm": data}), resource_store=resource_store, pipeline_config=hot(["dmm"])
    )
    cached = ScrapePayload(
        number=NUMBER, content_type=ContentType.CENSORED, no_organize=True, use_cache={CacheKind.metadata}
    )
    assert (await handler.handle(cached)).success
    meta = await repo.upsert_metadata(number=NUMBER, poster_urls=[still])
    row = value_row("poster_urls", 0, None, still, origin="unsourced", resource_url=still)
    judgment = {"metadata_id": meta.id, "number": NUMBER, "variant": "", "settled": 1}
    await lineage.record_judgment(judgment, [], [row], source="scrape")
    assert await _stale_hashes(repo, meta, sources) == ["poster:unsourced"]


@pytest.mark.asyncio
async def test_a_link_from_a_site_only_in_the_first_layer_is_attributed(
    repo: Repository, resource_store: ResourceStore, stores: tuple[LineageStore, SourcesStore]
) -> None:
    """来源库有快照而 ``raw`` 里没有的站 (重新解析后才读得出的存档页): 离线刮削照记它的链接, 来源也要认到那份快照上;
    以前记成「来源不明」的, 重算报差异, 采用后改记."""
    lineage, sources = stores
    data = with_extras(yonaka(), "dmm")
    handler = ScrapeHandler(
        repo=repo, factory=Factory({"dmm": data}), resource_store=resource_store, pipeline_config=hot(["dmm"])
    )
    meta = await repo.upsert_metadata(number=NUMBER, raw={"dmm": data.model_dump()})
    url = "https://web.archive.org/web/2020/https://maker.test/works/x1"
    archived = {**data.model_dump(), "source_url": url, "external_id": None}
    for key, payload in (("dmm", data.model_dump()), ("wayback_official", archived)):
        observation = SiteObservation(
            key=key, payload=payload, detail_url=payload["source_url"], fetched_at=datetime.now(UTC), pages=[]
        )
        await sources.record_observations(
            subject_kind="movie", subject_key=NUMBER, observations=[observation], attempts=[], metadata_id=meta.id
        )
    offline = ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, no_organize=True, offline=True)

    async def link_row() -> dict[str, Any]:
        rows = await lineage.rows(VALUES, {"number": NUMBER, "field": "source_urls"})
        [row] = [r for r in rows if r["item_group"] == "wayback_official"]
        return row

    original = handler._first_layer

    async def blind(meta: object) -> FirstLayer:
        return FirstLayer()

    handler._first_layer = blind  # type: ignore[method-assign]
    assert (await handler.handle(offline)).success
    handler._first_layer = original  # type: ignore[method-assign]
    assert (await link_row())["origin"] == "unsourced"

    stored = await repo.get_metadata_by_number(NUMBER, "")
    assert stored is not None and stored.id is not None and "wayback_official" not in stored.raw
    assert await _stale_hashes(repo, stored, sources) == ["link:unsourced"]

    recompute = RecomputeHandler(repo, handler, lambda: HotSettings().rating)
    payload = RecomputePayload(scope="metadata_ids", metadata_ids=[stored.id], adopt_differs=True, max_per_second=200)
    outcome = await recompute.handle(payload)
    assert outcome.success and outcome.followups
    for followup in outcome.followups:
        assert (await handler.handle(ScrapePayload.model_validate(followup.payload))).success
    row = await link_row()
    versions = await sources.movie_snapshot_versions(stored.id, NUMBER)
    [archive] = [v for v in versions if v.site_key == "wayback_official"]
    assert (row["origin"], row["source_key"], row["payload_sha256"]) == (
        "site",
        "wayback_official",
        archive.payload_sha256,
    )
    done = await repo.get_metadata_by_number(NUMBER, "")
    assert done is not None and done.source_urls == stored.source_urls
    assert await _stale_hashes(repo, done, sources) == []


@pytest.mark.asyncio
async def test_a_partial_scrape_keeps_links_of_sites_it_does_not_read(
    repo: Repository, resource_store: ResourceStore, stores: tuple[LineageStore, SourcesStore]
) -> None:
    """联网的部分刮削读不到只在来源库有快照的站: 它给过的链接照旧保留; 以前删掉的, 挑得出来, 离线重算补回."""
    lineage, sources = stores
    data = with_extras(yonaka(), "dmm")
    handler = ScrapeHandler(
        repo=repo, factory=Factory({"dmm": data}), resource_store=resource_store, pipeline_config=hot(["dmm"])
    )
    meta = await repo.upsert_metadata(number=NUMBER, raw={"dmm": data.model_dump()})
    url = "https://web.archive.org/web/2020/https://maker.test/works/x1"
    archived = {**data.model_dump(), "source_url": url, "external_id": None}
    for key, payload in (("dmm", data.model_dump()), ("wayback_official", archived)):
        observation = SiteObservation(
            key=key, payload=payload, detail_url=payload["source_url"], fetched_at=datetime.now(UTC), pages=[]
        )
        await sources.record_observations(
            subject_kind="movie", subject_key=NUMBER, observations=[observation], attempts=[], metadata_id=meta.id
        )
    offline = ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, no_organize=True, offline=True)
    partial = ScrapePayload(
        number=NUMBER,
        content_type=ContentType.CENSORED,
        no_organize=True,
        use_cache={CacheKind.metadata},
        only_sites=["dmm"],
    )

    async def links() -> dict[str, str]:
        stored = await repo.get_metadata_by_number(NUMBER, "")
        assert stored is not None
        return stored.source_urls

    assert (await handler.handle(offline)).success
    assert (await links())["wayback_official"] == url
    assert (await handler.handle(partial)).success
    assert (await links())["wayback_official"] == url
    assert await movie_targets(["links-restore"], repo, lineage, sources) == set()

    original = handler._keep_unread_links

    async def drop(*args: object) -> None:
        return None

    handler._keep_unread_links = drop  # type: ignore[method-assign]  # 旧行为: 链接被删掉
    assert (await handler.handle(partial)).success
    handler._keep_unread_links = original  # type: ignore[method-assign]
    assert "wayback_official" not in await links()
    assert await movie_targets(["links-restore"], repo, lineage, sources) == {meta.id}

    recompute = RecomputeHandler(repo, handler, lambda: HotSettings().rating)
    payload = RecomputePayload(
        scope="metadata_ids", metadata_ids=[meta.id or 0], adopt_differs=True, max_per_second=200
    )
    outcome = await recompute.handle(payload)
    assert outcome.success and outcome.followups
    for followup in outcome.followups:
        assert (await handler.handle(ScrapePayload.model_validate(followup.payload))).success
    assert (await links())["wayback_official"] == url
    assert await movie_targets(["links-restore"], repo, lineage, sources) == set()
