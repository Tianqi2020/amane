"""从 115 文件索引里挑出要重新打包的原档 (纯函数): 分卷合成一份, 裸视频与 ISO 各算一份.

只挑核实过的文件夹里、来源已确定、不是转码后的; 「不整理」「暂停处理」的不挑. 认不出番号的也算一份, 由调用方记成有问题.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from ...library.discard_pack import safe_name
from ..classify import MAX_NAME_BYTES, Cloud115Category
from ..holds import paused_files
from ..parts import part_label, part_order
from ..plan import FILM_CATEGORIES
from ..versions import SEPARATOR, SUBTITLE

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping, Sequence

    from ...db.holds import ProcessingHoldSnapshot
    from ...db.repos.cloud115 import FileMark, FileRow
    from ..scope import Scope
    from ..versions import Version, Versions


class Cloud115Packing(StrEnum):
    """原档现在的样子."""

    RAR = "rar"
    ZIP = "zip"
    BARE = "bare"
    """没打包的视频或 ISO."""
    UNSUPPORTED = "unsupported"
    """解不开的格式 (7z、分卷 zip 等)."""


class Skipped(StrEnum):
    """不挑的原因."""

    HOLD = "hold"
    PAUSED = "paused"
    UNVERIFIED = "unverified"
    UNDECIDED = "undecided"
    """来源还没定."""
    REVIEW = "review"
    """还没经用户审核."""
    TRANSCODED = "transcoded"
    SUBTITLE = "subtitle"
    """只装着字幕的压缩包."""


_PART = re.compile(r"^(?P<base>.+)\.part(?P<order>\d+)\.rar$", re.IGNORECASE)
_OLD_PART = re.compile(r"^(?P<base>.+)\.r(?P<order>\d{2,3})$", re.IGNORECASE)
_ZIP_PART = re.compile(r"^(?P<base>.+)\.z(?P<order>\d{2})$", re.IGNORECASE)
_NUMBERED = re.compile(r"^(?P<base>.+)\.(?P<order>\d{3})$")


@dataclass(frozen=True, slots=True)
class Original:
    files: tuple[FileRow, ...]
    """按分卷次序排好."""
    packing: Cloud115Packing
    version: Version
    origin: str
    """归档之前的位置."""
    missing: tuple[int, ...] = ()
    """缺的分卷是第几个 (最后几卷缺没缺要读包头才知道)."""

    @property
    def first(self) -> FileRow:
        return self.files[0]

    @property
    def number(self) -> str | None:
        return next((number for row in self.files if (number := row.effective_number)), None)

    @property
    def cd(self) -> int | None:
        return self.first.cd

    @property
    def size(self) -> int:
        return sum(row.size for row in self.files)


@dataclass(slots=True)
class Selection:
    originals: list[Original] = field(default_factory=list)
    skipped: Counter[Skipped] = field(default_factory=Counter)


@dataclass(frozen=True, slots=True)
class _Volume:
    base: str
    packing: Cloud115Packing
    order: int
    """从 1 起."""


def _volume(row: FileRow) -> _Volume | None:
    """压缩包的文件属于哪一份、是第几卷; 不是压缩包为空."""
    if row.category != Cloud115Category.ARCHIVE:
        return None
    name = row.name
    if found := _PART.match(name):
        return _Volume(f"{found['base']}.part", Cloud115Packing.RAR, int(found["order"]))
    if found := _OLD_PART.match(name):  # x.rar 是第一卷, x.r00 是第二卷
        return _Volume(found["base"], Cloud115Packing.RAR, int(found["order"]) + 2)
    if found := _ZIP_PART.match(name) or _NUMBERED.match(name):
        return _Volume(found["base"], Cloud115Packing.UNSUPPORTED, int(found["order"]))
    stem, suffix = PurePosixPath(name).stem, PurePosixPath(name).suffix.lower()
    if suffix == ".rar":
        return _Volume(stem, Cloud115Packing.RAR, 1)
    return _Volume(stem, Cloud115Packing.ZIP if suffix == ".zip" else Cloud115Packing.UNSUPPORTED, 1)


def local_name(name: str) -> str:
    """分卷下载到本机的文件名: 只留认次序要用的部分, 原名可能太长或含 Windows 不收的字符."""
    if found := _PART.match(name):
        return f"old.part{found['order']}.rar"
    if found := _OLD_PART.match(name):
        return f"old.r{found['order']}"
    return f"old{PurePosixPath(name).suffix.lower()}"


def grouped(rows: Iterable[FileRow]) -> list[tuple[Cloud115Packing, list[FileRow], tuple[int, ...]]]:
    """同一文件夹里同一份的分卷放在一起: (格式, 按次序排好的文件, 缺的卷)."""
    singles: list[tuple[Cloud115Packing, list[FileRow], tuple[int, ...]]] = []
    volumes: dict[tuple[str, str, bool], list[tuple[_Volume, FileRow]]] = defaultdict(list)
    for row in rows:
        volume = _volume(row)
        if volume is None:
            singles.append((Cloud115Packing.BARE, [row], ()))
        else:
            is_rar = volume.packing is Cloud115Packing.RAR
            volumes[row.parent_id, volume.base.casefold(), is_rar].append((volume, row))
    for members in volumes.values():
        members.sort(key=lambda item: (item[0].order, item[1].name))
        orders = {volume.order for volume, _ in members}
        # 次序重复 (x.part1.rar 与 x.part01.rar 同在) 分不清哪几个是一份, 当缺卷处理, 交给用户.
        doubled = tuple(order for order, count in Counter(v.order for v, _ in members).items() if count > 1)
        missing = tuple(order for order in range(1, max(orders) + 1) if order not in orders)
        packings = {volume.packing for volume, _ in members}
        packing = packings.pop() if len(packings) == 1 else Cloud115Packing.UNSUPPORTED
        gaps = () if packing is Cloud115Packing.UNSUPPORTED else tuple(sorted({*missing, *doubled}))
        singles.append((packing, [row for _, row in members], gaps))
    return singles


def select_originals(
    files: Iterable[FileRow],
    *,
    scope: Scope,
    versions: Versions,
    marks: Mapping[str, FileMark],
    holds: ProcessingHoldSnapshot,
    packed: Collection[str],
) -> Selection:
    """``packed``: 已经是我们打的包的文件 id (重新打包传回的、弃置时上传的), 不再挑."""
    result = Selection()
    rows = [
        row
        for row in files
        if row.category in FILM_CATEGORIES
        and row.manual_number != ""  # 空串 = 用户确认不是影片
        and row.id not in packed
        and scope.covers(row.path)
    ]
    paused = paused_files(rows, holds)
    for packing, members, missing in grouped(rows):
        first = members[0]
        mark = marks.get(first.id)
        origin = mark.origin if mark is not None and mark.origin else first.path
        version = versions.resolve(origin, mark.version if mark is not None else None)
        reason = _skip_reason(members, paused, version, scope, origin)
        if reason is not None or version is None:
            result.skipped[reason or Skipped.UNDECIDED] += 1
            continue
        result.originals.append(Original(tuple(members), packing, version, origin, missing))
    result.originals.sort(key=lambda item: (item.first.match_key or "", part_order(item.cd), item.first.path))
    return result


def _skip_reason(
    members: list[FileRow], paused: set[str], version: Version | None, scope: Scope, origin: str
) -> Skipped | None:
    first = members[0]
    if any(row.id in paused for row in members):
        return Skipped.PAUSED
    if any(row.hold for row in members):
        return Skipped.HOLD
    if not scope.verified(first.path, first.manual_number, origin):
        return Skipped.UNVERIFIED
    if version is None:
        return Skipped.UNDECIDED
    if scope.reviewing(first.path) or (version.review and not scope.archived(first.path)):
        return Skipped.REVIEW
    if version.name == SUBTITLE:
        return Skipped.SUBTITLE
    return Skipped.TRANSCODED if version.transcoded else None


def pack_name(
    number: str, cd: int | None, version: str, picture: Sequence[str | None], *, variant: str = "", fix: bool = False
) -> str:
    """新包的文件名: ``ABC-123-CD1-DMM-原版-4K-60fps.rar``. ``version`` 是版本文件夹名, ``picture`` 是分辨率与帧率, 不知道的略去.

    ``variant``: 同番号几部片的区分值, 写在番号后面的方括号里 (同 ``library.discard_pack.pack_stems``).
    """
    film = f"{number.upper()} [{safe_name(variant)}]" if variant else number.upper()
    parts = [film, part_label(cd), "FIX" if fix else None, version, *picture]
    name = f"{SEPARATOR.join(part for part in parts if part)}.rar"
    if len(name.encode()) > MAX_NAME_BYTES:
        raise ValueError(f"文件名超过 115 的上限 ({MAX_NAME_BYTES} 字节): {name}")
    return name


def resolution_label(width: int, height: int) -> str:
    """画面大小的说法: 按短边归档, 竖屏与 VR 的并排画面也适用."""
    short = min(width, height)
    long = max(width, height)
    for label, least_long, least_short in (
        ("8K", 7600, 3800),
        ("4K", 3800, 1900),
        ("1440P", 2500, 1300),
        ("1080P", 1800, 1000),
        ("720P", 1200, 650),
    ):
        if long >= least_long or short >= least_short:
            return label
    return f"{short}P"
