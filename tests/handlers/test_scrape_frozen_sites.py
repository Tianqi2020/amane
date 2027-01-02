"""没发请求的站 (只补抓别的站 / 登录熔断跳过): 库里的快照与 ``_stale`` 标记原样保留, 不记失败、不写 tried_at."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from amane.aggregate.stale import IDENTITY_MARK, STALE_MARK
from amane.config import HotSettings
from amane.crawlers.models import MediaMetadata
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.handlers.models import CacheKind
from amane.net.errors import FailureReason, SourceError
from amane.net.site_session import CIRCUIT_OPEN_DETAIL
from amane.observability.recorder import Recorder, _recorder_ctx
from amane.parsing import ContentType

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.media import ResourceStore

_DIRS: list[Path] = []


@pytest.fixture(autouse=True)
def _recorder(tmp_path: Path) -> Iterator[None]:
    _DIRS[:] = [tmp_path]
    token = _recorder_ctx.set(None)
    _new_task()
    yield
    _recorder_ctx.reset(token)


def _new_task() -> None:
    root = _DIRS[0] / f"task{len(list(_DIRS[0].glob('task*')))}"
    root.mkdir()
    _recorder_ctx.set(Recorder(root, 1))


class _Site:
    def __init__(self, title: str) -> None:
        self.title = title
        self.mode: str | FailureReason = "ok"
        self.calls = 0

    async def fetch(self, query: Any, options: Any = None) -> MediaMetadata | None:
        self.calls += 1
        if self.mode == "ok":
            return MediaMetadata.model_validate(
                {"number": "MIDV-123", "title": self.title, "actors": ["Actor A"], "studio": "S", "score": 8.0}
            )
        if self.mode == "circuit":
            raise SourceError(FailureReason.LOGIN_REQUIRED, detail=CIRCUIT_OPEN_DETAIL)
        assert isinstance(self.mode, FailureReason)
        raise SourceError(self.mode, detail="boom")


class _Factory:
    def __init__(self, sites: dict[str, _Site]) -> None:
        self._sites = sites

    async def get_crawlers(self, names: Iterable[str]) -> dict[str, Any]:
        return {name: self._sites[name] for name in names if name in self._sites}


async def _run(handler: ScrapeHandler, **payload: Any) -> Any:
    _new_task()
    result = await handler.handle(ScrapePayload(number="MIDV-123", content_type=ContentType.CENSORED, **payload))
    assert result.success is True, result.error
    assert result.result is not None
    return result.result


def _handler(repo: Repository, store: ResourceStore, **sites: _Site) -> ScrapeHandler:
    return ScrapeHandler(repo=repo, factory=_Factory(sites), resource_store=store, pipeline_config=HotSettings())


ONLY = {"only_sites": ["javdb"], "fresh_sites": ["javdb"], "use_cache": {CacheKind.metadata, CacheKind.trans}}


@pytest.mark.asyncio(loop_scope="function")
async def test_only_sites_leaves_retry_snapshot_of_other_site_untouched(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """其它站带失败类 ``_stale`` (retry 判定) 的快照: 只补抓 javdb 时连 ``_stale`` 的内容与时间也原样."""
    javdb, dmm = _Site("javdb title"), _Site("dmm title")
    handler = _handler(repo, resource_store, javdb=javdb, dmm=dmm)
    await _run(handler)
    dmm.mode = FailureReason.TIMEOUT
    await _run(handler, use_cache=set())  # dmm 失败 -> 旧快照带 _stale(timeout)
    before = await repo.get_metadata_by_number("MIDV-123")
    assert before is not None and before.raw["dmm"][STALE_MARK]["reason"] == "timeout"
    dmm_before = dict(before.raw["dmm"])
    dmm.calls = 0
    javdb.title = "javdb title 2"
    result = await _run(handler, **ONLY)
    after = await repo.get_metadata_by_number("MIDV-123")
    assert after is not None
    assert dmm.calls == 0
    assert after.raw["dmm"] == dmm_before  # raw 与 _stale 原样 (含 at / tried_at)
    assert after.raw["javdb"]["title"] == "javdb title 2"
    assert "dmm" not in result.failed_sites


@pytest.mark.asyncio(loop_scope="function")
async def test_only_sites_does_not_mark_refetch_snapshot_not_fetched(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """其它站的快照是身份待审 (refetch 判定): 不被标成 not_fetched, 内容与 ``_identity`` 原样."""
    javdb, dmm = _Site("javdb title"), _Site("dmm title")
    handler = _handler(repo, resource_store, javdb=javdb, dmm=dmm)
    await _run(handler)
    first = await repo.get_metadata_by_number("MIDV-123")
    assert first is not None
    marked = {**first.raw["dmm"], IDENTITY_MARK: {"state": "disputed", "at": "2026-12-01T00:00:00+00:00"}}
    await repo.upsert_metadata(number="MIDV-123", raw={**first.raw, "dmm": marked})
    before = await repo.get_metadata_by_number("MIDV-123")
    assert before is not None
    dmm_before = dict(before.raw["dmm"])
    dmm.calls = 0
    await _run(handler, **ONLY)
    after = await repo.get_metadata_by_number("MIDV-123")
    assert after is not None
    assert dmm.calls == 0
    assert after.raw["dmm"] == dmm_before
    assert STALE_MARK not in after.raw["dmm"]


@pytest.mark.asyncio(loop_scope="function")
async def test_circuit_skip_keeps_snapshot_and_is_not_a_failure(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """熔断跳过 = 没发请求: 已有的好快照不被打 ``_stale``, 不进 failed_sites; 解除后缓存模式真的去请求."""
    javdb, dmm = _Site("javdb title"), _Site("dmm title")
    handler = _handler(repo, resource_store, javdb=javdb, dmm=dmm)
    await _run(handler)
    before = await repo.get_metadata_by_number("MIDV-123")
    assert before is not None
    javdb_before = dict(before.raw["javdb"])
    javdb.mode = "circuit"
    result = await _run(handler, use_cache=set())  # 非缓存重刮: 全站请求, javdb 被熔断跳过
    after = await repo.get_metadata_by_number("MIDV-123")
    assert after is not None
    assert after.raw["javdb"] == javdb_before and STALE_MARK not in after.raw["javdb"]
    assert "javdb" not in result.failed_sites and "javdb" not in result.stale_sites
    # 任务摘要里仍能看到被熔断跳过 (login_required / circuit_open)
    row = next(o for o in result.outcomes if o.site == "javdb")
    assert row.reason is FailureReason.LOGIN_REQUIRED and row.detail == CIRCUIT_OPEN_DETAIL


@pytest.mark.asyncio(loop_scope="function")
async def test_circuit_skip_without_snapshot_leaves_no_mark_and_cooldown(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """没有 javdb 快照时被熔断跳过: 库里不出现 javdb 键 (没有 tried_at 冷却), 解除后缓存模式立刻请求."""
    javdb, dmm = _Site("javdb title"), _Site("dmm title")
    javdb.mode = "circuit"
    handler = _handler(repo, resource_store, javdb=javdb, dmm=dmm)
    result = await _run(handler)
    meta = await repo.get_metadata_by_number("MIDV-123")
    assert meta is not None
    assert "javdb" not in meta.raw and "javdb" not in result.failed_sites
    javdb.mode = "ok"
    javdb.calls = 0
    await _run(handler, use_cache={CacheKind.metadata, CacheKind.trans})
    assert javdb.calls == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_noncache_circuit_skip_still_uses_stored_snapshot_in_aggregation(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """非缓存重刮 (``use_cache`` 为空, db_cache 是 None): 熔断跳过的站照常拿库里的快照参与聚合, 影片字段与 field_sources 里仍有它."""
    javdb, dmm = _Site("javdb title"), _Site("dmm title")
    handler = _handler(repo, resource_store, javdb=javdb)
    await _run(handler)
    first = await repo.get_metadata_by_number("MIDV-123")
    assert first is not None and first.title == "javdb title"
    javdb.mode = "circuit"
    result = await _run(handler, use_cache=set())
    after = await repo.get_metadata_by_number("MIDV-123")
    assert after is not None and after.title == "javdb title"
    assert "javdb" in set(result.field_sources.values())
    assert STALE_MARK not in after.raw["javdb"]
    del dmm


@pytest.mark.asyncio(loop_scope="function")
async def test_circuit_skip_does_not_refresh_failure_cooldown(repo: Repository, resource_store: ResourceStore) -> None:
    """库里 javdb 是很久以前的失败标记: 熔断跳过不重写 ``tried_at`` (否则冷却重新计时); 解除熔断后缓存模式 (不带 fresh_sites) 真的去请求."""
    javdb, dmm = _Site("javdb title"), _Site("dmm title")
    handler = _handler(repo, resource_store, javdb=javdb, dmm=dmm)
    await _run(handler)
    first = await repo.get_metadata_by_number("MIDV-123")
    assert first is not None
    long_ago = "2026-01-01T00:00:00+00:00"
    stale = {"at": long_ago, "tried_at": long_ago, "reason": "timeout"}
    await repo.upsert_metadata(number="MIDV-123", raw={**first.raw, "javdb": {**first.raw["javdb"], STALE_MARK: stale}})
    javdb.mode = "circuit"
    await _run(handler, use_cache=set())
    mid = await repo.get_metadata_by_number("MIDV-123")
    assert mid is not None and mid.raw["javdb"][STALE_MARK] == stale  # 原因 / at / tried_at 原样
    javdb.mode = "ok"
    javdb.calls = 0
    await _run(handler, use_cache={CacheKind.metadata, CacheKind.trans})  # 没有 fresh_sites
    assert javdb.calls == 1


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("payload", [ONLY, {"use_cache": {CacheKind.metadata, CacheKind.trans}}], ids=["only", "full"])
@pytest.mark.parametrize("marked", [False, True], ids=["clean", "marked-earlier"])
async def test_untriggered_fallback_snapshot_is_not_marked_not_fetched(
    repo: Repository, resource_store: ResourceStore, payload: dict[str, Any], marked: bool
) -> None:
    """(fork, Q329) 兜底没触发 = 没发请求: 兜底站的旧快照不打 ``not_fetched``; 以前打上的撤掉."""
    javdb, dmm = _Site("javdb title"), _Site("dmm title")
    fallback = _Site("fallback title")
    handler = _handler(repo, resource_store, javdb=javdb, dmm=dmm, avbase=fallback)
    await _run(handler)
    first = await repo.get_metadata_by_number("MIDV-123")
    assert first is not None
    snap = {"number": "MIDV-123", "title": "fallback title", "actors": ["Actor A"]}
    if marked:
        snap[STALE_MARK] = {"at": "2026-12-01T00:00:00+00:00", "reason": "not_fetched"}
    await repo.upsert_metadata(number="MIDV-123", raw={**first.raw, "avbase": snap})
    fallback.calls = 0
    await _run(handler, **payload)
    after = await repo.get_metadata_by_number("MIDV-123")
    assert after is not None
    # 全量刮削 (用缓存) 遇到带记号的旧快照照常重取一次, 这是原有行为
    assert fallback.calls == int(marked and "fresh_sites" not in payload and "use_cache" in payload)
    assert STALE_MARK not in after.raw["avbase"]
