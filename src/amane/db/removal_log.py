"""(fork) 按规矩删掉的影片、媒体文件、演员的记录 (数据目录 ``archive/removed-YYYYMM.jsonl``), 备份据此区分「无故不见」."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import structlog

from .backup_entries import Removals, as_time, entry_key
from .raw_archive import ARCHIVE_DIRNAME, get_archive_dir

logger = structlog.get_logger(__name__)

ORPHAN_PREFIX = "orphan-cleanup-"
"""文件名后面是清理的时刻 (``orphan_archive``)."""


def record_removal(table: str, identity: object) -> None:
    """写不进只记日志: 少一条记录的后果是备份多钉一份, 不该挡住删除."""
    directory = get_archive_dir()
    if directory is None or identity is None:
        return
    try:
        now = datetime.now(UTC)
        row = {"table": table, "identity": str(identity), "time": now.isoformat(timespec="seconds")}
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / f"removed-{now:%Y%m}.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        logger.warning("removal not recorded", table=table, exc_info=True)


def _lines(directory: Path, pattern: str) -> list[tuple[str, dict]]:
    """``(文件名, 行)``; 读不懂的跳过 (结果是多钉)."""
    rows: list[tuple[str, dict]] = []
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
                rows.append((path.name, raw))
    return rows


def recorded_removals(data_dir: Path, discarded: dict[str, str]) -> Removals:
    """有记录可查的删除. 查别的记录 (例如撤销记录) 时只改这一个函数.

    ``discarded``: 弃置包里记的番号与打包时间.
    """
    archive = data_dir / ARCHIVE_DIRNAME
    found = Removals(discarded={n: at for n, raw in discarded.items() if (at := as_time(raw)) is not None})
    for _, raw in _lines(archive, "removed-*.jsonl"):
        found.add(str(raw.get("table")), str(raw.get("identity")), as_time(raw.get("time")))
    for _, raw in _lines(archive, "*-??????.jsonl"):  # 这之前删掉的片只有快照归档里有
        if raw.get("kind") == "metadata" and raw.get("reason") == "film_deleted":
            found.add("metadata", str(raw.get("subject")), as_time(raw.get("archived_at")))
    for name, raw in _lines(archive, f"{ORPHAN_PREFIX}*.jsonl"):
        row = raw.get("row")
        if raw.get("kind") == "actor" and isinstance(row, dict):
            stamp = as_time(name.removeprefix(ORPHAN_PREFIX).removesuffix(".jsonl"))
            found.add("actors", entry_key(row.get("id"), row.get("created_at")), stamp)
    return found
