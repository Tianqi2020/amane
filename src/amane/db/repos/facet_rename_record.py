"""(fork) 分类改名记进修改记录: 改前改后把会动到的行各取一遍, 差异就是这一步.

不走 ``Recorder.capture``: 它会把影片名下的子表整片带上, 改名只动下面这几张. 写法照放回的约定 (``before`` 为空 = 新增,
``after`` 为空 = 删掉), 放回、再撤回都由通用代码做. 改回原名且之后没有新片挂上时, 直接放回那条记录, 不再另写一套改名规则.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ...undo import Recorder, RestoreBlocked, read_archive, restore, undo_dir
from ...undo.rows import SLIM_COLUMNS, pk_of, select_rows
from ...utils.name_key import match_key
from ..models import FacetKind, FacetRule
from ..undo_models import UndoRecord

RENAME_KIND = "facet_rename"

FACET_TABLES = {
    FacetKind.ACTOR: "actors",
    FacetKind.DIRECTOR: "directors",
    FacetKind.TAG: "tags",
    FacetKind.STUDIO: "studios",
    FacetKind.PUBLISHER: "publishers",
    FacetKind.SERIES: "series",
    FacetKind.USER_TAG: "user_tags",
}
_LINKS = {
    FacetKind.ACTOR: ("metadata_actors", "actor_id"),
    FacetKind.DIRECTOR: ("metadata_directors", "director_id"),
    FacetKind.TAG: ("metadata_tags", "tag_id"),
    FacetKind.USER_TAG: ("metadata_user_tags", "user_tag_id"),
}

type Rows = dict[tuple[str, tuple[Any, ...]], dict[str, Any]]


@dataclass(frozen=True)
class RenameScope:
    kind: FacetKind
    facet_id: int
    old: str
    new: str
    films: tuple[int, ...]
    entity: str = ""
    """记录挂在哪类对象上; 空 = 这一类分类, ``tag_translations`` = 译名表的行 (``facet_id`` 是行号)."""
    ids: tuple[int, ...] = ()
    """分类实体的编号; 空 = 只有 ``facet_id``. 改译名会并掉同键的几个标签."""

    @property
    def key(self) -> str:
        return self.entity or FACET_TABLES[self.kind]


async def entity_name(session: AsyncSession, kind: FacetKind, facet_id: int) -> str | None:
    found = await select_rows(session, FACET_TABLES[kind], "id", [facet_id])
    return found[0]["name"] if found else None


async def films_of(session: AsyncSession, kind: FacetKind, facet_id: int, name: str) -> tuple[int, ...]:
    conn = await session.connection()
    if link := _LINKS.get(kind):
        table, column = link
        sql = f"SELECT metadata_id FROM {table} WHERE {column} = :value"
        value: object = facet_id
    else:
        sql, value = f"SELECT id FROM metadata WHERE {kind.value} = :value", name
    return tuple(sorted(int(row[0]) for row in (await conn.execute(text(sql), {"value": value})).all()))


async def snapshot(session: AsyncSession, scope: RenameScope, also: Rows | None = None) -> Rows:
    """``also`` 传改前取到的行: (Q627) 它们里的规则按来源名再取一次 —— 指向旧名的别名规则被压成屏蔽后不再指向任何名字,
    只按指向取不到, 会被当成删掉了."""
    await session.flush()
    names = [scope.old, scope.new]
    sources = names + [row["source_name"] for (table, _), row in (also or {}).items() if table == "facet_rules"]
    wanted: list[tuple[str, str, list[Any]]] = [
        (FACET_TABLES[scope.kind], "id", list(scope.ids or (scope.facet_id,))),
        ("facet_rules", "source_name", sources),
        ("facet_rules", "target_name", names),
        ("metadata", "id", list(scope.films)),
    ]
    if scope.kind is FacetKind.ACTOR:
        wanted.append(("actor_aliases", "actor_id", [scope.facet_id]))
        wanted.append(("facet_dedup_reviews", "decided_canonical", [scope.new]))  # 手改展示名的标记
    if link := _LINKS.get(scope.kind):
        wanted.append((link[0], "metadata_id", list(scope.films)))
    if scope.entity:
        wanted.append(("tag_translations", "translated", names))
    out: Rows = {}
    for table, column, values in wanted:
        for row in await select_rows(session, table, column, values, SLIM_COLUMNS.get(table)):
            if table == "facet_rules" and row["kind"].lower() != scope.kind.value:
                continue
            out[table, tuple(row[c] for c in pk_of(table))] = row
    return out


def add_changes(rec: Recorder, before: Rows, after: Rows) -> None:
    for key in {**before, **after}:
        old, new = before.get(key), after.get(key)
        if old != new:
            rec.add({"t": key[0], "before": old, "after": new, "root": False})


async def add_translation_follow(session: AsyncSession, rec: Recorder, scope: RenameScope) -> None:
    """译名表在改名提交之后才跟着改 (``follow_tag_translations``), 这里按它会改成的样子记 (认名办法同它)."""
    conn = await session.connection()
    key = match_key(scope.old)
    for found in (await conn.execute(text("SELECT * FROM tag_translations"))).mappings().all():
        row = dict(found)
        if match_key(row["translated"]) == key and row["translated"] != scope.new:
            rec.add(
                {
                    "t": "tag_translations",
                    "before": row,
                    "after": {**row, "translated": scope.new, "manual": 1},
                    "root": False,
                }
            )


async def _reversible(session: AsyncSession, scope: RenameScope) -> tuple[int, datetime] | None:
    """这次改名正好是把上一次改名改回去, 且之后挂着的影片没变过: 返回那条记录的编号与写完的时刻."""
    stmt = (
        select(UndoRecord)
        .where(
            col(UndoRecord.blocked_reason).is_(None),  # 恢复不了的当没有, 照常改名
            col(UndoRecord.kind) == RENAME_KIND,
            col(UndoRecord.entity) == scope.key,
            col(UndoRecord.entity_id) == scope.facet_id,
            col(UndoRecord.restored_at).is_(None),
        )
        .order_by(col(UndoRecord.id).desc())
        .limit(1)
    )
    record = (await session.exec(stmt)).first()
    if record is None or record.id is None or not record.file:
        return None
    try:
        payload = read_archive(undo_dir(session), record.file).get("payload") or {}
    except OSError:
        return None
    same = (payload.get("old"), payload.get("new"), payload.get("films")) == (scope.new, scope.old, list(scope.films))
    return (record.id, datetime.fromisoformat(payload["stamp"])) if same else None


async def roll_back(session: AsyncSession, scope: RenameScope) -> bool:
    """改回上一个名字且之后没有别的变化时, 放回那次改名 (别名规则与手改标记都不留) 并提交; 否则什么都不做.

    之后又定过规则的不放回: 照常改名, 让新规则生效.
    """
    found = await _reversible(session, scope)
    if found is None:
        return False
    record_id, stamp = found
    newer = select(FacetRule.id).where(col(FacetRule.updated_at) > stamp).limit(1)
    if (await session.exec(newer)).first() is not None:
        return False
    try:
        await restore(session, record_id)
    except RestoreBlocked:  # 留档此刻读不了: 照常改名
        return False
    return True
