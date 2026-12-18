"""日常刮削把库里已核实的 content_id 交给来源 (``SearchQuery.preferred_ids``): 同一条目 (番号 + variant) 的快照, 不串条目."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio
import structlog

from amane.config import HotSettings, ScrapingConfig
from amane.crawlers.models import MediaMetadata, SearchHint, SearchQuery
from amane.db.models import IdentityResolution, IdentityReview, IdentityReviewKind, IdentityReviewStatus
from amane.db.raw_archive import payload_sha256
from amane.enums import SiteName
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.handlers.models import CacheKind
from amane.handlers.preferred_content_id import library_preferred_ids
from amane.lineage import runtime as lineage_runtime
from amane.lineage.store import JUDGMENTS, VALUES, LineageStore
from amane.parsing import ContentType

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.media import ResourceStore

NUMBER = "ABC-123"
DMM_URL = "https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=abc00123/"


class Site:
    name = SiteName.JAVDB

    def __init__(self, year: int = 2015) -> None:
        self.year = year
        self.queries: list[SearchQuery] = []

    async def fetch(self, query: SearchQuery, options: Any = None) -> MediaMetadata | None:
        self.queries.append(query)
        return MediaMetadata.model_validate({"number": NUMBER, "title": "t", "release": f"{self.year}-05-05"})


class Factory:
    def __init__(self, site: Site) -> None:
        self._site = site

    async def get_crawlers(self, names: Any) -> dict[str, Any]:
        return {n: self._site for n in names if n in {"javdb", "r18dev", "dmm"}}


def _raw(cid: str, url: str) -> dict[str, dict[str, Any]]:
    return {
        "r18dev:jp": {"number": NUMBER, "external_id": cid, "release": "2015-05-05"},
        "dmm": {"number": NUMBER, "external_id": url, "release": "2015-05-05"},
    }


@pytest_asyncio.fixture
async def lineage(tmp_path: Path) -> AsyncIterator[LineageStore]:
    store = LineageStore(tmp_path / "lineage.db")
    lineage_runtime.set_store(store)
    yield store
    lineage_runtime.set_store(None)
    await store.close()


async def _judge(
    repo: Repository, store: LineageStore, number: str = NUMBER, variant: str = "", **judgment: Any
) -> int:
    """给条目写一条第二层判定 (``judgment`` 是列值) 并挂到条目上, 返回判定 id."""
    meta = await repo.get_metadata_by_number(number, variant)
    assert meta is not None
    verdicts = judgment.pop("verdicts", [])
    judgment_id = await store.record_judgment(
        {"metadata_id": meta.id, "number": number, "variant": variant, **judgment},
        [{"number": number, "variant": variant, **v} for v in verdicts],
        [],
        source="test",
    )
    assert meta.id is not None
    await repo.set_lineage_judgment(meta.id, judgment_id)
    return judgment_id


async def _scrape(repo: Repository, store: ResourceStore, year: int = 2015, **kwargs: Any) -> Site:
    site = Site(year)
    config = HotSettings(
        scraping=ScrapingConfig(content_routes={ContentType.CENSORED: [SiteName.JAVDB, SiteName.R18DEV, SiteName.DMM]})
    )
    handler = ScrapeHandler(repo=repo, factory=Factory(site), resource_store=store, pipeline_config=config)
    result = await handler.handle(ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, **kwargs))
    assert result.success, result.error
    return site


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("fresh_sites", "expected"),
    [
        ([], {"dmm": DMM_URL, "r18dev": "abc00123"}),
        # 点名强制重刮的站不用它的编号 (javdb 同时点名, 好让这次真的请求它); 它也不再给另一个站作证
        (["javdb", "dmm"], None),
    ],
)
async def test_verified_ids_of_the_entry_reach_the_query(
    repo: Repository,
    resource_store: ResourceStore,
    lineage: LineageStore,
    fresh_sites: list[str],
    expected: dict[str, str] | None,
) -> None:
    await repo.upsert_metadata(NUMBER, title="库里", raw=_raw("abc00123", DMM_URL))
    site = await _scrape(repo, resource_store, fresh_sites=fresh_sites)
    assert site.queries[0].preferred_ids == expected


@pytest.mark.asyncio(loop_scope="function")
async def test_unverified_or_unknown_entries_get_no_preference(
    repo: Repository, resource_store: ResourceStore, lineage: LineageStore
) -> None:
    # 没有这部片: 没有偏好
    assert (await _scrape(repo, resource_store)).queries[0].preferred_ids is None
    # 两个来源指向不同商品: 没有多源一致, 也没有身份核对记录
    await repo.upsert_metadata(NUMBER, title="库里", raw=_raw("abc00123", DMM_URL.replace("abc00123", "h_918abc123")))
    assert (await _scrape(repo, resource_store)).queries[0].preferred_ids is None


@pytest.mark.asyncio(loop_scope="function")
async def test_sibling_entries_do_not_share_ids(
    repo: Repository, resource_store: ResourceStore, lineage: LineageStore
) -> None:
    """主条目有已核实的编号; 刮的是 2009 年那个兄弟条目 (没有自己的快照): 不借用主条目的编号."""
    await repo.upsert_metadata(NUMBER, title="主条目", raw=_raw("abc00123", DMM_URL))
    await repo.upsert_metadata(NUMBER, variant="2009", title="拆出的条目")
    site = await _scrape(repo, resource_store, variant="2009", year=2009)
    assert site.queries[0].preferred_ids is None


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("use_cache", [{CacheKind.trans}, set()])
async def test_forced_rescrape_and_split_rescrape_carry_no_preference(
    repo: Repository, resource_store: ResourceStore, lineage: LineageStore, use_cache: set[CacheKind]
) -> None:
    """不读库里元数据缓存 (强制重刮; 拆分后主条目重刮也是 ``use_cache = {trans}``): 是要重新挑, 不带偏好."""
    await repo.upsert_metadata(NUMBER, title="库里", raw=_raw("abc00123", DMM_URL))
    site = await _scrape(repo, resource_store, use_cache=use_cache)
    assert site.queries[0].preferred_ids is None


async def _prefer(repo: Repository, **kw: Any) -> dict[str, str]:
    meta = await repo.get_metadata_by_number(NUMBER, "")
    return await library_preferred_ids(repo, meta, sites=["r18dev", "dmm", "javdb"], **kw)


@pytest.mark.asyncio(loop_scope="function")
async def test_no_lineage_store_or_unreadable_lineage_gives_nothing(
    repo: Repository, lineage: LineageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    await repo.upsert_metadata(NUMBER, title="库里", raw=_raw("abc00123", DMM_URL))
    meta = await repo.get_metadata_by_number(NUMBER, "")
    assert await _prefer(repo)
    lineage_runtime.set_store(None)  # 没有第二层: 人工写入与身份核对都无从核对
    assert await _prefer(repo) == {}
    lineage_runtime.set_store(lineage)

    async def broken(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        raise OSError("disk I/O error")

    monkeypatch.setattr(lineage, "rows", broken)  # 读出错
    with structlog.testing.capture_logs() as logs:
        assert await library_preferred_ids(repo, meta, sites=["dmm"]) == {}
    assert any("lineage unreadable" in str(entry["event"]) for entry in logs)


@pytest.mark.asyncio(loop_scope="function")
async def test_routes_without_r18dev_or_dmm_skip_the_lineage_read(
    repo: Repository, lineage: LineageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    await repo.upsert_metadata(NUMBER, title="库里", raw=_raw("abc00123", DMM_URL))
    meta = await repo.get_metadata_by_number(NUMBER, "")
    reads: list[str] = []

    async def spy(table: str, *_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        reads.append(table)
        return []

    monkeypatch.setattr(lineage, "rows", spy)
    assert await library_preferred_ids(repo, meta, sites=["javdb", "javlibrary"]) == {}
    assert not reads  # 整段跳过, 一张表也没读
    assert await library_preferred_ids(repo, meta, sites=["r18dev:jp"])
    assert reads


@pytest.mark.asyncio(loop_scope="function")
async def test_the_manual_external_ids_record_blocks_the_preference(repo: Repository, lineage: LineageStore) -> None:
    await repo.upsert_metadata(NUMBER, title="库里", raw=_raw("abc00123", DMM_URL))
    assert await _prefer(repo)
    await lineage.record_changes(
        NUMBER,
        "",
        [{"field": "external_ids", "item_index": 0, "value": "{}", "value_hash": "x", "origin": "manual"}],
        fields=["external_ids"],
        source="manual",
    )
    assert await _prefer(repo) == {}


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("decision", ["held", "discredited", "vote"])
async def test_a_doubted_file_witness_blocks_the_preference(
    repo: Repository, lineage: LineageStore, decision: str
) -> None:
    await repo.upsert_metadata(NUMBER, title="库里", raw=_raw("abc00123", DMM_URL))
    await _judge(repo, lineage, witness_decision=decision)
    assert await _prefer(repo) == {}


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("verdict", "relation", "kept"),
    [
        ("accepted", "match", True),
        ("accepted", "near", False),
        ("excluded", "match", False),
        ("demoted", "match", False),
    ],
)
async def test_the_per_site_verdicts_of_the_current_judgment_decide(
    repo: Repository, lineage: LineageStore, verdict: str, relation: str, kept: bool
) -> None:
    """逐站结论 (SKSK-001 / SKSK-003 一类): 被质疑的站不给偏好, 也不给另一个站作证."""
    await repo.upsert_metadata(NUMBER, title="库里", raw=_raw("abc00123", DMM_URL))
    await _judge(
        repo,
        lineage,
        witness_decision="file",
        verdicts=[{"site_key": "r18dev:jp", "verdict": verdict, "duration_relation": relation}],
    )
    assert bool(await _prefer(repo)) is kept


@pytest.mark.asyncio(loop_scope="function")
async def test_identity_match_needs_the_tight_window(repo: Repository, lineage: LineageStore) -> None:
    """BUG-004: 选中的是 120 分钟那部, 文件 130 分钟 (在用户 10% 容差内, 不在 3 分钟 / 3% 紧窗口里); 单一来源 + 宽容差的 match 不算核对."""
    raw: dict[str, dict[str, Any]] = {
        "r18dev:jp": {"number": NUMBER, "external_id": "abc00123", "release": "2015-05-05"}
    }
    await repo.upsert_metadata(NUMBER, title="库里", raw=raw)

    def verdicts(runtime: int) -> list[dict[str, Any]]:
        return [
            {
                "site_key": "r18dev:jp",
                "verdict": "accepted",
                "duration_relation": "match",
                "site_runtime": runtime,
                "payload_sha256": payload_sha256(raw["r18dev:jp"]),
            }
        ]

    base = {"witness_decision": "file", "tol_percent": 10.0, "tol_minutes": 5.0}
    await _judge(repo, lineage, file_duration_s=130 * 60, verdicts=verdicts(120), **base)
    assert await _prefer(repo) == {}
    await _judge(repo, lineage, file_duration_s=121 * 60, verdicts=verdicts(120), **base)
    assert await _prefer(repo) == {"r18dev": "abc00123"}


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("resolution", "kept"),
    [
        (IdentityResolution.CONFIRMED, False),  # 只放行整理, 不是判定: 即使结案了也不能拿到偏好
        (IdentityResolution.NFO, False),
        (IdentityResolution.ONLINE, True),
        (IdentityResolution.RECHECKED, True),
        (None, False),
    ],
)
async def test_only_online_or_rechecked_reviews_clear_the_doubt(
    repo: Repository,
    lineage: LineageStore,
    monkeypatch: pytest.MonkeyPatch,
    resolution: IdentityResolution | None,
    kept: bool,
) -> None:
    await repo.upsert_metadata(NUMBER, title="库里", raw=_raw("abc00123", DMM_URL))
    review = IdentityReview(
        media_file_id=1,
        kind=IdentityReviewKind.NFO,
        metadata_id=1,
        status=IdentityReviewStatus.RESOLVED if resolution is not None else IdentityReviewStatus.PENDING,
        resolution=resolution,
    )

    async def reviews(_metadata_id: int) -> list[IdentityReview]:
        return [review]

    monkeypatch.setattr(repo, "list_identity_reviews_of_metadata", reviews)
    assert bool(await _prefer(repo)) is kept


@pytest.mark.asyncio(loop_scope="function")
async def test_a_clashing_strong_hint_blocks_the_preference(repo: Repository, lineage: LineageStore) -> None:
    await repo.upsert_metadata(NUMBER, title="库里", raw=_raw("abc00123", DMM_URL))
    assert await _prefer(repo, hint=SearchHint(year=2015))
    assert await _prefer(repo, hint=SearchHint(year=2008)) == {}


@pytest.mark.asyncio(loop_scope="function")
async def test_judgment_lookup_uses_the_indexed_columns(repo: Repository, lineage: LineageStore) -> None:
    """判定与取值都按 ``(番号, variant, field)`` 取 (走现有索引), 不扫整张表."""
    assert JUDGMENTS and VALUES
    conn = await lineage.connection()
    async with conn.execute(
        f"EXPLAIN QUERY PLAN SELECT * FROM {VALUES} WHERE number = ? AND variant = ? AND field = ? AND superseded_at IS NULL",
        [NUMBER, "", "external_ids"],
    ) as cur:
        plan = " ".join(str(tuple(row)) for row in await cur.fetchall())
    assert "ix_field_values_number" in plan
