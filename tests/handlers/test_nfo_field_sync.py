"""NFO_FIELD_SYNC: 合并或改名后, 受影响影片的 NFO 里旧名按比对键换成新名."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings
from amane.db.models import FacetKind, TaskType
from amane.db.repo_types import FacetRename, MetadataFacetChange
from amane.handlers import (
    NfoFieldSyncHandler,
    NfoFieldSyncPayload,
    nfo_field_sync,
    nfo_sync_payload,
    reverse_sync_payloads,
)
from amane.media.nfo_marks import FileMarksNfoOutcome, FileMarksNfoResult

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
    assert result.retry is None  # 没有 NFO 的重做也做不成
    [problem] = result.result.problems  # (Q395) 没改成的逐项点名
    assert problem.startswith("NFS-003 ") and problem.endswith(": 找不到 NFO")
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
    assert result.retry is None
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
        pytest.param([_rename(FacetKind.USER_TAG, "a", "b")], [1], False, None, id="用户标签不进NFO"),
        pytest.param([_rename(FacetKind.STUDIO, "a", "a")], [1], False, None, id="名字没变"),
        pytest.param([_rename(FacetKind.STUDIO, "a", "b")], [], False, None, id="没有影片"),
        pytest.param(
            [_rename(FacetKind.USER_TAG, "a", "b"), _rename(FacetKind.ACTOR, "x", "y")],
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


def _change(metadata_id: int, before: list[str], after: list[str]) -> MetadataFacetChange:
    return MetadataFacetChange(metadata_id=metadata_id, before=before, after=after)


@pytest.mark.parametrize(
    ("kind", "changes", "expected"),
    [
        pytest.param(FacetKind.DIRECTOR, [_change(1, ["a"], ["b"])], [("b", "a", [1])], id="导演同步"),
        pytest.param(FacetKind.TAG, [_change(1, ["a"], ["b"])], [("b", "a", [1])], id="标签同步"),
        pytest.param(
            FacetKind.STUDIO,
            [_change(1, ["旧"], ["新"]), _change(2, ["旧"], ["新"])],
            [("新", "旧", [1, 2])],
            id="标量同组",
        ),
        pytest.param(
            FacetKind.STUDIO,
            [_change(1, ["甲"], ["新"]), _change(2, ["乙"], ["新"])],
            [("新", "乙", [2]), ("新", "甲", [1])],
            id="不同旧名分组",
        ),
        pytest.param(
            FacetKind.ACTOR, [_change(1, ["X", "旧"], ["X", "新"])], [("新", "旧", [1])], id="演员列表换掉一个名字"
        ),
        pytest.param(
            FacetKind.ACTOR, [_change(1, ["新", "旧"], ["新"])], [("", "旧", [1])], id="原本就同时含新旧名的加回旧名"
        ),
    ],
)
def test_reverse_sync_payloads(
    kind: FacetKind, changes: list[MetadataFacetChange], expected: list[tuple[str, str, list[int]]]
) -> None:
    got = [(p.renames[0].old, p.renames[0].new, p.metadata_ids) for p in reverse_sync_payloads(kind, changes)]
    assert got == expected


@pytest.mark.asyncio(loop_scope="function")
async def test_staging_library_is_skipped_without_touching_any_nfo(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """设了整理去向的源库: 不改 NFO (模板路径与视频旁都不), 不写任何文件, 只计入「跳过: 源库未整理」."""
    from amane.handlers import nfo_field_sync

    calls: list[Path] = []

    async def spy(video: Path, **_: object) -> None:
        calls.append(video)
        raise AssertionError("源库不应改写 NFO")

    monkeypatch.setattr(nfo_field_sync, "patch_nfo_facet_renames", spy)
    target = await repo.create_library(name="dst", path=str(tmp_path / "dst"))
    staging_root = tmp_path / "staging"
    staging = await repo.create_library(name="src", path=str(staging_root), organize_target_id=target.id)
    plain_root = tmp_path / "plain"
    plain = await repo.create_library(name="plain", path=str(plain_root))
    assert staging.id is not None and plain.id is not None
    staged_meta, _, staged_nfo = await _film(repo, staging.id, staging_root, "NFS-030", nfo=NFO)
    plain_meta, _, plain_nfo = await _film(repo, plain.id, plain_root, "NFS-031", nfo=NFO)
    before = staged_nfo.stat().st_mtime_ns

    result = await NfoFieldSyncHandler(repo, HotSettings()).handle(
        NfoFieldSyncPayload(renames=[_rename(FacetKind.STUDIO, OLD, NEW)], metadata_ids=[staged_meta])
    )

    assert result.result is not None
    assert (result.result.skipped_unorganized, result.result.patched, result.result.not_found) == (1, 0, 0)
    assert calls == [] and staged_nfo.read_text(encoding="utf-8") == NFO and staged_nfo.stat().st_mtime_ns == before
    assert sorted(p.name for p in staged_nfo.parent.iterdir()) == ["NFS-030.mp4", "NFS-030.nfo"]

    monkeypatch.undo()
    mixed = await NfoFieldSyncHandler(repo, HotSettings()).handle(
        NfoFieldSyncPayload(renames=[_rename(FacetKind.STUDIO, OLD, NEW)], metadata_ids=[staged_meta, plain_meta])
    )
    assert mixed.result is not None
    assert (mixed.result.skipped_unorganized, mixed.result.patched) == (1, 1)
    assert staged_nfo.read_text(encoding="utf-8") == NFO and plain_nfo.read_text(encoding="utf-8") == NFO.replace(
        OLD, NEW
    )


@pytest.mark.asyncio
async def test_reorganize_followups_skip_libraries_with_an_organize_target(repo: Repository, tmp_path: Path) -> None:
    """设了整理去向的源库不对自身提交整理任务 (整理会把它的文件搬到去向库)."""
    target = await repo.create_library(name="dst", path=str(tmp_path / "dst"))
    staging_root = tmp_path / "staging"
    staging = await repo.create_library(name="src", path=str(staging_root), organize_target_id=target.id)
    assert staging.id is not None
    meta_id, _, _ = await _film(repo, staging.id, staging_root, "NFS-040", nfo=NFO)

    result = await NfoFieldSyncHandler(repo, HotSettings()).handle(
        NfoFieldSyncPayload(renames=[_rename(FacetKind.STUDIO, "旧", "新")], metadata_ids=[meta_id], reorganize=True)
    )

    assert result.result is not None
    assert result.result.reorganize_tasks == 0 and result.followups == []


@pytest.mark.asyncio(loop_scope="function")
async def test_only_files_that_could_not_be_written_are_redone(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib_root = tmp_path / "lib"
    library = await repo.create_library(name="lib", path=str(lib_root))
    assert library.id is not None
    broken, _, _ = await _film(repo, library.id, lib_root, "NFS-030", nfo=NFO)
    missing, _, _ = await _film(repo, library.id, lib_root, "NFS-031", nfo=None)

    async def patch(video: Path, **_: object) -> FileMarksNfoResult:
        outcome = FileMarksNfoOutcome.FAILED if video.stem == "NFS-030" else FileMarksNfoOutcome.NO_NFO
        return FileMarksNfoResult(outcome=outcome)

    monkeypatch.setattr(nfo_field_sync, "patch_nfo_facet_renames", patch)
    result = await NfoFieldSyncHandler(repo, HotSettings()).handle(
        NfoFieldSyncPayload(renames=[_rename(FacetKind.STUDIO, OLD, NEW)], metadata_ids=[broken, missing])
    )

    assert result.retry is not None and result.retry.payload is not None
    assert result.retry.payload["metadata_ids"] == [broken]


@pytest.mark.asyncio(loop_scope="function")
async def test_redo_does_not_count_the_files_that_had_no_nfo_again(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(Q395 G02b-03) 同一部片一份写不进、一份没有 NFO: 重做只做写不进的那份."""
    lib_root = tmp_path / "lib"
    library = await repo.create_library(name="lib", path=str(lib_root))
    assert library.id is not None
    meta, _, nfo = await _film(repo, library.id, lib_root, "NFS-040", nfo=NFO)
    other = lib_root / "other" / "NFS-040-cd2.mp4"
    other.parent.mkdir()
    other.write_bytes(b"v")
    await repo.create_media_file(library.id, path=str(other), metadata_id=meta, number="NFS-040")

    async def patch(video: Path, **_: object) -> FileMarksNfoResult:
        outcome = FileMarksNfoOutcome.FAILED if video.parent == nfo.parent else FileMarksNfoOutcome.NO_NFO
        return FileMarksNfoResult(outcome=outcome)

    monkeypatch.setattr(nfo_field_sync, "patch_nfo_facet_renames", patch)
    handler = NfoFieldSyncHandler(repo, HotSettings())
    first = await handler.handle(
        NfoFieldSyncPayload(renames=[_rename(FacetKind.STUDIO, OLD, NEW)], metadata_ids=[meta])
    )
    assert first.retry is not None and first.retry.payload is not None

    again = await handler.handle(NfoFieldSyncPayload.model_validate(first.retry.payload))

    assert again.result is not None and (again.result.failed, again.result.not_found) == (1, 0)
