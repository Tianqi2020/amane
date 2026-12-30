"""「片库里删掉的片」的正面证据: 删除影片时 (``REASON_FILM_DELETED``) 追加进数据目录归档的那一行.

账本里有、片库里没有的番号, 只有在归档里能找到对应的删除记录时才算删除; 合并走了、导入出错、归档没写成的都不算,
免得把不该撤的标记撤掉. 归档是只增文件 (``archive/raw-snapshots-YYYYMM.jsonl``), 这里只读; 没有归档目录 (测试、归档关闭) 返回空集.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import structlog

from .. import task_issues  # (fork)
from ..db.raw_archive import REASON_FILM_DELETED, get_archive_dir
from .codes import number_key

if TYPE_CHECKING:
    from pathlib import Path

logger = structlog.get_logger()


class DeletedArchive:
    """读删除归档, 记住每个文件上次读到的结果 (归档只追加, 没变就不重读). 运行时持有一个 (``AppRuntime.deleted_archive``)."""

    def __init__(self) -> None:
        self._cache: dict[Path, tuple[tuple[int, int], frozenset[str]]] = {}
        """归档文件 -> ((修改时间 ns, 大小), 里面删过的番号)."""

    def numbers(self, archive_dir: Path | None = None) -> set[str]:
        """归档里记过「删除影片」的规范化番号 (``number_key``). 同步读文件, 调用方放进线程里跑."""
        directory = archive_dir if archive_dir is not None else get_archive_dir()
        if directory is None or not directory.is_dir():
            return set()
        found: set[str] = set()
        for path in sorted(directory.glob("raw-snapshots-*.jsonl")):
            try:
                found |= self._numbers_in(path)
            except OSError as exc:
                task_issues.warn("读删除归档 (按没删过处理, 不撤账号标记)", path.name, exc)  # (fork)
                logger.warning("javlibrary sync: archive unreadable", file=path.name, exc_info=True)
        return found

    def _numbers_in(self, path: Path) -> frozenset[str]:
        stat = path.stat()
        stamp = (stat.st_mtime_ns, stat.st_size)
        if (cached := self._cache.get(path)) is not None and cached[0] == stamp:
            return cached[1]
        found: set[str] = set()
        with path.open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if REASON_FILM_DELETED not in line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                subject = row.get("subject") if isinstance(row, dict) else None
                if isinstance(row, dict) and row.get("reason") == REASON_FILM_DELETED and isinstance(subject, str):
                    found.add(number_key(subject))
        result = frozenset(found)
        self._cache[path] = (stamp, result)
        return result
