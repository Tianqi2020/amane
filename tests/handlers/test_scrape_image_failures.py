"""(fork) 图片步没做完 (整步出错 / 单张写不成): 库里原有图片字段保持, 排一次只重做图片, 任务记「完成但有问题」."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from amane import task_issues
from amane.aggregate.models import AggregatedMetadata
from amane.enums import MetadataField
from amane.handlers import ScrapePayload
from amane.handlers.models import CacheKind, ScrapePart
from amane.handlers.scrape import _image_fields_failed
from amane.parsing import ContentType
from tests.handlers.test_scrape_parts import _DIRS, _env, _meta, _new_task, _recorder, _Site  # noqa: F401

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("kind", ["whole_step", "one_image"])
async def test_failed_image_step_keeps_library_images_and_queues_redo(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    env = _env(repo, resource_store, monkeypatch, javdb=_Site("title", thumb="http://a/1.jpg"))
    await env.run()
    before = await _meta(repo)
    assert before.thumb_urls == ["local:http://a/1.jpg"]
    env.factory.sites["javdb"] = _Site("title", thumb="http://a/2.jpg")

    async def broken(posters: list[str], thumbs: list[str], trailers: list[str], store: Any, *_: Any, **kw: Any) -> Any:
        if kind == "whole_step":
            raise PermissionError("file in use")
        from amane.media.pipeline import MaterializedImages

        async def locked(*args: Any, **kwargs: Any) -> Any:
            raise PermissionError("file in use")

        monkeypatch.setattr(store, "_acquire_locked", locked)
        assert await store.acquire("http://a/2.jpg", object()) is None
        return MaterializedImages(poster_urls=posters, thumb_urls=thumbs, trailer_urls=trailers)

    monkeypatch.setattr("amane.handlers.scrape.materialize_images", broken)
    _new_task()
    result = await env.handler.handle(
        ScrapePayload(number="MIDV-123", content_type=ContentType.CENSORED, use_cache=set())
    )

    assert result.success
    after = await _meta(repo)
    assert env.factory.sites["javdb"].calls == 1  # 新封面确实取到了, 才谈得上保留旧的
    assert after.thumb_urls == before.thumb_urls and after.poster_urls == before.poster_urls
    assert result.retry is not None and result.retry.network and result.retry.payload is not None
    redo = ScrapePayload.model_validate(result.retry.payload)
    assert redo.parts == {ScrapePart.images} and redo.no_organize and not redo.legacy_nfo
    _new_task()
    payload = ScrapePayload(number="MIDV-123", content_type=ContentType.CENSORED, use_cache=set())
    collected = await task_issues.run_collecting(env.handler, payload)
    assert any(w.step.startswith("图片没") for w in collected.warnings)  # 任务结果里看得出图片没做完


@pytest.mark.parametrize(
    ("failed", "expected"),
    [
        (["http://s/1.jpg"], set()),  # 一张剧照
        (["http://s/t.mp4"], {MetadataField.TRAILER_URLS}),
        (["http://s/p.jpg"], {MetadataField.POSTER_URLS}),
        (["derived:crop"], {MetadataField.POSTER_URLS}),
        (["http://s/c.jpg"], {MetadataField.POSTER_URLS, MetadataField.THUMB_URLS}),
        (["http://other/dvd.jpg"], {MetadataField.POSTER_URLS, MetadataField.THUMB_URLS}),
    ],
)
def test_local_write_failures_hold_back_only_their_own_fields(failed: list[str], expected: set[MetadataField]) -> None:
    metadata = AggregatedMetadata(
        number="MIDV-123",
        poster_urls=["http://s/p.jpg"],
        thumb_urls=["http://s/c.jpg"],
        trailer_urls=["http://s/t.mp4"],
        extrafanart_urls={"javdb": ["http://s/1.jpg"]},
    )
    assert _image_fields_failed(metadata, failed) == expected


@pytest.mark.asyncio(loop_scope="function")
async def test_a_failed_still_does_not_hold_back_the_new_cover(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _WithStill(_Site):
        async def fetch(self, query: Any, options: Any = None) -> Any:
            data = await super().fetch(query, options)
            assert data is not None
            return data.model_copy(update={"extrafanart": ["http://a/still.jpg"]})

    env = _env(repo, resource_store, monkeypatch, javdb=_WithStill("title", thumb="http://a/1.jpg"))
    await env.run()
    env.factory.sites["javdb"] = _WithStill("title", thumb="http://a/2.jpg")

    async def one_still_locked(
        posters: list[str], thumbs: list[str], trailers: list[str], store: Any, *_: Any, **kw: Any
    ) -> Any:
        from amane.media.pipeline import MaterializedImages

        async def locked(*args: Any, **kwargs: Any) -> Any:
            raise PermissionError("file in use")

        monkeypatch.setattr(store, "_acquire_locked", locked)
        await store.acquire("http://a/still.jpg", object())
        return MaterializedImages(
            poster_urls=posters, thumb_urls=[f"local:{url}" for url in thumbs], trailer_urls=trailers
        )

    monkeypatch.setattr("amane.handlers.scrape.materialize_images", one_still_locked)
    await env.run(use_cache=set())

    assert (await _meta(repo)).thumb_urls == ["local:http://a/2.jpg"]


@pytest.mark.asyncio(loop_scope="function")
async def test_cached_rescrape_does_not_add_refs_the_library_never_recorded(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """快照里有、库里没记链接的站 (当初请求过没采用的兜底站): 走缓存重刮不添上; 库里记着的留着."""
    env = _env(repo, resource_store, monkeypatch, javdb=_Site("title"))
    await env.run()
    first = await _meta(repo)
    page = "https://site.example.test/x"
    snapshot = {"number": "MIDV-123", "source_url": page, "external_id": "x-1"}
    raw = {**first.raw, "javbus": snapshot}
    cache = {CacheKind.metadata, CacheKind.trans}
    await repo.upsert_metadata(number="MIDV-123", content_type=ContentType.CENSORED, raw=raw)

    await env.run(parts={ScrapePart.metadata}, use_cache=cache)

    after = await _meta(repo)
    assert "javbus" in after.raw and "javbus" not in after.source_urls and "javbus" not in after.external_ids

    await repo.upsert_metadata(
        number="MIDV-123", content_type=ContentType.CENSORED, source_urls={**after.source_urls, "javbus": page}
    )
    await env.run(parts={ScrapePart.metadata}, use_cache=cache)
    assert (await _meta(repo)).source_urls.get("javbus") == page
