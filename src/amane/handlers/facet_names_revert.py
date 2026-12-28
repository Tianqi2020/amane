"""撤回一次「同步片商 / 厂牌名」(``FacetNamesSyncPayload.revert_task_id``): 先预演再执行. 只改数据库, 不写 NFO、不排整理.

- **片**: 第二层记录 (``field_values``, ``source='facet_names'``, 按任务号找; 老任务的记录没带任务号, 就按任务的起止时间找) 里每部片的前值 (``before_value``)
  是那次同步之前的写法. 只改回「现在的值仍等于那次同步写入的值」的片; 之后被别的程序或用户改过的不动, 列在结果里. 同一部片那次改了几次的取第一个前值、最后一个写入值.
  改回走现有的 ``set_film_scalar_name`` (被并掉的旧名字实体按需重建), 每部片一个 ``lineage_write("facet_names_revert")`` 范围, 第二层记录里查得到撤回.
- **规则**: 那次同步新增的自动规则删掉、改过的改回、删掉的补回 (前后值在 ``facet_rule_changes``, 同步写规则时记下; 「改」只指目标变了的, 只改了依据的没有记录);
  规则现在已不是那次写下的状态的不动. 没有这份记录的旧任务 (旧版本跑的): 只改回名字, 不删也不改规则, 结果里 ``rules_recorded`` 为假, 写明「规则没有恢复」.
  那次记下的逐片结论 (``facet_film_rules``) 一并恢复 (新建的删掉, 改写过的改回, 为了不把新值改回去而删掉的兄弟结论补回, 记录在 ``facet_film_rule_removals``).
- **撤销过标记**: 只标真有变化的牌子: 真改回了片的名字、或规则目标变了 / 删掉的牌子 (只新增了规则、只改了依据的不标); 涉及的名字的比对键记进 ``facet_name_reverts``; 之后的同步跳过名字落在其中的牌子 (不动规则、不改名,
  结果里列为 ``reverted_skip``), 清掉标记 (``DELETE /facets/names-reverts/{id}``) 才重新处理. 撤回本身不改设置.
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog

from ..db.models import FacetKind, TaskStatus, TaskType
from ..db.repo_types import MetadataFacetChange  # (fork)
from ..enum_text import enum_text  # (fork)
from ..lineage import runtime as lineage_runtime
from ..lineage.guard import lineage_write
from ..utils.name_key import match_key
from .models import FACET_NAMES_SAMPLE_LIMIT, FacetNamesRevertFilm, FacetNamesRevertKind, FacetNamesRevertOutcome

if TYPE_CHECKING:
    from ..db.repository import Repository

logger = structlog.get_logger()

NAME_KINDS = (FacetKind.STUDIO, FacetKind.PUBLISHER)
REVERT_ORIGIN = "facet_names_revert"


class RevertError(Exception):
    """撤回做不了 (任务不存在、不是同步任务、第二层记录没启用等): 原因写进任务的 error, 什么也没改."""


def _loads(value: Any) -> str | None:
    if value is None:
        return None
    try:
        decoded = json.loads(value)
    except TypeError, ValueError:
        return None
    return decoded if isinstance(decoded, str) else None


def _iso(moment: datetime) -> str:
    return (
        moment.replace(tzinfo=UTC).replace(microsecond=0).isoformat()
        if moment.tzinfo is None
        else moment.astimezone(UTC).replace(microsecond=0).isoformat()
    )


async def _lineage_rows(task_id: int, created: datetime, started: datetime, finished: datetime) -> list[dict[str, Any]]:
    """那次同步写下的第二层记录 (片商 / 发行商字段): 带任务号的, 或老记录没有任务号时按任务的起止时间找."""
    store = lineage_runtime.get_store()
    if store is None:
        raise RevertError("第二层记录没有启用, 找不到每部片的前值, 无法撤回")
    conn = await store.connection()
    start, end = _iso(started), _iso(finished + timedelta(seconds=1))
    cursor = await conn.execute(
        "SELECT id, number, variant, field, value, before_value FROM field_values "
        "WHERE source = 'facet_names' AND field IN ('studio', 'publisher') "
        "AND ((task_id = ? AND created_at >= ?) OR (task_id IS NULL AND created_at >= ? AND created_at <= ?)) "
        "ORDER BY id",
        (task_id, _iso(created), start, end),  # 早于任务创建的同号记录是清空任务记录前的旧任务
    )
    rows = await cursor.fetchall()
    return [
        {
            "id": r[0],
            "number": r[1],
            "variant": r[2] or "",
            "field": r[3],
            "value": _loads(r[4]),
            "before": _loads(r[5]),
        }
        for r in rows
    ]


def _count_locked(outcome: FacetNamesRevertKind, item: FacetNamesRevertFilm) -> None:
    """(fork) 用户锁住而没撤回的单独计."""
    outcome.films_locked += 1
    if len(outcome.locked_items) < FACET_NAMES_SAMPLE_LIMIT:
        outcome.locked_items.append(item)


async def revert_sync(
    repo: Repository,
    task_id: int,
    *,
    dry_run: bool,
    backup: Callable[[], Awaitable[Path | bool | None]],
) -> FacetNamesRevertOutcome:
    """撤回任务 ``task_id`` 的同步; ``dry_run`` 只算不写. 做不了抛 ``RevertError``."""
    task = await repo.get_task(task_id)
    if task is None:
        raise RevertError(f"没有任务 {task_id}")
    if task.type != TaskType.FACET_NAMES_SYNC:
        raise RevertError(f"任务 {task_id} 不是「同步片商 / 厂牌名」")
    if task.payload.get("revert_task_id") is not None:
        raise RevertError(f"任务 {task_id} 本身是一次撤回, 不能再撤回")
    if task.payload.get("dry_run"):
        raise RevertError(f"任务 {task_id} 是预演, 没有改动可撤回")
    if task.status not in (TaskStatus.DONE, TaskStatus.FAILED) or task.started_at is None:
        raise RevertError(f"任务 {task_id} 还没跑完或没有开始, 不能撤回")
    finished = task.finished_at or datetime.now(UTC)
    if any(m.task_id == task_id and m.created_at >= task.created_at for m in await repo.list_reverts()):
        raise RevertError(f"任务 {task_id} 已经撤回过 (撤销过标记还在); 要重新撤回请先清掉那个标记")

    result = FacetNamesRevertOutcome(task_id=task_id)
    rows = await _lineage_rows(task_id, task.created_at, task.started_at, finished)
    grouped: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        grouped[row["field"], row["number"], row["variant"]].append(row)

    names: dict[FacetKind, set[str]] = {kind: set() for kind in NAME_KINDS}
    pending: dict[FacetKind, list[tuple[int, str, FacetNamesRevertFilm]]] = {kind: [] for kind in NAME_KINDS}
    blocked: dict[FacetKind, list[MetadataFacetChange]] = {kind: [] for kind in NAME_KINDS}
    for kind in NAME_KINDS:
        outcome: FacetNamesRevertKind = getattr(result, str(kind))
        films = {key: chain for key, chain in grouped.items() if key[0] == str(kind)}
        current = await repo.film_scalar_values(kind, {(number, variant) for _f, number, variant in films})
        locked = await repo.user_locked_films(kind, [found[0] for found in current.values()])  # (fork) A-18
        for (_field, number, variant), chain in sorted(films.items()):
            before, written = chain[0]["before"], chain[-1]["value"]
            if before is None or written is None:
                continue
            found = current.get((number, variant))
            now = found[1] if found is not None else None
            item = FacetNamesRevertFilm(number=number, current=now or "", restored_to=before, written=written)
            if found is None or now is None:
                outcome.films_changed_since += 1
                if len(outcome.changed_since_items) < FACET_NAMES_SAMPLE_LIMIT:
                    outcome.changed_since_items.append(item)
            elif now == before:
                outcome.films_already += 1
            elif now == written and found[0] in locked:
                _count_locked(outcome, item)
                if not dry_run:  # 记进「锁住未改」, 用户确认后可强改回去
                    change = MetadataFacetChange(metadata_id=found[0], before=[written], after=[before])
                    blocked[kind].append(change)
            elif now == written:
                outcome.films_restored += 1
                names[kind].update((before, written))  # 只有真改回的片涉及的牌子才记「撤销过」
                pending[kind].append((found[0], number, item))
                if len(outcome.restored_items) < FACET_NAMES_SAMPLE_LIMIT:
                    outcome.restored_items.append(item)
            else:
                outcome.films_changed_since += 1
                if len(outcome.changed_since_items) < FACET_NAMES_SAMPLE_LIMIT:
                    outcome.changed_since_items.append(item)

    # 规则: 有前后值记录就按记录恢复 (「改」只指目标变了的; 只改了依据的没有记录). 没有记录的旧任务 (旧版本跑的, 如 9896) 只改回名字:
    # 不删也不改规则 (之后的同步可能已经改过), 结果里写明「规则没有恢复」.
    changes = {kind: await repo.list_rule_changes(kind, task_id) for kind in NAME_KINDS}
    film_rules: dict[FacetKind, tuple[int, int, int]] = {}
    for kind in NAME_KINDS:
        outcome = getattr(result, str(kind))
        outcome.rules_recorded = any(c.change == "run" for c in changes[kind])
        film_rules[kind] = await repo.revert_film_rules(kind, task_id, apply=False)
        if not outcome.rules_recorded:
            continue
        real = [c for c in changes[kind] if c.change != "run"]
        for change in real:
            if change.change != "added":  # 只新增了规则、库里没有片受影响的牌子不标
                names[kind].update(n for n in (change.source_name, change.before_target, change.after_target) if n)
        if real:
            deleted, restored, recreated, untouched = await repo.revert_rules(kind, real, apply=False)
            outcome.rules_deleted, outcome.rules_restored = deleted, restored
            outcome.rules_recreated, outcome.rules_untouched = recreated, untouched
        outcome.film_rules_removed, outcome.film_rules_restored, outcome.film_rules_recovered = film_rules[kind]

    anything = any(
        pending[kind]
        or getattr(result, str(kind)).rules_deleted
        or getattr(result, str(kind)).rules_restored
        or getattr(result, str(kind)).rules_recreated
        or any(film_rules[kind])
        for kind in NAME_KINDS
    )
    result.notes = [
        "撤回后之后的同步会跳过涉及的牌子 (结果里列为 reverted_skip): 不动规则、也不改名. 只标真有改名、合并、改片或规则目标变了的牌子. 清掉「撤销过」标记才会重新按规则处理 (DELETE /facets/names-reverts/{id}).",
        "撤回本身不改设置; 被并掉的实体按需重建 (实体上的收藏等标记以合并时的结果为准, 不会拆回去).",
    ]
    if not all(getattr(result, str(k)).rules_recorded for k in NAME_KINDS):
        result.notes.append(
            "规则没有恢复: 这次同步没有留下规则的前后值记录 (旧版本跑的), 只把片的名字改回, 不删也不改规则 (之后的同步可能已经改过它们); 撤销过标记照打. 规则还在: 这些片重刮时会被规则再套回同步后的名字 (清掉标记之前同步又不会处理这些牌子), 要彻底回退请改用规则管理删掉对应的自动规则."
        )
    # 之后的同步真改过库才算: 写规则时记过「run」记号 (同步崩溃、备份失败、拒绝执行的没有记号, 它们什么都没改).
    later: list[int] = []
    for t in await repo.list_tasks(task_types=[TaskType.FACET_NAMES_SYNC], limit=200):
        if (
            t.id is None
            or t.id <= task_id
            or t.status not in (TaskStatus.DONE, TaskStatus.FAILED)  # 失败的同步 (如有改名被拒绝) 多半也改过库
            or t.payload.get("dry_run")
            or t.payload.get("revert_task_id") is not None
        ):
            continue
        for kind in NAME_KINDS:
            if any(c.change == "run" for c in await repo.list_rule_changes(kind, t.id)):
                later.append(t.id)
                break
    if later:
        result.notes.append(
            f"之后还有真跑过的同步任务 {', '.join(map(str, later[:5]))}: 撤回较早的任务只改回它改过而之后没再变的片与规则; 建议从最新的往回撤."
        )

    async def note_blocked() -> None:  # (fork) A-18
        for kind in NAME_KINDS:
            if blocked[kind]:
                await repo.note_locked_skips(kind, blocked[kind], source=REVERT_ORIGIN)

    if dry_run or not anything:
        await note_blocked()  # 预演时为空; 没有别的可改时这就是全部写入
        for kind in NAME_KINDS:
            getattr(result, str(kind)).marked_names = len({match_key(n) for n in names[kind]}) if anything else 0
        return result

    # 真跑: 先备份 (失败什么都不改), 再改回片、恢复规则、写标记.
    if await backup() is False:
        raise RevertError("数据库备份失败, 什么都没有改")
    await note_blocked()
    for kind in NAME_KINDS:
        outcome = getattr(result, str(kind))
        restored_from: set[str] = set()
        for metadata_id, number, item in pending[kind]:
            async with lineage_write(
                REVERT_ORIGIN, decided_by="system", note=f"撤回任务 {task_id}: {enum_text(kind)} → {item.restored_to}"
            ):
                changed = await repo.set_film_scalar_name(kind, metadata_id, item.written, item.restored_to)
            if not changed:
                outcome.films_restored -= 1
                if metadata_id in await repo.user_locked_films(kind, [metadata_id]):  # (fork) 备份期间被用户锁住
                    _count_locked(outcome, item)
                    change = MetadataFacetChange(
                        metadata_id=metadata_id, before=[item.written], after=[item.restored_to]
                    )
                    await repo.note_locked_skips(kind, [change], source=REVERT_ORIGIN)
                else:  # 备份期间被别处改了: 不覆盖
                    outcome.films_changed_since += 1
                continue
            restored_from.add(item.written)
            logger.info(
                "facet names revert: film restored",
                kind=str(kind),
                number=number,
                old=item.written,
                new=item.restored_to,
            )
        real = [c for c in changes[kind] if c.change != "run"] if outcome.rules_recorded else []
        if real:
            deleted, restored, recreated, untouched = await repo.revert_rules(kind, real, apply=True)
            outcome.rules_deleted, outcome.rules_restored = deleted, restored
            outcome.rules_recreated, outcome.rules_untouched = recreated, untouched
        (
            outcome.film_rules_removed,
            outcome.film_rules_restored,
            outcome.film_rules_recovered,
        ) = await repo.revert_film_rules(kind, task_id, apply=True)
        if restored_from:  # 规则先恢复: 还是规则目标的显示名实体 (别的牌子在用的) 孤儿判定会留着
            outcome.entities_removed = await repo.delete_unused_scalar_entities(kind, restored_from)
        if names[kind]:
            marker = await repo.add_revert(kind, task_id, names[kind])
            result.revert_ids.append(marker.id or 0)
            outcome.marked_names = len(marker.name_keys)
    return result
