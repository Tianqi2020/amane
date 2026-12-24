"""(fork) 按规矩删掉的影片、媒体文件、演员的记录 (数据目录 ``archive/removed-YYYYMM.jsonl``), 备份据此区分「无故不见」."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import structlog

from .backup_entries import entry_key
from .raw_archive import ARCHIVE_DIRNAME, get_archive_dir

logger = structlog.get_logger(__name__)


def record_removal(table: str, identity: object) -> None:
    """写不进只记日志: 少一条记录的后果是备份多钉一份, 不该挡住删除."""
    directory = get_archive_dir()
    if directory is None or identity is None:
        return
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / f"removed-{datetime.now(UTC):%Y%m}.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"table": table, "identity": str(identity)}, ensure_ascii=False) + "\n")
    except OSError:
        logger.warning("removal not recorded", table=table, exc_info=True)


def _lines(directory: Path, pattern: str) -> list[dict]:
    rows: list[dict] = []
    for path in directory.glob(pattern):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            try:
                raw = json.loads(line)
            except ValueError:
                continue
            if isinstance(raw, dict):
                rows.append(raw)
    return rows


def recorded_removals(data_dir: Path, discarded: set[str]) -> dict[str, set[str]]:
    """有记录可查的删除: ``{表: 条目}``. 查别的记录 (例如撤销记录) 时只改这一个函数.

    ``discarded``: 弃置包里记的番号.
    """
    archive = data_dir / ARCHIVE_DIRNAME
    found: dict[str, set[str]] = {"metadata": set(discarded), "media_files": set(), "actors": set()}
    for raw in _lines(archive, "removed-*.jsonl"):
        found.setdefault(str(raw.get("table")), set()).add(str(raw.get("identity")))
    for raw in _lines(archive, "*-??????.jsonl"):  # 这之前删掉的片只有快照归档里有
        if raw.get("kind") == "metadata" and raw.get("reason") == "film_deleted":
            found["metadata"].add(str(raw.get("subject")))
    for raw in _lines(archive, "orphan-cleanup-*.jsonl"):
        row = raw.get("row")
        if raw.get("kind") == "actor" and isinstance(row, dict):
            found["actors"].add(entry_key(row.get("id"), row.get("created_at")))
    return found
