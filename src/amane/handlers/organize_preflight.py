"""(fork) 整库推演整理的门槛 (只读): 让「落盘前确认」页在落盘前一次看到整理时会拦下哪些片 (要求 D-21).

待审项那一道门由 ``db/repos/unresolved.py`` 归拢; 这里算其余的门, 每一道都用整理时用的同一个判定函数. 全库约万部要在两秒内算完,
所以只看库里的记录与路径写法, 不访问片库硬盘 (因此「文件已不在盘上」「目标位置被别的文件占着」这两种要到整理时才知道).
分段还没凑齐只拦自动整理, 不算.
"""

import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

from ..db.holds import touches
from ..library.rules import is_in_reserved_dir
from ..organize.misfit import is_misfit, is_series_entry
from ..organize.path_templates import (
    empty_placeholders,
    missing_template_fields,
    missing_template_fields_error,
    single_library_series_template_error,
)
from ..organize.series_folder import is_exempt_folder, series_folder_of
from ..organize.template import METADATA_FALLBACK_KEYS, PathEngine
from .duplicates import find_duplicates
from .identity import identity_gate
from .series_folder import current_mismatched_folder, folder_name_for, mismatched_folder, series_folder_approved

if TYPE_CHECKING:
    from ..config import HotSettings
    from ..db.models import Library, MediaFile, Metadata
    from ..db.repos.unresolved import PreflightInputs
    from ..db.repository import Repository

_ACTOR_PLACEHOLDERS = ("actor", "actors", "actress", "actresses")


class OrganizeGate(StrEnum):
    PROCESSING_HOLD = "processing_hold"
    IDENTITY = "identity"
    DUPLICATE = "duplicate"
    SERIES_FOLDER = "series_folder"
    MISSING_FIELDS = "missing_fields"


@dataclass(frozen=True)
class GateHit:
    gate: OrganizeGate
    metadata_id: int
    media_file_id: int
    number: str
    path: str
    folder: str | None = None
    """``series_folder``: 现在的系列文件夹名."""
    series: str | None = None
    """``series_folder``: 条目的系列 (没有系列时是片商 / 厂牌)."""
    detail: str = ""
    """``duplicate``: 库里已有那份的路径; ``missing_fields``: 缺什么."""


def _uses_actors(library: Library) -> bool:
    templates = (library.video_template, library.nfo_template, library.thumb_template, library.poster_template)
    return any(t and any(PathEngine(t).uses(name) for name in _ACTOR_PLACEHOLDERS) for t in templates)


def _placeholders(library: Library) -> frozenset[str]:
    """这个库的各路径模板里用到的元数据占位符."""
    templates = (
        library.video_template,
        library.link_template,
        library.strm_content_template,
        library.thumb_template,
        library.poster_template,
        library.fanart_template,
        library.extrafanart_template,
        library.extrafanart_name_template,
        library.nfo_template,
        library.trailer_template,
        library.subtitle_template,
    )
    engines = [PathEngine(t) for t in templates if t]
    return frozenset(name for name in METADATA_FALLBACK_KEYS if any(e.uses(name) for e in engines))


async def _may_be_held(repo: Repository, rows: PreflightInputs) -> list[int]:
    """暂停标记的预筛 (只为快): 逐个解析全库路径要十几秒. 路径里连标记番号的数字串都没有、番号也对不上的文件不可能命中,
    其余的交给整理用的 ``held_media_ids`` 判."""
    keys = await repo.processing_hold_keys()
    if not keys:
        return []
    needles: list[str] = []
    for key in keys:
        runs = re.findall(r"\d+", key)
        needle = max(runs, key=len).lstrip("0") if runs and not key.startswith("date:") else ""
        if not needle:  # 认不出数字串的标记: 不预筛
            return [f.id for f in rows.pending if f.id is not None]
        needles.append(needle)
    pattern = re.compile("|".join(map(re.escape, sorted(set(needles)))))
    out: list[int] = []
    for media in rows.pending:
        film = rows.films.get(media.metadata_id or 0)
        if media.id is not None and (
            touches(media.number, keys)
            or touches(film.number if film else None, keys)
            or pattern.search(unicodedata.normalize("NFKC", media.path))
        ):
            out.append(media.id)
    return out


async def organize_preflight(repo: Repository, hot: HotSettings) -> list[GateHit]:
    """还没整理过的文件里, 整理时会被待审项以外的门槛拦下的. 一个文件可以同时命中几道门."""
    rows = await repo.preflight_inputs()
    libraries = {lib.id: lib for lib in await repo.list_libraries() if lib.id is not None}
    held = await repo.held_media_ids(await _may_be_held(repo, rows))
    used = {lib_id: _placeholders(lib) for lib_id, lib in libraries.items()}
    single_errors = {lib_id: single_library_series_template_error(lib) for lib_id, lib in libraries.items()}
    genders: Mapping[int, Mapping] = {}
    if any(_uses_actors(lib) for lib in libraries.values()):
        genders = await repo.get_films_actor_genders(list(rows.films.values()))
    hits: list[GateHit] = []
    duplicate_held: set[int] = set()
    for media in rows.pending:
        film = rows.films.get(media.metadata_id or 0)
        library = libraries.get(media.library_id)
        if film is None or library is None or media.id is None or film.id is None:
            continue
        path = Path(media.path)
        if not library.contains(path) or is_in_reserved_dir(path):
            continue

        def hit(
            gate: OrganizeGate,
            *,
            folder: str | None = None,
            series: str | None = None,
            detail: str = "",
            _media: MediaFile = media,
            _film: Metadata = film,
        ) -> None:
            assert _media.id is not None and _film.id is not None
            hits.append(GateHit(gate, _film.id, _media.id, _film.number, _media.path, folder, series, detail))

        if media.id in held:
            hit(OrganizeGate.PROCESSING_HOLD)
            continue
        if (media.id in rows.identity_files or film.id in rows.duration_films) and await identity_gate(repo, media):
            hit(OrganizeGate.IDENTITY)
        if hot.nfo.duplicate_check and film.id in rows.multi_file_films:
            full = await repo.get_metadata(film.id)  # 内容比对要站点快照里的片长
            found = await find_duplicates(repo, media, full or film, disk=False, also_held=duplicate_held)
            review = await repo.get_duplicate_review_by_media(media.id)
            approved = set(review.approved_other_ids or []) if review and review.resolution == "keep_both" else set()
            if found and not {f.id for f in found} <= approved:
                duplicate_held.add(media.id)
                hit(OrganizeGate.DUPLICATE, detail=found[0].path)

        active = bool(film.series) and film.series.strip() in rows.active_series
        misfit_library = libraries.get(library.misfit_target_id or 0)
        misplaced = misfit_library is not None and is_misfit(library.series_kind, film.series, active=active)
        if not misplaced and hot.nfo.series_folder_check:
            root = Path(library.path)
            folder = series_folder_of(path, film.number, root)
            if (
                folder is not None
                and not is_exempt_folder(folder)
                # 先不带分类别名规则比 (纯计算), 不一致的少数才读规则再判一次.
                and mismatched_folder(path, film, root) is not None
                and await current_mismatched_folder(repo, path, film, root) is not None
                and not series_folder_approved(rows.series_reviews.get(media.id), film)
            ):
                hit(OrganizeGate.SERIES_FOLDER, folder=folder, series=folder_name_for(film))

        target = misfit_library if misplaced else libraries.get(library.organize_target_id or 0)
        target = target or library
        assert target.id is not None
        if not is_series_entry(film.series, active=active) and (error := single_errors[target.id]):
            hit(OrganizeGate.MISSING_FIELDS, detail=error)
        elif used[target.id] & empty_placeholders(film, genders.get(film.id)) and (
            missing := missing_template_fields(target, film, genders.get(film.id))
        ):
            hit(OrganizeGate.MISSING_FIELDS, detail=missing_template_fields_error(target, missing))
    return hits
