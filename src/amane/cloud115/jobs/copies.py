"""一部片在 115 上有哪几份: 给「重新下载」挑, 也给取回时认出要下哪些文件. 都按索引, 不访问 115."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..plan import FILM_CATEGORIES
from ..repack.originals import grouped
from ..scope import Scope
from ..versions import SUBTITLE, Versions

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

    from ...config.manager import Cloud115Config
    from ...db.cloud115_models import Cloud115Original
    from ...db.repos.cloud115 import FileRow
    from ...db.repos.cloud115_jobs import PackKey
    from ...db.repository import Repository
    from ..repack.originals import Cloud115Packing
    from ..versions import Version


@dataclass(frozen=True, slots=True)
class CloudCopy:
    """一个文件, 或一组分卷."""

    files: tuple[FileRow, ...]
    packing: Cloud115Packing
    missing: tuple[int, ...]
    """缺的分卷是第几个."""
    version: Version | None
    transcoded: bool
    verified: bool
    key: PackKey | None
    """我们自己打的包用的钥匙; 不是我们打的为空."""
    original: Cloud115Original | None
    """「原版核实」表里的那一行, 画面信息在里面."""

    @property
    def id(self) -> str:
        return self.files[0].id

    @property
    def cd(self) -> int | None:
        return self.files[0].cd

    @property
    def size(self) -> int:
        return sum(row.size for row in self.files)


async def copies_of(repo: Repository, cfg: Cloud115Config, match_key: str) -> list[CloudCopy]:
    """番号对得上的全部影片文件, 核实过的在前, 再按路径."""
    scope, versions = Scope.from_config(cfg), Versions.from_config(cfg)
    rows = [
        row
        for row in await repo.cloud115_for_keys([match_key])
        if row.category in FILM_CATEGORIES and scope.covers(row.path)
    ]
    ids = [row.id for row in rows]
    marks, keys = await repo.cloud115_marks(ids), await repo.cloud115_pack_keys(ids)
    originals = {
        file_id: item
        for item in await repo.cloud115_originals_of(ids)
        for file_id in (item.source_id, item.remote_id)
        if file_id is not None
    }
    copies: list[CloudCopy] = []
    for packing, members, missing in grouped(rows):
        first = members[0]
        mark = marks.get(first.id)
        origin = mark.origin if mark is not None and mark.origin else first.path
        version = versions.resolve(origin, mark.version if mark is not None else None)
        if version is not None and version.name == SUBTITLE:
            continue
        copies.append(
            CloudCopy(
                files=tuple(members),
                packing=packing,
                missing=missing,
                version=version,
                transcoded=version.transcoded if version is not None else versions.is_transcoded(origin),
                verified=scope.verified(first.path, first.manual_number, origin),
                key=keys.get(first.id),
                original=originals.get(first.id),
            )
        )
    return sorted(copies, key=lambda copy: (not copy.verified, copy.files[0].path))


async def chosen_copies(repo: Repository, cfg: Cloud115Config, match_key: str, ids: Collection[str]) -> list[CloudCopy]:
    """``ids`` 对应的几份, 按分集次序. 排队期间重新打包过的换成新包; 115 上已经没有的不在结果里."""
    moved = {item.source_id: item.remote_id for item in await repo.cloud115_originals_of(ids) if item.remote_id}
    copies = {copy.id: copy for copy in await copies_of(repo, cfg, match_key)}
    found = [copies.get(file_id) or copies.get(moved.get(file_id, "")) for file_id in ids]
    return sorted((copy for copy in found if copy is not None), key=lambda copy: (copy.cd or 0, copy.files[0].path))


def together(copies: Sequence[CloudCopy]) -> list[list[CloudCopy]]:
    """给用户挑的几个选项: 同一个文件夹里同一来源的 CD1、CD2 … 合成一个, 其余一份一个."""
    sets: dict[tuple[str, str | None], list[CloudCopy]] = {}
    options: list[list[CloudCopy]] = []
    for copy in copies:
        place = (copy.files[0].parent_id, copy.version.name if copy.version is not None else None)
        current = sets.get(place)
        if copy.cd is None:
            options.append([copy])
        elif current is not None and copy.cd not in {item.cd for item in current}:
            current.append(copy)
        else:
            sets[place] = [copy]
            options.append(sets[place])
    for option in options:
        option.sort(key=lambda copy: copy.cd or 0)
    return options
