"""「原版核实」表与 115 文件索引、片库之间的联系: 按索引更新表, 算新包放进哪个文件夹."""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING

from ...db.cloud115_models import Cloud115OriginalProblem
from ...db.repos.cloud115_originals import OriginalSeed
from ..holds import film_holds
from ..layout import UNKNOWN_FILM, ArchiveLayout, film_facts
from ..plan import already_copied
from ..restore import originals_only_in_archive
from ..rules import ensure_current_rules
from ..scope import Scope
from ..versions import Versions
from .originals import Cloud115Packing, select_originals
from .records import SourceFile

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping

    from ...compilation.kinds import CompilationKind
    from ...config.manager import Cloud115Config
    from ...db.cloud115_models import Cloud115Original
    from ...db.repository import Repository
    from ..layout import FilmFacts
    from .originals import Original, Selection

_FACTS_LIFE = 1800.0
"""片库信息多久重取一次 (秒): 后台一跑几天, 其间片库会变."""


def _seed(original: Original) -> OriginalSeed:
    first = original.first
    problem: Cloud115OriginalProblem | None = None
    detail: str | None = None
    if original.number is None:
        problem = Cloud115OriginalProblem.NO_NUMBER
    elif original.packing is Cloud115Packing.UNSUPPORTED:
        problem = Cloud115OriginalProblem.UNSUPPORTED
    elif original.missing:
        problem = Cloud115OriginalProblem.MISSING_VOLUME
        detail = f"第 {'、'.join(map(str, original.missing))} 卷缺失或重复"
    return OriginalSeed(
        source_id=first.id,
        number=original.number,
        number_picked=bool(first.manual_number),
        match_key=first.match_key,
        cd=original.cd,
        version=original.version.name,
        version_folder=original.version.folder,
        origin=original.origin,
        path=first.path,
        size=original.size,
        packing=original.packing.value,
        sources=[SourceFile.of(row).model_dump(mode="json") for row in original.files],
        problem=problem,
        detail=detail,
    )


async def refresh_originals(repo: Repository, cfg: Cloud115Config) -> Selection:
    """按现在的文件索引与设置更新表, 返回挑选的结果. 不知道哪些影片暂停处理时抛 ``HoldsUnavailable``."""
    await ensure_current_rules(repo, cfg)
    rows, marks, packed = await repo.cloud115_files(), await repo.cloud115_marks(), await repo.cloud115_packed_ids()
    holds = await film_holds(repo)
    copies, replaced = await repo.cloud115_packed_copies(), await repo.cloud115_replaced_contents()

    only_copy: dict[str, str] = {}
    if cfg.archive_mode == "copy":
        only_copy = await originals_only_in_archive(repo, Scope.from_config(cfg))

    def pick() -> tuple[Selection, list[OriginalSeed]]:
        scope = Scope.from_config(cfg)
        taken = set(packed)
        if cfg.archive_mode == "copy":  # 原件和归档里的副本只取一份: 取副本
            taken.update(already_copied(rows, marks, scope, copies, replaced))
            taken.update(only_copy)  # 原件只在归档里的先复制回去
        selection = select_originals(
            rows,
            scope=scope,
            versions=Versions.from_config(cfg),
            marks=marks,
            holds=holds,
            packed=taken,
        )
        return selection, [_seed(original) for original in selection.originals]

    selection, seeds = await asyncio.to_thread(pick)
    await repo.cloud115_sync_originals(seeds)
    return selection


class FilmFolders:
    """影片的归档位置, 与整理清单用同一套规则 (``ArchiveLayout``). ``apart``: 哪几种合集算总集编."""

    def __init__(self, repo: Repository, cfg: Cloud115Config, apart: Callable[[], Collection[CompilationKind]]) -> None:
        self._repo = repo
        self._apart = apart
        self._layout = ArchiveLayout.from_config(cfg)
        self._versions = Versions.from_config(cfg)
        self._facts: Mapping[str, FilmFacts] = {}
        self._until = 0.0

    async def __call__(self, row: Cloud115Original) -> tuple[str, ...]:
        assert row.number is not None
        film = await self.film(row.number, row.match_key or "", seller=self._versions.seller(row.origin))
        return (*film, row.version_folder)

    async def film(self, number: str, key: str, *, seller: str | None = None, verified: bool = True) -> tuple[str, ...]:
        """番号文件夹, 从归档文件夹逐级列出."""
        if time.monotonic() >= self._until:
            repo = self._repo
            kinds = self._apart()
            self._facts = film_facts(
                await repo.cloud115_library_films(),
                await repo.cloud115_vr_films(),
                await repo.cloud115_listed_works(kinds),
                await repo.compilations_apart(kinds),
            )
            self._until = time.monotonic() + _FACTS_LIFE
        facts = self._facts.get(key, UNKNOWN_FILM)
        folders = self._layout.folders if verified else self._layout.unverified_folders
        return folders(number, facts, seller)
