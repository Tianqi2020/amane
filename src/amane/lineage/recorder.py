"""刮削落库后写第二层: 一次判定 + 逐站结论 + 每个库值的来源 (逐项).

输入是落库之后的 ``Metadata`` (库里最终的值, 含锁定与保留的旧值)、聚合结果与它用到的快照; 输出由 ``LineageStore.record_judgment`` 一次事务写入.
来源按下面的顺序认定, 每个值只记一个 ``origin``:

- ``manual``: 字段在 ``field_sources`` 里标为手改 / 或被用户锁定且值与任何站都对不上;
- ``legacy_nfo``: 取自旧 NFO;
- ``site``: 取自某站 (``source_key`` 是站点键, ``payload_sha256`` 是那份快照的哈希); 列表字段逐项在**未被排除 / 存疑 / 定不下**的站里找出含这一项的站,
  找不到就退回字段的来源站并标 ``processed`` (图片已物化成本地地址、标签规范化、翻译等);
- ``kept``: 库里原值被保留 (本次没有站可取值);
- ``unsourced``: 找不到任何来源 (自检会列出).
"""

from __future__ import annotations

import hashlib
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from json import loads
from typing import TYPE_CHECKING, Any

import structlog

from amane.aggregate.special_edition import FILE_MEASURED_SOURCE
from amane.aggregate.stale import IDENTITY_MARK, is_stale
from amane.build_info import code_version

from ..db import raw_archive
from ..enums import MetadataField
from ..utils.text import decode_entities, normalize_long_text, strip_promo_boilerplate
from . import fields as lineage_fields
from .cast_changes import CastMember
from .first_layer import FirstLayer, snapshot_stills
from .product import product_key_of_snapshot
from .rows import expand, value_row
from .store import TRANSLATIONS, VALUES, VERDICTS, LineageStore, dumps, payload_sha256, value_hash
from .translation_link import carried_by, successor_row

if TYPE_CHECKING:
    from .cast_changes import CastWrite

logger = structlog.get_logger()

MANUAL = "manual"
NFO = "local_nfo"
#: 这些状态的站不能给库值供值 (快照留着当证据): 自检据此查「排除的站的东西进了库值」.
#: 存疑 (``disputed``) 不算禁用: 存疑站照常供值, 只记录并给一键换源 (用户定的口径); 追溯里「存疑」是单独的条件.
BARRED_STATES = frozenset({"excluded", "held"})
_DEMOTED_FALLBACK_FIELDS = frozenset({"poster_urls", "thumb_urls", "trailer_urls"})
"""降级站在这些商品字段上只在别的站都没值时才轮到, 记 ``demoted_fallback``."""


CIRCUIT_BASIS = "circuit_open"
"""逐站结论 ``skipped`` 的依据: 站点登录失效熔断期间没发请求."""
ACCESS_SKIP_BASES = lineage_fields.ACCESS_SKIP_BASES


_SKIPPABLE_STATES = frozenset({"accepted", "stale"})
"""被熔断跳过时可以记成 ``skipped`` 的原状态; excluded / held / disputed / demoted / released 是身份结论, 不让 ``skipped`` 盖掉, 保留原结论."""


def _basis(basis: Any, skip: str | None, state: str) -> Any:
    """没发请求的标注: 记成 ``skipped`` 的站 basis 就是跳过原因 (``circuit_open`` / ``account_suspended`` / ``budget_exhausted`` /
    ``on_demand_not_triggered``); 保留原结论的站在原 basis 后面追加 ``|原因``."""
    if skip is None:
        return basis
    if state in _SKIPPABLE_STATES:
        return skip
    return f"{basis}|{skip}" if basis else skip


def site_state(snapshot: Any) -> str:
    """快照在身份核对里的状态: accepted / excluded / held / disputed / demoted / released / stale."""
    if not isinstance(snapshot, Mapping):
        return "missing"
    if is_stale(snapshot):
        return "stale"
    mark = snapshot.get(IDENTITY_MARK)
    if isinstance(mark, Mapping) and mark.get("state"):
        return str(mark["state"])
    return "accepted"


def _snapshot_items(field: str, snap: Mapping[str, Any]) -> list[Any]:
    value = snap.get(field)
    if value is None:
        return []
    if field == "actors":
        return [a.get("name") if isinstance(a, Mapping) else a for a in value]
    if field == "extrafanart_urls":
        return [u for urls in (value or {}).values() for u in urls] if isinstance(value, Mapping) else list(value)
    if field in ("scores", "external_ids", "source_urls"):
        return [value] if value else []
    if isinstance(value, list):
        return list(value)
    return [value]


def _origin_of(field: str, source: str | None, locked: bool) -> str:
    if source == MANUAL or (locked and not source):
        return "manual"
    if source == NFO:
        return "legacy_nfo"
    if source == FILE_MEASURED_SOURCE:
        return "file"
    if source:
        return "site"
    return "unsourced"


KEPT_LINEAGE_FIELDS: Mapping[str, tuple[str, ...]] = {
    "extrafanart": ("extrafanart_urls",),
    "score": ("scores", "rating"),
    "release": ("release", "release_physical", "release_digital"),
}
"""``MetadataField`` 的名字与第二层字段名不同的对应 (其余同名): 发售日带着两个分日期, 评分带着综合评分."""


_REWRITTEN_FIELDS = frozenset({"tags", "actors", "directors"})
"""(fork) 写库时逐项改写过的列表字段: 标签翻译 / 收敛, 人名按演员库改成现名."""


def _rewritten_from_source(
    name: str, source: str | None, usable: Collection[str], snapshots: Mapping[str, Any]
) -> bool:
    """(fork) 改写过的项在字段来源的快照里按原样找不到是常态: 来源站没被排除且给过这个字段时记在它名下, 不因为某个被排除站恰好写着
    改写后的字样 (中文标签、旧艺名改成的现名) 就记成取自那个站."""
    if name not in _REWRITTEN_FIELDS or not source:
        return False
    return any(key in usable and _snapshot_items(name, snapshots[key]) for key in source.split(","))


def lineage_names(keep_fields: Collection[str], keep_links: bool = False) -> set[str]:
    """按部分重刮里保持现值的字段 -> 第二层字段名; ``keep_links`` 再带上外部 ID 与来源网址."""
    names = {name for field in keep_fields for name in KEPT_LINEAGE_FIELDS.get(str(field), (str(field),))}
    if keep_links:
        names |= {"external_ids", "source_urls"}
    return names


SOURCES_WITHOUT_SNAPSHOT = frozenset({"duga", "dmm_probed"})
"""(fork) 不是刮削站、没有快照的来源标签: DUGA 大封面 (``media/duga_cover.py``)、按图床规则探测来的封面 (``media/dmm_dvd_cover.py``).
逐项记了它们就照记, 不按值在快照里找."""


POSTER_FROM_STILLS = "from_extrafanart"
"""步骤: 海报借的是这个站的剧照 (封面不规范时拿剧照首张当海报, ``media/pipeline.py``)."""


def still_holders(snapshots: Mapping[str, Any], urls: Collection[Any]) -> list[str]:
    """哪些站的快照剧照里有这张图 (``urls``: 库值与它的原始网址); 过期与缺失的快照不算."""
    return [
        key
        for key, snap in snapshots.items()
        if site_state(snap) not in ("stale", "missing") and any(url in snapshot_stills(snap) for url in urls if url)
    ]


@dataclass(frozen=True, slots=True)
class _ValueContext:
    """(fork) ``build_values`` 一部片里各值共用的输入."""

    snapshots: Mapping[str, Any]
    states: Mapping[str, str]
    usable: Sequence[str]
    """能给值供值的快照键 (去掉排除 / 定不下 / 过期 / 缺失)."""
    live: Sequence[str]
    """没过期、没缺失的快照键 (含排除 / 定不下)."""
    item_sources: Mapping[str, Mapping[str, str]]
    item_origins: Mapping[str, str]
    first_layer: FirstLayer


@dataclass(slots=True)
class _Attribution:
    """(fork) 一个值认到的来源."""

    source: str | None
    snap_key: str | None = None
    """按组记的字段 (``r18dev:jp``) 的快照键: 来源列保持站名, 哈希取这个组自己的快照."""
    steps: list[str] = dataclass_field(default_factory=list)
    supporters: list[str] = dataclass_field(default_factory=list)


def _inherited_row(
    name: str, row: Mapping[str, Any] | None, first_layer: FirstLayer
) -> tuple[Mapping[str, Any] | None, str | None]:
    """(要沿用的旧行, 旧行记的原始网址); 当时没认出来源、现在可能认得出的旧行不沿用."""
    if row is None or row.get("origin") != "unsourced":
        return row, None
    if name == "poster_urls":
        return None, row.get("resource_url")  # 当时没认出来源: 重新认一次
    return (None, None) if first_layer.link_holder(row) is not None else (row, None)


def _carried_row(
    name: str,
    index: int,
    group: str | None,
    item: Any,
    kept_row: Mapping[str, Any],
    *,
    task_id: int | None,
    locked: int,
) -> dict[str, Any]:
    """沿用上一条判定的来源信息 (锁定状态按当前的算, 不照抄旧行)."""
    kept = (
        "origin",
        "source_key",
        "payload_sha256",
        "derived_from",
        "steps",
        "resource_url",
        "raw_value_hash",
    )
    return value_row(
        name,
        index,
        group,
        item,
        task_id=task_id,
        locked=locked,
        **{key: kept_row.get(key) for key in kept if kept_row.get(key) is not None},
    )


def _attribute(
    ctx: _ValueContext,
    name: str,
    group: str | None,
    item: Any,
    source: str | None,
    origin: str,
    known_url: str | None,
) -> _Attribution:
    """按字段种类认出这个值出自哪个站."""
    states = ctx.states
    if name in ("scores", "external_ids", "source_urls", "extrafanart_urls") and group:
        row_source = group.split(":", 1)[0] if group in ctx.snapshots else (group if group in states else source)
        picked = _Attribution(row_source, snap_key=group if group in ctx.snapshots else None)
        if group in states and states[group] in BARRED_STATES:
            picked.steps.append(f"barred:{states[group]}")
        return picked
    if name in lineage_fields.LIST_FIELDS and origin in ("site", "unsourced"):
        return _attribute_list_item(ctx, name, item, source, origin, known_url)
    picked = _Attribution(source)
    if name in ("release_physical", "release_digital") and origin == "unsourced":
        # 这两个日期没有自己的 ``field_sources``: 引擎逐项记的来源优先, 否则按值在快照里找 (先没被禁用的站, 再被禁用的站).
        declared = ctx.item_sources.get(name, {}).get(item) if isinstance(item, str) else None
        holders = [k for k in ctx.live if ctx.snapshots[k].get(name) == item]
        good = [k for k in holders if k in ctx.usable]
        holder = declared or (good[0] if good else (holders[0] if holders else None))
        picked.source = holder
        if holder is not None and holder in states and states[holder] in BARRED_STATES:
            picked.steps.append(f"barred:{states[holder]}")
    elif (
        origin == "site" and name in lineage_fields.SCALAR_FIELDS and source is not None and source in ctx.snapshots
    ) and ctx.snapshots[source].get(name) != item:
        picked.steps.append("processed")
    return picked


def _attribute_list_item(
    ctx: _ValueContext,
    name: str,
    item: Any,
    source: str | None,
    origin: str,
    known_url: str | None,
) -> _Attribution:
    """列表字段的一项: 引擎逐项记的来源优先, 否则在快照里按值找."""
    states, snapshots, usable = ctx.states, ctx.snapshots, ctx.usable
    picked = _Attribution(source)
    declared = ctx.item_sources.get(name, {}).get(item) if isinstance(item, str) else None
    if declared in SOURCES_WITHOUT_SNAPSHOT:  # (fork)
        picked.source = declared
        return picked
    if declared is not None and declared in states:
        picked.source = declared
        if states[declared] in BARRED_STATES:
            picked.steps.append(f"barred:{states[declared]}")
        elif states[declared] == "demoted" and name in _DEMOTED_FALLBACK_FIELDS:
            # 演员等作品字段照取值顺序取, 降级站排在前面也不算兜底; 只有商品字段才是最后的兜底.
            picked.steps.append("demoted_fallback")  # 降级站 (另一个商品) 只作最后的兜底来源
        return picked
    supporters = [k for k in usable if item in _snapshot_items(name, snapshots[k])]
    if source != NFO and source not in supporters:
        # 字段取自网上的站而这一项在它的快照里按原样找不到 (演员名按演员库改成了展示名等): 旧 NFO 恰好写着同样的值
        # 也不记成出自旧 NFO (它不是依据), 记在字段的来源站名下并标 processed.
        supporters = [k for k in supporters if k != NFO]
    picked.supporters = supporters
    leaked = [k for k in ctx.live if k not in usable and item in _snapshot_items(name, snapshots[k])]
    original_url = (ctx.item_origins.get(item) or known_url) if isinstance(item, str) else None
    stills = still_holders(snapshots, (item, original_url)) if name == "poster_urls" and not supporters else []
    if stills:
        preferred = [k for k in stills if k in usable] or stills
        picked.source = source if source in preferred else preferred[0]
        picked.steps.append(
            f"barred:{states[picked.source]}" if states[picked.source] in BARRED_STATES else POSTER_FROM_STILLS
        )
    elif supporters:
        picked.source = supporters[0] if source not in supporters else source
    elif leaked and not _rewritten_from_source(name, source, usable, snapshots):
        picked.source = leaked[0]
        picked.steps.append(f"barred:{states[leaked[0]]}")
    elif origin == "site":
        picked.steps.append("processed")
    return picked


def build_values(
    meta: Any,
    field_sources: Mapping[str, str],
    snapshots: Mapping[str, Any],
    *,
    task_id: int | None,
    item_sources: Mapping[str, Mapping[str, str]] | None = None,
    item_origins: Mapping[str, str] | None = None,
    field_notes: Mapping[str, Sequence[str]] | None = None,
    inherit: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    translated: Mapping[tuple[str, str], str] | None = None,
    first_layer: FirstLayer | None = None,
    cast_supporters: Mapping[str, Sequence[str]] | None = None,
    cast_before: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """库里当前每个值的来源行 (列表字段逐项一行).

    列表字段的来源以引擎取值时逐项记下的 ``item_sources`` (字段 -> {项: 来源站键}) 为准; 没有逐项记录的项 (标签翻译后、手改、库里保留的旧值)
    才退回在快照里按值找支持它的站: 先找没被禁用的站, 找不到再找被禁用的站 (值万一进了库, 记到那个站名下, 追溯查得出来).
    ``item_origins`` 是物化后的本地地址 -> 原始网址, 记原网址.

    ``translated`` ((字段, 值) -> ``translated:<模型>:<提示词前 12 位>``): 值正是这次某条译文的输出时, 步骤里的 ``processed`` 换成它.

    ``inherit`` (字段 -> 上一条判定里该字段的取值行) 给按部分重刮用: 范围外的字段这次没动, 值没变的行沿用上一条判定记的来源、
    快照哈希、步骤与原始网址 (``resource_url``), 不按这次聚合的结果重新认定.

    (fork, Q336) ``cast_supporters`` (演员写法 -> 列了她的来源键): 新写的演员行 ``derived_from`` 写全部支持站 (``value_hash`` 不变);
    ``cast_before``: 改前名单, 与现在不同时记在演员行第一行的 ``before_value`` (同 ``flush_scope``)."""
    first_layer = first_layer or FirstLayer()
    inherit = inherit or {}
    locked = set(meta.locked_fields or [])
    states = {key: site_state(snap) for key, snap in snapshots.items()}
    ctx = _ValueContext(
        snapshots=snapshots,
        states=states,
        usable=[key for key, st in states.items() if st not in BARRED_STATES and st not in ("stale", "missing")],
        live=[key for key, st in states.items() if st not in ("stale", "missing")],
        item_sources=item_sources or {},
        item_origins=item_origins or {},
        first_layer=first_layer,
    )
    rows: list[dict[str, Any]] = []
    for name in sorted(lineage_fields.RECORDED):
        value = getattr(meta, name, None)
        items = expand(name, value)
        if not items:
            continue
        source = field_sources.get(name)
        origin = _origin_of(name, source, name in locked)
        inherited = {(r.get("item_index"), r.get("item_group"), r.get("value_hash")): r for r in inherit.get(name, ())}
        is_locked = 1 if name in locked else 0
        for index, group, item in items:
            kept_row, known_url = _inherited_row(
                name, inherited.get((index, group, value_hash(item))) if name in inherit else None, first_layer
            )
            if kept_row is not None:
                rows.append(_carried_row(name, index, group, item, kept_row, task_id=task_id, locked=is_locked))
                continue
            picked = _attribute(ctx, name, group, item, source, origin, known_url)
            steps = [*(field_notes or {}).get(name, ()), *picked.steps]
            row_source, supporters = picked.source, picked.supporters
            mark = translated.get((name, item)) if translated and isinstance(item, str) else None
            if mark is not None:
                steps = [step for step in steps if step != "processed"]
                steps.append(mark)
            if any(step.startswith("barred:") for step in steps):
                # 值来自被排除 / 定不下的站: 不只留记录, 当场报出来 (任务日志 warning; 自检 ``barred_source`` 同样列出).
                logger.warning(
                    "lineage: value taken from a barred source",
                    field=name,
                    source=row_source,
                    steps=[step for step in steps if step.startswith("barred:")],
                )
            held: str | None = None  # (fork) ``raw`` 里没有这个站: 链接认到第一层那一份上
            if group and group not in snapshots and row_source is None:
                held = first_layer.link_holder({"field": name, "item_group": group, "value": dumps(item)})
                if held is not None:
                    row_source = group.split(":", 1)[0]
            row_origin = "site" if row_source and origin == "unsourced" else origin
            if row_origin == "site" and not row_source:
                row_origin = "unsourced"
            lookup = picked.snap_key or row_source
            snap = snapshots.get(lookup) if lookup else None
            original = (ctx.item_origins.get(item) or known_url) if isinstance(item, str) else None
            if name == "actors" and cast_supporters and isinstance(item, str) and cast_supporters.get(item):
                supporters = list(cast_supporters[item])  # (fork, Q336)
            rows.append(
                value_row(
                    name,
                    index,
                    group,
                    item,
                    task_id=task_id,
                    origin=row_origin,
                    source_key=row_source,
                    payload_sha256=payload_sha256(snap) if isinstance(snap, Mapping) else held,
                    derived_from=dumps(supporters) if supporters else None,
                    steps=dumps(steps) if steps else None,
                    locked=is_locked,
                    **({"resource_url": original, "raw_value_hash": value_hash(original)} if original else {}),
                )
            )
    if cast_before is not None and list(cast_before) != list(getattr(meta, "actors", None) or []):  # (fork, Q336)
        for row in rows:
            if row["field"] == "actors" and row["item_index"] == 0:
                row["before_value"] = dumps(list(cast_before))
    # 综合评分是派生值: 记它由哪些行算出.
    for row in rows:
        if row["field"] == "rating":
            row["origin"] = "derived"
            row["derived_from"] = dumps(
                sorted({r["source_key"] for r in rows if r["field"] == "scores" and r["source_key"]})
            )
    return rows


def build_verdicts(
    snapshots: Mapping[str, Any],
    *,
    excluded: list[dict[str, Any]],
    held: list[dict[str, Any]],
    disputes: list[dict[str, Any]],
    demoted: list[dict[str, Any]],
    durations: Mapping[str, str],
    failed_sites: list[str],
    task_id: int | None,
    circuit_skipped: Collection[str] | Mapping[str, str] = (),
    fresh: Collection[str] | None = None,
    prior: Mapping[str, tuple[str | None, int | None]] | None = None,
) -> list[dict[str, Any]]:
    """逐站结论. ``fresh``: 这次刮削真正请求到的快照键 (没有给就全当新请求); 其余是复用缓存 / 沿用库里旧快照, 记 ``cached=1``,
    ``snapshot_task_id`` 沿用上一条判定里同一份内容 (哈希相同) 记的任务, 对不上就留空 (不冒认是这次任务取的)."""
    # 没发请求的站 → 原因 (只给站名集合时一律是登录熔断, 旧调用方式).
    skips: dict[str, str] = (
        dict(circuit_skipped) if isinstance(circuit_skipped, Mapping) else dict.fromkeys(circuit_skipped, CIRCUIT_BASIS)
    )
    detail: dict[str, dict[str, Any]] = {}
    for items in (demoted, disputes, held, excluded):
        for item in items:
            detail[str(item.get("site"))] = item
    out: list[dict[str, Any]] = []
    for key, snap in sorted(snapshots.items()):
        site = key.split(":", 1)[0]
        state = site_state(snap)
        info = detail.get(site) or detail.get(key) or {}
        sha = payload_sha256(snap) if isinstance(snap, Mapping) else None
        reused = fresh is not None and key not in fresh
        old_sha, old_task = (prior or {}).get(key, (None, None))
        out.append(
            {
                "site_key": key,
                "payload_sha256": sha,
                "snapshot_task_id": (old_task if old_sha == sha else None) if reused else task_id,
                "cached": 1 if reused else 0,
                "verdict": "skipped"
                if site in skips and state in _SKIPPABLE_STATES
                else ("failed" if site in failed_sites and state == "accepted" else state),
                "duration_relation": durations.get(site) or durations.get(key),
                "site_runtime": snap.get("runtime") if isinstance(snap, Mapping) else None,
                "conflicts_with": dumps(info.get("conflicts_with")),
                "dimensions": dumps(info.get("dimensions")),
                # 没有冲突维度的排除 (兜底结果一致维度不足 / 窄化丢站等) 靠 ``reason`` 说明为什么: 判定行的 basis 不能是空的.
                "basis": _basis(
                    info.get("basis") or (info.get("reason") if state == "excluded" else None), skips.get(site), state
                ),
                "strength": info.get("strength"),
                "product_key": product_key_of_snapshot(snap) if isinstance(snap, Mapping) else None,
                "edition": dumps(snap.get("edition")) if isinstance(snap, Mapping) else None,
            }
        )
    # 被熔断跳过、库里又没有快照的站也留一行: 补抓清单要靠它知道「这个站这次是因为登录失效被跳过的」.
    present = {key.split(":", 1)[0] for key in snapshots}
    out.extend(
        {
            "site_key": site,
            "payload_sha256": None,
            "snapshot_task_id": None,
            "cached": 0,
            "verdict": "skipped",
            "duration_relation": None,
            "site_runtime": None,
            "conflicts_with": None,
            "dimensions": None,
            "basis": skips[site],
            "strength": None,
            "product_key": None,
        }
        for site in sorted(set(skips) - present)
    )
    return out


def _cast_supporters(result: Any) -> dict[str, tuple[str, ...]]:
    """(fork, Q336) 名单里每个写法的全部支持站: ``AggregateResult.cast_evidence``; 结果对象没有它时为空 (照原来的写法记)."""
    evidence = getattr(result, "cast_evidence", None) or {}
    return {str(name): tuple(item.supporters) for name, item in evidence.items() if item.supporters}


async def _cast_before(store: LineageStore, meta: Any, cast: CastWrite | None) -> list[str] | None:
    """(fork, Q336) 改前名单: 调用方给的, 否则这部片现行的演员取值行; 都没有返回 None."""
    if cast is not None and cast.before is not None:
        return [member.name if isinstance(member, CastMember) else str(member) for member in cast.before]
    rows = await store.rows(VALUES, {"number": meta.number, "variant": meta.variant or "", "field": "actors"})
    if not rows:
        return None
    return [loads(row["value"]) for row in sorted(rows, key=lambda r: (r["item_index"], r["id"]))]


def _skips_of(result: Any) -> dict[str, str]:
    """本次没发请求的站 → 原因: ``AggregateResult.skip_reasons``; 没有它 (旧结果对象) 时 ``circuit_skipped_sites`` 一律按登录熔断."""
    reasons = getattr(result, "skip_reasons", None)
    if reasons:
        return dict(reasons)
    return dict.fromkeys(getattr(result, "circuit_skipped_sites", ()) or (), CIRCUIT_BASIS)


def settings_fingerprint(settings: Any) -> str | None:
    """判定时生效的刮削设置 (来源顺序、各站开关、身份与片长容差等) 的指纹: 同一份设置同一个值, 改过设置后能看出哪些判定是旧设置下做的.

    取不到 (不是 pydantic 模型) 返回 None.
    """
    dump = getattr(settings, "model_dump", None)
    if dump is None:
        return None
    return raw_archive.payload_sha256(dump(mode="json"))[:16]


TRANSLATED_FIELDS = (MetadataField.TITLE, MetadataField.PLOT, MetadataField.TAGS)
"""留痕的影片字段 (演员简介已有 ``actor_overview`` 记录, 不重复)."""


def _stored_form(event: Any) -> str:
    """译文事件的落库形态: 带占位符的输出还原人名, 再经过落库前的清理 (简介去宣传套话并归一空白与 HTML 实体, 短字段解码实体)."""
    value: str = getattr(event, "stored", None) or event.output
    if event.field is MetadataField.PLOT:
        return normalize_long_text(strip_promo_boilerplate(value)) or value  # (fork)
    return decode_entities(value)  # (fork)


def _use_first_layer_hashes(first_layer: FirstLayer, *tables: Sequence[dict[str, Any]]) -> None:
    """(fork) 就地把各表行的快照哈希换成第一层那一份的 (沿用上一条判定的行也一样)."""
    for rows in tables:
        for row in rows:
            if (found := first_layer.replacement(row)) is not None:
                row["payload_sha256"] = found


def translation_marks(events: Sequence[Any]) -> dict[tuple[str, str], str]:
    """(字段, 译文输出) -> ``translated:<模型>:<提示词前 12 位>``: 同一输出出现多次时取最后一次."""
    return {
        (str(e.field), _stored_form(e)): f"translated:{e.model}:{e.prompt_sha256[:12]}"
        for e in events
        if e.field in TRANSLATED_FIELDS
    }


def build_translation_rows(
    events: Sequence[Any],
    meta: Any,
    field_sources: Mapping[str, str],
    snapshots: Mapping[str, Any],
    *,
    task_id: int | None,
) -> list[dict[str, Any]]:
    """这次刮削的译文记录: 只留最终落库值正好等于译文输出的那些 (没被采用的译文不记). ``source_key`` / ``payload_sha256`` 是译文输入取自的快照."""
    current: dict[tuple[str, int], Any] = {}
    for event in events:
        field = str(event.field)
        if event.field not in TRANSLATED_FIELDS:
            continue
        stored = getattr(meta, field, None)
        if event.field is MetadataField.TAGS:
            index = next((i for i, tag in enumerate(stored or []) if tag == _stored_form(event)), None)
        else:
            index = 0 if stored == _stored_form(event) else None
        if index is not None:
            current[(field, index)] = event
    rows: list[dict[str, Any]] = []
    for (field, index), event in sorted(current.items()):
        source = field_sources.get(field)
        snapshot = snapshots.get(source) if source else None
        rows.append(
            {
                "task_id": task_id,
                "field": field,
                "item_index": index,
                "target": str(event.target),
                "input_sha256": event.input_sha256,
                "source_key": source,
                "payload_sha256": payload_sha256(snapshot) if isinstance(snapshot, Mapping) else None,
                "prompt_sha256": event.prompt_sha256,
                "model": event.model,
                "model_basis": event.model_basis,
                "output": event.output,
                "output_sha256": hashlib.sha256(event.output.encode("utf-8")).hexdigest(),
                "cache_hit": 1 if event.cache_hit else 0,
                "translated_at": event.translated_at.isoformat() if event.translated_at else None,
                "retry_strategy": event.retry_strategy,
                "fallback_from": event.fallback_from,
            }
        )
    return rows


async def record_scrape(
    store: LineageStore,
    *,
    meta: Any,
    result: Any,
    snapshots: Mapping[str, Any],
    task_id: int | None,
    media_file_id: int | None,
    file_duration: Any | None,
    review_id: int | None = None,
    source: str = "scrape",
    decided_by: str = "system",
    settings_fingerprint: str | None = None,
    reused_sites: Collection[str] = (),
    keep_fields: Collection[str] = (),
    keep_links: bool = False,
    translations: Sequence[Any] = (),
    keep_translations: bool = False,
    keep_translation_fields: Collection[str] = (),
    first_layer: FirstLayer | None = None,
    cast: CastWrite | None = None,
) -> int:
    """写一次刮削的第二层记录, 返回判定 id (调用方据此更新 ``metadata.lineage_judgment_id``).

    ``cast`` (fork, Q336): 演员表写入上下文 (刮削处理器建, S3), 原样交给 ``LineageStore.record_judgment`` (S1 在那里算前后差).

    ``keep_fields``: 按部分重刮里范围外、保持库里现值的字段 (``MetadataField`` 的名字, 第二层的字段名按 ``KEPT_LINEAGE_FIELDS`` 换算);
    ``keep_links`` 为真时外部 ID 与来源网址也算. 它们的取值行沿用上一条判定 (值没变的行原样带上来源与原始网址),
    对不上的行至少按库里合并后的 ``meta.field_sources`` 认来源, 不用这次聚合结果的 ``field_sources`` (那是没写库的值).
    ``keep_translations``: 这次没有翻译器 (没有译文可记): 所有字段的现行译文记录原样保留, 不标为被取代.
    ``keep_translation_fields`` (fork): 这次没送翻译的字段 (锁定等), 现行译文记录原样保留.
    ``first_layer`` (``lineage/first_layer.py``): 这部片在第一层的快照; 按 ``snapshots`` 现算的哈希改记第一层原来那一份的.
    """
    witness = result.witness or {}
    judgment = {
        "metadata_id": meta.id,
        "number": meta.number,
        "variant": meta.variant or "",
        "task_id": task_id,
        "media_file_id": media_file_id,
        "file_duration_s": getattr(file_duration, "seconds", file_duration),
        "tol_percent": getattr(file_duration, "tolerance_percent", None),
        "tol_minutes": getattr(file_duration, "tolerance_minutes", None),
        "witness_decision": witness.get("decision"),
        "witness_strength": witness.get("strength"),
        "witness_note": witness.get("note"),
        "main_sites": dumps(sorted(getattr(result, "main_sites", None) or [])),
        "settled": 0 if (result.held_sources or result.identity_disputes) else 1,
        "review_id": review_id,
        "settings_fingerprint": settings_fingerprint,
    }
    fresh = {k for k in (*result.raw, *result.identity_raw) if k not in set(reused_sites)}
    current_verdicts = await store.rows(VERDICTS, {"number": meta.number, "variant": meta.variant or ""})
    prior = {str(v["site_key"]): (v["payload_sha256"], v["snapshot_task_id"]) for v in current_verdicts}
    first_layer = first_layer or FirstLayer()
    aliases = first_layer.aliases
    computed = {first: sha for sha, first in aliases.items()}
    prior = {key: (computed.get(sha, sha), task) for key, (sha, task) in prior.items()}
    verdicts = build_verdicts(
        snapshots,
        excluded=result.excluded_sources,
        held=result.held_sources,
        disputes=result.identity_disputes,
        demoted=result.demoted_sources,
        durations=result.duration_relations,
        failed_sites=result.failed_sites,
        task_id=task_id,
        circuit_skipped=_skips_of(result),
        fresh=fresh,
        prior=prior,
    )
    field_sources: Mapping[str, str] = result.field_sources
    inherit: dict[str, list[Mapping[str, Any]]] = {}
    if keep_fields or keep_links:
        names = lineage_names(keep_fields, keep_links)
        stored_sources = meta.field_sources or {}
        field_sources = {
            **{k: v for k, v in result.field_sources.items() if k not in keep_fields},
            **{k: stored_sources[k] for k in keep_fields if k in stored_sources},
        }
        for row in await store.rows(VALUES, {"number": meta.number, "variant": meta.variant or ""}):
            if str(row.get("field")) in names:
                inherit.setdefault(str(row["field"]), []).append(row)
        inherit = {name: inherit.get(name, []) for name in names}
    values = build_values(
        meta,
        field_sources,
        snapshots,
        task_id=task_id,
        item_sources=result.metadata.item_sources,
        item_origins=result.metadata.item_origins,
        field_notes=result.field_notes,
        inherit=inherit,
        translated=translation_marks(translations),
        first_layer=first_layer,
        cast_supporters=_cast_supporters(result),  # (fork, Q336)
        cast_before=await _cast_before(store, meta, cast),
    )
    # (fork) 这次没有新译文、但落库简介就是现行译文记录 (清理过的) 时: 记录保留或写接替记录, 不因没有译文事件而断掉.
    translation_rows = build_translation_rows(translations, meta, field_sources, snapshots, task_id=task_id)
    carried: list[str] = []
    plot = str(MetadataField.PLOT)
    if meta.plot and plot not in keep_fields and not any(row["field"] == plot for row in translation_rows):
        key = {"number": meta.number, "variant": meta.variant or "", "field": plot}
        for row in reversed(await store.rows(TRANSLATIONS, key)):
            kind = carried_by(str(row.get("output") or ""), meta.plot)
            if kind == "same":
                carried.append(plot)
            elif kind == "cleaned":
                translation_rows.append({**successor_row(row, meta.plot), "field": plot, "task_id": task_id})
            if kind is not None:
                break
    _use_first_layer_hashes(first_layer, verdicts, values, translation_rows)  # (fork)
    judgment_id = await store.record_judgment(
        judgment,
        verdicts,
        values,
        source=source,
        decided_by=decided_by,
        translations=translation_rows,
        keep_translation_fields=[
            *carried,
            *keep_translation_fields,
            *map(str, keep_fields),
            *(str(f) for f in TRANSLATED_FIELDS if keep_translations),
        ],
        cast=cast,
    )
    # 字段分歧清单 (只记录, 不改值).
    await store.record_disagreements(
        [
            {
                "field": d["field"],
                "chosen_source": d.get("chosen_site"),
                "majority": d.get("majority"),
                "values": d.get("values"),
            }
            for d in result.field_disagreements
        ],
        number=meta.number,
        variant=meta.variant or "",
        metadata_id=meta.id,
        task_id=task_id,
        source=source,
    )
    return judgment_id


__all__ = [
    "BARRED_STATES",
    "build_values",
    "build_verdicts",
    "code_version",
    "record_scrape",
    "site_state",
    "value_hash",
]
