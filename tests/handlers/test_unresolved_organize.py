"""ORGANIZE 的落盘前确认: 影片 / 演员 / 封面等还有待审项时不整理, 处理完或关掉该类别后放行."""

from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest
from sqlmodel import select

from amane.config import HotSettings, NfoConfig, ScrapingConfig
from amane.db.models import (
    Actor,
    ActorFieldReviewKind,
    ImageReviewKind,
    ImageReviewResolution,
    MediaFileStatus,
    NfoFieldReview,
    NfoReviewStatus,
)
from amane.db.repos import ActorFieldReviewDraft, ImageFinding
from amane.enums import MetadataField
from amane.handlers import OrganizeHandler, OrganizePayload
from amane.media import ResourceStore
from amane.observability.models import OrganizeConflictReason
from tests.helpers import NUMBER_ONLY_TEMPLATE

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.net.http import WebClient

NUMBER = "AIAV-001"


async def _setup(repo: Repository, tmp_path: Path, **meta_fields) -> tuple[int, int, int, Path]:
    """返回 (库 id, 影片 id, 文件 id, 视频路径); 视频在库里的 inbox 下, 整理会把它挪进番号文件夹."""
    root = tmp_path / "lib"
    root.mkdir()
    lib = await repo.create_library(
        video_template=NUMBER_ONLY_TEMPLATE, name="lib", path=str(root), write_nfo=False, copy_resources=[]
    )
    assert lib.id is not None
    meta = await repo.upsert_metadata(number=NUMBER, **meta_fields)
    assert meta.id is not None
    video = root / "inbox" / f"{NUMBER}.mp4"
    video.parent.mkdir()
    video.write_bytes(b"v")
    media = await repo.create_media_file(
        lib.id, path=str(video), number=NUMBER, status=MediaFileStatus.SCRAPED, metadata_id=meta.id
    )
    assert media.id is not None
    return lib.id, meta.id, media.id, video


async def _run(repo: Repository, store: ResourceStore, lib_id: int, media_id: int, nfo: NfoConfig | None = None):
    handler = OrganizeHandler(repo, HotSettings(nfo=nfo or NfoConfig()), store, cast("WebClient", None))
    result = await handler.handle(OrganizePayload(library_id=lib_id, media_file_ids=[media_id]))
    assert result.success is True and result.result is not None
    return result.result


async def _pending_nfo_review(repo: Repository, meta_id: int) -> None:
    await repo.replace_nfo_reviews(
        meta_id,
        [
            NfoFieldReview(
                metadata_id=0,
                field=MetadataField.TITLE,
                status=NfoReviewStatus.PENDING,
                nfo_value="a",
                online_value="b",
            )
        ],
    )


@pytest.mark.asyncio(loop_scope="function")
async def test_no_unresolved_organizes_as_usual(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    lib_id, _, media_id, video = await _setup(repo, tmp_path)
    result = await _run(repo, resource_store, lib_id, media_id)
    assert (result.organized, result.conflicted) == (1, 0)
    assert not video.exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_unresolved_holds_file(repo: Repository, resource_store: ResourceStore, tmp_path: Path) -> None:
    lib_id, meta_id, media_id, video = await _setup(repo, tmp_path)
    await _pending_nfo_review(repo, meta_id)
    await repo.replace_image_reviews(
        meta_id,
        [ImageFinding(ImageReviewKind.LOW_RESOLUTION, "低清", [{"url": "u", "role": "primary"}])],
        checked=[ImageReviewKind.LOW_RESOLUTION],
    )
    result = await _run(repo, resource_store, lib_id, media_id)
    assert (result.organized, result.conflicted) == (0, 1)
    conflict = result.conflicts[0]
    assert (conflict.reason, conflict.path) == (OrganizeConflictReason.unresolved_reviews, str(video))
    assert "NFO 字段冲突×1" in conflict.detail and "封面待审×1" in conflict.detail
    # 不移动, 不写 NFO, 不放图片.
    media = await repo.get_media_file(media_id)
    assert media is not None and media.path == str(video)
    assert sorted(p.name for p in video.parent.iterdir()) == [video.name]
    assert [p.name for p in video.parent.parent.iterdir()] == ["inbox"]


@pytest.mark.asyncio(loop_scope="function")
async def test_gate_kind_removed_lets_file_through(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    lib_id, meta_id, media_id, video = await _setup(repo, tmp_path)
    await _pending_nfo_review(repo, meta_id)
    result = await _run(repo, resource_store, lib_id, media_id, NfoConfig(gate_disabled_kinds=["nfo_field"]))
    assert (result.organized, result.conflicted) == (1, 0)
    assert not video.exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_resolved_review_releases_file(repo: Repository, resource_store: ResourceStore, tmp_path: Path) -> None:
    lib_id, meta_id, media_id, _ = await _setup(repo, tmp_path)
    await _pending_nfo_review(repo, meta_id)
    assert (await _run(repo, resource_store, lib_id, media_id)).conflicted == 1
    await repo.replace_nfo_reviews(meta_id, [])  # 人工处理完, 待审行不在了
    assert (await _run(repo, resource_store, lib_id, media_id)).organized == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_manual_release_lets_file_through_until_new_item(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """人工放行后整理放行; 放行后又出现新的未决项就照样搁置."""
    lib_id, meta_id, media_id, video = await _setup(repo, tmp_path)
    await _pending_nfo_review(repo, meta_id)
    assert (await repo.release_organize_gate([meta_id], None, "ok"))[0] == [meta_id]
    await repo.replace_image_reviews(
        meta_id,
        [ImageFinding(ImageReviewKind.LOW_RESOLUTION, "低清", [{"url": "u", "site": "d", "role": "primary"}])],
        checked=[ImageReviewKind.LOW_RESOLUTION],
    )
    blocked = await _run(repo, resource_store, lib_id, media_id)
    assert blocked.conflicted == 1 and video.exists()
    await repo.release_organize_gate([meta_id], None)
    assert (await _run(repo, resource_store, lib_id, media_id)).organized == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_unscraped_actor_blocks_the_actors_film(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    lib_id, _, media_id, video = await _setup(repo, tmp_path, actors=["甲"])  # 演员还没刮削过
    result = await _run(repo, resource_store, lib_id, media_id)
    assert (result.organized, result.conflicts[0].reason) == (0, OrganizeConflictReason.unresolved_reviews)
    assert video.exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_field_conflict_does_not_block_organize(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """演员字段冲突 (生日 / 身高 / 三围) 不挡落盘: 整理不写这些字段, 只有推送演员资料才写; 待审行仍在."""
    lib_id, _, media_id, video = await _setup(repo, tmp_path, actors=["甲"])
    async with repo._write_session() as session:
        actor = (await session.exec(select(Actor))).one()
        actor.last_scraped_at = datetime.now(UTC)
        session.add(actor)
        await session.commit()
        actor_id = actor.id
    assert actor_id is not None
    await repo.replace_actor_field_reviews(
        actor_id,
        [ActorFieldReviewDraft("birthday", ActorFieldReviewKind.CONFLICT, {"1990-01-01": ["a"]}, None, "分歧")],
    )
    assert (await _run(repo, resource_store, lib_id, media_id)).organized == 1
    assert not video.exists()
    assert [r.field for r in await repo.list_actor_field_reviews(actor_id=actor_id)] == ["birthday"]


async def _second_film(repo: Repository, lib_id: int, root: Path, number: str) -> tuple[int, int]:
    meta = await repo.upsert_metadata(number=number)
    assert meta.id is not None
    video = root / "inbox" / f"{number}.mp4"
    video.write_bytes(b"v")
    media = await repo.create_media_file(
        lib_id, path=str(video), number=number, status=MediaFileStatus.SCRAPED, metadata_id=meta.id
    )
    assert media.id is not None
    return meta.id, media.id


@pytest.mark.asyncio(loop_scope="function")
async def test_unresolved_appearing_mid_batch_blocks_later_files(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """未决项按每个文件开始前现查: 整理途中 (别的线程刮削) 新记下的待审能挡住批里后面的文件."""
    lib_id, _, media_a, video_a = await _setup(repo, tmp_path)
    meta_b, media_b = await _second_film(repo, lib_id, video_a.parent.parent, "AIAV-002")
    original = repo.unresolved_items
    calls = 0

    async def spy(ids, kinds=None):
        nonlocal calls
        calls += 1
        found = await original(ids, kinds)
        if calls == 1:  # 第一个文件检查完后, 第二部片冒出一条待审
            await _pending_nfo_review(repo, meta_b)
        return found

    monkeypatch.setattr(repo, "unresolved_items", spy)
    handler = OrganizeHandler(repo, HotSettings(), resource_store, cast("WebClient", None))
    result = await handler.handle(OrganizePayload(library_id=lib_id, media_file_ids=[media_a, media_b]))
    assert result.success is True and result.result is not None
    assert (result.result.organized, result.result.conflicted) == (1, 1)
    assert not video_a.exists() and (video_a.parent / "AIAV-002.mp4").exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_every_file_of_the_film_is_held_including_copies(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """同一部片的多段 / 副本文件都挡 (门槛按影片判, 不按文件)."""
    lib_id, meta_id, media_a, video_a = await _setup(repo, tmp_path)
    video_b = video_a.parent / "AIAV-001-CD2.mp4"
    video_b.write_bytes(b"v")
    media_b = await repo.create_media_file(
        lib_id, path=str(video_b), number=NUMBER, status=MediaFileStatus.SCRAPED, metadata_id=meta_id
    )
    assert media_b.id is not None
    await _pending_nfo_review(repo, meta_id)
    handler = OrganizeHandler(repo, HotSettings(), resource_store, cast("WebClient", None))
    out = await handler.handle(OrganizePayload(library_id=lib_id, media_file_ids=[media_a, media_b.id]))
    assert out.result is not None and (out.result.organized, out.result.conflicted) == (0, 2)
    assert video_a.exists() and video_b.exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_settings_are_read_per_file(repo: Repository, resource_store: ResourceStore, tmp_path: Path) -> None:
    """类别筛选用每个文件开始时的当前设置: 中途关掉某类, 后面的文件放行."""
    lib_id, meta_a, media_a, video_a = await _setup(repo, tmp_path)
    meta_b, media_b = await _second_film(repo, lib_id, video_a.parent.parent, "AIAV-002")
    assert meta_a is not None
    await _pending_nfo_review(repo, meta_b)
    # 第一个文件被挪走之后, 设置里关掉「NFO 字段冲突」这一类 (模拟整理途中用户改了设置)
    default, relaxed = HotSettings(), HotSettings(nfo=NfoConfig(gate_disabled_kinds=["nfo_field"]))
    handler = OrganizeHandler(repo, default, resource_store, cast("WebClient", None))
    handler._hot = lambda: default if video_a.exists() else relaxed  # type: ignore[method-assign]
    out = await handler.handle(OrganizePayload(library_id=lib_id, media_file_ids=[media_a, media_b]))
    assert out.result is not None and (out.result.organized, out.result.conflicted) == (2, 0)


@pytest.mark.asyncio(loop_scope="function")
async def test_unscraped_actor_holds_until_scraped(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    lib_id, _, media_id, video = await _setup(repo, tmp_path, actors=["甲"])
    result = await _run(repo, resource_store, lib_id, media_id)
    assert result.conflicted == 1 and "演员资料未刮削×1" in result.conflicts[0].detail
    async with repo._write_session() as session:
        actor = (await session.exec(select(Actor))).one()
        actor.last_scraped_at = datetime.now(UTC)
        session.add(actor)
        await session.commit()
    assert (await _run(repo, resource_store, lib_id, media_id)).organized == 1
    assert not video.exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_keep_local_choice_organizes_with_keep_existing_images(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """封面待审里选了「保留本地图」: 这部片整理时按「保留已有图片」处理, 即使全局设置是替换."""
    lib_id, meta_id, media_id, _ = await _setup(repo, tmp_path)
    await repo.replace_image_reviews(
        meta_id,
        [ImageFinding(ImageReviewKind.LOCAL_DIFFERS, "r", [{"url": "u", "role": "primary"}])],
        checked=[ImageReviewKind.LOCAL_DIFFERS],
    )
    review = (await repo.page_image_reviews(offset=0, limit=10))[0][0].review
    assert review.id is not None
    await repo.settle_image_review(review.id, ImageReviewResolution.KEEP_LOCAL)
    seen: list[bool] = []
    original = OrganizeHandler._place_and_commit

    async def spy(self, *args, **kwargs):
        seen.append(kwargs["hot"].scraping.keep_existing_images)
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(OrganizeHandler, "_place_and_commit", spy)
    handler = OrganizeHandler(
        repo,
        HotSettings(scraping=ScrapingConfig(keep_existing_images=False)),
        resource_store,
        cast("WebClient", None),
    )
    out = await handler.handle(OrganizePayload(library_id=lib_id, media_file_ids=[media_id]))
    assert out.result is not None and out.result.organized == 1
    assert seen == [True]


@pytest.mark.asyncio(loop_scope="function")
async def test_unverified_actor_review_is_only_a_hint(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """演员身份未核实只作提示: 默认配置 (gate_disabled_kinds 为空) 也不挡落盘; 演员字段冲突照挡."""
    lib_id, _, media_id, video = await _setup(repo, tmp_path, actors=["甲"])
    async with repo._write_session() as session:
        actor = (await session.exec(select(Actor))).one()
        actor.last_scraped_at = datetime.now(UTC)
        session.add(actor)
        await session.commit()
        actor_id = actor.id
    assert actor_id is not None
    await repo.replace_actor_field_reviews(
        actor_id,
        [ActorFieldReviewDraft("source:javdb", ActorFieldReviewKind.UNVERIFIED, {}, None, "页面主名不是这个演员")],
    )
    assert (await _run(repo, resource_store, lib_id, media_id)).organized == 1
    assert not video.exists()  # 已挪进番号文件夹
    # 待审行仍在, 作提示
    assert [r.field for r in await repo.list_actor_field_reviews(actor_id=actor_id)] == ["source:javdb"]


def test_enabled_kinds_never_includes_hint_kinds() -> None:
    from amane.db.models import UnresolvedKind
    from amane.handlers.unresolved import enabled_kinds

    assert UnresolvedKind.ACTOR_UNVERIFIED not in enabled_kinds(HotSettings())
    assert UnresolvedKind.ACTOR_FIELD not in enabled_kinds(HotSettings())  # 演员字段待审同样只作提示
    assert UnresolvedKind.ACTOR_UNSCRAPED in enabled_kinds(HotSettings())
    assert UnresolvedKind.ACTOR_UNVERIFIED not in enabled_kinds(HotSettings(nfo=NfoConfig(gate_disabled_kinds=[])))
