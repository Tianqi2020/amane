"""百度二维码行的解码入库: 新行在写入时解 (``ingest.store_extraction``), 存量行在读链接清单时补 (``decode_pending``).

补解码只读本地图片、不联网; 解过一次的行 (``decode_status`` 不为空, 失败的也算) 不再解, 所以每次读清单不重复做.
日志只写链接 id (或帖子与图片名) 与原因, 不写解出的内容.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import structlog

from ..enums import ForumSource
from .hub import DOWNLOADS_SUBDIR
from .qr_decode import DECODE_OK, QrResult, decode_baidu_qr

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from ..db.repos import LinkRow
    from ..db.repository import Repository

logger = structlog.get_logger()

__all__ = ["decode_pending", "log_not_adopted"]

MAX_PENDING_PER_CALL = 200
"""一次补解码最多处理的行数 (一页清单里的二维码本来也不多)."""


def log_not_adopted(result: QrResult, **ids: object) -> None:
    """没采用的解码结果记 info: 链接标识与原因, 不含二维码内容."""
    if result.status != DECODE_OK:
        logger.info("forum qr not adopted", status=result.status, reason=result.reason, **ids)


def _read_image(data_dir: Path, relative: str) -> bytes | None:
    """图片只在 ``forum-downloads`` 下读; 路径解析后跑出这个目录 / 文件不在返回 ``None``."""
    root = (data_dir / DOWNLOADS_SUBDIR).resolve()
    try:
        path = (data_dir / relative).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            return None
        return path.read_bytes()
    except OSError, ValueError:
        return None


def _decode_file(data_dir: Path, relative: str) -> QrResult:
    data = _read_image(data_dir, relative)
    if data is None:
        return QrResult("failed", "image_missing")
    return decode_baidu_qr(data)


async def decode_pending(repo: Repository, rows: Sequence[LinkRow], data_dir: Path) -> list[LinkRow]:
    """``rows`` 里还没解码的 ``baidu_qr`` 行补解码并写回库, 返回更新后的行 (顺序不变, 别的行原样). 幂等."""
    out: list[LinkRow] = []
    budget = MAX_PENDING_PER_CALL
    for row in rows:
        if row.source != ForumSource.BAIDU_QR.value or row.decode_status is not None or row.id is None or budget <= 0:
            out.append(row)
            continue
        budget -= 1
        try:
            result = await asyncio.to_thread(_decode_file, data_dir, row.value)
            log_not_adopted(result, link_id=row.id)
            updated = await repo.forum_link_set_decoded(row.id, status=result.status, url=result.url, code=result.code)
        except Exception as exc:  # 一行出错不能让清单接口报 500: 这一行原样返回, 下次再试
            logger.info("forum qr decode skipped", link_id=row.id, error=type(exc).__name__)
            out.append(row)
            continue
        out.append(updated if updated is not None else row)
    return out
