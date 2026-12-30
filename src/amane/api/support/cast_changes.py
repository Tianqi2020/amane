"""(fork) 演员表改动依据记录 (``lineage.cast_changes``) 的接口转换: 行 → ``CastChangeItem``, 带影片标题与线程审核结论. 只读."""

from collections.abc import Sequence
from dataclasses import asdict
from typing import Any

import aiosqlite

from ...lineage import cast_changes as cc
from ..models.lineage import (
    CastChangeItem,
    CastCostarTransitionItem,
    CastCoverageGapItem,
    CastPageListingItem,
    CastSiteListingItem,
    CastTriggerItem,
    ChangeReviewItem,
)


def cast_change_item(
    row: cc.CastChangeRow, *, title: str | None = None, reviews: Sequence[dict[str, Any]] = ()
) -> CastChangeItem:
    change = row.change
    return CastChangeItem(
        id=row.id,
        occurred_at=change.occurred_at or row.created_at,
        occurred_after=change.occurred_after,
        created_at=row.created_at,
        current=row.current,
        metadata_id=change.metadata_id,
        number=change.number,
        variant=change.variant,
        title=title,
        judgment_id=change.judgment_id,
        task_id=change.task_id,
        person=change.person,
        person_key=change.person_key,
        actor_id=change.actor_id,
        person_before=change.person_before,
        actor_id_before=change.actor_id_before,
        change=change.change,
        track=change.track,
        before_list=list(change.before_list),
        after_list=list(change.after_list),
        reason=change.reason,
        reason_text=change.reason_text,
        signal=change.signal,
        listings=[CastSiteListingItem.model_validate(asdict(item)) for item in change.listings],
        pages=[CastPageListingItem.model_validate(asdict(item)) for item in change.pages],
        counter=[CastCoverageGapItem.model_validate(asdict(item)) for item in change.counter],
        costar=CastCostarTransitionItem.model_validate(asdict(change.costar)) if change.costar is not None else None,
        triggered_by=_trigger_item(change.triggered_by),
        certainty=change.certainty,
        evidence_from=list(change.evidence_from),
        searched=list(change.searched),
        source=change.source,
        decided_by=change.decided_by,
        note=change.note,
        reviews=[ChangeReviewItem.model_validate(r) for r in reviews],
    )


def _trigger_item(trigger: cc.CastTrigger | None) -> CastTriggerItem | None:
    if trigger is None:
        return None
    return CastTriggerItem(
        kind=trigger.kind,
        task_id=trigger.task_id,
        root_task_id=trigger.root_task_id,
        task_type=trigger.task_type,
        run_id=trigger.run_id,
        rule_change_ids=list(trigger.rule_change_ids),
        operator=trigger.operator,
        approval=trigger.approval,
        refs=dict(trigger.refs),
    )


async def cast_change_items(
    conn: aiosqlite.Connection, rows: Sequence[cc.CastChangeRow], *, titles: dict[int, str | None] | None = None
) -> list[CastChangeItem]:
    """一批行转成接口项; 审核结论按 (规则编号, 番号, 版本) 查一次."""
    cache: dict[tuple[tuple[str, ...], str, str], list[dict[str, Any]]] = {}
    items: list[CastChangeItem] = []
    for row in rows:
        change = row.change
        rule_ids = change.triggered_by.rule_change_ids if change.triggered_by else ()
        key = (tuple(rule_ids), change.number, change.variant)
        if key not in cache:
            cache[key] = await cc.reviews_for(conn, rule_ids, number=change.number, variant=change.variant)
        title = titles.get(change.metadata_id) if titles and change.metadata_id is not None else None
        items.append(cast_change_item(row, title=title, reviews=cache[key]))
    return items
