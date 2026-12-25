"""(fork) 整库推演整理的门槛 (只读): 让「落盘前确认」页在落盘前一次看到整理时会拦下哪些片 (要求 D-21).

待审项那一道门由 ``db/repos/unresolved.py`` 归拢; 这里算其余的门, 每一道都用整理时用的同一个判定函数. 全库约万部要在两秒内算完,
所以只看库里的记录与路径写法, 不访问片库硬盘 (因此「文件已不在盘上」「目标位置被别的文件占着」这两种要到整理时才知道).
分段还没凑齐只拦自动整理, 不算.
"""

import asyncio
import os
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

from ..db.models import DuplicateReviewStatus, FacetKind
from ..library.rules import is_in_reserved_dir
from ..organize.misfit import is_misfit, is_series_entry
from ..organize.path_templates import (
    empty_placeholders,
    missing_template_fields,
    missing_template_fields_error,
    single_library_series_template_error,
)
from ..organize.template import METADATA_FALLBACK_KEYS, PathEngine
from ..utils.path import path_key
from .duplicates import find_duplicates
from .identity import identity_gate
from .series_folder import folder_name_for, mismatched_folder, series_folder_approved

if TYPE_CHECKING:
    from ..config import HotSettings
    from ..db.models import DuplicateReview, Library, MediaFile, Metadata
    from ..db.repos.unresolved import PreflightInputs
    from ..db.repository import Repository

_ACTOR_PLACEHOLDERS = ("actor", "actors", "actress", "actresses")

YIELD_EVERY = 50
"""逐部判断每这么多部让出一次事件循环, 别的页面和任务不被卡住."""


class OrganizeGate(StrEnum):
    PROCESSING_HOLD = "processing_hold"
    IDENTITY = "identity"
    DUPLICATE = "duplicate"
    SERIES_FOLDER = "series_folder"
    MISSING_FIELDS = "missing_fields"


class _Duplicates:
    """查重要读的行一次读齐 (口径同 ``list_duplicate_candidates`` / ``get_duplicate_review_by_media``)."""

    def __init__(self, libraries: list[Library], files: list[MediaFile], reviews: list[DuplicateReview]) -> None:
        self.libraries = libraries
        self.files = {f.id: f for f in files}
        self.by_film: dict[int, list[MediaFile]] = {}
        for f in files:
            self.by_film.setdefault(f.metadata_id or 0, []).append(f)
        self.reviews: dict[int, DuplicateReview] = {}
        for review in reviews:
            if review.media_file_id is not None:
                self.reviews.setdefault(review.media_file_id, review)
        self.pending = {
            r.media_file_id for r in reviews if r.status is DuplicateReviewStatus.PENDING and r.media_file_id
        }

    async def list_libraries(self) -> list[Library]:
        return self.libraries

    async def list_duplicate_candidates(self, metadata_id: int, exclude_media_file_id: int) -> list[MediaFile]:
        return [
            f for f in self.by_film.get(metadata_id, []) if f.id != exclude_media_file_id and f.id not in self.pending
        ]

    async def get_duplicate_review_by_media(self, media_file_id: int) -> DuplicateReview | None:
        return self.reviews.get(media_file_id)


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


def _root_keys(library: Library) -> tuple[str, ...]:
    """本库各文件夹的比较键, 带结尾分隔符 (同 ``Library.contains`` 的口径)."""
    return tuple(os.path.join(path_key(root), "") for root in library.roots)  # noqa: PTH118


def _compact(text: str) -> str:
    """只留字母数字并去掉 0: 分隔符和补零写法不同的番号, 压出来是一样的."""
    return "".join(c for c in text if c.isalnum() and c != "0")


def _hold_needles(keys: frozenset[str]) -> list[tuple[str, str, str]] | None:
    """每个标记键的 (字母串, 数字串, 压紧写法); 认不出形状的返回 None (不预筛)."""
    needles: set[tuple[str, str, str]] = set()
    for key in keys:
        if match := re.fullmatch(r"(?:fc2:|([a-z]+))-?0*([0-9]+)", key):
            needles.add((match[1] or "", match[2], _compact(key.removeprefix("fc2:"))))
        else:
            return None
    return sorted(needles)


async def _may_be_held(repo: Repository, rows: PreflightInputs) -> list[int]:
    """暂停标记的预筛 (只为快): 逐个解析全库番号与路径要十几秒. 宁可多认: 字母串与数字串同时出现, 或压紧写法出现
    (系列名本身带数字的, 如 ``T28-430``), 都交给整理用的 ``held_media_ids`` 判."""
    keys = await repo.processing_hold_keys()
    if not keys:
        return []
    needles = _hold_needles(keys)
    if needles is None:
        return [f.id for f in rows.pending if f.id is not None]
    out: list[int] = []
    for media in rows.pending:
        film = rows.films.get(media.metadata_id or 0)
        text = unicodedata.normalize("NFKC", f"{media.number} {film.number if film else ''} {media.path}").casefold()
        packed = _compact(text)
        if media.id is not None and any(
            (letters in text and digits in text) or compact in packed for letters, digits, compact in needles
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
    # 每个文件都要判在不在库里: 库目录先归一好, 逐个建 Path 比父目录在几万个文件上要一秒多.
    roots = {lib_id: _root_keys(lib) for lib_id, lib in libraries.items()}
    checked: set[int] = set()
    if hot.nfo.duplicate_check:
        checked = {f.metadata_id for f in rows.pending if f.metadata_id in rows.multi_file_films}
    duplicates = _Duplicates(list(libraries.values()), *await repo.preflight_duplicates(checked))
    checked_films = {m.id: m for m in await repo.get_metadata_by_ids(sorted(checked))}
    # 模板要的资料缺着的, 攒起来一次读整行.
    incomplete: list[tuple[MediaFile, int, Library]] = []
    hits: list[GateHit] = []
    duplicate_held: set[int] = set()
    unsettled: list[tuple[MediaFile, Metadata, Path, Path, str]] = []
    for index, media in enumerate(rows.pending):
        if index % YIELD_EVERY == 0:
            await asyncio.sleep(0)
        film = rows.films.get(media.metadata_id or 0)
        library = libraries.get(media.library_id)
        if film is None or library is None or media.id is None or film.id is None:
            continue
        path = Path(media.path)
        key = path_key(media.path)
        if not (key.startswith(roots[media.library_id]) or f"{key}{os.sep}" in roots[media.library_id]) or (
            is_in_reserved_dir(path)
        ):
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
            # 内容比对要整行 (文件的实测时长、影片的站点快照)
            whole_file, whole_film = duplicates.files.get(media.id), checked_films.get(film.id)
            if whole_file is None or whole_film is None:
                continue
            found = await find_duplicates(duplicates, whole_file, whole_film, disk=False, also_held=duplicate_held)
            review = duplicates.reviews.get(media.id)
            approved = set(review.approved_other_ids or []) if review and review.resolution == "keep_both" else set()
            if found and not {f.id for f in found} <= approved:
                duplicate_held.add(media.id)
                hit(OrganizeGate.DUPLICATE, detail=found[0].path)

        active = bool(film.series) and film.series.strip() in rows.active_series
        misfit_library = libraries.get(library.misfit_target_id or 0)
        misplaced = misfit_library is not None and is_misfit(library.series_kind, film.series, active=active)
        if not misplaced and hot.nfo.series_folder_check:
            root = Path(library.path)
            # 先不带分类别名规则比 (纯计算); 不一致的少数攒起来, 规则一次读齐再判.
            folder = mismatched_folder(path, film, root)
            if folder is not None and not series_folder_approved(rows.series_reviews.get(media.id), film):
                unsettled.append((media, film, path, root, folder))

        target = misfit_library if misplaced else libraries.get(library.organize_target_id or 0)
        target = target or library
        assert target.id is not None
        if not is_series_entry(film.series, active=active) and (error := single_errors[target.id]):
            hit(OrganizeGate.MISSING_FIELDS, detail=error)
        elif empty_placeholders(film, genders.get(film.id), only=used[target.id]):
            incomplete.append((media, film.id, target))
    whole_films = {m.id: m for m in await repo.get_metadata_by_ids([film_id for _, film_id, _ in incomplete])}
    for index, (media, film_id, target) in enumerate(incomplete):
        if index % YIELD_EVERY == 0:
            await asyncio.sleep(0)
        whole = whole_films.get(film_id)
        if whole is None or not (missing := missing_template_fields(target, whole, genders.get(film_id))):
            continue
        assert media.id is not None
        detail = missing_template_fields_error(target, missing)
        hits.append(GateHit(OrganizeGate.MISSING_FIELDS, film_id, media.id, whole.number, media.path, detail=detail))
    names = [folder for *_, folder in unsettled]
    rules = await repo.load_rules_for_names(
        {FacetKind.SERIES: names, FacetKind.STUDIO: names, FacetKind.PUBLISHER: names}
    )
    for media, film, path, root, folder in unsettled:
        assert media.id is not None and film.id is not None
        if mismatched_folder(path, film, root, rules) is not None:
            hits.append(
                GateHit(
                    OrganizeGate.SERIES_FOLDER,
                    film.id,
                    media.id,
                    film.number,
                    media.path,
                    folder,
                    folder_name_for(film),
                )
            )
    return sorted(hits, key=lambda h: h.media_file_id)
