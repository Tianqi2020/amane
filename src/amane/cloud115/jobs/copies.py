"""一部片在 115 上有哪几份: 给「重新下载」挑, 也给取回时认出要下哪些文件. 都按索引, 不访问 115."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from ...db.repos.cloud115 import FileRow, with_folder_parts
from ..classify import derive, match_key
from ..parts import part_order
from ..plan import FILM_CATEGORIES
from ..repack.originals import Cloud115Packing, grouped
from ..scope import Scope
from ..versions import SUBTITLE, UNKNOWN_LEVEL, Versions, generation_of

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Sequence

    from ...config.manager import Cloud115Config
    from ...db.cloud115_models import Cloud115Original
    from ...db.repos.cloud115_jobs import PackKey
    from ...db.repository import Repository
    from ..classify import Classifier
    from ..versions import Version
    from .records import CloudFile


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
    origin: str = ""
    """归档前的完整路径."""

    @property
    def id(self) -> str:
        return self.files[0].id

    @property
    def level(self) -> int:
        return self.version.level if self.version is not None else UNKNOWN_LEVEL

    @property
    def generation(self) -> int:
        return generation_of(self.files[0].name)

    @property
    def cd(self) -> int | None:
        return self.files[0].cd

    @property
    def size(self) -> int:
        return sum(row.size for row in self.files)


def one_of_each(rows: Sequence[FileRow], scope: Scope) -> list[FileRow]:
    """归档里已经有同样内容的归档外文件不单列: 原件和复制出来的副本只算一份, 用副本."""
    inside = {(row.sha1, row.size) for row in rows if row.sha1 and scope.archived(row.path)}
    return [row for row in rows if scope.archived(row.path) or (row.sha1, row.size) not in inside]


async def copies_of(repo: Repository, cfg: Cloud115Config, match_key: str, *, every: bool = False) -> list[CloudCopy]:
    """番号对得上的全部影片文件, 核实过的在前, 级别高的在前, 同级的转码版本号大的在前, 再按路径."""
    scope, versions = Scope.from_config(cfg), Versions.from_config(cfg)
    rows = [
        row
        for row in await repo.cloud115_for_keys([match_key])
        if row.category in FILM_CATEGORIES and scope.covers(row.path)
    ]
    if not every:
        rows = one_of_each(rows, scope)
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
                origin=origin,
            )
        )
    return sorted(copies, key=lambda copy: (not copy.verified, copy.level, -copy.generation, copy.files[0].path))


async def chosen_copies(repo: Repository, cfg: Cloud115Config, match_key: str, ids: Collection[str]) -> list[CloudCopy]:
    """``ids`` 对应的几份, 按分集次序. 排队期间重新打包过的换成新包; 115 上已经没有的不在结果里."""
    moved = {item.source_id: item.remote_id for item in await repo.cloud115_originals_of(ids) if item.remote_id}
    copies = {copy.id: copy for copy in await copies_of(repo, cfg, match_key, every=True)}
    found = [copies.get(file_id) or copies.get(moved.get(file_id, "")) for file_id in ids]
    return sorted(
        (copy for copy in found if copy is not None), key=lambda copy: (part_order(copy.cd), copy.files[0].path)
    )


def cloud_row(classifier: Classifier, file: CloudFile) -> FileRow:
    """云下载好的一个文件, 写成索引里一行的样子 (云下载的文件夹不盘点, 索引里没有)."""
    found = derive(classifier, file.name, file.size, is_dir=False, folders=PurePosixPath(file.path).parts[1:-1])
    return FileRow(
        id=file.id,
        parent_id=file.parent_id,
        is_dir=False,
        name=file.name,
        path=file.path,
        size=file.size,
        sha1=file.sha1,
        pick_code=file.pick_code,
        duration_s=None,
        definition=None,
        uploaded_at=None,
        category=found.category,
        number=found.number,
        number_from=found.number_from,
        cd=found.cd,
        manual_number=None,
        match_key=match_key(found.number) if found.number else None,
        hold=False,
        excluded=False,
    )


def cloud_copies(classifier: Classifier, files: Iterable[CloudFile]) -> list[CloudCopy]:
    """云下载好的一部片: 没打包的文件合成一份 (字幕要跟着视频), 每组分卷一份."""
    parts = grouped(with_folder_parts([cloud_row(classifier, file) for file in files]))
    bare = tuple(row for packing, rows, _ in parts if packing is Cloud115Packing.BARE for row in rows)
    packed = [
        (packing, tuple(rows), missing) for packing, rows, missing in parts if packing is not Cloud115Packing.BARE
    ]
    return [
        CloudCopy(
            files=rows,
            packing=packing,
            missing=missing,
            version=None,
            transcoded=False,
            verified=False,
            key=None,
            original=None,
        )
        for packing, rows, missing in [*([(Cloud115Packing.BARE, bare, ())] if bare else []), *packed]
    ]


def together(copies: Sequence[CloudCopy]) -> list[list[CloudCopy]]:
    """给用户挑的几个选项: 同一个文件夹里同一来源的 CD1、CD2 … 合成一个, 其余一份一个."""
    sets: dict[tuple[str, str | None], list[CloudCopy]] = {}
    options: list[list[CloudCopy]] = []
    for copy in copies:
        place = (copy.files[0].parent_id, copy.version.name if copy.version is not None else None)
        current = sets.get(place)
        if copy.cd is None or copy.cd < 0:  # 特典不和分集合在一起
            options.append([copy])
        elif current is not None and copy.cd not in {item.cd for item in current}:
            current.append(copy)
        else:
            sets[place] = [copy]
            options.append(sets[place])
    for option in options:
        option.sort(key=lambda copy: part_order(copy.cd))
    return options
