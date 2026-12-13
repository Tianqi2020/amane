"""ORGANIZE 的落盘前确认: 影片 / 演员 / 封面等还有待审项时不整理, 处理完或关掉该类别后放行."""

from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest
from sqlmodel import col, select

from amane.config import HotSettings, NfoConfig
from amane.db.models import (
    Actor,
    ActorFieldReviewKind,
    ImageReviewKind,
    MediaFileStatus,
    NfoFieldReview,
    NfoReviewStatus,
)
from amane.db.repos import ActorFieldReviewDraft, ImageFinding
from amane.enums import MetadataField
from amane.handlers import OrganizeHandler, OrganizePayload
from amane.media import ResourceStore
from amane.observability.models import OrganizeConflictReason

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.net.http import WebClient

NUMBER = "AIAV-001"


async def _setup(repo: Repository, tmp_path: Path, **meta_fields) -> tuple[int, int, int, Path]:
    """返回 (库 id, 影片 id, 文件 id, 视频路径); 视频在库里的 inbox 下, 整理会把它挪进番号文件夹."""
    root = tmp_path / "lib"
    root.mkdir()
    lib = await repo.create_library(name="lib", path=str(root), write_nfo=False, copy_resources=[])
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
    assert "nfo_field" in conflict.detail and "image" in conflict.detail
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
    result = await _run(repo, resource_store, lib_id, media_id, NfoConfig(gate_kinds=["image"]))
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
async def test_actor_review_blocks_the_actors_film(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    lib_id, _, media_id, video = await _setup(repo, tmp_path, actors=["甲"])
    async with repo._session() as session:
        actor_id = (await session.exec(select(Actor.id).where(col(Actor.name) == "甲"))).one()
    assert actor_id is not None
    await repo.replace_actor_field_reviews(
        actor_id,
        [ActorFieldReviewDraft("birthday", ActorFieldReviewKind.CONFLICT, {"1990-01-01": ["a"]}, None, "分歧")],
    )
    result = await _run(repo, resource_store, lib_id, media_id)
    assert (result.organized, result.conflicts[0].reason) == (0, OrganizeConflictReason.unresolved_reviews)
    assert video.exists()
