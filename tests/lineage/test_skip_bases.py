"""没发请求的几种原因进第二层逐站结论 (``skipped`` + basis): 登录熔断 / 账号停用 / 请求预算 / 按需站没触发;
补抓清单把前三种列为 ``circuit_skipped``, 按需站没触发不列; 按需站的评分照常并入."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio

from amane.aggregate.stale import IDENTITY_MARK
from amane.config import HotSettings
from amane.crawlers.models import MediaMetadata
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.lineage import runtime
from amane.lineage.recorder import build_verdicts
from amane.lineage.site_gaps import DEFAULT_RESCRAPE_STATES, GAP_STATES, list_site_gaps
from amane.lineage.store import LineageStore
from amane.net.errors import FailureReason, SourceError
from amane.net.site_session import ACCOUNT_SUSPENDED_DETAIL, BUDGET_EXHAUSTED_DETAIL
from amane.parsing import ContentType

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore

NUMBER = "MIDV-123"
ROUTES = {"censored": ["dmm", "javdb"]}
FULL = {
    "number": NUMBER,
    "title": "T",
    "actors": ["Actor A"],
    "studio": "S",
    "plot": "あらすじ",  # 日文: 简介目标语言下纯拉丁字母不算有值
    "release": "2018-08-19",
    "runtime": 120,
    "poster_urls": ["http://x/p.jpg"],
    "thumb_urls": ["http://x/t.jpg"],
    "extrafanart": ["http://x/e.jpg"],
    "tags": ["tag"],
    "score": 8.0,
}


class _Site:
    def __init__(self, **extra: Any) -> None:
        self.extra = extra
        self.error: SourceError | None = None
        self.calls = 0

    async def fetch(self, query: Any, options: Any = None) -> MediaMetadata | None:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return MediaMetadata.model_validate({**FULL, **self.extra})


class _Factory:
    def __init__(self, sites: dict[str, _Site]) -> None:
        self._sites = sites

    async def get_crawlers(self, names: Iterable[str]) -> dict[str, Any]:
        return {name: self._sites[name] for name in names if name in self._sites}


@pytest_asyncio.fixture
async def store(tmp_path: Path) -> AsyncGenerator[LineageStore]:
    s = LineageStore(tmp_path / "lineage.db")
    runtime.set_store(s)
    yield s
    runtime.set_store(None)
    await s.close()


def _handler(repo: Repository, resource_store: ResourceStore, *, on_demand: bool, **sites: _Site) -> ScrapeHandler:
    cfg = HotSettings()
    cfg.scraping.content_routes = {ContentType.CENSORED: ["dmm", "javdb"]}
    cfg.scraping.site_config["javdb"].on_demand = on_demand
    return ScrapeHandler(repo=repo, factory=_Factory(sites), resource_store=resource_store, pipeline_config=cfg)


async def _run(handler: ScrapeHandler, **payload: Any) -> Any:
    result = await handler.handle(ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, **payload))
    assert result.success is True, result.error
    return result.result


def test_build_verdicts_records_each_basis_and_keeps_identity_conclusions() -> None:
    snaps = {
        "a": {"title": "a"},
        "b": {"title": "b"},
        "c": {"title": "c"},
        "d": {"title": "d", IDENTITY_MARK: {"state": "excluded"}},
    }
    rows = build_verdicts(
        snaps,
        excluded=[{"site": "d", "basis": "duration"}],
        held=[],
        disputes=[],
        demoted=[],
        durations={},
        failed_sites=[],
        task_id=1,
        circuit_skipped={"a": "account_suspended", "b": "budget_exhausted", "c": "on_demand_not_triggered", "d": "x"},
    )
    by = {r["site_key"]: r for r in rows}
    assert [(by[k]["verdict"], by[k]["basis"]) for k in "abc"] == [
        ("skipped", "account_suspended"),
        ("skipped", "budget_exhausted"),
        ("skipped", "on_demand_not_triggered"),
    ]
    assert by["d"]["verdict"] == "excluded" and by["d"]["basis"] == "duration|x"


@pytest.mark.parametrize(
    ("reason", "detail"),
    [
        (FailureReason.ACCOUNT_SUSPENDED, ACCOUNT_SUSPENDED_DETAIL),
        (FailureReason.RATE_LIMITED, BUDGET_EXHAUSTED_DETAIL),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_access_skip_is_a_site_gap_and_not_a_failure(
    repo: Repository, resource_store: ResourceStore, store: LineageStore, reason: FailureReason, detail: str
) -> None:
    javdb, dmm = _Site(), _Site()
    javdb.error = SourceError(reason, detail=detail)
    result = await _run(_handler(repo, resource_store, on_demand=False, javdb=javdb, dmm=dmm))
    assert "javdb" not in result.failed_sites
    verdicts = [v for v in await store.rows("identity_site_verdicts", {"number": NUMBER}) if v["site_key"] == "javdb"]
    assert [(v["verdict"], v["basis"]) for v in verdicts] == [("skipped", detail)]
    gaps = await list_site_gaps(repo, store, "javdb", routes=ROUTES, states=DEFAULT_RESCRAPE_STATES)
    assert [(g.number, g.state, g.reason) for g in gaps] == [(NUMBER, "circuit_skipped", detail)]  # 原因按实际依据列


@pytest.mark.asyncio(loop_scope="function")
async def test_on_demand_site_not_triggered_is_skipped_but_not_a_gap(
    repo: Repository, resource_store: ResourceStore, store: LineageStore
) -> None:
    """dmm 给齐了关键字段: 按需的 javdb 不请求, 逐站结论 skipped / on_demand_not_triggered, 补抓清单不把它当缺口 (默认状态下为空)."""
    javdb, dmm = _Site(title="javdb title"), _Site()
    result = await _run(_handler(repo, resource_store, on_demand=True, javdb=javdb, dmm=dmm))
    assert javdb.calls == 0 and "javdb" not in result.failed_sites
    verdicts = [v for v in await store.rows("identity_site_verdicts", {"number": NUMBER}) if v["site_key"] == "javdb"]
    assert [(v["verdict"], v["basis"]) for v in verdicts] == [("skipped", "on_demand_not_triggered")]
    assert await list_site_gaps(repo, store, "javdb", routes=ROUTES, states=DEFAULT_RESCRAPE_STATES) == []
    assert [g.state for g in await list_site_gaps(repo, store, "javdb", routes=ROUTES, states=GAP_STATES)] == [
        "missing"
    ]
    entry = next(item for item in result.rescue_report if item.site == "javdb")
    assert entry.status == "skipped" and entry.reason == "on_demand_not_triggered"


@pytest.mark.asyncio(loop_scope="function")
async def test_on_demand_site_is_requested_when_a_key_field_is_empty_and_report_says_why(
    repo: Repository, resource_store: ResourceStore, store: LineageStore
) -> None:
    javdb = _Site(title="javdb title", thumb_urls=["http://db/t.jpg"], score=9.0)
    dmm = _Site(thumb_urls=[])
    result = await _run(_handler(repo, resource_store, on_demand=True, javdb=javdb, dmm=dmm))
    assert javdb.calls == 1
    entry = next(item for item in result.rescue_report if item.site == "javdb")
    assert "no_thumb" in entry.triggers
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and meta.thumb_urls == ["http://db/t.jpg"] and "javdb" in meta.raw
    assert {"dmm", "javdb"} <= set(meta.raw)


@pytest.mark.asyncio(loop_scope="function")
async def test_on_demand_only_sites_and_fresh_sites_still_request_it(
    repo: Repository, resource_store: ResourceStore, store: LineageStore
) -> None:
    """点名补抓 (only_sites / fresh_sites) 的站是用户要它请求: 不按需."""
    javdb, dmm = _Site(title="javdb title"), _Site()
    handler = _handler(repo, resource_store, on_demand=True, javdb=javdb, dmm=dmm)
    await _run(handler)
    assert javdb.calls == 0
    await _run(handler, only_sites=["javdb"], fresh_sites=["javdb"])
    assert javdb.calls == 1
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and meta.raw["javdb"]["title"] == "javdb title"
