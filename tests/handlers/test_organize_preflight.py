"""落盘前确认页要和整理的门槛对得上: 待审项以外的门 (身份、重复、系列文件夹) 也要提前算出来."""

from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest

from amane.config import HotSettings, NfoConfig
from amane.db.models import MediaFileStatus
from amane.handlers import OrganizeHandler, OrganizePayload
from amane.handlers.organize_preflight import OrganizeGate, organize_preflight
from amane.media import ResourceStore
from amane.parsing import version_folders
from tests.helpers import NUMBER_ONLY_TEMPLATE

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.net.http import WebClient

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _file(repo: Repository, lib_id: int, root: Path, relative: str, number: str, meta_id: int) -> int:
    video = root / relative
    video.parent.mkdir(parents=True, exist_ok=True)
    video.write_bytes(b"v" + relative.encode())
    media = await repo.create_media_file(
        lib_id, path=str(video), number=number, status=MediaFileStatus.SCRAPED, metadata_id=meta_id
    )
    assert media.id is not None
    return media.id


async def test_preflight_lists_folder_and_filename_version_mismatches(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """片源文件夹定的版本与文件名写的不一致: 落盘前就列出来, 和整理时暂缓的是同一批."""
    monkeypatch.setattr(version_folders, "_folders", ())
    root = tmp_path / "lib"
    root.mkdir()
    lib = await repo.create_library(
        video_template=NUMBER_ONLY_TEMPLATE, name="lib", path=str(root), write_nfo=False, copy_resources=[]
    )
    assert lib.id is not None
    version_folders.register_version_folders([(str(root / "cracked"), "cracked")])
    ids: dict[str, int] = {}
    for number in ("AIAV-001", "AIAV-002", "AIAV-003"):
        meta = await repo.upsert_metadata(number=number)
        assert meta.id is not None
        ids[number] = meta.id
    conflicting = await _file(repo, lib.id, root, "cracked/AIAV-001-流出.mp4", "AIAV-001", ids["AIAV-001"])
    agreeing = await _file(repo, lib.id, root, "cracked/AIAV-002.mp4", "AIAV-002", ids["AIAV-002"])
    elsewhere = await _file(repo, lib.id, root, "inbox/AIAV-003-流出.mp4", "AIAV-003", ids["AIAV-003"])

    hot = HotSettings()
    hits = await organize_preflight(repo, hot)
    assert [(h.media_file_id, h.gate, h.version, h.name_version) for h in hits] == [
        (conflicting, OrganizeGate.VERSION_MISMATCH, "cracked", "leaked")
    ]

    handler = OrganizeHandler(repo, hot, resource_store, cast("WebClient", None))
    ran = await handler.handle(OrganizePayload(library_id=lib.id, media_file_ids=[conflicting, agreeing, elsewhere]))
    assert ran.result is not None
    assert {c.path for c in ran.result.conflicts} == {h.path for h in hits}


async def test_preflight_matches_what_organize_holds(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    lib = await repo.create_library(
        video_template=NUMBER_ONLY_TEMPLATE, name="lib", path=str(root), write_nfo=False, copy_resources=[]
    )
    assert lib.id is not None
    ids: dict[str, int] = {}
    for number, series in (
        ("AIAV-001", "夏の思い出"),
        ("AIAV-002", None),
        ("AIAV-003", "夏の思い出"),
        ("AIAV-004", None),
    ):
        meta = await repo.upsert_metadata(number=number, series=series)
        assert meta.id is not None
        ids[number] = meta.id
    mismatched = await _file(repo, lib.id, root, "冬の記録/AIAV-001/AIAV-001.mp4", "AIAV-001", ids["AIAV-001"])
    first = await _file(repo, lib.id, root, "a/AIAV-002.mp4", "AIAV-002", ids["AIAV-002"])
    second = await _file(repo, lib.id, root, "b/AIAV-002 x.mp4", "AIAV-002", ids["AIAV-002"])
    punct = await _file(repo, lib.id, root, "夏の思い出。/AIAV-003/AIAV-003.mp4", "AIAV-003", ids["AIAV-003"])
    plain = await _file(repo, lib.id, root, "inbox/AIAV-004.mp4", "AIAV-004", ids["AIAV-004"])

    hot = HotSettings(nfo=NfoConfig(duplicate_check=True, series_folder_check=True))
    hits = await organize_preflight(repo, hot)
    assert {(h.media_file_id, h.gate) for h in hits} == {
        (mismatched, OrganizeGate.SERIES_FOLDER),
        (first, OrganizeGate.DUPLICATE),
    }
    series_hit = next(h for h in hits if h.gate is OrganizeGate.SERIES_FOLDER)
    assert (series_hit.folder, series_hit.series) == ("冬の記録", "夏の思い出")
    summary, _, _ = await repo.unresolved_overview(
        frozenset(), offset=0, limit=10, also_held={h.metadata_id for h in hits}
    )
    assert (summary.pending_films, summary.held_back_films, summary.ready_films) == (4, 2, 2)

    handler = OrganizeHandler(repo, hot, resource_store, cast("WebClient", None))
    ran = await handler.handle(
        OrganizePayload(library_id=lib.id, media_file_ids=[mismatched, first, second, punct, plain])
    )
    assert ran.result is not None
    assert {c.path for c in ran.result.conflicts} == {h.path for h in hits}


async def test_missing_duplicate_rows_do_not_skip_the_other_gates(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """读库之间文件被并发删改, 查重缺行: 缺资料这道门照样要报."""
    root = tmp_path / "lib"
    lib = await repo.create_library(
        name="lib", path=str(root), video_template="{actor}/{number}{ext}", write_nfo=False, copy_resources=[]
    )
    assert lib.id is not None
    meta = await repo.upsert_metadata(number="AIAV-010")
    assert meta.id is not None
    ids = [await _file(repo, lib.id, root, f"{p}/AIAV-010.mp4", "AIAV-010", meta.id) for p in ("a", "b")]

    async def gone(*_: object) -> tuple[list, list]:
        return [], []

    monkeypatch.setattr(repo, "preflight_duplicates", gone)
    hits = await organize_preflight(repo, HotSettings(nfo=NfoConfig(duplicate_check=True)))

    assert [(h.media_file_id, h.gate) for h in hits] == [(i, OrganizeGate.MISSING_FIELDS) for i in ids]
