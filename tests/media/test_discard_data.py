"""(fork) 弃置片在项目数据目录里的文件: 弃置时挪进数据目录下的 ``discarded/``, 取消弃置时挪回, 启动迁移幂等."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.discard import DiscardRecord
from amane.media import ResourceStore
from amane.media.discard_data import (
    discard_film_resources,
    film_resource_refs,
    migrate_discarded_resources,
    restore_film_resources,
)
from amane.media.resource_store import DISCARDED_DIRNAME, RESOURCE_URL_PREFIX

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.models import Metadata
    from amane.db.repository import Repository

COVER = "https://img.example/cover.jpg"
POSTER = "https://img.example/poster.jpg"
STILL = "https://img.example/still1.jpg"
TRAILER = "https://img.example/trailer.mp4"


async def _seed_resource(store: ResourceStore, url: str, data: bytes) -> None:
    async def producer(dest: Path) -> bool:
        dest.write_bytes(data)
        return True

    # 派生资源接口只要 locator 与产出; 这里直接借它落一份「已下载」的行与文件, locator 当 URL 用
    res = await store.acquire_derived(url, "seed", "x", producer)
    assert res is not None


async def _film(repo: Repository, number: str = "DSC-001", **extra: object) -> Metadata:
    meta = await repo.upsert_metadata(
        number=number,
        thumb_urls=[COVER],
        poster_urls=[POSTER],
        trailer_urls=[TRAILER],
        extrafanart_urls={"dmm": [STILL]},
        **extra,  # type: ignore[arg-type]
    )
    assert meta.id is not None
    return meta


async def _gone(repo: Repository, number: str = "DSC-001") -> Metadata:
    """弃置状态已落库的片 (``discard_film_resources`` 在弃置落库之后调用)."""
    meta = await _film(repo, number)
    assert meta.id is not None
    discarded = await repo.apply_metadata_discard(meta.id, DiscardRecord(), [])
    assert discarded is not None
    return discarded


async def _put(store: ResourceStore, url: str, data: bytes) -> Path:
    """在资源表里登记 ``url`` 并落一份文件 (走 ``acquire_derived`` 的落盘通道, 再把行的 url 改成要的值)."""
    from sqlmodel import select

    from amane.db.models import Resource

    await _seed_resource(store, url, data)
    locator = (await store.list_all())[-1].url
    async with store._write_session() as session:
        row = (await session.exec(select(Resource).where(Resource.url == locator))).first()
        assert row is not None
        row.url = url
        session.add(row)
        await session.commit()
    found = await store.get_by_url(url)
    assert found is not None
    return store.full_path(found)


def test_film_refs_cover_all_image_and_trailer_fields() -> None:
    from amane.db.models import Metadata

    meta = Metadata(
        number="X-1",
        thumb_urls=[COVER],
        poster_urls=[POSTER, f"{RESOURCE_URL_PREFIX}/0123456789abcdef"],
        trailer_urls=[TRAILER],
        extrafanart_urls={"dmm": [STILL], "javbus": ["https://img.example/still2.jpg"]},
    )

    refs = film_resource_refs(meta)

    assert {COVER, POSTER, TRAILER, STILL, "https://img.example/still2.jpg"} <= set(refs)
    assert f"{RESOURCE_URL_PREFIX}/0123456789abcdef" in refs
    assert len(refs) == len(set(refs))


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_moves_files_and_rewrites_records(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    meta = await _gone(repo)
    cover = await _put(resource_store, COVER, b"cover-bytes")
    trailer = await _put(resource_store, TRAILER, b"trailer-bytes")
    assert cover.is_file() and trailer.is_file()

    report = await discard_film_resources(repo, resource_store, meta)

    assert report.moved == 2
    moved_cover = await resource_store.get_by_url(COVER)
    assert moved_cover is not None
    new_path = resource_store.full_path(moved_cover)
    assert moved_cover.file_path.startswith(f"{DISCARDED_DIRNAME}/")
    assert new_path.is_file() and new_path.read_bytes() == b"cover-bytes"
    assert new_path.is_relative_to(tmp_path / DISCARDED_DIRNAME)
    assert not cover.exists() and not trailer.exists()
    # 相对结构不变: discarded/resources/<分片>/<文件>
    assert new_path.relative_to(tmp_path / DISCARDED_DIRNAME / "resources") == cover.relative_to(tmp_path / "resources")
    # 照常能按 URL 取到, 按 hash 也找得到
    assert await resource_store.resolve(COVER) == new_path
    found = await resource_store.get_by_url_hash(new_path.stem)
    assert found is not None and found[1] == new_path


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_moves_super_resolution_product(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    meta = await _gone(repo)
    await _put(resource_store, POSTER, b"small")
    row = await resource_store.get_by_url(POSTER)
    assert row is not None

    async def produce(src: Path, out: Path) -> bool:
        out.write_bytes(b"upscaled-bytes")
        return True

    await resource_store.upscale_in_place(row, {"tool": "x", "scale": 2, "output_format": "jpg"}, produce)
    before = await resource_store.get_by_url(POSTER)
    assert before is not None
    old_product = resource_store.sr_path(before)
    assert old_product is not None

    await discard_film_resources(repo, resource_store, meta)

    after = await resource_store.get_by_url(POSTER)
    assert after is not None
    product = resource_store.sr_path(after)
    assert product is not None and product.read_bytes() == b"upscaled-bytes"
    assert product.is_relative_to(tmp_path / DISCARDED_DIRNAME / "resources-sr")
    assert not old_product.exists()
    assert resource_store.served(after)[0] == product

    await restore_film_resources(repo, resource_store, meta)

    back = await resource_store.get_by_url(POSTER)
    assert back is not None
    assert resource_store.sr_path(back) == old_product and old_product.read_bytes() == b"upscaled-bytes"


@pytest.mark.asyncio(loop_scope="function")
async def test_shared_resource_stays_when_another_film_uses_it(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    gone = await _gone(repo, "DSC-001")
    await repo.upsert_metadata(number="DSC-001", variant="2009", thumb_urls=[COVER])  # 另一个版本的片共用封面
    cover = await _put(resource_store, COVER, b"shared")
    trailer = await _put(resource_store, TRAILER, b"own")

    report = await discard_film_resources(repo, resource_store, gone)

    assert report.moved == 1 and report.shared == 1
    assert cover.is_file()  # 别的片还在用的不动
    assert not trailer.exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_restore_moves_everything_back(repo: Repository, resource_store: ResourceStore, tmp_path: Path) -> None:
    meta = await _gone(repo)
    cover = await _put(resource_store, COVER, b"cover-bytes")
    await discard_film_resources(repo, resource_store, meta)

    report = await restore_film_resources(repo, resource_store, meta)

    assert report.restored == 1
    row = await resource_store.get_by_url(COVER)
    assert row is not None and not row.file_path.startswith(f"{DISCARDED_DIRNAME}/")
    assert resource_store.full_path(row) == cover and cover.read_bytes() == b"cover-bytes"
    assert not (tmp_path / DISCARDED_DIRNAME / "resources").exists() or not any(
        p.is_file() for p in (tmp_path / DISCARDED_DIRNAME).rglob("*")
    )


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_is_idempotent_and_ignores_missing_files(repo: Repository, resource_store: ResourceStore) -> None:
    meta = await _gone(repo)
    await _put(resource_store, COVER, b"c")

    first = await discard_film_resources(repo, resource_store, meta)
    second = await discard_film_resources(repo, resource_store, meta)

    assert first.moved == 1 and second.moved == 0  # 第二遍没有要挪的; 没有记录的链接 (预告片等) 不算错


@pytest.mark.asyncio(loop_scope="function")
async def test_startup_migration_moves_existing_discarded_films_once(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    gone = await _gone(repo, "DSC-001")
    kept = await repo.upsert_metadata(number="KEP-001", thumb_urls=["https://img.example/kept.jpg"])
    assert gone.id is not None and kept.id is not None
    gone_cover = await _put(resource_store, COVER, b"g")
    kept_cover = await _put(resource_store, "https://img.example/kept.jpg", b"k")

    first = await migrate_discarded_resources(repo, resource_store)
    second = await migrate_discarded_resources(repo, resource_store)

    assert first.moved == 1 and first.films == 1
    assert second.moved == 0
    assert not gone_cover.exists() and kept_cover.is_file()
    row = await resource_store.get_by_url(COVER)
    assert row is not None and row.file_path.startswith(f"{DISCARDED_DIRNAME}/")


@pytest.mark.asyncio(loop_scope="function")
async def test_startup_migration_pulls_back_files_a_live_film_uses(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """弃置片挪走的文件, 若后来被没弃置的片 (或演员) 引用, 启动对账时挪回去."""
    gone = await _gone(repo, "DSC-001")
    assert gone.id is not None
    cover = await _put(resource_store, COVER, b"g")
    await discard_film_resources(repo, resource_store, gone)
    assert not cover.exists()
    await repo.upsert_metadata(number="NEW-001", thumb_urls=[COVER])  # 没弃置的新片也用这张封面

    report = await migrate_discarded_resources(repo, resource_store)

    assert report.restored == 1
    assert cover.is_file()


@pytest.mark.asyncio(loop_scope="function")
async def test_startup_migration_repairs_row_after_interrupted_move(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """文件已挪到 discarded/ 但记录没改 (进程在两步之间被终止): 对账把记录改过去, 不重复挪."""
    gone = await _gone(repo, "DSC-001")
    assert gone.id is not None
    cover = await _put(resource_store, COVER, b"g")
    target = tmp_path / DISCARDED_DIRNAME / "resources" / cover.relative_to(tmp_path / "resources")
    target.parent.mkdir(parents=True)
    cover.replace(target)

    await migrate_discarded_resources(repo, resource_store)

    row = await resource_store.get_by_url(COVER)
    assert row is not None and row.file_path.startswith(f"{DISCARDED_DIRNAME}/")
    assert resource_store.full_path(row) == target and target.is_file()


def test_discarded_dir_is_a_protected_data_usage_class() -> None:
    """数据目录下的 ``discarded/`` 在数据管理里单独成一类, 不能被「其他数据」当普通目录清掉."""
    from amane.app.data_usage.models import POLICIES, DataUsageLevel, DataUsageType
    from amane.app.data_usage.scope import classify_data_name

    assert classify_data_name(DISCARDED_DIRNAME) is DataUsageType.DISCARDED_DATA
    assert POLICIES[DataUsageType.DISCARDED_DATA].level is DataUsageLevel.PROTECTED


def test_discarded_rows_are_never_counted_as_image_or_trailer_cache() -> None:
    from amane.app.data_usage.models import DataUsageType
    from amane.app.data_usage.scope import classify_resource
    from amane.db.models import Resource

    row = Resource(url="https://img.example/x.jpg", file_path="discarded/resources/ab/abc.jpg", mime_type="image/jpeg")

    assert classify_resource(row, {row.url}, set()) is DataUsageType.DISCARDED_DATA
    assert classify_resource(row, set(), set()) is DataUsageType.DISCARDED_DATA


@pytest.mark.parametrize("form", ["url", "internal"])
@pytest.mark.asyncio(loop_scope="function")
async def test_resource_used_by_an_actor_stays(repo: Repository, resource_store: ResourceStore, form: str) -> None:
    gone = await _gone(repo)
    cover = await _put(resource_store, COVER, b"shared-with-actor")
    ref = COVER if form == "url" else f"/api/resources/{ResourceStore.url_hash(COVER)}?v=1"
    await repo.upsert_metadata(number="ACT-001", actors=["演员乙"])
    actor = (await repo.list_actors(limit=10))[0]
    assert actor.id is not None
    await repo.update_actor(actor.id, image_urls=[ref])

    report = await discard_film_resources(repo, resource_store, gone)

    assert report.shared == 1 and cover.is_file()
