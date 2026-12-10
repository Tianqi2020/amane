"""站点这次没取到 (失败 / 查无此片) 时, 旧快照留在 raw 里并记 ``_last_failure``; 取到了就整份替换."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from amane.aggregate.stale import STALE_MARK, StalePlan, current_sources
from amane.config import HotSettings
from amane.crawlers.models import MediaMetadata
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.handlers.models import CacheKind
from amane.net.errors import FailureReason, SourceError
from amane.observability.recorder import Recorder, _recorder_ctx
from amane.parsing import ContentType

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.media import ResourceStore


_TASK_DIRS: list[Path] = []


@pytest.fixture(autouse=True)
def _recorder(tmp_path: Path) -> Iterator[None]:
    """装一个真的任务记录器 (每次 ``_new_task`` 换一个, 同真实环境里一个任务一份): 站点失败原因经它进 ``site_outcomes``."""
    _TASK_DIRS[:] = [tmp_path]
    token = _recorder_ctx.set(None)
    _new_task()
    yield
    _recorder_ctx.reset(token)


def _new_task() -> None:
    root = _TASK_DIRS[0] / f"task{len(list(_TASK_DIRS[0].glob('task*')))}"
    root.mkdir()
    _recorder_ctx.set(Recorder(root, 1))


class _Site:
    """可切换的站点: 返回数据 / 抛 SourceError / 返回 None (查无此片)."""

    def __init__(self, title: str) -> None:
        self.title = title
        self.mode: str | FailureReason = "ok"

    async def fetch(self, query: Any, options: Any = None) -> MediaMetadata | None:
        if self.mode == "ok":
            return MediaMetadata.model_validate(
                {"number": "MIDV-123", "title": self.title, "actors": ["Actor A"], "studio": "S"}
            )
        if self.mode == "none":
            return None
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


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    "reason", [FailureReason.LOGIN_REQUIRED, FailureReason.TIMEOUT, FailureReason.NOT_FOUND, "none"]
)
@pytest.mark.parametrize("use_cache", [set(), {CacheKind.trans}])
async def test_failed_site_keeps_old_snapshot(
    repo: Repository, resource_store: ResourceStore, reason: Any, use_cache: set[CacheKind]
) -> None:
    javdb, dmm = _Site("javdb title"), _Site("dmm title")
    handler = ScrapeHandler(
        repo=repo,
        factory=_Factory({"javdb": javdb, "dmm": dmm}),
        resource_store=resource_store,
        pipeline_config=HotSettings(),
    )
    await _run(handler)
    first = await repo.get_metadata_by_number("MIDV-123")
    assert first is not None
    assert {"javdb", "dmm"} <= set(first.raw)
    old_javdb = dict(first.raw["javdb"])

    javdb.mode = reason
    dmm.title = "dmm title 2"
    result = await _run(handler, use_cache=use_cache)
    meta = await repo.get_metadata_by_number("MIDV-123")
    assert meta is not None
    assert result.stale_sites == ["javdb"]
    kept = dict(meta.raw["javdb"])
    mark = kept.pop(STALE_MARK)
    assert kept == old_javdb  # 旧快照原样
    assert mark["at"]
    if reason != "none":
        assert mark["reason"] == str(reason)
    assert meta.raw["dmm"]["title"] == "dmm title 2"  # 取到的站整份替换
    assert STALE_MARK not in meta.raw["dmm"]

    # 下次成功: 快照取代旧的, 标记消失.
    javdb.mode = "ok"
    javdb.title = "javdb title 2"
    result = await _run(handler, use_cache={CacheKind.trans})
    meta = await repo.get_metadata_by_number("MIDV-123")
    assert meta is not None
    assert meta.raw["javdb"]["title"] == "javdb title 2"
    assert STALE_MARK not in meta.raw["javdb"]
    assert result.stale_sites == []


@pytest.mark.asyncio(loop_scope="function")
async def test_excluded_site_snapshot_is_dropped(repo: Repository) -> None:
    """身份核对排除 (drop_raw_sites) 仍删旧快照, 失败标记不影响."""
    await repo.upsert_metadata(number="MIDV-123", raw={"a": {"title": "A"}, "b": {"title": "B"}})
    await repo.upsert_metadata(
        number="MIDV-123",
        raw={"c": {"title": "C"}},
        merge_raw=True,
        drop_raw_sites=["a"],
        stale=StalePlan(at="t", marks={"b": {"at": "t", "reason": "timeout"}}),
    )
    meta = await repo.get_metadata_by_number("MIDV-123")
    assert meta is not None
    assert meta.raw == {"b": {"title": "B", STALE_MARK: {"at": "t", "reason": "timeout"}}, "c": {"title": "C"}}


@pytest.mark.asyncio(loop_scope="function")
async def test_cache_hit_keeps_stale_mark_in_db(repo: Repository, resource_store: ResourceStore) -> None:
    """强制刮削失败 -> 库里旧快照标 _stale; 之后按缓存刮削命中它, 标记不被 model_dump 的副本冲掉."""
    javdb, dmm = _Site("javdb title"), _Site("dmm title")
    handler = ScrapeHandler(
        repo=repo,
        factory=_Factory({"javdb": javdb, "dmm": dmm}),
        resource_store=resource_store,
        pipeline_config=HotSettings(),
    )
    await _run(handler)
    javdb.mode = FailureReason.LOGIN_REQUIRED
    await _run(handler, use_cache={CacheKind.trans})
    first = await repo.get_metadata_by_number("MIDV-123")
    assert first is not None
    stale = dict(first.raw["javdb"][STALE_MARK])
    assert stale["reason"] == "login_required"

    # 缓存刮削: javdb 取自库里的旧快照 (缓存命中), 站点这次其实可用也不会被请求.
    javdb.mode = "ok"
    javdb.title = "should not be fetched"
    await _run(handler, use_cache={CacheKind.metadata})
    after = await repo.get_metadata_by_number("MIDV-123")
    assert after is not None
    assert after.raw["javdb"][STALE_MARK] == stale
    assert after.raw["javdb"]["title"] == "javdb title"
    assert "javdb" not in current_sources(after.raw)


@pytest.mark.asyncio(loop_scope="function")
async def test_unqueried_and_all_failed_paths_mark_stale(repo: Repository, resource_store: ResourceStore) -> None:
    """没有任何站取到 (整任务失败、提前返回) 时, 已存在条目的旧快照也要有交代."""
    javdb, dmm = _Site("javdb title"), _Site("dmm title")
    handler = ScrapeHandler(
        repo=repo,
        factory=_Factory({"javdb": javdb, "dmm": dmm}),
        resource_store=resource_store,
        pipeline_config=HotSettings(),
    )
    await _run(handler)
    before = await repo.get_metadata_by_number("MIDV-123")
    assert before is not None
    javdb.mode = FailureReason.TIMEOUT
    dmm.mode = FailureReason.LOGIN_REQUIRED
    _new_task()
    result = await handler.handle(
        ScrapePayload(number="MIDV-123", content_type=ContentType.CENSORED, use_cache={CacheKind.trans})
    )
    assert result.success is False
    after = await repo.get_metadata_by_number("MIDV-123")
    assert after is not None
    assert after.raw["javdb"][STALE_MARK]["reason"] == "timeout"
    assert after.raw["dmm"][STALE_MARK]["reason"] == "login_required"
    assert after.updated_at == before.updated_at  # 只写 raw 一列


@pytest.mark.asyncio(loop_scope="function")
async def test_stale_default_reasons(repo: Repository) -> None:
    await repo.upsert_metadata(number="MIDV-123", raw={"a": {"title": "A"}, "b": {"title": "B"}, "c": {"title": "C"}})
    await repo.upsert_metadata(
        number="MIDV-123",
        raw={"a": {"title": "A2"}},
        merge_raw=True,
        stale=StalePlan(at="t", routed_sites={"a", "b"}, untouched_sites={"b"}),
    )
    meta = await repo.get_metadata_by_number("MIDV-123")
    assert meta is not None
    assert STALE_MARK not in meta.raw["b"]  # 缓存命中: 原样
    assert meta.raw["c"][STALE_MARK] == {"at": "t", "reason": "not_in_route"}
    assert set(current_sources(meta.raw)) == {"a", "b"}


@pytest.mark.asyncio(loop_scope="function")
async def test_add_raw_snapshots_touches_only_raw(repo: Repository) -> None:
    meta = await repo.upsert_metadata(
        number="MIDV-123", title="T", scores={"a": 8.0}, raw={"a": {"title": "A", "score": 8, "score_count": 10}}
    )
    before = await repo.get_metadata_by_number("MIDV-123")
    assert before is not None
    assert meta.id is not None
    added = await repo.add_raw_snapshots(
        meta.id, {"a": {"title": "X"}, "b:jp": {"title": "B", "score": 2, "score_count": 1000}}
    )
    assert added == ["b:jp"]
    after = await repo.get_metadata_by_number("MIDV-123")
    assert after is not None
    assert set(after.raw) == {"a", "b:jp"}
    assert after.raw["a"] == before.raw["a"]
    assert (after.rating, after.updated_at, after.title, after.scores) == (
        before.rating,
        before.updated_at,
        before.title,
        before.scores,
    )
