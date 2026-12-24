"""(fork) 空条目清理删掉的整行留档 (``archive/orphan-cleanup-<时间戳>.jsonl``), 维护接口与定期清理共用."""

import json
from datetime import UTC, datetime
from pathlib import Path

import structlog

from .. import failures  # (fork)
from .repos.orphans import OrphanKindScan

logger = structlog.get_logger()


def write_orphan_archive(directory: Path, scans: list[OrphanKindScan]) -> Path | None:
    """每行 ``{"kind", "row"}``; 没有可写的行返回 None. 留档失败只记 error (数据库备份已在删除前生成, 仍可追溯)."""
    rows = [(scan.kind, row) for scan in scans for row in scan.archived]
    if not rows:
        return None
    path = directory / f"orphan-cleanup-{datetime.now(UTC):%Y%m%dT%H%M%S%fZ}.jsonl"
    try:
        with failures.watch("orphan_archive", "孤儿清理的留档写不进", threshold=1, hint="删除前另有整库备份"):
            directory.mkdir(parents=True, exist_ok=True)
            with path.open("w", encoding="utf-8") as fh:
                for kind, row in rows:
                    fh.write(json.dumps({"kind": str(kind), "row": row}, ensure_ascii=False) + "\n")
    except OSError:
        logger.error("orphan cleanup archive failed", path=str(path), exc_info=True)
        return None
    return path
