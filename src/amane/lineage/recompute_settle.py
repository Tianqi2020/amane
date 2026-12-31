"""(fork) 离线采用写库后, 把这部片的重算结果记成现在的实情 (否则「有差异」一直挂在待处理里)."""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from ..aggregate.identity import NO_POSITIVE_DIMENSION, is_legacy_mark, is_nfo_tainted_mark
from ..aggregate.stale import IDENTITY_MARK, STALE_MARK
from ..utils.name_key import match_key
from . import append_only as ao
from .recompute import NOT_COMPARED_FIELDS, RESULTS, save_results, stored_values, unpack_detail

if TYPE_CHECKING:
    from ..db.models import Metadata
    from .store import LineageStore

_ROW_META = frozenset({"id", *ao.COMMON_COLUMNS})
_REDO_NOTE = "等重做图片"
_CHECKABLE_REASONS = (  # ``unresolved_reasons`` 核对得了的明细键
    "source_changes",
    "legacy_reviews",
    "edition_reviews",
    "stale_costars",
    "stale_hashes",
    "costar_changes",
    "unmask_missing",
    "identity_marks",
    "identity_marks_cleared",
    "identity_marks_unheld",
    "voided_witness_marks",
)


def _plain(value: Any) -> Any:
    value = json.loads(json.dumps(value, ensure_ascii=False, default=str))
    return None if value in ("", [], {}) else value


def unadopted_fields(changed: list[str], detail: Mapping[str, Any], current: Mapping[str, Any]) -> list[str]:
    """采用之后仍原样没动、而候选确实多出东西的字段. 值变了 (哪怕与候选写法不同: 现行流程重新生成的) 或候选只少不多的不算."""
    left: list[str] = []
    for name in changed:
        diff = detail.get(name)
        if not isinstance(diff, Mapping):
            continue
        before, wanted, now = _plain(diff.get("stored")), _plain(diff.get("candidate")), _plain(current.get(name))
        if now == wanted or now != before:
            continue
        if isinstance(before, dict) and isinstance(wanted or {}, dict) and (wanted or {}).items() <= before.items():
            continue  # 候选只是少了几项: 保留原值就是结论
        left.append(name)
    return left


def waiting_images(changed: list[str], detail: Mapping[str, Any], metadata: Metadata) -> list[str]:
    """图片字段里被点名的那个地址还在库里的 (采用不动图片, 另排的「只重做图片」还没换掉它). 图片地址不在 ``stored_values`` 里, 单独取."""
    left: list[str] = []
    for name in changed:
        diff = detail.get(name)
        if name not in NOT_COMPARED_FIELDS or not isinstance(diff, Mapping) or not (url := diff.get("stored")):
            continue
        urls = getattr(metadata, name) or []
        if isinstance(urls, Mapping):  # 剧照按站分组
            urls = [item for group in urls.values() for item in group]
        if url in urls:
            left.append(name)
    return left


def _recorded(span: Sequence[Any], records: Sequence[Mapping[str, Any]]) -> bool:
    """``[起点, 打码写法, 状态]`` 已记在库里. 旧结果行只有前两项."""
    keys = ("start", "masked", "status")[: len(span)]
    return any([item.get(key) for key in keys] == list(span) for item in records)


def unresolved_reasons(
    detail: Mapping[str, Any],
    metadata: Metadata,
    *,
    legacy_reviews: Collection[str] = (),
    missing_edition_reviews: Collection[str] = (),
    stale_costars: Collection[str] = (),
    stale_hashes: Collection[str] | None = (),
    unmask_records: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    pending_costars: Collection[str] = (),
) -> list[str]:
    """字段值之外让这部片算「有差异」的原因里, 采用后仍然成立的. 其余参数是库里现在的实情 (``stale_hashes`` 为 ``None``: 来源库读不到, 没法核对)."""
    left: list[str] = []
    sources = metadata.field_sources or {}
    if kept := sorted(
        name
        for name, change in (detail.get("source_changes") or {}).items()
        if change.get("stored") is not None and sources.get(name) == change["stored"]
    ):
        left.append(f"来源仍记着原来的站: {'、'.join(kept)}")
    if rows := sorted(set(detail.get("legacy_reviews") or ()) & set(legacy_reviews)):
        left.append(f"旧 NFO 判定行还在: {'、'.join(rows)}")
    if rows := sorted(set(detail.get("edition_reviews") or ()) & set(missing_edition_reviews)):  # (fork)
        left.append(f"版次待审行仍没建: {'、'.join(rows)}")
    if names := sorted(set(detail.get("stale_costars") or ()) & set(stale_costars)):
        left.append(f"共演待审里括号残段还在: {'、'.join(names)}")
    current = {(match_key(name), reason) for name, _, reason in (item.rpartition("|") for item in pending_costars)}
    if (
        undone := [  # (fork)
            item
            for item in detail.get("costar_changes") or ()
            if (item[0] == "+") != ((match_key((parts := item[1:].rpartition("|"))[0]), parts[2]) in current)
        ]
    ):
        left.append(f"共演待审仍没更新: {'、'.join(undone)}")
    if hashes := detail.get("stale_hashes"):
        if stale_hashes is None:
            left.append("来源库读不到, 快照哈希没法核对")
        elif set(hashes) & set(stale_hashes):
            left.append("快照哈希仍没改记")
    recorded = unmask_records or {}
    if fields := sorted(
        name
        for name, spans in (detail.get("unmask_missing") or {}).items()
        if any(not _recorded(span, recorded.get(name, ())) for span in spans)
    ):
        left.append(f"打码处仍没有还原记录: {'、'.join(fields)}")
    raw = metadata.raw or {}
    voided = set(detail.get("voided_witness_marks") or ())
    cleared = set(detail.get("identity_marks_cleared") or ())  # (fork)
    unheld = set(detail.get("identity_marks_unheld") or ())  # (fork)
    marks: list[str] = []
    for key in sorted(voided | set(detail.get("identity_marks") or ())):
        snap = raw.get(key)
        if not isinstance(snap, Mapping):
            continue
        mark = snap.get(IDENTITY_MARK)
        if key in unheld:  # (fork) 要做的是离开「没有正面一致」的 held, 变成什么都行
            if isinstance(mark, Mapping) and mark.get("state") == "held" and mark.get("basis") == NO_POSITIVE_DIMENSION:
                marks.append(key)
            continue
        if key in cleared:  # (fork) 要做的是去掉旧标记
            if is_legacy_mark(mark):
                marks.append(key)
            continue
        if (
            (isinstance(mark, Mapping) and mark.get("state") in ("excluded", "held") and is_nfo_tainted_mark(mark))
            or (
                mark is None and key not in voided and STALE_MARK in snap  # 该打的排除标记没写进库
            )
            or (key not in voided and is_legacy_mark(mark))
        ):  # 重判后换成新标记的没写进去, 旧标记还在
            marks.append(key)
    if marks:
        left.append(f"快照身份标记仍没改: {'、'.join(marks)}")
    return left


async def settle_adopted(
    store: LineageStore,
    metadata: Metadata,
    *,
    legacy_reviews: Collection[str] = (),
    missing_edition_reviews: Collection[str] = (),
    stale_costars: Collection[str] = (),
    stale_hashes: Collection[str] | None = (),
    unmask_records: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    pending_costars: Collection[str] = (),
    images_redone: bool = False,
    images_queued: Collection[str] | None = None,
) -> None:
    """``images_redone``: 调用方是做成了的「只重做图片」: 只结清采用时记着在等它的行, 图片字段不再算没做完.

    ``images_queued``: 这次采用排了「只重做图片」的字段 (``image_drift`` 判出的). 不在其中的图片字段是比过、决定保留现图的
    (重做过一次之后 ``image_materializations`` 记着同样的输入与结果), 不再记「等重做图片」. ``None`` 是这次没核对图片."""
    conn = await store.connection()
    rows = await ao.current_rows(conn, RESULTS, {"metadata_id": metadata.id, "status": "differs"})
    if not rows:
        return
    row = dict(rows[0])
    if images_redone and _REDO_NOTE not in (row.get("note") or ""):
        return  # 没采用过的行: 重做图片 (缺图补做等) 不替它下结论
    changed = json.loads(row.get("changed_fields") or "[]")
    detail = unpack_detail(row.get("detail"))
    if not changed and not any(detail.get(key) for key in _CHECKABLE_REASONS):
        return  # 旧版写的行: 明细里没记原因, 核对不了, 不改成「相同」
    fields = detail.get("fields", {})
    images = [] if images_redone else waiting_images(changed, fields, metadata)
    if images_queued is not None:
        images = [name for name in images if name in images_queued]
    left = unadopted_fields([n for n in changed if n not in NOT_COMPARED_FIELDS], fields, stored_values(metadata))
    reasons = unresolved_reasons(
        detail,
        metadata,
        legacy_reviews=legacy_reviews,
        missing_edition_reviews=missing_edition_reviews,
        stale_costars=stale_costars,
        stale_hashes=stale_hashes,
        unmask_records=unmask_records,
        pending_costars=pending_costars,
    )
    if left:
        reasons.insert(0, f"仍是原值: {'、'.join(left)}")
    if images:
        reasons.append(f"{_REDO_NOTE}: {'、'.join(images)}")
    new = {k: v for k, v in row.items() if k not in _ROW_META}
    note = f"采用后{'; '.join(reasons)}" if reasons else "已采用 (或保留原值: 候选没有多出内容)"
    # 没处理掉的照旧「有差异」; 处理完但还有要模型才能比的字段, 记「要模型」
    waiting = json.loads(row.get("needs_model") or "[]")
    new["status"] = "differs" if reasons else "needs_model" if waiting else "same"
    new["changed_fields"] = json.dumps([*left, *images])
    await save_results(store, [new], note=note)
