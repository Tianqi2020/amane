"""论坛链接清单的合并与分卷识别 (纯函数, 只决定怎么显示; ``forum_links`` 里的记录不删不改).

- 合并: 同一番号下, 来源相同、内容相同 (见 ``content_id``)、提取码与解压密码也相同的几条算一条.
  分卷条目另外要求两帖的整组分卷内容完全相同, 否则不合 (免得一组被拆到两个帖子下).
- 分卷: 同一帖子、同一来源里, 能从文件名认出的几段压缩包 (见 ``split_volumes``).
- 网盘链接看不出文件名, 同帖有几条时只能提示 (见 ``hint_unnamed``), 不影响合并.
"""

from __future__ import annotations

import re
from collections.abc import Hashable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Protocol
from urllib.parse import unquote, urlsplit

from ..enums import ForumSource
from .qr_decode import DECODE_OK

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping, Sequence

    from ..db.repos import LinkRow

_ED2K = re.compile(r"ed2k://\|file\|(?P<name>[^|]+)\|(?P<size>\d+)\|(?P<hash>[0-9a-f]{32})\|", re.IGNORECASE)
_BTIH = re.compile(r"\bxt=urn:btih:(?P<hash>[0-9a-z]+)", re.IGNORECASE)

_PART = re.compile(r"(?P<base>.+)\.part(?P<index>\d{1,3})\.(?:rar|7z|zip|exe)", re.IGNORECASE)
_NUMBERED = re.compile(r"(?P<base>.+\.(?:7z|zip|rar|tar|mp4|mkv|avi|wmv|ts|iso))\.(?P<index>\d{3})", re.IGNORECASE)
_ZIP_SPLIT = re.compile(r"(?P<base>.+)\.z(?P<index>\d{2})", re.IGNORECASE)
_RAR_OLD = re.compile(r"(?P<base>.+)\.r(?P<index>\d{2})", re.IGNORECASE)
_LAST_PIECE = re.compile(r"(?P<base>.+)\.(?P<ext>zip|rar)", re.IGNORECASE)


class MergeableLink(Protocol):
    """判断两条链接是否同一条要看的字段."""

    @property
    def resource_id(self) -> str: ...
    @property
    def source(self) -> str: ...
    @property
    def value(self) -> str: ...
    @property
    def extract_code(self) -> str | None: ...
    @property
    def unzip_password(self) -> str | None: ...
    @property
    def decode_status(self) -> str | None: ...
    @property
    def decoded_url(self) -> str | None: ...
    @property
    def decoded_code(self) -> str | None: ...


def _trim(url: str) -> str:
    return url.strip().rstrip("/")


def content_id(link: MergeableLink) -> tuple[str, ...] | None:
    """链接指向的内容; ``None`` = 认不出, 不与任何一条合并 (没解出链接的二维码).

    ed2k 按文件名 (不分大小写) + 大小 + hash (服务器、``h=`` 等附加段不算); 磁力按 btih (不分大小写);
    二维码按解出的分享链接; 其余去首尾空白和末尾斜杠后原样比较.
    """
    if link.source == ForumSource.BAIDU_QR.value:
        if link.decode_status != DECODE_OK or not link.decoded_url:
            return None
        return ("url", _trim(link.decoded_url))
    value = link.value.strip()
    if found := _ED2K.match(value):
        return ("ed2k", unquote(found["name"]).casefold(), str(int(found["size"])), found["hash"].lower())
    if value.lower().startswith("magnet:") and (found := _BTIH.search(value)):
        return ("btih", found["hash"].lower())
    return ("url", _trim(value))


def merge_key(link: MergeableLink) -> Hashable | None:
    """同一番号内的合并键; ``None`` = 单独一条."""
    content = content_id(link)
    if content is None:
        return None
    code = link.extract_code
    if link.source == ForumSource.BAIDU_QR.value:
        code = code or link.decoded_code
    return (link.source, content, code or "", link.unzip_password or "")


# -- 分卷 ----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Volume:
    index: int
    total: int
    """同组里看得到的最大序号 (各段齐全时就是段数)."""
    group: tuple[str, str, str, str]
    """(帖子, 来源, 分卷写法, 去掉段号的文件名)."""
    missing: tuple[int, ...] = ()
    """1 到 ``total`` 之间帖子里没给的序号 (更靠后的缺段无从得知)."""
    guessed: bool = False
    """不是从文件名认出的, 是照同帖另一组分卷的条数和次序推的."""


def _file_name(source: str, value: str) -> str:
    """链接里写明的文件名; 看不出来 (磁力、二维码、网盘分享页) 返回空串."""
    if source in (ForumSource.BAIDU_QR.value, ForumSource.SUBTITLE.value):
        return ""
    value = value.strip()
    if found := _ED2K.match(value):
        return unquote(found["name"])
    if value.lower().startswith(("http://", "https://")):
        try:
            path = urlsplit(value).path
        except ValueError:
            return ""
        return unquote(path.rstrip("/").rsplit("/", 1)[-1])
    return ""


def _explicit_volume(name: str) -> tuple[str, str, int] | None:
    """文件名本身就写明是第几段的: (写法, 组名, 序号)."""
    if found := _PART.fullmatch(name):
        return "part", found["base"], int(found["index"])
    if found := _NUMBERED.fullmatch(name):
        return "numbered", found["base"], int(found["index"])
    if found := _ZIP_SPLIT.fullmatch(name):
        return "zip", found["base"], int(found["index"])
    if found := _RAR_OLD.fullmatch(name):
        return "rar", found["base"], int(found["index"]) + 2  # .rar 是第 1 段, .r00 是第 2 段
    return None


def split_volumes(links: Sequence[MergeableLink]) -> dict[tuple[str, str, str], Volume]:
    """认出分卷: (帖子, 来源, 链接) -> 第几段.

    ``.zNN`` / ``.rNN`` 这种老写法要同帖同来源里有对应的 ``.zip`` / ``.rar`` 才认 (单独的 ``x.r18`` 多半只是番号或版本号),
    反过来 ``.zip`` / ``.rar`` 也只有在有这些段时才算一段.
    """
    pieces: dict[tuple[str, str, str], tuple[tuple[str, str, str, str], int]] = {}
    plain: list[tuple[MergeableLink, str, str]] = []
    for link in links:
        name = _file_name(link.source, link.value)
        if not name:
            continue
        if found := _explicit_volume(name):
            family, base, index = found
            group = (link.resource_id, link.source, family, base.casefold())
            pieces[(link.resource_id, link.source, link.value)] = (group, index)
        elif last := _LAST_PIECE.fullmatch(name):
            plain.append((link, last["ext"].lower(), last["base"].casefold()))
    highest: dict[tuple[str, str, str, str], int] = {}
    for group, index in pieces.values():
        highest[group] = max(index, highest.get(group, 0))
    completed: set[tuple[str, str, str, str]] = set()
    for link, ext, base in plain:
        group = (link.resource_id, link.source, ext, base)
        if group not in highest:
            continue
        completed.add(group)
        index = 1 if ext == "rar" else 1 + highest[group]  # .rar 是第一段, .zip 是最后一段
        pieces[(link.resource_id, link.source, link.value)] = (group, index)
    pieces = {
        key: (group, index)
        for key, (group, index) in pieces.items()
        if group[2] not in ("zip", "rar") or group in completed
    }
    present: dict[tuple[str, str, str, str], set[int]] = {}
    for group, index in pieces.values():
        present.setdefault(group, set()).add(index)
    missing = {group: tuple(sorted(set(range(1, max(seen))) - seen)) for group, seen in present.items()}
    return {key: Volume(index, max(present[group]), group, missing[group]) for key, (group, index) in pieces.items()}


def hint_unnamed(
    links: Sequence[MergeableLink], volumes: Mapping[tuple[str, str, str], Volume]
) -> dict[tuple[str, str, str], Volume | int]:
    """同一帖子里有几条看不出文件名的 1fichier 链接时该怎么提示: (帖子, 来源, 链接) -> 推出的分卷, 或同帖共几条.

    同帖有条数相同、各段齐全的分卷 (别的来源写明了文件名; 有几种相同的都算) 时按次序当作第几卷; 没有就只说共几条, 可能都要下.
    磁力与二维码不算: 同帖几条多半是不同的版本, 各下各的.
    """
    found: dict[str, list[MergeableLink]] = {}
    for link in links:
        if link.source == ForumSource.FICHIER.value and not _file_name(link.source, link.value):
            found.setdefault(link.resource_id, []).append(link)
    whole: dict[str, dict[tuple[str, str, str, str], int]] = {}
    for volume in volumes.values():
        if not volume.missing:
            whole.setdefault(volume.group[0], {})[volume.group] = volume.total
    hints: dict[tuple[str, str, str], Volume | int] = {}
    for post, items in found.items():
        total = len(items)
        if total < 2:
            continue
        match = total in whole.get(post, {}).values()
        for index, link in enumerate(items, 1):
            group = (post, link.source, "guessed", "")
            hints[(post, link.source, link.value)] = Volume(index, total, group, guessed=True) if match else total
    return hints


# -- 合并 ----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class MergedLink:
    link: LinkRow
    """显示用的那一条: 帖子信息取 ``preferred`` 里的帖子 (没有就取最早入库的), ``id`` 总是最早入库的那条."""
    other_posts: tuple[str, ...]
    """同一条链接还出现在这些别的帖子里."""
    volume: Volume | None
    together: int | None = None
    """看不出文件名的链接: 同帖同来源共几条, 可能要全部下载 (推得出是第几卷时记在 ``volume``)."""


def _bucket[L: MergeableLink](
    links: Sequence[L], volumes: dict[tuple[str, str, str], Volume], preferred: Collection[str]
) -> list[list[L]]:
    """把同一番号的链接分成一条一组; 组里第一个是显示用的那一条."""
    groups = [volumes.get((link.resource_id, link.source, link.value)) for link in links]
    keys = [key if (key := merge_key(link)) is not None else ("single", i) for i, link in enumerate(links)]
    members: dict[tuple[str, str, str, str], set[Hashable]] = {}
    first: dict[tuple[str, str, str, str], int] = {}
    for position, (volume, key) in enumerate(zip(groups, keys, strict=True)):
        if volume:
            members.setdefault(volume.group, set()).add(key)
            first.setdefault(volume.group, position)

    def rank(position: int) -> tuple[bool, int, int]:
        # 整组分卷按组在帖子里最早出现的位置排, 同组各段因此都取同一个帖子显示
        volume = groups[position]
        return links[position].resource_id not in preferred, first[volume.group] if volume else position, position

    buckets: dict[Hashable, list[L]] = {}
    for position in sorted(range(len(links)), key=rank):
        volume = groups[position]
        whole = frozenset(members[volume.group]) if volume else None
        buckets.setdefault((keys[position], whole), []).append(links[position])
    return list(buckets.values())


def count_distinct(links: Sequence[MergeableLink]) -> int:
    """合并后的条数 (``links`` 属于同一个番号, 按入库次序)."""
    return len(_bucket(links, split_volumes(links), ()))


def merge_links(links: Sequence[LinkRow], preferred: Collection[str] = ()) -> list[MergedLink]:
    """``links`` 是同一番号的链接; ``preferred`` 里的帖子优先当显示用的那一条."""
    ordered = sorted(links, key=lambda item: item.id or 0)
    volumes = split_volumes(ordered)
    hints = hint_unnamed(ordered, volumes)
    merged: list[MergedLink] = []
    for rows in _bucket(ordered, volumes, preferred):
        shown = rows[0]
        first_id = min((row.id for row in rows if row.id is not None), default=None)
        posts = dict.fromkeys(row.resource_id for row in sorted(rows, key=lambda item: item.id or 0))
        posts.pop(shown.resource_id, None)
        key = (shown.resource_id, shown.source, shown.value)
        volume, hint = volumes.get(key), hints.get(key)
        if isinstance(hint, Volume):
            volume, hint = hint, None
        merged.append(MergedLink(replace(shown, id=first_id), tuple(posts), volume, hint))
    return merged


def adjoin_volumes[T](items: Sequence[T], volume_of: Callable[[T], Volume | None]) -> list[T]:
    """同一组分卷挪到一起 (放在组里最先出现的位置), 按序号排; 别的条目次序不变."""
    groups: dict[tuple[str, str, str, str], list[tuple[int, T]]] = {}
    for item in items:
        if volume := volume_of(item):
            groups.setdefault(volume.group, []).append((volume.index, item))
    out: list[T] = []
    for item in items:
        volume = volume_of(item)
        if volume is None:
            out.append(item)
        elif members := groups.pop(volume.group, None):
            out.extend(member for _, member in sorted(members, key=lambda pair: pair[0]))
    return out
