from collections.abc import Sequence

from ...db.models import CostarRecord
from ...lineage import cast_changes as cc
from ...lineage.store import LineageStore
from ...utils.name_key import match_key
from ..models.costars import CostarItem
from ..models.lineage import CastChangeItem
from .cast_changes import cast_change_items


def costar_item(
    row: CostarRecord,
    *,
    number: str | None = None,
    title: str | None = None,
    changes: Sequence[CastChangeItem] = (),
) -> CostarItem:
    """``changes`` 是这部片的演员表改动记录 (按发生时间升序); 只挑这个人的."""
    assert row.id is not None
    mine = _person_changes(row, changes)
    evidence = _evidence(mine)
    return CostarItem.model_validate(
        {
            "id": row.id,
            "metadata_id": row.metadata_id,
            "number": number,
            "title": title,
            "name": row.name,
            "status": row.status.value,
            "reason": row.reason,
            "sources": list(row.sources),
            "groups": list(row.groups),
            "written": dict(row.written),
            "basis": row.basis or _summary(mine),
            "updated_at": row.updated_at,
            "evidence": evidence,
            "history": [c for c in mine if c.track is cc.Track.COSTAR],
        }
    )


async def lineage_changes(store: LineageStore | None, metadata_ids: Sequence[int]) -> dict[int, list[CastChangeItem]]:
    """这些片的演员表改动记录; 第二层不可用时为空."""
    if store is None:
        return {}
    conn = await store.connection()
    out: dict[int, list[CastChangeItem]] = {}
    for metadata_id in dict.fromkeys(metadata_ids):
        out[metadata_id] = await cast_change_items(conn, await cc.list_for_movie(conn, metadata_id))
    return out


def _person_changes(row: CostarRecord, changes: Sequence[CastChangeItem]) -> list[CastChangeItem]:
    keys = {match_key(name) for name in (row.name, *row.written.values())} - {""}

    def same(item: CastChangeItem) -> bool:
        names = (item.person, item.person_before, *(listing.written for listing in item.listings))
        return any(name and match_key(name) in keys for name in names)

    return [item for item in changes if same(item)]


def _current(changes: Sequence[CastChangeItem], track: cc.Track) -> CastChangeItem | None:
    return next((c for c in reversed(changes) if c.current and c.track is track), None)


def _evidence(changes: Sequence[CastChangeItem]) -> CastChangeItem | None:
    """共演轨道的当前行优先; 它没有任何来源 / 资料页 / 反证而名单轨道的当前行有时用后者."""
    costar, cast = _current(changes, cc.Track.COSTAR), _current(changes, cc.Track.CAST)
    for item in (costar, cast):
        if item is not None and (item.listings or item.pages or item.counter):
            return item
    return costar or cast


def _summary(changes: Sequence[CastChangeItem]) -> str | None:
    """库里 ``basis`` 为空时的摘要: 共演记录带的依据文字 → 名单当前行的原因 → 共演当前行的原因."""
    costar, cast = _current(changes, cc.Track.COSTAR), _current(changes, cc.Track.CAST)
    if costar is not None and costar.costar is not None and costar.costar.basis:
        return costar.costar.basis
    for item in (cast, costar):
        if item is not None and item.reason_text:
            return item.reason_text
    return None
