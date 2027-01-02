"""(fork) 上一版空条目清理的留档 (``archive/orphan-cleanup-<时间戳>.jsonl``) 一次性转成撤销记录.

启动时跑; 转过的文件改名 ``<名>.imported``, 批次号记着文件名, 中途断了重跑也不会转两遍. 读不懂的文件原样留着.
每行 ``{"kind", "row"}``. 两种写法: 带 ``children`` 的, ``row["raw"]`` 是条目原样行、``children`` 是 ``{子表: [原样行]}``;
更早的 ``row`` 就是整个条目 (演员另带 ``aliases``、``user_tags``, 它的 ``raw`` 是各站原文那一列), 这里换算成库里的原样行.
"""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import structlog
from sqlalchemy.dialects import sqlite
from sqlmodel import SQLModel, col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from .. import failures
from ..db.models import Actor, Director, Publisher, Series, Studio, Tag, UserTag
from ..db.undo_models import UndoRecord
from ..utils.name_key import match_key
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


_MODELS: dict[str, type[SQLModel]] = {
    "actor": Actor,
    "director": Director,
    "tag": Tag,
    "studio": Studio,
    "publisher": Publisher,
    "series": Series,
}


def _stored(model: type[SQLModel], data: dict[str, Any]) -> dict[str, Any]:
    """导出的条目换算成库里的原样行."""
    entity = model.model_validate(data)
    dialect = sqlite.dialect()
    row: dict[str, Any] = {}
    for column in SQLModel.metadata.tables[str(model.__tablename__)].columns:
        value = getattr(entity, column.key)
        process = column.type.dialect_impl(dialect).bind_processor(dialect)  # 通用类型本身不带转换
        row[column.name] = process(value) if process else value
    return row


async def _from_dump(session: AsyncSession, kind: str, data: dict[str, Any]) -> dict[str, Any]:
    """旧写法的一条 → ``{"raw": 原样行, "children": {子表: [原样行]}}``."""
    raw = _stored(_MODELS[kind], {k: v for k, v in data.items() if k not in ("aliases", "user_tags")})
    children: dict[str, list[dict[str, Any]]] = {}
    if kind == "actor":
        for position, alias in enumerate(data.get("aliases") or []):
            entry = alias if isinstance(alias, dict) else {"name": alias}
            children.setdefault("actor_aliases", []).append(
                {
                    "id": -1 - position,  # 占位: 放回时另给编号
                    "actor_id": raw["id"],
                    "name": entry["name"],
                    "match_key": match_key(entry["name"]),
                    "position": entry.get("position", position),
                    "created_at": raw["created_at"],
                    "updated_at": raw["updated_at"],
                }
            )
        for tag in data.get("user_tags") or []:
            named = tag.get("name") if isinstance(tag, dict) else tag
            where = col(UserTag.id) == named if isinstance(named, int) else col(UserTag.name) == named
            if (tag_id := (await session.exec(select(UserTag.id).where(where))).first()) is not None:
                children.setdefault("actor_user_tags", []).append({"actor_id": raw["id"], "user_tag_id": tag_id})
    return {"raw": raw, "children": children}


def _read(path: Path) -> dict[str, list[dict[str, Any]]]:
    found: dict[str, list[dict[str, Any]]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            entry = json.loads(line)
        except ValueError:  # 写到一半断掉的行: 跳过, 别的照转 (原文件改名留着)
            logger.warning("legacy orphan archive line unreadable", path=str(path), exc_info=True)
            continue
        row = entry["row"]
        if entry["kind"] in _KINDS and ("children" not in row or "raw" in row):
            found.setdefault(entry["kind"], []).append(row)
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
        for kind, saved in found.items():
            table, label = _KINDS[kind]
            rows = [row if "children" in row else await _from_dump(session, kind, row) for row in saved]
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
