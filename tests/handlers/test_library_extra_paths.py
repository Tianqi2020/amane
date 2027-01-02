"""(fork) 一个媒体库多个文件夹: 规范化与嵌套、扫描、整理."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings
from amane.db.models import MediaFileStatus, TaskType
from amane.db.repos.libraries import normalize_extra_paths
from amane.handlers import OrganizeHandler, OrganizePayload, RefreshHandler, RefreshPayload
from amane.handlers._common import LibraryTaskLocks
from amane.handlers.models import ScanMode

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore


def test_normalize_drops_blank_duplicates_and_main(tmp_path: Path) -> None:
    main, extra = tmp_path / "main", tmp_path / "extra"
    main.mkdir()
    extra.mkdir()
    out = normalize_extra_paths(str(main), [" ", str(extra), str(extra), str(main)])
    assert out == [str(extra.resolve())]


@pytest.mark.parametrize(
    "extras",
    [
        ["main/sub"],  # 在主文件夹里面
        ["."],  # 包住主文件夹
        ["a", "a/b"],  # 额外文件夹彼此嵌套
    ],
)
def test_normalize_rejects_nesting(tmp_path: Path, extras: list[str]) -> None:
    main = tmp_path / "main"
    (main / "sub").mkdir(parents=True)
    (tmp_path / "a" / "b").mkdir(parents=True)
    with pytest.raises(ValueError, match="互相嵌套"):
        normalize_extra_paths(str(main), [str(tmp_path / e) for e in extras])


def test_library_roots_and_membership(tmp_path: Path) -> None:
    from amane.db.models import Library

    lib = Library(name="t", path=str(tmp_path / "main"), extra_paths=[str(tmp_path / "extra")])
    assert lib.roots == [str(tmp_path / "main"), str(tmp_path / "extra")]
    assert lib.root_of(tmp_path / "extra" / "x" / "A-1.mp4") == str(tmp_path / "extra")
    assert lib.contains(tmp_path / "main" / "A-1.mp4")
    assert not lib.contains(tmp_path / "other" / "A-1.mp4")
    assert lib.root_for(tmp_path / "other" / "A-1.mp4") == str(tmp_path / "main")


@pytest.mark.asyncio(loop_scope="function")
async def test_repo_update_extra_paths(repo: Repository, tmp_path: Path) -> None:
    main, extra = tmp_path / "main", tmp_path / "extra"
    main.mkdir()
    extra.mkdir()
    lib = await repo.create_library(name="t", path=str(main))
    assert lib.id is not None and lib.extra_paths == []
    updated = await repo.update_library(lib.id, extra_paths=[str(extra)])
    assert updated is not None and updated.extra_paths == [str(extra.resolve())]
    with pytest.raises(ValueError, match="互相嵌套"):
        await repo.update_library(lib.id, extra_paths=[str(main / "inner")])
    cleared = await repo.update_library(lib.id, extra_paths=[])
    assert cleared is not None and cleared.extra_paths == []


@pytest.mark.asyncio(loop_scope="function")
async def test_organize_target_may_not_nest_with_extra_folder(repo: Repository, tmp_path: Path) -> None:
    main, extra = tmp_path / "main", tmp_path / "extra"
    main.mkdir()
    (extra / "done").mkdir(parents=True)
    with pytest.raises(ValueError, match="嵌套"):
        await repo.create_library(
            name="t", path=str(main), extra_paths=[str(extra)], organize_target_path=str(extra / "done")
        )


@pytest.mark.asyncio(loop_scope="function")
async def test_new_target_library_has_no_extra_folders(repo: Repository, tmp_path: Path) -> None:
    main, extra = tmp_path / "main", tmp_path / "extra"
    main.mkdir()
    extra.mkdir()
    lib = await repo.create_library(
        name="t", path=str(main), extra_paths=[str(extra)], organize_target_path=str(tmp_path / "done")
    )
    assert lib.organize_target_id is not None
    target = await repo.get_library(lib.organize_target_id)
    assert target is not None and target.extra_paths == []


@pytest.mark.asyncio(loop_scope="function")
async def test_refresh_of_main_folder_schedules_extra_folders(repo: Repository, tmp_path: Path) -> None:
    main, extra = tmp_path / "main", tmp_path / "extra"
    main.mkdir()
    extra.mkdir()
    (main / "ABC-001.mp4").write_bytes(b"v")
    (extra / "ABC-002.mp4").write_bytes(b"v")
    lib = await repo.create_library(name="t", path=str(main), extra_paths=[str(extra)], write_nfo=False)
    assert lib.id is not None
    handler = RefreshHandler(repo)

    first = await handler.handle(RefreshPayload(library_id=lib.id, path=str(main), scan={ScanMode.add}, scrape=set()))
    assert first.success, first.error
    refreshes = [f for f in first.followups if f.task_type is TaskType.REFRESH]
    assert [f.payload["path"] for f in refreshes] == [str(extra.resolve())]

    second = await handler.handle(RefreshPayload.model_validate(refreshes[0].payload))
    assert second.success, second.error
    assert not [f for f in second.followups if f.task_type is TaskType.REFRESH]  # 不再接力
    paths = sorted(Path(f.path).name for f in await repo.list_media_files(library_id=lib.id, limit=None))
    assert paths == ["ABC-001.mp4", "ABC-002.mp4"]


@pytest.mark.asyncio(loop_scope="function")
async def test_scope_check_accepts_extra_folder(repo: Repository, tmp_path: Path) -> None:
    from fastapi import HTTPException

    main, extra = tmp_path / "main", tmp_path / "extra"
    main.mkdir()
    (extra / "sub").mkdir(parents=True)
    lib = await repo.create_library(name="t", path=str(main), extra_paths=[str(extra)])
    assert lib.id is not None
    ok = RefreshPayload(library_id=lib.id, path=str(extra / "sub"))
    await ok.resolve(repo)
    assert ok.path == str((extra / "sub").resolve())
    with pytest.raises(HTTPException):
        await RefreshPayload(library_id=lib.id, path=str(tmp_path / "elsewhere")).resolve(repo)


@pytest.mark.asyncio(loop_scope="function")
async def test_organize_moves_extra_folder_file_into_main_folder(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """没设去向时按本库模板落到主文件夹; 整理前的清点不能把额外文件夹里的记录当成库外删掉."""
    main, extra = tmp_path / "main", tmp_path / "extra"
    main.mkdir()
    (extra / "in").mkdir(parents=True)
    source = extra / "in" / "ABC-003.mp4"
    source.write_bytes(b"v")
    lib = await repo.create_library(
        name="t", path=str(main), extra_paths=[str(extra)], video_template="{number}/{number}.{ext}", write_nfo=False
    )
    assert lib.id is not None
    meta = await repo.upsert_metadata(number="ABC-003")
    media = await repo.create_media_file(
        lib.id, path=str(source), number="ABC-003", status=MediaFileStatus.SCRAPED, metadata_id=meta.id
    )
    assert media.id is not None

    handler = OrganizeHandler(repo, HotSettings(), resource_store, None, library_locks=LibraryTaskLocks())
    result = await handler.handle(OrganizePayload(library_id=lib.id, path=str(main)))
    assert result.success is True, result.error
    assert result.result is not None and result.result.organized == 1

    dest = main / "ABC-003" / "ABC-003.mp4"
    assert dest.read_bytes() == b"v"
    assert not source.exists()
    row = await repo.get_media_file(media.id)
    assert row is not None and Path(row.path) == dest
