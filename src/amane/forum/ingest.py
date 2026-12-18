"""抽取结果入库的共用部分: 把二维码图片与字幕文件写到资源目录, 生成链接行 (执行器与本地补处理共用).

写到磁盘的文件名一律是清洗过的安全文件名 (只取 basename, 去掉路径分隔符与 ``..``, 保留后缀); 值是相对 ``data_dir`` 的路径.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from ..db.repos import LinkRow
from ..enums import ForumSource
from .codes import safe_filename
from .extract import Extraction
from .qr_decode import decode_baidu_qr
from .qr_links import log_not_adopted


def relative_path(path: Path, root: Path) -> str:
    """相对 ``data_dir`` 的路径 (统一用 ``/`` 分隔); 不在其下时只留文件名."""
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.name


def _unique_name(name: str, taken: set[str]) -> str:
    candidate = name
    index = 2
    stem, dot, ext = name.rpartition(".")
    while candidate.casefold() in taken:
        candidate = f"{stem}.{index}.{ext}" if dot else f"{name}.{index}"
        index += 1
    taken.add(candidate.casefold())
    return candidate


async def store_extraction(
    extraction: Extraction, *, number_key: str, resource_id: str, dest_dir: Path, data_dir: Path
) -> list[LinkRow]:
    """抽取结果 → 链接行: 文本链接, 二维码图片 (写成 ``qr-N.<后缀>``) 与字幕文件 (写成清洗过的原名) 都落到 ``dest_dir``."""
    password = extraction.unzip_password
    rows = [
        LinkRow(number_key, resource_id, link.source.value, link.value, link.extract_code, password)
        for link in extraction.links
    ]
    for index, image in enumerate(extraction.images, start=1):
        target = dest_dir / f"qr-{index}{Path(safe_filename(image.filename)).suffix.casefold()}"
        await asyncio.to_thread(target.write_bytes, image.data)
        decoded = await asyncio.to_thread(
            decode_baidu_qr, image.data
        )  # 写入时就解; 链接 id 此时还没有, 日志记帖子与图片名
        log_not_adopted(decoded, resource_id=resource_id, image=target.name)
        rows.append(
            LinkRow(
                number_key,
                resource_id,
                ForumSource.BAIDU_QR.value,
                relative_path(target, data_dir),
                image.extract_code,
                password,
                decode_status=decoded.status,
                decoded_url=decoded.url,
                decoded_code=decoded.code,
            )
        )
    taken: set[str] = set()
    for subtitle in extraction.subtitles:
        name = _unique_name(safe_filename(subtitle.filename, fallback="subtitle"), taken)
        target = dest_dir / name
        await asyncio.to_thread(target.write_bytes, subtitle.data)
        rows.append(
            LinkRow(
                number_key, resource_id, ForumSource.SUBTITLE.value, relative_path(target, data_dir), None, password
            )
        )
    return rows
