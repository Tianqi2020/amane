"""(fork) 按列分批取引用 (``collect_live_resource_refs`` / ``list_refs``) 与整行取法结果相同: 清理任务按它删图, 漏一条就误删."""

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio
from PIL import Image
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel

from amane.db.models import Actor, Metadata
from amane.db.repository import Repository
from amane.handlers import file as file_handler
from amane.media import ResourceStore
from amane.media.archive_still import archive_refs
from amane.media.resource_store import RESOURCE_URL_PREFIX

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from pathlib import Path

STILL = "https://pics.dmm.co.jp/digital/video/abc00001/abc00001jp-1.jpg"


@pytest_asyncio.fixture
async def env(tmp_path: Path) -> AsyncGenerator[tuple[Repository, ResourceStore]]:
    engine = create_async_engine("sqlite+aiosqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    yield Repository(engine), ResourceStore(engine=engine, base_dir=tmp_path / "resources")
    await engine.dispose()


async def _by_whole_rows(repo: Repository) -> tuple[set[str], set[str]]:
    """改动前的取法: 整行分页读影片与演员."""
    urls: set[str] = set()
    hashes: set[str] = set()
    films, _total = await repo.list_metadata(limit=1000)
    for meta in films:
        for url in (*meta.poster_urls, *meta.thumb_urls, *meta.trailer_urls):
            file_handler.add_resource_ref(url, urls, hashes)
        for site_urls in meta.extrafanart_urls.values():
            for url in site_urls:
                file_handler.add_resource_ref(url, urls, hashes)
            urls.update(archive_refs(site_urls))
    for actor in await repo.list_actors(limit=1000):
        for url in actor.image_urls or []:
            file_handler.add_resource_ref(url, urls, hashes)
    return urls, hashes


@pytest.mark.asyncio
async def test_live_refs_match_whole_row_collection(env, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, _store = env
    monkeypatch.setattr(file_handler, "LIVE_REFS_PAGE", 2)  # 跨多批; 演员那边最后一批正好装满
    ids: list[int] = []
    for i in range(6):
        meta = await repo.upsert_metadata(
            f"ABC-{i:03d}",
            poster_urls=[f"https://img.example/poster{i}.jpg", f"{RESOURCE_URL_PREFIX}/{i:016x}?v=1", ""],
            thumb_urls=[f"https://img.example/thumb{i}.jpg"],
            trailer_urls=[f"https://img.example/trailer{i}.mp4"],
            extrafanart_urls={"dmm": [STILL.replace("-1.", f"-{i}.")], "javbus": [f"https://img.example/ef{i}.jpg"]},
        )
        assert meta.id is not None
        ids.append(meta.id)
    empty = await repo.upsert_metadata("ABC-100")
    assert empty.id is not None
    async with repo._write_session() as session:
        discarded = await session.get(Metadata, ids[-1])
        assert discarded is not None
        discarded.discarded_at = datetime.now(UTC)
        session.add(discarded)
        for i in range(4):
            images = [f"https://img.example/actor{i}.jpg", f"{RESOURCE_URL_PREFIX}/{100 + i:016x}"]
            session.add(Actor(name=f"演员{i}", image_urls=images if i else []))
        await session.commit()

    urls, hashes = await file_handler.collect_live_resource_refs(repo)

    assert (urls, hashes) == await _by_whole_rows(repo)
    for i in range(6):  # 含弃置的 ABC-005
        assert {f"https://img.example/{kind}{i}.jpg" for kind in ("poster", "thumb", "ef")} <= urls
        assert f"https://img.example/trailer{i}.mp4" in urls
        assert f"{i:016x}" in hashes
        assert set(archive_refs([STILL.replace("-1.", f"-{i}.")])) <= urls
    assert archive_refs([STILL])  # 样例地址确实带出存档资源键
    assert "https://img.example/actor3.jpg" in urls and f"{103:016x}" in hashes


@pytest.mark.asyncio
async def test_list_refs_matches_list_all(env) -> None:
    _repo, store = env

    async def producer(dest: Path) -> bool:
        Image.new("RGB", (8, 8), "blue").save(dest)
        return True

    assert await store.list_refs(page=2) == []
    for i in range(5):
        assert await store.acquire_derived(f"https://cdn.example/{i}.jpg", "crop", "seed", producer) is not None

    refs = await store.list_refs(page=2)

    rows = sorted(await store.list_all(), key=lambda r: r.id or 0)
    assert [(r.url, r.file_path, r.mime_type) for r in refs] == [(r.url, r.file_path, r.mime_type) for r in rows]


@pytest.mark.asyncio
async def test_list_all_pages_and_legacy_filter(env) -> None:
    """(Q248) ``list_all`` 分批读不漏行; ``list_legacy`` 与 ``has_legacy_marker`` 判定一致."""
    _repo, store = env

    async def producer(dest: Path) -> bool:
        Image.new("RGB", (8, 8), "blue").save(dest)
        return True

    marks: list[object] = [{"scale": 2}, {"file": "x.jpg"}, None, "1", {"file": None}, {}]
    for i, sr in enumerate(marks):
        url = f"https://cdn.example/{i}.jpg"
        res = await store.acquire_derived(url, "crop", "seed", producer)
        assert res is not None
        await store.patch_meta(res.url, set_={"sr": sr})

    rows = await store.list_all(page=2)
    assert len(rows) == len(marks) and len({r.url for r in rows}) == len(marks)
    legacy = {r.url for r in await store.list_legacy()}
    assert legacy == {r.url for r in rows if store.has_legacy_marker(r)}
    assert len(legacy) == 2  # {"scale": 2} 与 {}
