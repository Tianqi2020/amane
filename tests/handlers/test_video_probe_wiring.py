"""登记写入实测值、库扫描只补读尚无实测值的行、强制重读."""

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from amane.config import HotSettings
from amane.db.repository import Repository
from amane.handlers import RefreshHandler, RefreshPayload
from amane.handlers._common import refresh_video_info, register_media_file
from amane.handlers.file import FileOperationsResult, PlaceOutcome, apply_file_operations
from amane.library import LibraryFileKind, LibraryHit
from amane.media import ResourceStore
from amane.parsing import FileInfo, VideoSize
from tests.helpers import NUMBER_ONLY_TEMPLATE


class _Probe:
    """替代 probe_video_size: 记录调用路径, 按文件名给出尺寸."""

    def __init__(self, sizes: dict[str, VideoSize | None]) -> None:
        self.sizes = sizes
        self.calls: list[str] = []

    async def __call__(self, path: Path) -> VideoSize | None:
        self.calls.append(path.name)
        return self.sizes.get(path.name)


def _patch(monkeypatch: pytest.MonkeyPatch, probe: _Probe) -> None:
    monkeypatch.setattr("amane.handlers._common.probe_video_size", probe)
    monkeypatch.setattr("amane.handlers.refresh.probe_video_size", probe)


@pytest.mark.asyncio
async def test_register_writes_measured_values_on_both_branches(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe = _Probe(
        {
            "A-1.mp4": VideoSize(width=3840, height=2160, frame_rate=23.976),
            "B-2.mp4": VideoSize(width=1280, height=720),
            "C-3.mp4": None,
        }
    )
    _patch(monkeypatch, probe)
    lib = await repo.create_library(video_template=NUMBER_ONLY_TEMPLATE, name="t", path=str(tmp_path))
    assert lib.id is not None
    for name in ("A-1.mp4", "B-2.mp4", "C-3.mp4"):
        (tmp_path / name).write_bytes(b"\x00" * 10)

    registered = await register_media_file(repo, lib.id, tmp_path / "A-1.mp4", library=lib)
    assert (registered.video_width, registered.video_height, registered.video_frame_rate) == (3840, 2160, 23.976)
    assert registered.definition == "4K"
    from_scan = await register_media_file(
        repo, lib.id, tmp_path / "B-2.mp4", scan_hit=LibraryHit(tmp_path / "B-2.mp4", LibraryFileKind.MEDIA, size=10)
    )
    assert (from_scan.video_width, from_scan.video_height, from_scan.definition) == (1280, 720, "720p")
    unreadable = await register_media_file(repo, lib.id, tmp_path / "C-3.mp4", library=lib)
    assert (unreadable.video_width, unreadable.video_height, unreadable.definition) == (None, None, None)


@pytest.mark.asyncio
async def test_scan_probes_only_rows_without_measurement(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe = _Probe({"NEW-1.mp4": VideoSize(width=1920, height=1080), "OLD-2.mp4": VideoSize(width=3840, height=2160)})
    _patch(monkeypatch, probe)
    lib = await repo.create_library(video_template=NUMBER_ONLY_TEMPLATE, name="t", path=str(tmp_path), write_nfo=False)
    assert lib.id is not None
    for name in ("NEW-1.mp4", "OLD-2.mp4", "DONE-3.mp4", "BAD-4.mp4"):
        (tmp_path / name).write_bytes(b"\x00" * 10)
    done = await repo.create_media_file(
        library_id=lib.id, path=str(tmp_path / "DONE-3.mp4"), size=10, video_width=640, video_height=480
    )
    stale = await repo.create_media_file(library_id=lib.id, path=str(tmp_path / "OLD-2.mp4"))
    bad = await repo.create_media_file(library_id=lib.id, path=str(tmp_path / "BAD-4.mp4"))
    assert done.id is not None and stale.id is not None and bad.id is not None
    probe.calls.clear()  # 登记时的读取不计入扫描

    handler = RefreshHandler(repo=repo)
    result = await handler.handle(RefreshPayload(library_id=lib.id, path=str(tmp_path), scrape=set()))
    assert result.success is True
    # 新文件由登记读取, 无实测值的老行补读一次, 已有实测值的行不读.
    assert sorted(probe.calls) == ["BAD-4.mp4", "NEW-1.mp4", "OLD-2.mp4"]
    assert (await repo.get_media_file(stale.id)).definition == "4K"  # type: ignore[union-attr]
    assert (await repo.get_media_file(done.id)).definition == "480p"  # type: ignore[union-attr]
    bad_row = await repo.get_media_file(bad.id)
    assert bad_row is not None and bad_row.video_height is None

    # 第二次扫描: 只有读不出的行再试一次.
    probe.calls.clear()
    await handler.handle(RefreshPayload(library_id=lib.id, path=str(tmp_path), scrape=set()))
    assert probe.calls == ["BAD-4.mp4"]


@pytest.mark.asyncio
async def test_refresh_video_info_forces_reread(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe = _Probe({"A-1.mp4": VideoSize(width=3840, height=2160, frame_rate=60.0)})
    _patch(monkeypatch, probe)
    lib = await repo.create_library(video_template=NUMBER_ONLY_TEMPLATE, name="t", path=str(tmp_path))
    assert lib.id is not None
    media = await repo.create_media_file(
        library_id=lib.id, path=str(tmp_path / "A-1.mp4"), video_width=640, video_height=480
    )
    size = await refresh_video_info(repo, media)
    assert size is not None and size.width == 3840
    assert (media.video_width, media.video_frame_rate, media.definition) == (3840, 60.0, "4K")
    assert media.id is not None
    stored = await repo.get_media_file(media.id)
    assert stored is not None and (stored.video_height, stored.definition) == (2160, "4K")

    # 读不出时保留原有实测值.
    probe.sizes.clear()
    assert await refresh_video_info(repo, media) is None
    kept = await repo.get_media_file(media.id)
    assert kept is not None and kept.video_height == 2160


@pytest.mark.asyncio
async def test_organize_uses_effective_definition(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """整理时 FileInfo.definition 取库内有效值: {def?} 与分辨率水印按实测, 不按文件名."""
    captured: list[FileInfo] = []

    async def fake_execute(*args: object, **_kwargs: object) -> FileOperationsResult:
        captured.extend(arg for arg in args if isinstance(arg, FileInfo))
        return FileOperationsResult(outcome=PlaceOutcome.FAILED, error="stub")

    monkeypatch.setattr("amane.handlers.file.execute_file_operations", fake_execute)
    lib = await repo.create_library(name="t", path=str(tmp_path), video_template="{number}{def?}.{ext}")
    assert lib.id is not None
    meta = await repo.upsert_metadata(number="ABC-001")
    media = await repo.create_media_file(
        library_id=lib.id, path=str(tmp_path / "ABC-001-720p.mp4"), video_width=3840, video_height=2160
    )
    assert media.id is not None

    await apply_file_operations(repo, media.id, meta, HotSettings(), MagicMock(spec=ResourceStore))

    assert [info.definition for info in captured] == ["4K"]


@pytest.mark.asyncio
async def test_scan_rereads_measurement_when_size_changed(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """文件内容换了 (大小变了) 时, 已有实测值的行也重读; 读不出时保持原值, 不阻止大小更新."""
    probe = _Probe({"SAME-1.mp4": VideoSize(width=1920, height=1080), "CHG-2.mp4": VideoSize(width=1920, height=1080)})
    _patch(monkeypatch, probe)
    lib = await repo.create_library(video_template=NUMBER_ONLY_TEMPLATE, name="t", path=str(tmp_path), write_nfo=False)
    assert lib.id is not None
    for name in ("SAME-1.mp4", "CHG-2.mp4"):
        (tmp_path / name).write_bytes(b"\x00" * 10)
    same = await repo.create_media_file(
        library_id=lib.id, path=str(tmp_path / "SAME-1.mp4"), size=10, video_width=640, video_height=480
    )
    changed = await repo.create_media_file(
        library_id=lib.id, path=str(tmp_path / "CHG-2.mp4"), size=5, video_width=640, video_height=480
    )
    assert same.id is not None and changed.id is not None
    probe.calls.clear()

    handler = RefreshHandler(repo=repo)
    await handler.handle(RefreshPayload(library_id=lib.id, path=str(tmp_path), scrape=set()))

    assert probe.calls == ["CHG-2.mp4"]
    stored_same = await repo.get_media_file(same.id)
    stored_changed = await repo.get_media_file(changed.id)
    assert stored_same is not None and stored_changed is not None
    assert (stored_same.video_height, stored_same.definition) == (480, "480p")
    assert (stored_changed.video_height, stored_changed.definition, stored_changed.size) == (1080, "1080p", 10)

    # 再换一次内容但读不出: 保持上次的实测值, 大小仍更新.
    await repo.update_media_file(changed.id, size=7)
    probe.sizes.clear()
    await handler.handle(RefreshPayload(library_id=lib.id, path=str(tmp_path), scrape=set()))
    kept = await repo.get_media_file(changed.id)
    assert kept is not None
    assert (kept.video_height, kept.size) == (1080, 10)


@pytest.mark.asyncio
async def test_organize_recomputes_definition_after_vr_tag_change(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """标签编辑不重算 definition 列: 整理按条目当前的 VR 状态现算, 并把列同步."""
    captured: list[FileInfo] = []

    async def fake_execute(*args: object, **_kwargs: object) -> FileOperationsResult:
        captured.extend(arg for arg in args if isinstance(arg, FileInfo))
        return FileOperationsResult(outcome=PlaceOutcome.FAILED, error="stub")

    monkeypatch.setattr("amane.handlers.file.execute_file_operations", fake_execute)
    lib = await repo.create_library(video_template=NUMBER_ONLY_TEMPLATE, name="t", path=str(tmp_path))
    assert lib.id is not None
    vr = await repo.upsert_metadata(number="ABC-001", tags=["VR"])
    assert vr.id is not None
    media = await repo.create_media_file(
        library_id=lib.id, path=str(tmp_path / "ABC-001.mp4"), video_width=7680, video_height=3840, metadata_id=vr.id
    )
    assert media.id is not None and media.definition == "8K"

    edited = await repo.update_metadata(vr.id, tags=[])
    assert edited is not None and edited.vr is False
    stale = await repo.get_media_file(media.id)
    assert stale is not None and stale.definition == "8K"

    await apply_file_operations(repo, media.id, edited, HotSettings(), MagicMock(spec=ResourceStore))

    assert [info.definition for info in captured] == ["4K"]
    fresh = await repo.get_media_file(media.id)
    assert fresh is not None and fresh.definition == "4K"
