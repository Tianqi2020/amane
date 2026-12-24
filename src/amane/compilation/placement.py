"""总集编单独放: 哪些影片算, 整理时放进哪个媒体库. 115 归档用同一条判据 (``Repository.compilations_apart``)."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from ..enums import LibrarySeriesKind, MoveMode
from ..organize.misfit import is_series_entry
from ..utils.path import is_any_descendant, path_is_under, path_key, resolved_path
from ..utils.threads import path_is_dir
from .kinds import CompilationKind

if TYPE_CHECKING:
    from ..config.manager import CompilationConfig
    from ..db.models import Library, Metadata
    from ..db.repository import Repository

__all__ = ["ApartLibraries", "apart_libraries"]

SINGLE_NAME = "总集编"
SERIES_NAME = "总集编系列"


@dataclass(frozen=True, slots=True)
class ApartLibraries:
    """放总集编的两个库. 没设置文件夹的一个为空."""

    kinds: Sequence[CompilationKind] = ()
    single: Library | None = None
    series: Library | None = None
    others: list[Library] = field(default_factory=list)
    """不含正在整理的库."""

    async def library_for(self, repo: Repository, metadata: Metadata, *, series_active: bool) -> Library | None:
        """这部片该放进的库; 不是总集编、或没设置对应文件夹时为空."""
        if metadata.id is None or (self.single is None and self.series is None):
            return None
        if not await repo.compilations_apart(self.kinds, [metadata.id]):
            return None
        if self.series is not None and is_series_entry(metadata.series, active=series_active):
            return self.series
        return self.single


async def apart_libraries(
    repo: Repository, config: CompilationConfig, library: Library, safe_dirs: Sequence[Path] | None
) -> ApartLibraries | str:
    """设置里的两个文件夹对应的媒体库, 还不是媒体库的按 ``library`` 的配置建一个. 用不了时返回原因.

    只有整理方式为「移动」的库才分出总集编: 复制或链接会让同一个文件在两个库各留一行.
    """
    if not config.folder_kinds or library.move_mode is not MoveMode.MOVE:
        return ApartLibraries()
    found: dict[LibrarySeriesKind, Library] = {}
    for raw, name, layout in (
        (config.folder, SINGLE_NAME, LibrarySeriesKind.SINGLE),
        (config.series_folder, SERIES_NAME, LibrarySeriesKind.SERIES),
    ):
        if not raw:
            continue
        path = await asyncio.to_thread(resolved_path, raw)
        if path_key(str(path)) == path_key(library.path):
            found[layout] = library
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
        found[layout] = target
    return ApartLibraries(
        kinds=tuple(config.folder_kinds),
        single=found.get(LibrarySeriesKind.SINGLE),
        series=found.get(LibrarySeriesKind.SERIES),
        others=[target for target in found.values() if target.id != library.id],
    )
