"""ORGANIZE 的身份待审: 待审的文件不整理, 已排队的任务也被拦; 确认后放行."""

from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest

from amane.config import HotSettings
from amane.db.models import IdentityResolution, IdentityVerdict, MediaFileStatus
from amane.handlers import OrganizeHandler, OrganizePayload
from amane.observability.models import OrganizeConflictReason
from tests.helpers import NUMBER_ONLY_TEMPLATE

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore
    from amane.net.http import WebClient

NUMBER = "AIAV-001"


async def _setup(repo: Repository, tmp_path: Path) -> tuple[int, int, int, Path]:
    root = tmp_path / "lib"
    video = root / f"{NUMBER}.mp4"
    root.mkdir()
    video.write_bytes(b"v")
    lib = await repo.create_library(video_template=NUMBER_ONLY_TEMPLATE, name="t", path=str(root))
    metadata = await repo.upsert_metadata(number=NUMBER, title="标题")
    assert lib.id is not None and metadata.id is not None
    media = await repo.create_media_file(
        lib.id, path=str(video), number=NUMBER, status=MediaFileStatus.SCRAPED, metadata_id=metadata.id
    )
    assert media.id is not None
    return lib.id, metadata.id, media.id, video


async def _run(repo: Repository, store: ResourceStore, lib_id: int, media_id: int):
    handler = OrganizeHandler(repo, HotSettings(), store, cast("WebClient", object()))
    result = await handler.handle(OrganizePayload(library_id=lib_id, media_file_ids=[media_id]))
    assert result.success is True and result.result is not None
    return result.result


@pytest.mark.asyncio(loop_scope="function")
async def test_pending_identity_holds_then_confirm_releases(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    lib_id, meta_id, media_id, video = await _setup(repo, tmp_path)
    review = await repo.hold_identity(
        media_id,
        meta_id,
        verdict=IdentityVerdict.UNAVAILABLE,
        confidence=None,
        reason="",
        file_duration=None,
        difference_reasons=["actors_disjoint"],
        differences=[],
    )
    assert review.id is not None

    result = await _run(repo, resource_store, lib_id, media_id)
    assert (result.organized, result.conflicted) == (0, 1)
    assert [c.reason for c in result.conflicts] == [OrganizeConflictReason.identity_unconfirmed]
    assert video.exists()
    held = await repo.get_media_file(media_id)
    assert held is not None and held.path == str(video)

    await repo.resolve_identity(review.id, IdentityResolution.CONFIRMED)
    result = await _run(repo, resource_store, lib_id, media_id)
    assert (result.organized, result.conflicted) == (1, 0)


@pytest.mark.asyncio(loop_scope="function")
async def test_no_review_organizes_as_usual(repo: Repository, resource_store: ResourceStore, tmp_path: Path) -> None:
    lib_id, _, media_id, _ = await _setup(repo, tmp_path)
    result = await _run(repo, resource_store, lib_id, media_id)
    assert (result.organized, result.conflicted) == (1, 0)
