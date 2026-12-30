"""G02a-15: 几处每轮 / 每次调用的读取量不应随库的大小线性增长.

全部合成数据、内存 / 临时库、假客户端. 断言的是调用次数, 不是耗时."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from amane.app import runtime
from amane.config import HotSettings
from amane.crawlers.actor import ActorMetadata
from amane.db.models import FacetDedupSource, FacetKind
from amane.db.repo_types import FacetGroupDraft
from amane.handlers import facet_official_ids
from amane.handlers.actor_borrowed_name import blocked_by_rival

from ..handlers.test_actor_image_retry import FakeStore, _actor, _run

if TYPE_CHECKING:
    from amane.db.repository import Repository


@pytest.mark.asyncio
async def test_avatar_retry_reads_download_history_in_bulk(repo: Repository) -> None:
    """前提: 50 位演员的头像还没下到. 只有没下到的网址查历史 (已下到的不查, 审查原文「每个网址」说宽了)."""
    for i in range(50):
        await _actor(repo, f"甲{i}", [f"https://img.example.test/{i}.jpg"])
    store = FakeStore(ok=False)
    asked: list[str] = []
    real = store.fetch_history

    async def counting(url: str) -> list[dict[str, object]]:
        asked.append(url)
        return await real(url)

    store.fetch_history = counting  # type: ignore[method-assign]
    await _run(repo, store)
    assert len(asked) <= 5, f"{len(asked)} history queries for 50 actors"


class _Result:
    def all(self) -> list[tuple[str, str, int, int]]:
        return []


@pytest.mark.asyncio
async def test_official_lookup_reuses_one_database_connection(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    """前提: 配了 r18 镜像库, 待审里有几组厂牌名, 分类查重落库后整批重审."""
    built: list[object] = []

    class Db:
        @asynccontextmanager
        async def session(self):  # type: ignore[no-untyped-def]
            session = AsyncMock()
            session.execute.return_value = _Result()
            yield session

        async def close(self) -> None:
            pass

    def build(_config: object) -> Db:
        built.append(object())
        return Db()

    monkeypatch.setattr(runtime, "build_r18_db", build)
    for i in range(5):
        a, b = f"甲社{i}", f"甲舎{i}"
        await repo.upsert_metadata(f"AAA-{i}01", publisher=a)
        await repo.upsert_metadata(f"AAA-{i}02", publisher=b)
        draft = FacetGroupDraft(
            kind=FacetKind.PUBLISHER,
            names=[a, b],
            suggested_canonical=a,
            reason="只差一个字",
            source=FacetDedupSource.RULE,
        )
        assert await repo.add_pending_facet_dedup(draft) is not None
    await facet_official_ids.settle_pending(repo, HotSettings(), FacetKind.PUBLISHER)
    assert len(built) <= 1, f"{len(built)} database connections for 5 pending rows"


@pytest.mark.asyncio
async def test_rival_check_does_not_load_every_pending_review(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """前提: 待审里有 30 组与这两位无关的演员重名, 判一页时只需要同时含这两位的那一组."""
    names = [f"演员{i:02}甲" for i in range(60)]
    for i, name in enumerate(names):
        await repo.upsert_metadata(f"BBB-{i:03}", actors=[name])
    for a, b in zip(names[::2], names[1::2], strict=True):
        draft = FacetGroupDraft(
            kind=FacetKind.ACTOR, names=[a, b], suggested_canonical=a, reason="r", source=FacetDedupSource.RULE
        )
        assert await repo.add_pending_facet_dedup(draft) is not None
    actors = await repo.find_actors_like_name(names[0])
    rival = await repo.find_actors_like_name(names[2])
    loaded: list[int] = []
    real = repo.list_facet_dedup_reviews

    async def counting(*args: Any, **kwargs: Any) -> Any:
        rows, total = await real(*args, **kwargs)
        loaded.append(len(rows))
        return rows, total

    monkeypatch.setattr(repo, "list_facet_dedup_reviews", counting)
    for _site in range(3):  # 一位演员几个站各有一条认领
        await blocked_by_rival(repo, actors[0], rival[0].id, "minnano", ActorMetadata(name=names[0]))  # type: ignore[arg-type]
    assert sum(loaded) <= 3, f"loaded {loaded} rows"
