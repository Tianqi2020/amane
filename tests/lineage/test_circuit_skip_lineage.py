"""登录熔断跳过要可查: 第二层逐站结论 ``skipped`` (basis ``circuit_open``), 补抓清单单列 ``circuit_skipped``, 补抓成功后自然消失."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio

from amane.aggregate.stale import IDENTITY_MARK, STALE_MARK, StalePlan, merge_raw_keep_stale
from amane.config import HotSettings
from amane.crawlers.models import MediaMetadata
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.lineage import runtime
from amane.lineage.site_gaps import DEFAULT_RESCRAPE_STATES, list_site_gaps
from amane.lineage.store import LineageStore
from amane.net.errors import FailureReason, SourceError
from amane.net.site_session import CIRCUIT_OPEN_DETAIL
from amane.parsing import ContentType

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore

NUMBER = "MIDV-123"


class _Site:
    def __init__(self, title: str) -> None:
        self.title = title
        self.circuit = False
        self.calls = 0

    async def fetch(self, query: Any, options: Any = None) -> MediaMetadata | None:
        self.calls += 1
        if self.circuit:
            raise SourceError(FailureReason.LOGIN_REQUIRED, detail=CIRCUIT_OPEN_DETAIL)
        return MediaMetadata.model_validate(
            {"number": NUMBER, "title": self.title, "actors": ["Actor A"], "studio": "S", "score": 8.0}
        )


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


def _handler(repo: Repository, resource_store: ResourceStore, **sites: _Site) -> ScrapeHandler:
    cfg = HotSettings()
    cfg.scraping.content_routes = {ContentType.CENSORED: ["dmm", "javdb"]}
    return ScrapeHandler(repo=repo, factory=_Factory(sites), resource_store=resource_store, pipeline_config=cfg)


async def _run(handler: ScrapeHandler, **payload: Any) -> Any:
    result = await handler.handle(ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, **payload))
    assert result.success is True, result.error
    return result.result


ROUTES = {"censored": ["dmm", "javdb"]}


@pytest.mark.asyncio(loop_scope="function")
async def test_circuit_skip_is_recorded_listed_and_disappears_after_success(
    repo: Repository, resource_store: ResourceStore, store: LineageStore
) -> None:
    javdb, dmm = _Site("javdb title"), _Site("dmm title")
    javdb.circuit = True
    handler = _handler(repo, resource_store, javdb=javdb, dmm=dmm)
    await _run(handler)
    verdicts = await store.rows("identity_site_verdicts", {"number": NUMBER})
    skipped = [v for v in verdicts if v["site_key"] == "javdb"]
    assert len(skipped) == 1 and skipped[0]["verdict"] == "skipped" and skipped[0]["basis"] == "circuit_open"
    assert next(v for v in verdicts if v["site_key"] == "dmm")["verdict"] == "accepted"

    gaps = await list_site_gaps(repo, store, "javdb", routes=ROUTES, states=DEFAULT_RESCRAPE_STATES)
    assert [(g.number, g.state, g.reason) for g in gaps] == [(NUMBER, "circuit_skipped", "circuit_open")]
    assert await list_site_gaps(repo, store, "javdb", routes=ROUTES, states=["failed"]) == []

    # 熔断解除后补抓成功: 新判定取代旧的, 状态自然消失
    javdb.circuit = False
    await _run(handler, only_sites=["javdb"], fresh_sites=["javdb"])
    assert await list_site_gaps(repo, store, "javdb", routes=ROUTES, states=DEFAULT_RESCRAPE_STATES) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_circuit_skip_with_existing_snapshot_keeps_values_and_marks_verdict(
    repo: Repository, resource_store: ResourceStore, store: LineageStore
) -> None:
    """非缓存重刮 + 熔断: 库里的 javdb 快照照常参与聚合 (取值来源仍有 javdb), 逐站结论记 skipped, cached 与实际复用一致."""
    javdb, dmm = _Site("javdb title"), _Site("dmm title")
    handler = _handler(repo, resource_store, javdb=javdb, dmm=dmm)
    await _run(handler)
    javdb.circuit = True
    dmm.calls = 0
    result = await _run(handler, use_cache=set())
    assert dmm.calls == 1 and javdb.calls == 2  # dmm 重新请求; javdb 被熔断跳过 (抛了一次)
    assert "javdb" in set(result.field_sources.values()) or "dmm" in set(result.field_sources.values())
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and STALE_MARK not in meta.raw["javdb"]
    rows = [v for v in await store.rows("identity_site_verdicts", {"number": NUMBER}) if v["site_key"] == "javdb"]
    row = max(rows, key=lambda v: v["judgment_id"])  # 最新一次判定
    assert row["verdict"] == "skipped" and row["cached"] == 1


def test_frozen_site_keeps_stale_but_takes_this_runs_identity_marks() -> None:
    """没发请求的站: ``_stale`` 的原因与时间原样; 本次身份核对得到的 ``_identity`` 照常叠加, 库里与第二层口径一致."""
    old_stale = {"at": "2026-12-01T00:00:00+00:00", "tried_at": "2026-12-01T00:00:00+00:00", "reason": "timeout"}
    kept = {"javdb": {"title": "old", STALE_MARK: dict(old_stale)}, "dmm": {"title": "d"}}
    incoming = {"javdb": {"title": "old", IDENTITY_MARK: {"state": "excluded", "at": "now"}}, "dmm": {"title": "d2"}}
    plan = StalePlan(at="2026-12-12T00:00:00+00:00", frozen_sites={"javdb"})
    merged = merge_raw_keep_stale(kept, incoming, plan)
    assert merged["javdb"][STALE_MARK] == old_stale
    assert merged["javdb"][IDENTITY_MARK]["state"] == "excluded"
    assert merged["dmm"] == {"title": "d2"}


def test_skipped_does_not_cover_identity_verdicts() -> None:
    """被熔断跳过的站: 原状态是 accepted / stale 记 ``skipped``; excluded / held / disputed / demoted / released 保留原结论, basis 追加 ``circuit_open``."""
    from amane.lineage.recorder import build_verdicts

    snaps = {
        "accepted": {"title": "a"},
        "stale": {STALE_MARK: {"reason": "timeout"}},
        "excluded": {"title": "e", IDENTITY_MARK: {"state": "excluded"}},
        "held": {"title": "h", IDENTITY_MARK: {"state": "held"}},
        "disputed": {"title": "d", IDENTITY_MARK: {"state": "disputed"}},
        "demoted": {"title": "m", IDENTITY_MARK: {"state": "demoted"}},
        "released": {"title": "r", IDENTITY_MARK: {"state": "released"}},
    }
    rows = build_verdicts(
        snaps,
        excluded=[{"site": "excluded", "basis": "duration"}],
        held=[],
        disputes=[],
        demoted=[],
        durations={},
        failed_sites=[],
        task_id=1,
        circuit_skipped=set(snaps),
    )
    by = {r["site_key"]: r for r in rows}
    assert by["accepted"]["verdict"] == "skipped" and by["accepted"]["basis"] == "circuit_open"
    assert by["stale"]["verdict"] == "skipped"
    for name in ("excluded", "held", "disputed", "demoted", "released"):
        assert by[name]["verdict"] == name
        assert by[name]["basis"].endswith("circuit_open")
    assert by["excluded"]["basis"] == "duration|circuit_open"
