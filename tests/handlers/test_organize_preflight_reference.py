"""(fork) 落盘前确认的整库推演为了快只读几列、先筛候选; 结果必须和不做任何优化、逐片过每道门完全一样."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings, NfoConfig
from amane.db.models import IdentityVerdict, MediaFileStatus
from amane.db.series_state import active_names
from amane.enums import LibrarySeriesKind
from amane.handlers.duplicates import find_duplicates
from amane.handlers.identity import identity_gate
from amane.handlers.organize_preflight import OrganizeGate, organize_preflight
from amane.handlers.series_folder import current_mismatched_folder, series_folder_approved
from amane.library.rules import is_in_reserved_dir
from amane.organize.duplicates import file_version
from amane.organize.misfit import is_misfit, is_series_entry
from amane.organize.path_templates import missing_template_fields, single_library_series_template_error
from amane.parsing import version_folders

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _naive(repo: Repository, hot: HotSettings) -> set[tuple[OrganizeGate, int]]:
    """每个文件取整行、逐道门问一遍."""
    libraries = {lib.id: lib for lib in await repo.list_libraries() if lib.id is not None}
    async with repo._session() as session:
        active = await active_names(session)
    out: set[tuple[OrganizeGate, int]] = set()
    duplicate_held: set[int] = set()
    for media in sorted(await repo.list_media_files(limit=None), key=lambda m: m.id or 0):
        assert media.id is not None
        if media.metadata_id is None or await repo.list_organize_history(media_file_id=media.id):
            continue
        film = await repo.get_metadata(media.metadata_id)
        library = libraries.get(media.library_id)
        path = Path(media.path)
        if film is None or library is None or not library.contains(path) or is_in_reserved_dir(path):
            continue
        if await identity_gate(repo, media):
            out.add((OrganizeGate.IDENTITY, media.id))
        if file_version(media, film.content_type, disk=False).conflict is not None:
            out.add((OrganizeGate.VERSION_MISMATCH, media.id))
        if hot.nfo.duplicate_check:
            found = await find_duplicates(repo, media, film, disk=False, also_held=duplicate_held)
            review = await repo.get_duplicate_review_by_media(media.id)
            approved = set(review.approved_other_ids or []) if review and review.resolution == "keep_both" else set()
            if found and not {f.id for f in found} <= approved:
                duplicate_held.add(media.id)
                out.add((OrganizeGate.DUPLICATE, media.id))
        is_active = bool(film.series) and film.series.strip() in active
        misfit_library = libraries.get(library.misfit_target_id or 0)
        misplaced = misfit_library is not None and is_misfit(library.series_kind, film.series, active=is_active)
        if (
            not misplaced
            and hot.nfo.series_folder_check
            and await current_mismatched_folder(repo, path, film, Path(library.path)) is not None
            and not series_folder_approved(await repo.get_series_folder_review_by_media(media.id), film)
        ):
            out.add((OrganizeGate.SERIES_FOLDER, media.id))
        target = misfit_library if misplaced else libraries.get(library.organize_target_id or 0)
        target = target or library
        assert target.id is not None
        genders = (await repo.get_films_actor_genders([film])).get(film.id or 0)
        if (
            not is_series_entry(film.series, active=is_active) and single_library_series_template_error(target)
        ) or missing_template_fields(target, film, genders):
            out.add((OrganizeGate.MISSING_FIELDS, media.id))
    return out


async def test_preflight_equals_the_unoptimized_walk(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "lib"
    monkeypatch.setattr(version_folders, "_folders", ())
    version_folders.register_version_folders([(str(root / "v"), "cracked")])
    pending = await repo.create_library(name="pending", path=str(tmp_path / "pending"), video_template="{number}")
    single = await repo.create_library(
        name="single",
        path=str(root),
        video_template="{studio}/{number}",
        series_kind=LibrarySeriesKind.SINGLE,
        misfit_target_id=pending.id,
    )
    series_lib = await repo.create_library(
        name="series",
        path=str(tmp_path / "series"),
        video_template="{series}/{number}",
        series_kind=LibrarySeriesKind.SERIES,
        misfit_target_id=pending.id,
    )
    assert single.id is not None and series_lib.id is not None

    films: list[tuple[str, str | None, str | None]] = [
        ("AIAV-001", "夏の思い出", "甲社"),
        ("AIAV-002", None, "甲社"),
        ("AIAV-003", "夏の思い出", None),
        ("AIAV-004", None, None),
        ("AIAV-005", "夏の思い出", "甲社"),
        ("AIAV-006", None, "甲社"),
        ("AIAV-007", None, "甲社"),
        ("T28-908", None, "甲社"),
    ]
    ids: dict[str, int] = {}
    for number, series, studio in films:
        meta = await repo.upsert_metadata(number=number, series=series, studio=studio)
        assert meta.id is not None
        ids[number] = meta.id

    async def add(lib_id: int, base: Path, relative: str, number: str) -> int:
        video = base / relative
        video.parent.mkdir(parents=True, exist_ok=True)
        video.write_bytes(b"v" + relative.encode())
        media = await repo.create_media_file(
            lib_id, path=str(video), number=number, status=MediaFileStatus.SCRAPED, metadata_id=ids[number]
        )
        assert media.id is not None
        return media.id

    await add(series_lib.id, tmp_path / "series", "冬の記録/AIAV-001/AIAV-001.mp4", "AIAV-001")
    await add(series_lib.id, tmp_path / "series", "夏の思い出。/AIAV-005/AIAV-005.mp4", "AIAV-005")
    await add(single.id, root, "a/AIAV-002.mp4", "AIAV-002")
    await add(single.id, root, "b/AIAV-002 x.mp4", "AIAV-002")
    await add(single.id, root, "c/AIAV-002 y.mp4", "AIAV-002")
    await add(single.id, root, "AIAV-003.mp4", "AIAV-003")
    await add(single.id, root, "AIAV-004.mp4", "AIAV-004")
    await add(single.id, root, "v/AIAV-004-流出.mp4", "AIAV-004")  # 文件夹定的是破解, 文件名写流出
    pending_identity = await add(single.id, root, "AIAV-006.mp4", "AIAV-006")
    await add(single.id, root, "AIAV-007.mp4", "AIAV-007")
    await add(single.id, root, ".amane_trash/AIAV-007.mp4", "AIAV-007")
    await add(single.id, tmp_path / "elsewhere", "AIAV-007.mp4", "AIAV-007")
    await add(single.id, root, "e/aiav00007hhb.mp4", "AIAV-007")
    await repo.hold_identity(
        pending_identity,
        ids["AIAV-006"],
        verdict=IdentityVerdict.NO,
        confidence=None,
        reason="",
        file_duration=None,
        difference_reasons=[],
        differences=[],
    )
    done = await add(single.id, root, "done/AIAV-002.mp4", "AIAV-002")  # 整理过的不再算
    await repo.add_organize_history(
        media_file_id=done,
        metadata_id=ids["AIAV-002"],
        number="AIAV-002",
        source_library_id=single.id,
        source_path=str(root / "x.mp4"),
        dest_path=str(root / "done/AIAV-002.mp4"),
        dest_library_id=single.id,
    )
    await add(single.id, root, "T28-908.mp4", "T28-908")  # 系列名本身带数字

    hot = HotSettings(nfo=NfoConfig(duplicate_check=True, series_folder_check=True))
    got = {(hit.gate, hit.media_file_id) for hit in await organize_preflight(repo, hot)}

    assert got == await _naive(repo, hot)
    assert {gate for gate, _ in got} == set(OrganizeGate)  # 每道门都有样本, 对比才有意义
