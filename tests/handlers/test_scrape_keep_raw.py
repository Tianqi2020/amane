"""站点这次没取到 (失败 / 查无此片) 时, 旧快照留在 raw 里并记 ``_last_failure``; 取到了就整份替换."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from amane.aggregate.stale import LAST_FAILURE_MARK
from amane.config import HotSettings
from amane.crawlers.models import MediaMetadata
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.net.errors import FailureReason, SourceError
from amane.observability.recorder import Recorder, _recorder_ctx
from amane.parsing import ContentType

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.media import ResourceStore


@pytest.fixture(autouse=True)
def _recorder(tmp_path: Path) -> Iterator[None]:
    """装一个真的任务记录器: 站点失败原因经它进 ``site_outcomes``."""
    (tmp_path / "task").mkdir()
    token = _recorder_ctx.set(Recorder(tmp_path / "task", 1))
    yield
    _recorder_ctx.reset(token)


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
    result = await handler.handle(ScrapePayload(number="MIDV-123", content_type=ContentType.CENSORED, **payload))
    assert result.success is True, result.error
    assert result.result is not None
    return result.result


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    "reason", [FailureReason.LOGIN_REQUIRED, FailureReason.TIMEOUT, FailureReason.NOT_FOUND, "none"]
)
@pytest.mark.parametrize("use_cache", [[], ["trans"]])
async def test_failed_site_keeps_old_snapshot(
    repo: Repository, resource_store: ResourceStore, reason: Any, use_cache: list[str]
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
    mark = kept.pop(LAST_FAILURE_MARK)
    assert kept == old_javdb  # 旧快照原样
    assert mark["at"]
    if reason != "none":
        assert mark["reason"] == str(reason)
    assert meta.raw["dmm"]["title"] == "dmm title 2"  # 取到的站整份替换
    assert LAST_FAILURE_MARK not in meta.raw["dmm"]

    # 下次成功: 快照取代旧的, 标记消失.
    javdb.mode = "ok"
    javdb.title = "javdb title 2"
    result = await _run(handler, use_cache=["trans"])
    meta = await repo.get_metadata_by_number("MIDV-123")
    assert meta is not None
    assert meta.raw["javdb"]["title"] == "javdb title 2"
    assert LAST_FAILURE_MARK not in meta.raw["javdb"]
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
        site_failures={"b": {"at": "t", "reason": "timeout"}},
    )
    meta = await repo.get_metadata_by_number("MIDV-123")
    assert meta is not None
    assert meta.raw == {"b": {"title": "B", LAST_FAILURE_MARK: {"at": "t", "reason": "timeout"}}, "c": {"title": "C"}}
