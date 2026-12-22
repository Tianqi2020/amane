"""(fork) 弃置片放在等待上传文件夹里、紧挨视频 rar 的两种包: ``.data`` (项目数据) 与 ``.internal`` (本机缓存文件).

两种包都是 rar (复用 ``library/rar.py``: 存储、按设置加密并连文件名一起加密、``rar t`` 与列表校验), 扩展名不变;
``metadata.json`` / ``manifest.json`` 里写格式版本. 写盘删除走 ``fsops``, 绝不覆盖已有的包.
三种包的名字见 ``pack_stems``, 写好后的大小与 SHA-1 见 ``measure_pack``.

规则 (用户 12-21 批准): 视频与字幕打成 rar 移到待上传目录时, 同一文件夹里另放一个 ``<rar 同名>.data``, 将来项目数据丢了,
也能从文件名认出这是弃置的视频、并从 ``.data`` 里找回番号、标题、各字段的值与来源、演员、分类、弃置原因与评价.
包里: ``metadata.json`` (格式见 ``build_payload``)、项目生成的 NFO、封面和海报 (有就放).
同步实现, 调用方放进线程池.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import tempfile
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog

from ..db.discard import PackFile
from . import fsops, outputs
from .rar import RarError, RarTool, locate_rar, nfc

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence
    from datetime import datetime

    from ..config import DiscardConfig
    from ..config.manager import DiscardPackKind
    from ..db.models import Metadata

logger = structlog.get_logger()

DATA_SUFFIX = ".data"
INTERNAL_SUFFIX = ".internal"
FORMAT_VERSION = 2
"""``.data`` 的格式版本 (1 = 早期的 zip, 2 = rar)."""
INTERNAL_FORMAT_VERSION = 1
METADATA_NAME = "metadata.json"
NFO_NAME = "movie.nfo"

_PACK_BASE_TIMEOUT = 600.0
_PACK_THROUGHPUT = 5_000_000.0
_HASH_CHUNK = 4 * 1024 * 1024
_UNSAFE_IN_NAME = re.compile(r'[\x00-\x1f<>:"/\\|?*]+')

_IMAGE_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif"})


@dataclass(frozen=True, slots=True)
class PackImage:
    """放进包里的一张图: 包内文件名 (``cover.jpg`` / ``poster.jpg``) 与本机来源文件."""

    name: str
    source: Path


def pack_stems(number: str, variant: str, cds: Sequence[int | None], taken: Collection[str] = ()) -> list[str]:
    """一部片每个视频的包名 (不含扩展名), 与 ``cds`` (各视频文件名里的分集号) 一一对应.

    ``<番号>[ [<同号区分值>]][-CD<n>]``: 三种包都以番号开头, 同一部片的几个视频、同番号的另一部片全部放进同一个文件夹也不重名
    (115 上放到已有同名文件的文件夹会直接覆盖). 分集号齐全且不重复时用原来的; 几个视频没有分集号 (几份副本) 时依次编号; 只有一个
    视频又没有分集号时不加后缀. ``taken``: 这部片已经传到 115 的包名, 避开不用.
    """
    base = _UNSAFE_IN_NAME.sub("_", number).strip(" .")
    if variant:
        base = f"{base} [{_UNSAFE_IN_NAME.sub('_', variant)}]"
    used = {nfc(name).casefold() for name in taken}

    def is_free(stem: str) -> bool:
        return nfc(stem).casefold() not in used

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


def sha1_of(path: Path, cancel: threading.Event) -> str | None:
    """文件的 SHA-1 (大写十六进制); 边读边算, 中途要求取消时停下返回 ``None``."""
    digest = hashlib.sha1(usedforsecurity=False)
    with path.open("rb") as handle:
        while chunk := handle.read(_HASH_CHUNK):
            if cancel.is_set():
                return None
            digest.update(chunk)
    return digest.hexdigest().upper()


def measure_pack(path: Path, cancel: threading.Event | None = None) -> PackFile:
    """(同步, 要把整个包读一遍) 写好并核对过的包的字节数与 SHA-1, 上传到 115 时用; 读不出来记日志留空, 不算弃置失败."""
    size: int | None = None
    try:
        size = path.stat().st_size
        return PackFile(size, sha1_of(path, cancel or threading.Event()))
    except OSError as exc:
        logger.warning("discard pack hash failed", path=str(path), error=str(exc))
        return PackFile(size, None)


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


def data_members(payload: dict[str, Any], nfo_text: str, images: Sequence[PackImage]) -> list[tuple[str, bytes | Path]]:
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


def write_pack(
    path: Path, members: Sequence[tuple[str, bytes | Path]], tool: RarTool, *, cancel: threading.Event | None = None
) -> None:
    """把 ``members`` 打成 ``path`` (rar): 先打到同目录临时名, ``rar t`` 并逐个核对包内名字与字节数, 通过后才改成正式名.

    ``path`` 已存在抛 ``FileExistsError`` (绝不覆盖: 可能是别的弃置留下、还没上传走的). 任何失败不留半截文件.
    """
    cancel = cancel or threading.Event()
    if path.exists():
        raise FileExistsError(f"包已存在, 不覆盖: {path}")
    partial = path.with_name(f".{path.stem}.{uuid.uuid4().hex[:8]}.partial{path.suffix}")
    try:
        with tempfile.TemporaryDirectory(prefix="amane-pack-") as staging:
            staged: list[Path] = []
            sizes: dict[str, int] = {}
            for name, source in members:
                target = Path(staging) / name
                if isinstance(source, bytes):
                    target.write_bytes(source)
                else:
                    shutil.copyfile(source, target)
                staged.append(target)
                sizes[nfc(name)] = target.stat().st_size
            timeout = _PACK_BASE_TIMEOUT + sum(sizes.values()) / _PACK_THROUGHPUT
            tool.pack(partial, staged, cancel=cancel, timeout=timeout)
            tool.test(partial, cancel=cancel, timeout=timeout)
            listed = {entry.name: entry.size for entry in tool.list_entries(partial, cancel=cancel, timeout=timeout)}
            if listed != sizes:
                raise RarError(f"{path.name}: 包内文件名与字节数和要打包的不一致")

        def place() -> None:
            fsops.raw_move(partial, path)

        fsops.create(path, place, kind=outputs.OutputKind.OTHER)
    finally:
        partial.unlink(missing_ok=True)


def extract_pack(archive: Path, dest: Path, tool: RarTool, *, cancel: threading.Event | None = None) -> None:
    """``rar t`` 通过后把 ``archive`` 解到空目录 ``dest``."""
    cancel = cancel or threading.Event()
    timeout = _PACK_BASE_TIMEOUT + archive.stat().st_size / _PACK_THROUGHPUT
    tool.test(archive, cancel=cancel, timeout=timeout)
    tool.extract(archive, dest, cancel=cancel, timeout=timeout)


def read_member(archive: Path, name: str, tool: RarTool) -> bytes:
    """只解出包里的 ``name`` 并返回内容 (核对这是哪部片的包时用, 不必解开整个包)."""
    with tempfile.TemporaryDirectory(prefix="amane-peek-") as temp:
        tool.extract(archive, Path(temp), cancel=threading.Event(), timeout=_PACK_BASE_TIMEOUT, members=(name,))
        return (Path(temp) / name).read_bytes()


def remove_pack(path: Path) -> None:
    """撤掉本次写的包 (后续步骤失败时回退); 经 ``fsops`` (记账时挪进存放处), 不存在算成功."""
    fsops.remove(path, missing_ok=True, kind=outputs.OutputKind.OTHER)
