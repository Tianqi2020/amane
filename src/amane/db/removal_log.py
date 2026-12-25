"""(fork) 按规矩删掉的影片、媒体文件、演员的记录 (数据目录 ``archive/removed-YYYYMM.jsonl``), 备份据此区分「无故不见」.

程序里删这三张表的行的地方都经这里的 ``record_*`` 登记; 新加的删除要在 ``tests/db/test_delete_sites.py`` 里归类, 漏了会报.
不用数据库触发器: 那样程序出错删掉的行也会被当成有据可查.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import structlog

from .backup_entries import Removals, as_time, entry_key, film_key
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


def record_film(number: object, variant: object) -> None:
    record_removal("metadata", film_key(number, variant))


def record_media(row_id: object, created_at: object) -> None:
    record_removal("media_files", entry_key(row_id, created_at))


def record_actor(row_id: object, created_at: object) -> None:
    record_removal("actors", entry_key(row_id, created_at))


def record_entity(entity: object) -> None:
    """删分类实体之前调: 是演员才记 (导演、标签等备份不按条目比)."""
    if getattr(entity, "__tablename__", None) == "actors":
        record_actor(getattr(entity, "id", None), getattr(entity, "created_at", None))


def record_row(table: str, row: Mapping[str, Any]) -> None:
    """按表名删一行 (撤销放回) 之前调."""
    if table == "metadata":
        record_film(row.get("number"), row.get("variant"))
    elif table == "media_files":
        record_media(row.get("id"), row.get("created_at"))
    elif table == "actors":
        record_actor(row.get("id"), row.get("created_at"))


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
    since: datetime | None = None
    """开始记删除记录的时间."""
    for _, raw in _lines(archive, "removed-*.jsonl"):
        at = as_time(raw.get("time"))
        found.add(str(raw.get("table")), str(raw.get("identity")), at)
        if at is not None:
            since = at if since is None else min(since, at)
    # 这之前删掉的片只有快照归档里有; 归档不分版本, 有记录之后的不再认
    for _, raw in _lines(archive, "*-??????.jsonl"):
        if raw.get("kind") == "metadata" and raw.get("reason") == "film_deleted":
            at = as_time(raw.get("archived_at"))
            if at is not None and (since is None or at <= since):
                found.add("metadata", str(raw.get("subject")), at)
    for name, raw in _lines(archive, f"{ORPHAN_PREFIX}*.jsonl*"):  # 转成撤销记录后改名 ``.imported``, 一样认
        row = raw.get("row")
        if raw.get("kind") == "actor" and isinstance(row, dict):
            stamp = as_time(name.removeprefix(ORPHAN_PREFIX).removesuffix(".imported").removesuffix(".jsonl"))
            found.add("actors", entry_key(row.get("id"), row.get("created_at")), stamp)
    return found
