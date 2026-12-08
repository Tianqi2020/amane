"""MediaFile 实测画面大小与有效分辨率 (definition) 的落库口径."""

import pytest

from amane.db.repository import Repository
from amane.parsing import StereoFormat


@pytest.mark.asyncio
async def test_create_with_measured_size_wins_over_filename(repo: Repository) -> None:
    lib = await repo.create_library(name="t", path="/")
    assert lib.id is not None
    cases = [
        # (文件名, 宽, 高, 期望 definition)
        ("/v/A-1-720p.mp4", 3840, 2160, "4K"),
        ("/v/A-2-4K.mp4", 1280, 720, "720p"),
        ("/v/A-3-1080p.mp4", None, None, "1080p"),
        ("/v/A-4.mp4", None, None, None),
        ("/v/A-5-1080p.mp4", 0, 0, "1080p"),
    ]
    for path, width, height, expected in cases:
        media = await repo.create_media_file(library_id=lib.id, path=path, video_width=width, video_height=height)
        assert media.definition == expected, path


@pytest.mark.asyncio
async def test_path_change_keeps_measured_tier(repo: Repository) -> None:
    lib = await repo.create_library(name="t", path="/")
    assert lib.id is not None
    measured = await repo.create_media_file(
        library_id=lib.id, path="/v/A-1.mp4", video_width=1920, video_height=1080, video_frame_rate=29.97
    )
    unmeasured = await repo.create_media_file(library_id=lib.id, path="/v/B-1.mp4")
    assert measured.id is not None and unmeasured.id is not None

    after_update = await repo.update_media_file(measured.id, path="/v/A-1-720p.mp4")
    after_move = await repo.update_media_file_path(measured.id, "/v/new/A-1-480p.mp4")
    assert after_update is not None and after_update.definition == "1080p"
    assert after_move.updated is not None
    assert after_move.updated.definition == "1080p"
    assert after_move.updated.video_frame_rate == 29.97
    # 无实测值时仍随文件名.
    renamed = await repo.update_media_file(unmeasured.id, path="/v/B-1-720p.mp4")
    assert renamed is not None and renamed.definition == "720p"


@pytest.mark.asyncio
async def test_writing_measurement_recomputes_definition(repo: Repository) -> None:
    lib = await repo.create_library(name="t", path="/")
    assert lib.id is not None
    media = await repo.create_media_file(library_id=lib.id, path="/v/A-1-720p.mp4")
    assert media.id is not None and media.definition == "720p"
    updated = await repo.update_media_file(media.id, video_width=3840, video_height=2160)
    assert updated is not None and updated.definition == "4K"
    # 实测值清空后回退文件名.
    cleared = await repo.update_media_file(media.id, video_width=None, video_height=None)
    assert cleared is not None and cleared.definition == "720p"


@pytest.mark.asyncio
async def test_vr_definition_follows_entry_and_manual_stereo(repo: Repository) -> None:
    """条目绑定前按 2D 算; 绑定 VR 条目后按整幅宽度; 手动立体排布改变单眼高度; 清除后恢复自动推导."""
    lib = await repo.create_library(name="t", path="/")
    assert lib.id is not None
    vr = await repo.upsert_metadata(number="VR-001", tags=["VR専用"])
    plain = await repo.upsert_metadata(number="ABC-001", tags=["単体作品"])
    media = await repo.create_media_file(library_id=lib.id, path="/v/VR-001.mp4", video_width=7680, video_height=3840)
    assert media.id is not None and media.definition == "4K"

    bound = await repo.update_media_file(media.id, metadata_id=vr.id)
    assert bound is not None and bound.definition == "8K"
    unbound = await repo.update_media_file(media.id, metadata_id=None)
    assert unbound is not None and unbound.definition == "4K"
    other = await repo.update_media_file(media.id, metadata_id=plain.id)
    assert other is not None and other.definition == "4K"

    small = await repo.create_media_file(
        library_id=lib.id, path="/v/VR-002.mp4", video_width=3000, video_height=3000, metadata_id=vr.id
    )
    assert small.id is not None
    # 3000x3000 自动猜测为上下 (比例 1.0): 单眼高度 1500.
    assert small.definition == "1080p"
    manual_sbs = await repo.update_media_file(small.id, stereo_format=StereoFormat.FSBS)
    assert manual_sbs is not None and manual_sbs.definition == "4K"
    manual_none = await repo.update_media_file(small.id, stereo_format=StereoFormat.NONE)
    assert manual_none is not None
    assert manual_none.stereo_format is StereoFormat.NONE
    assert manual_none.definition == "4K"
    cleared = await repo.update_media_file(small.id, stereo_format=None)
    assert cleared is not None and cleared.stereo_format is None and cleared.definition == "1080p"


@pytest.mark.asyncio
async def test_vr_flags_by_metadata_ids(repo: Repository) -> None:
    vr = await repo.upsert_metadata(number="VR-001", tags=["VR専用"])
    plain = await repo.upsert_metadata(number="ABC-001", tags=["単体作品"])
    assert vr.id is not None and plain.id is not None
    assert await repo.vr_by_metadata_ids([]) == {}
    assert await repo.vr_by_metadata_ids([vr.id, plain.id, vr.id, 999_999]) == {vr.id: True, plain.id: False}
