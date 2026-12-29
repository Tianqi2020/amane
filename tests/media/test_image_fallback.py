"""(fork) 在用的图下到之后才认出是坏图: 排只重做图片的任务, 按候选顺序改下后一张. 网址与名字全部虚构."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from PIL import Image

from amane.aggregate.actor_avatar import order_avatars
from amane.config import HotSettings
from amane.db.models import Actor, Resource, TaskStatus, TaskType
from amane.db.repository import Repository
from amane.enums import ActorField, DownloadableResource
from amane.handlers.actor_image_retry import retry_missing_avatars
from amane.media import ResourceStore, materialize_images
from amane.media.image_fallback import queue_image_fallbacks
from amane.media.resource_store import META_BROKEN, META_PLACEHOLDER
from amane.parsing import ContentType

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncEngine

    from amane.net.http import WebClient

KINDS = {DownloadableResource.thumb, DownloadableResource.poster, DownloadableResource.extrafanart}
A, B, C = (f"https://img.example.test/{name}.jpg" for name in "abc")


@pytest_asyncio.fixture
async def stores(tmp_path: Path, resource_engine: AsyncEngine) -> AsyncGenerator[tuple[Repository, ResourceStore]]:
    """条目表与资源表在同一个库里 (与生产一致)."""
    yield Repository(resource_engine), ResourceStore(engine=resource_engine, base_dir=tmp_path / "resources")


class _Client:
    def __init__(self, size: tuple[int, int] = (800, 538), truncated: tuple[str, ...] = ()) -> None:
        self.size = size
        self.truncated = truncated
        """这些网址上的文件本身就不完整."""
        self.downloaded: list[str] = []

    async def head_info(self, url: str, **kwargs: object) -> None:
        return None

    async def download(self, url: str, dest: Path, **kwargs: object) -> bool:
        self.downloaded.append(url)
        dest.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", self.size, "blue").save(dest)
        if url in self.truncated:
            dest.write_bytes(dest.read_bytes()[: dest.stat().st_size // 2])
        return True


async def _row(store: ResourceStore, url: str, *, broken: bool = False, size: tuple[int, int] = (800, 538)) -> None:
    name = store.url_hash(url)
    path = store.data_dir / "resources" / name[:2] / f"{name}.jpg"
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, "red").save(path)
    mark = {META_PLACEHOLDER: {META_BROKEN: "truncated", "sha256": name}} if broken else {}
    async with store._session() as session:
        session.add(
            Resource(
                url=url, file_path=f"{name[:2]}/{name}.jpg", content_hash=name, size=path.stat().st_size, meta=mark
            )
        )
        await session.commit()


async def _queued(repo: Repository) -> list[str]:
    tasks = await repo.list_tasks(statuses=(TaskStatus.QUEUED,), task_types=(TaskType.SCRAPE,), limit=100)
    assert all(t.payload["parts"] == ["images"] and t.payload["no_organize"] for t in tasks)
    return sorted(t.payload["number"] for t in tasks)


@pytest.mark.asyncio
async def test_broken_first_cover_is_queued_and_the_next_candidate_downloaded(
    stores: tuple[Repository, ResourceStore], tmp_path: Path
) -> None:
    repo, resource_store = stores
    await _row(resource_store, A, broken=True)
    await repo.upsert_metadata("ZZZ-001", thumb_urls=[A, B, C])

    assert await queue_image_fallbacks(repo, resource_store, KINDS, retry_days=30) == 1
    assert await _queued(repo) == ["ZZZ-001"]

    client = _Client(truncated=(A,))
    out = await materialize_images(
        [],
        [A, B, C],
        [],
        resource_store,
        cast("WebClient", client),
        HotSettings(),
        tmp_path,
        content_type=ContentType.CENSORED,
        revalidate_remote=False,
    )
    assert out.thumb_urls[0] == B and not out.cover_missing
    assert C not in client.downloaded


@pytest.mark.asyncio
async def test_same_candidates_are_queued_once(stores: tuple[Repository, ResourceStore]) -> None:
    repo, resource_store = stores
    await _row(resource_store, A, broken=True)
    await repo.upsert_metadata("ZZZ-001", thumb_urls=[A, B])
    assert await queue_image_fallbacks(repo, resource_store, KINDS, retry_days=30) == 1
    task = await repo.claim_next_task()
    assert task is not None and task.id is not None
    assert await repo.complete_task(task.id)
    assert await queue_image_fallbacks(repo, resource_store, KINDS, retry_days=30) == 0
    await repo.upsert_metadata("ZZZ-001", thumb_urls=[A, B, C])  # 来了新候选: 再排
    assert await queue_image_fallbacks(repo, resource_store, KINDS, retry_days=30) == 1


@pytest.mark.asyncio
async def test_only_items_with_something_left_to_try_are_queued(stores: tuple[Repository, ResourceStore]) -> None:
    repo, resource_store = stores
    for url in (A, "https://img.example.test/bad2.jpg"):
        await _row(resource_store, url, broken=True)
    await _row(resource_store, C)
    await repo.upsert_metadata("EXHAUSTED-1", thumb_urls=[A, "https://img.example.test/bad2.jpg"])
    await repo.upsert_metadata("GOOD-1", thumb_urls=[C, B])
    await repo.upsert_metadata("POSTER-1", thumb_urls=[C], poster_urls=[A, C])  # 后面的已经下到: 换到首位
    await repo.upsert_metadata("STILLS-1", thumb_urls=[C], extrafanart_urls={"x": [A], "y": [B]})
    await repo.upsert_metadata("OFF-1", trailer_urls=[A, B])  # 没开预告片下载

    await queue_image_fallbacks(repo, resource_store, KINDS, retry_days=30)

    assert await _queued(repo) == ["POSTER-1", "STILLS-1"]


@pytest.mark.asyncio
async def test_broken_avatar_is_ordered_last(stores: tuple[Repository, ResourceStore]) -> None:
    _, resource_store = stores
    await _row(resource_store, A, broken=True)
    assert await order_avatars([A, B], resource_store) == [B, A]


@pytest.mark.asyncio
@pytest.mark.parametrize("on_hand", [True, False], ids=["downloaded_already", "never_downloaded"])
async def test_broken_avatar_falls_back_to_the_next_candidate(
    stores: tuple[Repository, ResourceStore], on_hand: bool
) -> None:
    repo, resource_store = stores
    await _row(resource_store, A, broken=True, size=(400, 600))
    if on_hand:
        await _row(resource_store, B, size=(400, 600))
    async with repo._write_session() as session:
        actor = Actor(name="架空甲子", image_urls=[A, B], locked_fields=[])
        session.add(actor)
        await session.commit()
        actor_id = actor.id
    assert actor_id is not None and str(ActorField.IMAGE_URLS) not in actor.locked_fields
    client = _Client(size=(400, 600))

    async def history(url: str) -> list[dict[str, object]]:
        return []

    await retry_missing_avatars(
        repo, resource_store, cast("WebClient", client), HotSettings(), history=history, sleep=AsyncMock()
    )

    assert client.downloaded == ([] if on_hand else [B])
    updated = await repo.get_actor(actor_id)
    assert updated is not None and updated.image_urls == [B, A]


@pytest.mark.asyncio
async def test_every_affected_film_is_queued_at_once(stores: tuple[Repository, ResourceStore]) -> None:
    repo, resource_store = stores
    await _row(resource_store, A, broken=True)
    for index in range(205):
        await repo.upsert_metadata(f"ZZZ-{index:03d}", thumb_urls=[A, B])

    assert await queue_image_fallbacks(repo, resource_store, KINDS, retry_days=30) == 205


@pytest.mark.asyncio
async def test_films_whose_redo_would_ask_javdb_are_left_alone(stores: tuple[Repository, ResourceStore]) -> None:
    """重做图片会向 javdb 发请求的不排; javdb 的图别处下到后再查到就排."""
    repo, resource_store = stores
    javdb = "https://c0.jdbstatic.com/covers/zz/zzzz.jpg"
    await _row(resource_store, A, broken=True)
    await repo.upsert_metadata("ZZZ-001", thumb_urls=[A, javdb])
    assert await queue_image_fallbacks(repo, resource_store, KINDS, retry_days=30) == 0
    assert await _queued(repo) == []

    await _row(resource_store, javdb)
    assert await queue_image_fallbacks(repo, resource_store, KINDS, retry_days=30) == 1


@pytest.mark.asyncio
async def test_a_record_past_its_lifetime_is_queued_again(stores: tuple[Repository, ResourceStore]) -> None:
    """一时下不到 (任务出错、排队被清空) 的不是永远不排: 过了有效期再排一次."""
    repo, resource_store = stores
    await _row(resource_store, A, broken=True)
    await repo.upsert_metadata("ZZZ-001", thumb_urls=[A, B])

    async def run(now: float, days: int = 30) -> int:
        queued = await queue_image_fallbacks(repo, resource_store, KINDS, retry_days=days, now=now)
        while (task := await repo.claim_next_task()) is not None and task.id is not None:
            assert await repo.fail_task(task.id, "503")
        return queued

    day = 86400.0
    assert await run(1000 * day) == 1
    assert await run(1029 * day) == 0
    assert await run(1031 * day) == 1
    assert await run(1032 * day) == 0  # 重排后从这次起重新计时
    assert await run(1035 * day, days=3) == 1
