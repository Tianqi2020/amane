"""(fork) 弃置片的 ``.data`` 包: 弃置时放在 115 待上传目录里、紧挨视频 rar 的一个 zip, 装这部片的项目数据.

规则 (用户 12-21 批准): 视频与字幕打成 rar 移到待上传目录时, 同一文件夹里另放一个 ``<rar 同名>.data``, 将来项目数据丢了,
也能从文件名认出这是弃置的视频、并从 ``.data`` 里找回番号、标题、各字段的值与来源、演员、分类、弃置原因与评价.
包里: ``metadata.json`` (格式见 ``build_payload``, ``format_version`` 现为 1)、项目生成的 NFO、封面和海报 (有就放).
写盘走 ``fsops.create`` (测试模式可撤回); 同步实现, 调用方放进线程池.
"""

from __future__ import annotations

import json
import uuid
import zipfile
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from . import fsops, outputs

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime
    from pathlib import Path

    from ..db.models import Metadata

DATA_SUFFIX = ".data"
FORMAT_VERSION = 1
METADATA_NAME = "metadata.json"
NFO_NAME = "movie.nfo"

_IMAGE_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif"})


@dataclass(frozen=True, slots=True)
class PackImage:
    """放进包里的一张图: 包内文件名 (``cover.jpg`` / ``poster.jpg``) 与本机来源文件."""

    name: str
    source: Path


def data_path_for(archive: Path) -> Path:
    """rar 路径对应的 ``.data`` 路径 (同目录同名, 多版本的片靠 rar 的文件名区分)."""
    return archive.with_name(f"{archive.stem}{DATA_SUFFIX}")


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


def write_data_pack(path: Path, payload: dict[str, Any], nfo_text: str, images: Sequence[PackImage]) -> None:
    """写 ``path`` (zip): 先写同目录的临时文件, 写完整再改名, 经 ``fsops.create``; 失败不留半截文件.

    目标已存在时被替换 (同一部片重新弃置、或补写时重生成); 与 rar 不同, ``.data`` 是可由库里数据重生成的派生物.
    """
    partial = path.with_name(f".{path.stem}.{uuid.uuid4().hex[:8]}.partial{DATA_SUFFIX}")

    def make() -> None:
        try:
            with zipfile.ZipFile(partial, "w") as pack:
                pack.writestr(
                    METADATA_NAME,
                    json.dumps(payload, ensure_ascii=False, indent=2),
                    compress_type=zipfile.ZIP_DEFLATED,
                )
                pack.writestr(NFO_NAME, nfo_text, compress_type=zipfile.ZIP_DEFLATED)
                for image in images:
                    pack.write(image.source, image.name, compress_type=zipfile.ZIP_STORED)
            partial.replace(path)
        finally:
            partial.unlink(missing_ok=True)

    fsops.create(path, make, kind=outputs.OutputKind.OTHER)


def remove_data_pack(path: Path) -> None:
    """撤掉本次写的 ``.data`` (后续步骤失败时回退); 不存在算成功, 删不掉抛 ``OSError``."""
    path.unlink(missing_ok=True)
