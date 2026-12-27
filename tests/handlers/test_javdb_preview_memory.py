"""(fork) javdb 预告的「问过、没有」记忆要跨刮削生效: 第一次写进库, 第二次刮削 (快照重新生成) 不再请求."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

import pytest

from amane.handlers import ScrapeHandler, ScrapePayload
from amane.parsing import ContentType
from tests.aggregate.moon_data import NUMBER, with_extras, yonaka
from tests.handlers.sandbox_support import Factory, hot

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore

JAVDB = "javdb"


@pytest.mark.asyncio
async def test_second_scrape_does_not_ask_javdb_again(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []

    async def preview_trailer(detail_url: str) -> tuple[str | None, str]:
        asked.append(detail_url)
        return None, "no_preview_box"

    async def images_step(*_args: object, javdb_preview: Any, **_kwargs: object) -> None:
        # 图片步里别的来源都没有预告时走到的那一步; 之后让图片步失败, 不下任何东西
        assert await javdb_preview() is None
        raise RuntimeError("stop after the preview step")

    monkeypatch.setattr("amane.handlers.scrape.materialize_images", images_step)
    factory = Factory({JAVDB: with_extras(yonaka(), JAVDB)})
    monkeypatch.setattr(factory.sites[JAVDB], "preview_trailer", preview_trailer, raising=False)
    handler = ScrapeHandler(
        repo=repo,
        factory=factory,
        resource_store=resource_store,
        pipeline_config=hot([JAVDB]),
        translator=None,
        web_client=cast(Any, object()),
    )
    payload = ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, no_organize=True)

    for _ in range(3):
        assert (await handler.handle(payload)).success

    assert asked == ["http://javdb/x"]

    # 用户要求重取图片: 不沿用「没有」, 再问一次
    again = payload.model_copy(update={"refetch_images": True})
    assert (await handler.handle(again)).success
    assert asked == ["http://javdb/x"] * 2
    stored = await repo.get_metadata_by_number(NUMBER, "")
    assert stored is not None and stored.raw["javdb"]["_preview"]["reason"] == "no_preview_box"
