"""NFO_FIELD_SYNC: 合并或改名后, 受影响影片的 NFO 里旧名按比对键换成新名."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings
from amane.db.models import FacetKind, TaskType
from amane.db.repo_types import FacetRename
from amane.handlers import NfoFieldSyncHandler, NfoFieldSyncPayload, nfo_sync_payload

if TYPE_CHECKING:
    from amane.db.repository import Repository

OLD = "SWITCH（SWITCH）"
NEW = "SWITCH(SWITCH)"
NFO = f"<movie>\n  <series>旧系列</series>\n  <studio>{OLD}</studio>\n  <tag>片商:{OLD}</tag>\n</movie>\n"


def _rename(kind: FacetKind, old: str, new: str) -> FacetRename:
    return FacetRename(kind=kind, old=old, new=new)


async def _film(
    repo: Repository, lib_id: int, lib_root: Path, number: str, *, nfo: str | None
) -> tuple[int, int, Path]:
    meta = await repo.upsert_metadata(number, studio=OLD, series="旧系列")
    assert meta.id is not None
    folder = lib_root / OLD / number
    folder.mkdir(parents=True)
    video = folder / f"{number}.mp4"
    video.write_bytes(b"v")
    nfo_path = folder / f"{number}.nfo"
    if nfo is not None:
        nfo_path.write_text(nfo, encoding="utf-8")
    media = await repo.create_media_file(lib_id, path=str(video), metadata_id=meta.id, number=number)
    assert media.id is not None
    return meta.id, media.id, nfo_path


@pytest.mark.asyncio(loop_scope="function")
async def test_patches_found_nfo_and_counts_the_rest(repo: Repository, tmp_path: Path) -> None:
    lib_root = tmp_path / "lib"
    library = await repo.create_library(name="lib", path=str(lib_root))
    assert library.id is not None
    first, _, first_nfo = await _film(repo, library.id, lib_root, "NFS-001", nfo=NFO)
    second, _, second_nfo = await _film(
        repo, library.id, lib_root, "NFS-002", nfo="<movie>\n  <studio>Other</studio>\n</movie>\n"
    )
    third, _, _ = await _film(repo, library.id, lib_root, "NFS-003", nfo=None)

    payload = NfoFieldSyncPayload(renames=[_rename(FacetKind.STUDIO, OLD, NEW)], metadata_ids=[first, second, third])
    result = await NfoFieldSyncHandler(repo, HotSettings()).handle(payload)

    assert result.success and result.result is not None
    assert (result.result.patched, result.result.unchanged, result.result.not_found, result.result.failed) == (
        1,
        1,
        1,
        0,
    )
    assert first_nfo.read_text(encoding="utf-8") == NFO.replace(OLD, NEW)
    assert second_nfo.read_text(encoding="utf-8") == "<movie>\n  <studio>Other</studio>\n</movie>\n"
    assert result.followups == []


@pytest.mark.asyncio(loop_scope="function")
async def test_link_template_library_is_skipped(repo: Repository, tmp_path: Path) -> None:
    lib_root = tmp_path / "lib"
    library = await repo.create_library(name="lib", path=str(lib_root), link_template="{number}/{number}.strm")
    assert library.id is not None
    meta_id, _, nfo = await _film(repo, library.id, lib_root, "NFS-010", nfo=NFO)

    result = await NfoFieldSyncHandler(repo, HotSettings()).handle(
        NfoFieldSyncPayload(renames=[_rename(FacetKind.STUDIO, OLD, NEW)], metadata_ids=[meta_id])
    )

    assert result.result is not None and (result.result.patched, result.result.not_found) == (0, 1)
    assert nfo.read_text(encoding="utf-8") == NFO


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("kind", "reorganize", "queued"),
    [
        pytest.param(FacetKind.STUDIO, True, True, id="模板用到片商"),
        pytest.param(FacetKind.SERIES, True, False, id="模板没用到系列"),
        pytest.param(FacetKind.ACTOR, True, False, id="模板没用到演员"),
        pytest.param(FacetKind.STUDIO, False, False, id="没勾选整理"),
    ],
)
async def test_reorganize_followups_only_for_relevant_templates(
    repo: Repository, tmp_path: Path, kind: FacetKind, reorganize: bool, queued: bool
) -> None:
    lib_root = tmp_path / "lib"
    library = await repo.create_library(name="lib", path=str(lib_root))
    assert library.id is not None
    meta_id, media_id, _ = await _film(repo, library.id, lib_root, "NFS-020", nfo=NFO)

    result = await NfoFieldSyncHandler(repo, HotSettings()).handle(
        NfoFieldSyncPayload(renames=[_rename(kind, "旧", "新")], metadata_ids=[meta_id], reorganize=reorganize)
    )

    assert result.result is not None
    assert result.result.reorganize_tasks == len(result.followups) == (1 if queued else 0)
    if queued:
        [followup] = result.followups
        assert followup.task_type is TaskType.ORGANIZE
        assert followup.payload["library_id"] == library.id and followup.payload["media_file_ids"] == [media_id]


@pytest.mark.parametrize(
    ("renames", "ids", "reorganize", "expected"),
    [
        pytest.param([_rename(FacetKind.TAG, "a", "b")], [1], False, None, id="标签不同步"),
        pytest.param([_rename(FacetKind.STUDIO, "a", "a")], [1], False, None, id="名字没变"),
        pytest.param([_rename(FacetKind.STUDIO, "a", "b")], [], False, None, id="没有影片"),
        pytest.param(
            [_rename(FacetKind.TAG, "a", "b"), _rename(FacetKind.ACTOR, "x", "y")],
            [2, 1, 2],
            True,
            ([_rename(FacetKind.ACTOR, "x", "y")], [2, 1], True),
            id="过滤并去重",
        ),
    ],
)
def test_nfo_sync_payload(
    renames: list[FacetRename],
    ids: list[int],
    reorganize: bool,
    expected: tuple[list[FacetRename], list[int], bool] | None,
) -> None:
    payload = nfo_sync_payload(renames, ids, reorganize=reorganize)
    if expected is None:
        assert payload is None
    else:
        assert payload is not None
        assert (payload.renames, payload.metadata_ids, payload.reorganize) == expected
