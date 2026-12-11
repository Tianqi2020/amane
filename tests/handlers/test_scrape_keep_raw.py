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
                {
                    "number": "MIDV-123",
                    "title": self.title,
                    "actors": ["Actor A"],
                    "studio": "S",
                    "score": 8.0,
                    "score_count": 100,
                }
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
async def test_cache_hit_keeps_internal_keys_and_non_failure_stale_is_retried(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """H2: 缓存命中的快照整份保留 (含 _ 开头的内部键); 非失败类标记 (没查 / 不在路由) 的站回到路由后先重试, 成功就清掉标记."""
    javdb, dmm = _Counting("javdb title"), _Counting("dmm title")
    handler = _handler(repo, resource_store, javdb=javdb, dmm=dmm)
    await _run(handler)
    meta = await repo.get_metadata_by_number("MIDV-123")
    assert meta is not None
    raw = {
        **meta.raw,
        "javdb": {**meta.raw["javdb"], STALE_MARK: {"at": "2026-01-01T00:00:00+00:00", "reason": "not_in_route"}},
        "dmm": {**meta.raw["dmm"], "_restored_from": {"backup": "x.bak"}},
    }
    await repo.upsert_metadata(number="MIDV-123", raw=raw)

    javdb.calls = dmm.calls = 0
    javdb.title = "javdb back in route"
    await _run(handler, use_cache={CacheKind.metadata})
    after = await repo.get_metadata_by_number("MIDV-123")
    assert after is not None
    assert dmm.calls == 0  # 缓存命中
    assert after.raw["dmm"]["_restored_from"] == {"backup": "x.bak"}  # 内部键没被 model_dump 的副本冲掉
    assert javdb.calls == 1  # 站点回到路由: 先重试一次
    assert after.raw["javdb"]["title"] == "javdb back in route"
    assert STALE_MARK not in after.raw["javdb"]


async def _stale_javdb(repo: Repository, store: ResourceStore, mark: dict[str, Any]) -> tuple[ScrapeHandler, _Counting]:
    javdb, dmm = _Counting("javdb title"), _Counting("dmm title")
    handler = _handler(repo, store, javdb=javdb, dmm=dmm)
    await _run(handler)
    meta = await repo.get_metadata_by_number("MIDV-123")
    assert meta is not None
    await repo.upsert_metadata(number="MIDV-123", raw={**meta.raw, "javdb": {**meta.raw["javdb"], STALE_MARK: mark}})
    javdb.calls = 0
    return handler, javdb


@pytest.mark.asyncio(loop_scope="function")
async def test_failure_stale_cooldown_by_reason(repo: Repository, resource_store: ResourceStore) -> None:
    """失败类旧快照按原因冷却: 冷却期内缓存模式复用、不请求, 只更新 at (tried_at 不变); 过了冷却或没有 tried_at 先重试."""
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    recent = (now - timedelta(minutes=30)).isoformat()
    handler, javdb = await _stale_javdb(
        repo, resource_store, {"at": recent, "tried_at": recent, "reason": "login_required"}
    )
    javdb.mode = FailureReason.LOGIN_REQUIRED
    await _run(handler, use_cache={CacheKind.metadata})
    assert javdb.calls == 0  # 登录墙冷却 24 小时
    meta = await repo.get_metadata_by_number("MIDV-123")
    assert meta is not None
    mark = meta.raw["javdb"][STALE_MARK]
    assert mark["tried_at"] == recent
    assert mark["at"] > recent

    # 超时只冷却 1 小时: 30 分钟前试过仍在冷却, 2 小时前试过就要重试.
    old = (now - timedelta(hours=2)).isoformat()
    handler, javdb = await _stale_javdb(repo, resource_store, {"at": old, "tried_at": old, "reason": "timeout"})
    javdb.mode = FailureReason.TIMEOUT
    await _run(handler, use_cache={CacheKind.metadata})
    assert javdb.calls == 1
    meta = await repo.get_metadata_by_number("MIDV-123")
    assert meta is not None
    mark = meta.raw["javdb"][STALE_MARK]
    assert mark["tried_at"] > old  # 真的发出了请求才更新 tried_at

    # 旧标记没有 tried_at: 视为冷却已过.
    handler, javdb = await _stale_javdb(repo, resource_store, {"at": recent, "reason": "login_required"})
    javdb.mode = FailureReason.LOGIN_REQUIRED
    result = await _run(handler, use_cache={CacheKind.metadata})
    assert javdb.calls == 1
    assert "javdb" in result.stale_fallback_sites
    assert "javdb" in result.stale_sites


@pytest.mark.asyncio(loop_scope="function")
async def test_pinned_stale_snapshot_never_falls_back_and_keeps_reason(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """P4: clue_mismatch / ambiguous 的旧快照重新请求又失败: 原因保留、失败另记 last_failure, 不作为回退快照进聚合."""
    handler, javdb = await _stale_javdb(
        repo, resource_store, {"at": "2026-01-01T00:00:00+00:00", "reason": "clue_mismatch"}
    )
    javdb.mode = FailureReason.TIMEOUT
    result = await _run(handler, use_cache={CacheKind.metadata})
    assert javdb.calls == 1
    assert "javdb" not in result.stale_fallback_sites
    meta = await repo.get_metadata_by_number("MIDV-123")
    assert meta is not None
    mark = meta.raw["javdb"][STALE_MARK]
    assert mark["reason"] == "clue_mismatch"
    assert mark["last_failure"]["reason"] == "timeout"
    assert "javdb" not in meta.scores  # 没进聚合
    assert meta.title == "dmm title"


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


class _Counting(_Site):
    def __init__(self, title: str) -> None:
        super().__init__(title)
        self.calls = 0

    async def fetch(self, query: Any, options: Any = None) -> MediaMetadata | None:
        self.calls += 1
        return await super().fetch(query, options)


def _handler(repo: Repository, store: ResourceStore, **sites: _Site) -> ScrapeHandler:
    return ScrapeHandler(repo=repo, factory=_Factory(sites), resource_store=store, pipeline_config=HotSettings())


@pytest.mark.asyncio(loop_scope="function")
async def test_cache_mode_clue_mismatch_marks_stale_and_is_not_reused(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """H-A: 缓存模式下线索判定先于「命中不动」: 对不上的快照标 clue_mismatch 并进 stale_sites;
    H-C 前半: 这种旧快照下次不当缓存复用, 重新请求."""
    javdb, dmm = _Counting("javdb title"), _Counting("dmm title")
    handler = _handler(repo, resource_store, javdb=javdb, dmm=dmm)
    await _run(handler)

    import amane.aggregate.engine as engine

    real = engine._contradicts_hint
    monkeypatch.setattr(
        engine, "_contradicts_hint", lambda site, meta, query: site == "javdb" or real(site, meta, query)
    )
    result = await _run(handler, use_cache={CacheKind.metadata})
    meta = await repo.get_metadata_by_number("MIDV-123")
    assert meta is not None
    assert meta.raw["javdb"][STALE_MARK]["reason"] == "clue_mismatch"
    assert meta.raw["javdb"]["title"] == "javdb title"  # 旧快照没删
    assert "javdb" in result.stale_sites
    assert "javdb" not in current_sources(meta.raw)

    monkeypatch.setattr(engine, "_contradicts_hint", real)
    javdb.calls = 0
    javdb.title = "javdb v2"
    await _run(handler, use_cache={CacheKind.metadata})
    after = await repo.get_metadata_by_number("MIDV-123")
    assert after is not None
    assert javdb.calls == 1  # 没当缓存复用
    assert after.raw["javdb"]["title"] == "javdb v2"
    assert STALE_MARK not in after.raw["javdb"]


@pytest.mark.asyncio(loop_scope="function")
async def test_cache_mode_retries_failure_stale_snapshot(repo: Repository, resource_store: ResourceStore) -> None:
    """H-C 后半: 因失败标旧的快照, 缓存模式先重新请求: 仍失败则退回旧快照 (标记保留、时间更新、进 stale_sites), 成功则取代."""
    javdb, dmm = _Counting("javdb title"), _Counting("dmm title")
    handler = _handler(repo, resource_store, javdb=javdb, dmm=dmm)
    await _run(handler)
    javdb.mode = FailureReason.LOGIN_REQUIRED
    await _run(handler, use_cache={CacheKind.trans})
    first = await repo.get_metadata_by_number("MIDV-123")
    assert first is not None
    at1 = first.raw["javdb"][STALE_MARK]["at"]

    # 刚失败过: 冷却期内缓存模式照常复用旧快照、不请求; 把 tried_at 拨到两天前才重试.
    javdb.calls = 0
    await _run(handler, use_cache={CacheKind.metadata, CacheKind.trans})
    assert javdb.calls == 0
    await repo.upsert_metadata(
        number="MIDV-123",
        raw={
            **first.raw,
            "javdb": {
                **first.raw["javdb"],
                STALE_MARK: {**first.raw["javdb"][STALE_MARK], "tried_at": "2026-01-01T00:00:00+00:00"},
            },
        },
    )
    result = await _run(handler, use_cache={CacheKind.metadata, CacheKind.trans})
    second = await repo.get_metadata_by_number("MIDV-123")
    assert second is not None
    assert javdb.calls == 1  # 缓存模式也重试了
    mark = second.raw["javdb"][STALE_MARK]
    assert mark["reason"] == "login_required"
    assert mark["at"] > at1
    assert second.raw["javdb"]["title"] == "javdb title"
    assert "javdb" in result.stale_sites
    assert "javdb" in second.scores  # 退回的旧快照进了聚合

    await repo.upsert_metadata(
        number="MIDV-123",
        raw={
            **second.raw,
            "javdb": {
                **second.raw["javdb"],
                STALE_MARK: {**second.raw["javdb"][STALE_MARK], "tried_at": "2026-01-01T00:00:00+00:00"},
            },
        },
    )
    javdb.mode = "ok"
    javdb.title = "javdb fresh"
    await _run(handler, use_cache={CacheKind.metadata, CacheKind.trans})
    third = await repo.get_metadata_by_number("MIDV-123")
    assert third is not None
    assert third.raw["javdb"]["title"] == "javdb fresh"
    assert STALE_MARK not in third.raw["javdb"]


@pytest.mark.asyncio(loop_scope="function")
async def test_local_nfo_snapshot_is_not_marked_without_file(repo: Repository, resource_store: ResourceStore) -> None:
    """H-B: 不带文件的缓存刮削没去读 NFO: local_nfo 快照保持原样, 不按路由标 not_in_route."""
    javdb = _Counting("javdb title")
    handler = _handler(repo, resource_store, javdb=javdb)
    await _run(handler)
    await repo.upsert_metadata(
        number="MIDV-123",
        raw={
            "javdb": {"number": "MIDV-123", "title": "javdb title"},
            "local_nfo": {"number": "MIDV-123", "title": "nfo"},
        },
        merge_raw=True,
    )
    await _run(handler, use_cache={CacheKind.metadata})
    meta = await repo.get_metadata_by_number("MIDV-123")
    assert meta is not None
    assert STALE_MARK not in meta.raw["local_nfo"]
    assert "local_nfo" in current_sources(meta.raw)


@pytest.mark.asyncio(loop_scope="function")
async def test_rating_counts_come_from_stale_snapshot_used_in_aggregate(repo: Repository) -> None:
    """退回使用的旧快照进了聚合 (scores 里有它), 评分人数必须取自这份快照, 不能按假定人数."""
    base: dict[str, dict[str, object]] = {
        "a": {"score": 9.0, "score_count": 5000},
        "b": {"score": 5.0, "score_count": 50},
    }
    plain = await repo.upsert_metadata(number="AAA-001", scores={"a": 9.0, "b": 5.0}, raw=base)
    stale_raw: dict[str, dict[str, object]] = {
        **base,
        "a": {**base["a"], STALE_MARK: {"at": "t", "reason": "timeout"}},
    }
    marked = await repo.upsert_metadata(number="AAA-002", scores={"a": 9.0, "b": 5.0}, raw=stale_raw)
    assert marked.rating == plain.rating
