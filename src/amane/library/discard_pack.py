"""(fork) 弃置片放在等待上传文件夹里、紧挨视频 rar 的两种包: ``.data`` (项目数据) 与 ``.internal`` (本机缓存文件).

两种包都是 rar, 扩展名不变; ``metadata.json`` / ``manifest.json`` 里写格式版本. 三种包的名字见 ``pack_stems``; 怎么打、怎么解见
``pack_io.py`` (核心) 与 ``media/packs.py`` (带钥匙与登记的入口).

规则 (用户 12-21 批准): 视频与字幕打成 rar 移到待上传目录时, 同一文件夹里另放一个 ``<rar 同名>.data``, 将来项目数据丢了,
也能从文件名认出这是弃置的视频、并从 ``.data`` 里找回番号、标题、各字段的值与来源、演员、分类、弃置原因与评价.
包里: ``metadata.json`` (格式见 ``build_payload``)、项目生成的 NFO、封面和海报 (有就放).
同步实现, 调用方放进线程池.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from itertools import count
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..cloud115.parts import part_label
from .rar import RarError, RarTool, locate_rar, nfc

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence
    from datetime import datetime

    from ..config import DiscardConfig
    from ..config.manager import DiscardPackKind
    from ..db.models import Metadata
    from .pack_io import PackMember

DATA_SUFFIX = ".data"
INTERNAL_SUFFIX = ".internal"
FORMAT_VERSION = 2
"""``.data`` 的格式版本 (1 = 早期的 zip, 2 = rar)."""
INTERNAL_FORMAT_VERSION = 1
METADATA_NAME = "metadata.json"
NFO_NAME = "movie.nfo"

_UNSAFE_IN_NAME = re.compile(r'[\x00-\x1f<>:"/\\|?*]+')

_IMAGE_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif"})


@dataclass(frozen=True, slots=True)
class PackImage:
    """放进包里的一张图: 包内文件名 (``cover.jpg`` / ``poster.jpg``) 与本机来源文件."""

    name: str
    source: Path


def safe_name(text: str) -> str:
    return _UNSAFE_IN_NAME.sub("_", text)


def pack_stems(number: str, variant: str, cds: Sequence[int | None], taken: Collection[str] = ()) -> list[str]:
    """一部片每个视频的包名 (不含扩展名), 与 ``cds`` (各视频文件名里的分集号) 一一对应.

    ``<番号>[ [<同号区分值>]][-CD<n>]``: 三种包都以番号开头, 同一部片的几个视频、同番号的另一部片全部放进同一个文件夹也不重名
    (115 上放到已有同名文件的文件夹会直接覆盖). 分集号齐全且不重复时用原来的; 几个视频没有分集号 (几份副本) 时依次编号; 只有一个
    视频又没有分集号时不加后缀. ``taken``: 这部片已经传到 115 的包名, 避开不用.
    """
    base = safe_name(number).strip(" .")
    if variant:
        base = f"{base} [{safe_name(variant)}]"
    used = {nfc(name).casefold() for name in taken}

    def is_free(stem: str) -> bool:
        return nfc(stem).casefold() not in used

    if any(cd is not None and cd < 0 for cd in cds):  # 特典按 SP 命名, 不能顶着分集号; 其余照旧
        specials = [f"{base}-{part_label(cd)}" if cd is not None and cd < 0 else None for cd in cds]
        named = [name for name in specials if name is not None]
        if len(set(named)) != len(named):  # 几个特典同名: 依次编号
            numbers = (f"{base}-SP{order}" for order in count(1))
            free = (stem for stem in numbers if is_free(stem))
            specials = [next(free) if name is not None else None for name in specials]
        others = [cd for cd in cds if cd is None or cd >= 0]
        rest = iter(pack_stems(number, variant, others, taken) if others else [])
        stems = [name if name is not None else next(rest) for name in specials]
        if len({nfc(stem).casefold() for stem in stems}) == len(stems) and all(is_free(stem) for stem in stems):
            return stems
        return [stem if is_free(stem) else f"{stem}-2" for stem in stems]
    if None not in cds and len(set(cds)) == len(cds):
        stems = [f"{base}-CD{cd}" for cd in cds]
    else:
        stems = [base] if len(cds) == 1 else []
    if stems and all(is_free(stem) for stem in stems):
        return stems
    stems, number_of_disc = [], 0
    while len(stems) < len(cds):
        number_of_disc += 1
        if is_free(stem := f"{base}-CD{number_of_disc}"):
            stems.append(stem)
    return stems


def data_path_for(archive: Path) -> Path:
    """rar 路径对应的 ``.data`` 路径 (同目录同名)."""
    return archive.with_name(f"{archive.stem}{DATA_SUFFIX}")


def internal_path_for(archive: Path) -> Path:
    """rar 路径对应的 ``.internal`` 路径 (命名规则同 rar)."""
    return archive.with_name(f"{archive.stem}{INTERNAL_SUFFIX}")


def image_entry_name(base: str, source: Path) -> str:
    """包内图片名: ``base`` 加来源的扩展名 (不是图片扩展名的一律 ``.jpg``)."""
    suffix = source.suffix.lower()
    return f"{base}{suffix if suffix in _IMAGE_SUFFIXES else '.jpg'}"


def build_payload(
    metadata: Metadata,
    *,
    actors: Sequence[tuple[str, Sequence[str]]],
    reasons: Sequence[str],
    comment: str,
    discarded_at: datetime,
    project_version: str,
    project_build: str,
) -> dict[str, Any]:
    """``metadata.json`` 的内容. 字段值与来源照库里现状原样给 (``field_sources`` 是字段名到来源名),
    演员是 ``[{"name": 展示名, "aliases": [别名...]}]``, 分类单列 (标签、片商、厂牌、系列、导演)."""
    return {
        "format_version": FORMAT_VERSION,
        "project": "amane",
        "project_version": project_version,
        "project_build": project_build,
        "number": metadata.number,
        "variant": metadata.variant,
        "title": metadata.title,
        "fields": {
            "title": metadata.title,
            "plot": metadata.plot,
            "release": metadata.release,
            "release_physical": metadata.release_physical,
            "release_digital": metadata.release_digital,
            "runtime": metadata.runtime,
            "content_type": str(metadata.content_type),
            "scores": dict(metadata.scores or {}),
            "rating": metadata.rating,
            "user_rating": metadata.user_rating,
            "external_ids": dict(metadata.external_ids or {}),
            "source_urls": dict(metadata.source_urls or {}),
            "poster_urls": list(metadata.poster_urls or []),
            "thumb_urls": list(metadata.thumb_urls or []),
            "trailer_urls": list(metadata.trailer_urls or []),
            "extrafanart_urls": {site: list(urls) for site, urls in (metadata.extrafanart_urls or {}).items()},
            "locked_fields": list(metadata.locked_fields or []),
        },
        "field_sources": dict(metadata.field_sources or {}),
        "actors": [{"name": name, "aliases": list(aliases)} for name, aliases in actors],
        "categories": {
            "tags": list(metadata.tags or []),
            "studio": metadata.studio,
            "publisher": metadata.publisher,
            "series": metadata.series,
            "directors": list(metadata.directors or []),
        },
        "discard": {
            "reasons": list(reasons),
            "comment": comment,
            "discarded_at": discarded_at.isoformat(),
        },
    }


def data_members(payload: dict[str, Any], nfo_text: str, images: Sequence[PackImage]) -> list[PackMember]:
    """``.data`` 的成员: ``(包内名, 内容或来源文件)``."""
    return [
        (METADATA_NAME, json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")),
        (NFO_NAME, nfo_text.encode("utf-8")),
        *((image.name, image.source) for image in images),
    ]


def pack_tool(config: DiscardConfig, kind: DiscardPackKind) -> RarTool:
    """按设置组装打包用的 rar 调用 (这种包的密码); 找不到程序抛 ``RarError``."""
    return RarTool(
        exe=locate_rar(config.rar_path), password=config.password_for(kind), recovery_percent=config.recovery_percent
    )


def open_tool(config: DiscardConfig, key_id: str | None, fingerprint: str | None, name: str) -> RarTool:
    """打开一个已有包用的 rar 调用: 按记录里的钥匙编号 / 指纹找密码; 找不到抛 ``RarError``, 不拿别的钥匙试. 慢哈希, 放线程里调."""
    password = config.find_password(key_id, fingerprint)
    if password is None:
        raise RarError(f"{name}: 这个压缩包用的密码已不在设置里, 请把当时的密码填回 rar 密码后重试")
    return RarTool(exe=locate_rar(config.rar_path), password=password)
