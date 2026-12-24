"""(fork) 上一版空条目清理的留档 (``archive/orphan-cleanup-<时间戳>.jsonl``) 一次性转成撤销记录.

启动时跑; 转过的文件改名 ``<名>.imported``, 批次号记着文件名, 中途断了重跑也不会转两遍. 读不懂的文件原样留着.
每行 ``{"kind", "row"}``, ``row`` 里 ``raw`` 是条目原样行、``children`` 是 ``{子表: [原样行]}``; 没有 ``raw`` 的更老写法放不回, 跳过.
"""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import structlog
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from .. import failures
from ..db.undo_models import UndoRecord
from .capture import BATCH_SIZE, staged
from .finish import ORPHAN_KIND

logger = structlog.get_logger()

_PREFIX = "orphan-cleanup-"
_DONE = ".imported"
_PER_ENTRY_LIMIT = 50
_KINDS = {
    "actor": ("actors", "演员"),
    "director": ("directors", "导演"),
    "tag": ("tags", "标签"),
    "studio": ("studios", "片商"),
    "publisher": ("publishers", "发行"),
    "series": ("series", "系列"),
}


def _read(path: Path) -> dict[str, list[dict[str, Any]]]:
    found: dict[str, list[dict[str, Any]]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            entry = json.loads(line)
        except ValueError:  # 写到一半断掉的行: 跳过, 别的照转 (原文件改名留着)
            logger.warning("legacy orphan archive line unreadable", path=str(path))
            continue
        if entry["kind"] in _KINDS and "raw" in entry["row"]:
            found.setdefault(entry["kind"], []).append(entry["row"])
    return found


def _made_at(path: Path) -> datetime:
    try:
        return datetime.strptime(path.stem.removeprefix(_PREFIX), "%Y%m%dT%H%M%S%fZ").replace(tzinfo=UTC)
    except ValueError:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)


async def _import_file(session: AsyncSession, path: Path) -> int:
    batch = f"legacy-{path.stem.removeprefix(_PREFIX)}"
    if (await session.exec(select(UndoRecord.id).where(col(UndoRecord.batch) == batch).limit(1))).first():
        return 0
    found = _read(path)
    total = sum(len(rows) for rows in found.values())
    size = 1 if total <= _PER_ENTRY_LIMIT else BATCH_SIZE
    made = 0
    async with staged(session) as records:
        for kind, rows in found.items():
            table, label = _KINDS[kind]
            for start in range(0, len(rows), size):
                part = rows[start : start + size]
                names = [str(row["raw"].get("name", "")) for row in part]
                rec = records.new(
                    kind=ORPHAN_KIND,
                    title=f"清掉空条目: {label} {names[0]}"
                    if len(part) == 1
                    else f"清掉空{label} {len(part)} 条 ({'、'.join(names[:3])} 等)",
                    action="delete_orphans",
                    origin="auto",
                    entity=table,
                    entity_id=part[0]["raw"].get("id") if len(part) == 1 else None,
                    batch=batch,
                    created_at=_made_at(path),
                )
                for row in part:
                    rec.add({"t": table, "before": row["raw"], "after": None, "root": True})
                    for child, child_rows in row.get("children", {}).items():
                        for value in child_rows:
                            rec.add({"t": child, "before": value, "after": None, "root": False})
                await rec.stage()
                made += 1
        await records.commit()
    return made


async def import_orphan_archives(session: AsyncSession, directory: Path) -> int:
    """``directory`` 里还没转过的旧留档逐个转 (每个文件一个事务); 返回生成的记录数."""
    made = 0
    for path in sorted(directory.glob(f"{_PREFIX}*.jsonl")):
        try:
            made += await _import_file(session, path)
            path.rename(path.with_name(path.name + _DONE))
        except Exception as exc:
            await session.rollback()
            failures.note(
                "orphan_archive_import",
                "旧的空条目清理留档没能转进修改记录, 原文件没动, 下次启动再试",
                str(exc),
                threshold=1,
            )
            logger.warning("legacy orphan archive import failed", path=str(path), error=str(exc), exc_info=True)
    if made:
        logger.info("legacy orphan archives imported", records=made)
    return made
