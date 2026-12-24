"""存量补处理 (只读本地文件, 不发任何网络请求): 对已下载的附件按现行规则重新抽一遍.

- 以前被当成 ``archive_unsupported`` 的 ``.torrent`` (现在能取出磁力链接);
- 已下载的 zip 里有字幕文件 (``.srt`` 等) 而当时没抽出来.

每个资源目录处理完写一个标记文件 ``.reprocessed`` (按抽取规则版本), 以后不再重读; 链接按 ``(帖子, 来源, 值)`` 去重, 重复跑不会产生重复链接.
正文里有链接的帖子 (没有附件) 需要重新打开页面, 不在这里做.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

import structlog

from .. import task_issues  # (fork)
from ..db.repos import ResourceRow
from .extract import ArchiveRejected, extract_attachment
from .gateway import MAX_ATTACHMENT_BYTES
from .hub import DOWNLOADS_SUBDIR
from .ingest import store_extraction

if TYPE_CHECKING:
    from ..db.repository import Repository

logger = structlog.get_logger()

MARKER_NAME = ".reprocessed-v1"
"""抽取规则的版本标记; 规则再变时改版本号即可让存量重跑一遍."""
_REPROCESS_SUFFIXES = frozenset({".zip", ".torrent"})


@dataclass(slots=True)
class BackfillResult:
    resources: int = 0
    links: int = 0
    numbers: set[str] | None = None


def _local_file(resource: ResourceRow, data_dir: Path) -> Path | None:
    """资源的下载文件在本地的位置; 不在 ``forum-downloads`` 内 (防路径穿越) 或不存在为 ``None``."""
    if not resource.download_file:
        return None
    root = (data_dir / DOWNLOADS_SUBDIR).resolve()
    try:
        path = (data_dir / resource.download_file).resolve()
    except OSError, ValueError:
        return None
    if not path.is_relative_to(root) or not path.is_file():
        return None
    return path


async def backfill_local(repo: Repository, data_dir: Path) -> BackfillResult:
    """补处理所有已下载、还没按现行规则处理过的附件. 单个资源出任何问题只记日志, 不影响其它."""
    result = BackfillResult(numbers=set())
    for resource in await repo.forum_resources_downloaded():
        path = _local_file(resource, data_dir)
        if path is None or path.suffix.casefold() not in _REPROCESS_SUFFIXES:
            continue
        marker = path.parent / MARKER_NAME
        if marker.exists():
            continue
        try:
            added = await _reprocess(repo, resource, path, data_dir)
        except Exception as exc:
            task_issues.warn("补处理论坛附件", str(resource.resource_id), exc)
            logger.warning("forum backfill failed", resource=resource.resource_id, error_class=type(exc).__name__)
            continue
        await asyncio.to_thread(marker.write_text, "1", "utf-8")
        result.resources += 1
        result.links += added
        if added and result.numbers is not None:
            result.numbers.add(resource.number)
    if result.resources:
        logger.info("forum backfill done", resources=result.resources, new_links=result.links)
    return result


async def _reprocess(repo: Repository, resource: ResourceRow, path: Path, data_dir: Path) -> int:
    error: str | None = resource.last_error
    rows = []
    try:
        if path.stat().st_size > MAX_ATTACHMENT_BYTES:
            raise ArchiveRejected("too_large")
        extraction = extract_attachment(PurePosixPath(path.name).name, path.read_bytes())
        rows = await store_extraction(
            extraction,
            number_key=resource.number,
            resource_id=resource.resource_id,
            dest_dir=path.parent,
            data_dir=data_dir,
        )
        if error in {"archive_unsupported", "torrent_unparsable"}:
            error = None
    except ArchiveRejected as rejected:
        if error == "archive_unsupported":
            error = rejected.reason if rejected.reason == "torrent_unparsable" else error
    added = await repo.forum_links_add(rows)
    if error != resource.last_error:
        await repo.forum_resource_save(
            ResourceRow(
                resource.resource_id,
                resource.number,
                resource.board_id,
                resource.board_name,
                resource.title,
                downloaded_at=resource.downloaded_at,
                download_file=resource.download_file,
                last_error=error,
            )
        )
    return added
