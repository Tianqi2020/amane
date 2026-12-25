"""(fork) 图片步没做完 (整步出错 / 单张写不成): 库里原有图片字段保持, 排一次只重做图片, 任务记「完成但有问题」."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from amane import task_issues
from amane.handlers import ScrapePayload
from amane.handlers.models import ScrapePart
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
    result = await env.handler.handle(ScrapePayload(number="MIDV-123", content_type=ContentType.CENSORED))

    assert result.success
    after = await _meta(repo)
    assert after.thumb_urls == before.thumb_urls and after.poster_urls == before.poster_urls
    assert result.retry is not None and result.retry.network and result.retry.payload is not None
    redo = ScrapePayload.model_validate(result.retry.payload)
    assert redo.parts == {ScrapePart.images} and redo.no_organize and not redo.legacy_nfo
    _new_task()
    payload = ScrapePayload(number="MIDV-123", content_type=ContentType.CENSORED)
    collected = await task_issues.run_collecting(env.handler, payload)
    assert any(w.step.startswith("图片没") for w in collected.warnings)  # 任务结果里看得出图片没做完
