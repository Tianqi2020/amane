"""总集编与待弃置单独放: 哪些影片算, 整理时放进哪个媒体库. 115 归档用同两条判据 (``Repository.compilations_apart``、
``Repository.discard_candidates``).

待弃置 (内容已在库的可弃置候选) 先于总集编. 标记撤掉的片还在待弃置文件夹里时, 按整理记录找回来源库移回去."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ..concurrency.detached import SharedReads, Stalled
from ..enums import LibrarySeriesKind, MoveMode
from ..organize.misfit import is_misfit, is_series_entry
from ..utils.path import is_any_descendant, path_is_under, path_key, resolved_path, stored_forms
from ..utils.threads import path_is_dir
from .kinds import CompilationKind

if TYPE_CHECKING:
    from ..config.manager import CompilationConfig
    from ..db.models import Library, Metadata
    from ..db.repository import Repository
    from .models import Overlap

__all__ = [
    "ApartLibraries",
    "DiscardMove",
    "DiscardOverview",
    "DiscardProblem",
    "Home",
    "apart_libraries",
    "discard_overview",
]

logger = structlog.get_logger()

SINGLE_NAME = "总集编"
SERIES_NAME = "总集编系列"
DISCARD_NAME = "待弃置"
DISCARD_SERIES_NAME = "待弃置系列"

_MAPPED_S = 3.0
"""查映射盘最多等多久 (只查本机, 网络提供程序卡住时才会超时)."""
_MAPPED = SharedReads()


@dataclass(frozen=True, slots=True)
class Home:
    """待弃置库里一个文件的来源库, 以及它的整理去向与纠错去向."""

    source: Library
    organize: Library | None = None
    misfit: Library | None = None

    def destination(self, series: str | None, *, series_active: bool) -> Library:
        """按来源库的纠错规则, 现在该放进哪个库."""
        if self.misfit is not None and is_misfit(self.source.series_kind, series, active=series_active):
            return self.misfit
        return self.organize or self.source

    @property
    def libraries(self) -> list[Library]:
        return [item for item in (self.source, self.organize, self.misfit) if item is not None]


@dataclass(frozen=True, slots=True)
class ApartLibraries:
    """放总集编与待弃置的库. 没设置文件夹的为空."""

    kinds: Sequence[CompilationKind] = ()
    single: Library | None = None
    series: Library | None = None
    others: list[Library] = field(default_factory=list)
    """不含正在整理的库."""
    discard: Library | None = None
    discard_series: Library | None = None
    in_discard: bool = False
    """正在整理的就是待弃置库."""
    homes: Mapping[int, Home] = field(default_factory=dict)
    """``media_file_id`` -> 移回去的依据; 只在整理待弃置库时有."""
    back_ids: frozenset[int] = frozenset()
    """``homes`` 里各库的 id."""

    def discards(self, library: Library) -> bool:
        """``library`` 是不是待弃置库."""
        return any(item is not None and item.id == library.id for item in (self.discard, self.discard_series))

    async def library_for(
        self, repo: Repository, metadata: Metadata, *, series_active: bool, media_file_id: int | None = None
    ) -> Library | None:
        """这部片该放进的库: 待弃置, 其次总集编, 再次从待弃置移回. 都不是时为空."""
        if metadata.id is None:
            return None
        series = is_series_entry(metadata.series, active=series_active)
        if (self.discard or self.discard_series) and await repo.discard_candidates([metadata.id]):
            target = (self.discard_series if series else None) or self.discard
            if target is None and self.in_discard:
                target = self.discard_series  # 只设了系列文件夹: 已经在里面的单集候选不移回
            if target is not None:
                return target
        if (self.single or self.series) and await repo.compilations_apart(self.kinds, [metadata.id]):
            target = self.series if series and self.series is not None else self.single
            if target is not None:
                return target
        home = self.homes.get(media_file_id) if media_file_id is not None else None
        return home.destination(metadata.series, series_active=series_active) if home is not None else None


async def apart_libraries(
    repo: Repository, config: CompilationConfig, library: Library, safe_dirs: Sequence[Path] | None
) -> ApartLibraries | str:
    """设置里的文件夹对应的媒体库, 还不是媒体库的按 ``library`` 的配置建一个. 用不了时返回原因.

    只有整理方式为「移动」的库才分出去: 复制或链接会让同一个文件在两个库各留一行.
    """
    if library.move_mode is not MoveMode.MOVE:
        return ApartLibraries()
    wanted: list[tuple[str, str, LibrarySeriesKind]] = []
    if config.folder_kinds:
        wanted += [
            (config.folder, SINGLE_NAME, LibrarySeriesKind.SINGLE),
            (config.series_folder, SERIES_NAME, LibrarySeriesKind.SERIES),
        ]
    wanted += [
        (config.discard_folder, DISCARD_NAME, LibrarySeriesKind.SINGLE),
        (config.discard_series_folder, DISCARD_SERIES_NAME, LibrarySeriesKind.SERIES),
    ]
    found: dict[str, Library] = {}
    every = await repo.list_libraries()
    for raw, name, layout in wanted:
        if not raw:
            continue
        path = await asyncio.to_thread(resolved_path, raw)
        discarding = name in (DISCARD_NAME, DISCARD_SERIES_NAME)
        if discarding and (busy := _in_use(every, {path_key(str(path))})):
            return (
                f"「{name}」的文件夹被媒体库「{busy[0].name}」占用 (设了去向或系列口径、或是别的库的去向的库的根目录, "
                f"或与它的额外文件夹重叠), 不能当待弃置文件夹: {raw}"
            )
        if path_key(str(path)) == path_key(library.path):
            found[name] = library
            continue
        if safe_dirs is not None and not is_any_descendant(path, *safe_dirs):
            return f"「{name}」的文件夹不在允许访问的目录里: {raw}"
        if any(path_is_under(str(path), root) or path_is_under(root, str(path)) for root in library.roots):
            return f"「{name}」的文件夹与媒体库「{library.name}」互相嵌套: {raw}"
        try:
            target = await repo.library_at(library, name=name, path=str(path), layout=layout)
        except ValueError as exc:
            return str(exc)
        if not await path_is_dir(Path(target.path)):
            return f"「{name}」的文件夹不存在: {raw}"
        found[name] = target
    discard, discard_series = found.get(DISCARD_NAME), found.get(DISCARD_SERIES_NAME)
    in_discard = any(item is not None and item.id == library.id for item in (discard, discard_series))
    homes = await _homes(repo, library, await _aside_folders(config), check_disk=True) if in_discard else {}
    back = {item.id: item for home in homes.values() for item in home.libraries if item.id is not None}
    others = {item.id: item for item in (*found.values(), *back.values()) if item.id != library.id}
    return ApartLibraries(
        kinds=tuple(config.folder_kinds),
        single=found.get(SINGLE_NAME),
        series=found.get(SERIES_NAME),
        others=list(others.values()),
        discard=discard,
        discard_series=discard_series,
        in_discard=in_discard,
        homes=homes,
        back_ids=frozenset(back),
    )


def _in_use(every: Sequence[Library], keys: Collection[str]) -> list[Library]:
    """占着 ``keys`` 里某个文件夹、平常收片的库. 两种: 根目录 (含额外文件夹) 在里面, 且设了整理去向、纠错去向或系列口径,
    或是别的库的整理去向、纠错去向; 任何库的额外文件夹与它相同或互相嵌套 (按它另建库会和这个库重叠).
    它不能当中转的待弃置库, 里面没标记的片会被当成「标记已撤」移走. 整理与概览都按这里判."""
    targets = {target for item in every for target in (item.organize_target_id, item.misfit_target_id)}
    return [
        item
        for item in every
        if (
            (
                item.organize_target_id is not None
                or item.misfit_target_id is not None
                or item.series_kind is not LibrarySeriesKind.NONE
                or item.id in targets
            )
            and any(path_key(root) in keys for root in item.roots)
        )
        or any(path_is_under(extra, key) or path_is_under(key, extra) for extra in item.extra_paths for key in keys)
    ]


async def _aside_folders(config: CompilationConfig) -> set[str]:
    """四个单独放的文件夹的比较键: 它们只是中转, 不算「原来的媒体库」."""
    raws = (config.folder, config.series_folder, config.discard_folder, config.discard_series_folder)
    return {path_key(str(await asyncio.to_thread(resolved_path, raw))) for raw in raws if raw}


async def _homes(repo: Repository, library: Library, aside: Collection[str], *, check_disk: bool) -> dict[int, Home]:
    """待弃置库 ``library`` 里各文件移回去的依据. 来源库或它设了的去向用不了的不给 (留在原处). 只读.

    ``check_disk`` 为假时不看文件夹还在不在 (不访问磁盘)."""
    assert library.id is not None
    passing = [item.id for item in await repo.list_libraries() if item.id is not None and path_key(item.path) in aside]
    sources = await repo.latest_sources(library.id, passing)
    known: dict[int, Home | None] = {}
    for source_id in set(sources.values()):
        known[source_id] = await _home(repo, source_id, aside, check_disk=check_disk)
    return {media_id: home for media_id, source_id in sources.items() if (home := known[source_id]) is not None}


async def _home(repo: Repository, source_id: int, aside: Collection[str], *, check_disk: bool) -> Home | None:
    source = await repo.get_library(source_id)
    if source is None:
        return None
    targets: list[Library | None] = []
    for target_id in (source.organize_target_id, source.misfit_target_id):
        target = None
        if target_id is not None:
            target = await repo.get_library(target_id)
            if target is None or path_key(target.path) in aside:
                return None
            if check_disk and not await path_is_dir(Path(target.path)):
                return None
        targets.append(target)
    organize, misfit = targets
    if check_disk and organize is None and not await path_is_dir(Path(source.path)):
        return None
    return Home(source, organize, misfit)


@dataclass(frozen=True, slots=True)
class DiscardMove:
    """下次整理会移进或移出待弃置的一个文件."""

    metadata_id: int
    number: str
    path: str
    overlap: Overlap | None = None
    """移进时: 最强的一条依据."""
    home: str | None = None
    """移回时: 目标库的根目录; 为空表示找不到原来的媒体库, 会留在原处."""


class DiscardProblem(StrEnum):
    """概览没有列出进出, 或列出的可能不准的原因."""

    FAILED = "failed"
    LIBRARY_IN_USE = "library_in_use"
    """待弃置文件夹被媒体库占用 (见 ``_in_use``), 整理会拒绝."""
    MAPPING_TIMEOUT = "mapping_timeout"
    """映射盘没查到, 按字面比: 进出照常列出, 但可能不准."""


@dataclass(frozen=True, slots=True)
class DiscardOverview:
    entering: tuple[DiscardMove, ...] = ()
    leaving: tuple[DiscardMove, ...] = ()
    problem: DiscardProblem | None = None
    problem_libraries: tuple[str, ...] = ()


async def _folder_forms(raws: Iterable[str]) -> tuple[dict[str, tuple[str, ...]], bool]:
    """每个填写的文件夹在库记录里可能的写法 (``stored_forms``), 以及是否超时. 在线程里查, 超时按字面."""
    wanted = tuple(dict.fromkeys(raw for raw in raws if raw))

    def look() -> dict[str, tuple[str, ...]]:
        return {raw: stored_forms(raw) for raw in wanted}

    try:
        return await _MAPPED.read("\n".join(wanted), look, timeout=_MAPPED_S), False
    except Stalled:
        logger.warning("mapped drive lookup timed out, comparing paths literally")
        return {raw: (os.path.abspath(raw),) for raw in wanted}, True  # noqa: PTH100


async def discard_overview(repo: Repository, config: CompilationConfig) -> DiscardOverview | None:
    """两个待弃置文件夹都没设时为空. 只读: 不建媒体库, 不建目录, 也不访问磁盘 (只比库记录里存的路径, 网络盘没响应时页面不受连累)."""
    if not config.discard_folder and not config.discard_series_folder:
        return None
    raws = (config.folder, config.series_folder, config.discard_folder, config.discard_series_folder)
    forms, timed_out = await _folder_forms(raws)
    folders = [form for raw in (config.discard_folder, config.discard_series_folder) if raw for form in forms[raw]]
    keys = {path_key(folder) for folder in folders}
    every = await repo.list_libraries()
    if busy := tuple(item.name for item in _in_use(every, keys)):  # 整理会拒绝, 这里不列
        logger.warning("discard folder is a library in use", libraries=busy)
        return DiscardOverview(problem=DiscardProblem.LIBRARY_IN_USE, problem_libraries=busy)
    libraries = [item for item in every if item.move_mode is MoveMode.MOVE]
    candidates = await repo.discard_candidates()

    entering: list[DiscardMove] = []
    move_ids = {item.id for item in libraries}
    for film in await repo.get_metadata_by_ids(list(candidates)):
        assert film.id is not None
        # 只设了系列文件夹时, 单集片不移.
        if not config.discard_folder and not is_series_entry(film.series, active=await repo.series_active(film.series)):
            continue
        entering.extend(
            DiscardMove(film.id, film.number, media.path, overlap=candidates[film.id][0])
            for media in await repo.get_media_by_metadata_id(film.id)
            if media.library_id in move_ids and not any(path_is_under(media.path, folder) for folder in folders)
        )

    leaving: list[DiscardMove] = []
    aside = {path_key(form) for raw in raws if raw for form in forms[raw]}
    for library in libraries:
        assert library.id is not None
        # 只有整理待弃置库本身才移回 (同 ``apart_libraries``).
        if path_key(library.path) not in keys:
            continue
        media_files = [
            item
            for item in await repo.list_media_files(library_id=library.id, limit=None)
            if item.metadata_id is not None and item.metadata_id not in candidates
        ]
        if not media_files:
            continue
        homes = await _homes(repo, library, aside, check_disk=False)
        ids = [item.metadata_id for item in media_files if item.metadata_id is not None]
        films = {film.id: film for film in await repo.get_metadata_by_ids(ids)}
        apart = await repo.compilations_apart(config.folder_kinds, ids)
        for media in media_files:
            if media.id is None or (film := films.get(media.metadata_id)) is None or film.id is None:
                continue
            active = await repo.series_active(film.series)
            target: str | None = None
            if film.id in apart:  # 撤了待弃置但还是总集编: 去总集编文件夹
                series = is_series_entry(film.series, active=active)
                raw = (config.series_folder if series else "") or config.folder
                target = forms[raw][-1] if raw else None
            if target is None and (home := homes.get(media.id)) is not None:
                target = home.destination(film.series, series_active=active).path
            leaving.append(DiscardMove(film.id, film.number, media.path, home=target))

    return DiscardOverview(
        entering=tuple(sorted(entering, key=lambda item: (item.number, item.path))),
        leaving=tuple(sorted(leaving, key=lambda item: (item.number, item.path))),
        problem=DiscardProblem.MAPPING_TIMEOUT if timed_out else None,
    )
