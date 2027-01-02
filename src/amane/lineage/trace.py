"""来源追溯查询: 在第二层里回答「库里这个值来自哪个站、那个站当时被判成什么」.

``trace(store, query)`` 把可以组合的条件翻成一条 SQL (``field_values`` 连 ``identity_site_verdicts``), 返回逐行结果和按片、按字段的汇总;
``selfcheck`` 是「库值无来源记录」一类 (要读主库的 ``Metadata``, 由调用方传入当前值).
"""

from __future__ import annotations

import contextlib
import json
from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from dataclasses import field as dc_field
from typing import Any

from . import append_only as ao
from . import cast_changes as cc
from . import fields as lineage_fields
from .rows import expand
from .store import VALUES, VERDICTS, LineageStore, value_hash

BARRED_VERDICTS = ("excluded", "held")
"""不能给库值供值的结论; 存疑 (disputed) 照常供值, 单独查, 不在这里."""
SUSPECT_VERDICTS = ("excluded", "held", "disputed")
"""一键重刮的对象: 被禁用的与存疑的站 (别的站的缓存不动)."""
ALL_VERDICTS = ("accepted", "excluded", "held", "disputed", "demoted", "released", "stale", "failed", "skipped")


@dataclass
class TraceQuery:
    """全部条件可组合 (取交集); 都不给时返回当前所有字段取值 (受 ``limit`` 限制)."""

    numbers: Sequence[str] = ()
    fields: Sequence[str] = ()
    origins: Sequence[str] = ()
    sites: Sequence[str] = ()
    """来源站 (站名或带语言的节点键)."""
    verdicts: Sequence[str] = ()
    """来源站在写入那次判定里的结论 (excluded / held / disputed / demoted ...)."""
    duration_relations: Sequence[str] = ()
    """来源站片长与文件时长的关系 (far / near / match / none)."""
    payload_sha256: str | None = None
    since: str | None = None
    until: str | None = None
    product_mismatch: bool = False
    """来源站的商品编号与同一次判定里 dmm 的不一致."""
    ever_affected: bool = False
    """包括已被取代的行, 且来源快照在写入时或之后任何一次判定里是被排除 / 定不下的 (存疑不算): 查以前写进库、后来被判为另一部的值."""
    locked_barred: bool = False
    """锁定的值, 来源站在写入那次判定里是被排除 / 定不下的 (存疑不算)."""
    include_superseded: bool = False
    limit: int = 1000


@dataclass
class TraceRow:
    id: int
    number: str
    variant: str
    field: str
    item_index: int
    value: Any
    origin: str
    source_key: str | None
    verdict: str | None
    duration_relation: str | None
    basis: str | None
    product_key: str | None
    locked: bool
    judged_at: str
    written_at: str
    superseded_at: str | None
    payload_sha256: str | None
    task_id: int | None
    later_verdicts: list[str] = dc_field(default_factory=list)


@dataclass
class TraceResult:
    rows: list[TraceRow]
    by_number: dict[str, int]
    by_field: dict[str, int]
    truncated: bool
    #: 命中的 (番号, 站) 清单: 一键重刮对这些站关缓存.
    suspect_sites: dict[str, list[str]]


_VERDICT_KEY = "COALESCE(fv.item_group, fv.source_key)"
"""(fork) 逐站结论的键: 分组记的行 (剧照 / 外部编号 / 评分 / 来源网址) 分组名带语言 (``r18dev:jp``), 来源列只记站名."""

_BASE = f"""
SELECT fv.id, fv.number, fv.variant, fv.field, fv.item_index, fv.value, fv.origin, fv.source_key, fv.locked,
       fv.created_at, fv.superseded_at, fv.payload_sha256, fv.task_id, fv.judgment_id,
       v.verdict, v.duration_relation, v.basis, v.product_key, j.created_at AS judged_at,
       {_VERDICT_KEY} AS verdict_key
FROM {VALUES} fv
LEFT JOIN {VERDICTS} v ON v.judgment_id = fv.judgment_id AND v.site_key = {_VERDICT_KEY}
LEFT JOIN identity_judgments j ON j.id = fv.judgment_id
"""


def _marks(n: int) -> str:
    return ",".join("?" * n)


def _where(q: TraceQuery) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []

    def add(sql: str, *values: Any) -> None:
        clauses.append(sql)
        params.extend(values)

    if not (q.include_superseded or q.ever_affected):
        add("fv.superseded_by IS NULL")
    if q.numbers:
        add(f"fv.number COLLATE NOCASE IN ({_marks(len(q.numbers))})", *q.numbers)
    if q.fields:
        add(f"fv.field IN ({_marks(len(q.fields))})", *q.fields)
    if q.origins:
        add(f"fv.origin IN ({_marks(len(q.origins))})", *q.origins)
    if q.sites:
        add(
            f"(fv.source_key IN ({_marks(len(q.sites))}) OR substr(fv.source_key, 1, instr(fv.source_key || ':', ':') - 1) IN ({_marks(len(q.sites))}))",
            *q.sites,
            *q.sites,
        )
    if q.verdicts:
        add(f"v.verdict IN ({_marks(len(q.verdicts))})", *q.verdicts)
    if q.duration_relations:
        add(f"v.duration_relation IN ({_marks(len(q.duration_relations))})", *q.duration_relations)
    if q.payload_sha256:
        add("fv.payload_sha256 = ?", q.payload_sha256)
    if q.since:
        add("fv.created_at >= ?", q.since)
    if q.until:
        add("fv.created_at <= ?", q.until)
    if q.product_mismatch:
        add(
            f"v.product_key IS NOT NULL AND EXISTS (SELECT 1 FROM {VERDICTS} a WHERE a.judgment_id = v.judgment_id "
            "AND a.site_key = 'dmm' AND a.product_key IS NOT NULL AND a.product_key <> v.product_key)"
        )
    if q.locked_barred:
        add(f"fv.locked = 1 AND v.verdict IN ({_marks(len(BARRED_VERDICTS))})", *BARRED_VERDICTS)
    if q.ever_affected:
        # 当时被判为另一部, 或同一份快照 (payload) 在之后任何一次判定里被判为另一部.
        add(
            f"(v.verdict IN ({_marks(len(BARRED_VERDICTS))}) OR (fv.payload_sha256 IS NOT NULL AND EXISTS ("
            f"SELECT 1 FROM {VERDICTS} b WHERE b.payload_sha256 = fv.payload_sha256 AND b.site_key = {_VERDICT_KEY} "
            f"AND b.verdict IN ({_marks(len(BARRED_VERDICTS))}))))",
            *BARRED_VERDICTS,
            *BARRED_VERDICTS,
        )
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", params


async def trace(store: LineageStore, q: TraceQuery) -> TraceResult:
    conn = await store.connection()
    where, params = _where(q)
    sql = f"{_BASE}{where} ORDER BY fv.number, fv.field, fv.item_index, fv.id LIMIT ?"
    async with conn.execute(sql, [*params, q.limit + 1]) as cursor:
        found = await cursor.fetchall()
        names = [d[0] for d in cursor.description]
    records = [dict(zip(names, row, strict=True)) for row in found]
    truncated = len(records) > q.limit
    records = records[: q.limit]
    rows: list[TraceRow] = []
    for r in records:
        value: Any = r["value"]
        with contextlib.suppress(ValueError):
            value = json.loads(value) if value is not None else None
        later: list[str] = []
        if q.ever_affected and r["payload_sha256"]:
            async with conn.execute(
                f"SELECT DISTINCT verdict FROM {VERDICTS} WHERE payload_sha256 = ? AND site_key = ?",
                (r["payload_sha256"], r["verdict_key"]),
            ) as cur:
                later = sorted(row[0] for row in await cur.fetchall())
        rows.append(
            TraceRow(
                id=r["id"],
                number=r["number"],
                variant=r["variant"],
                field=r["field"],
                item_index=r["item_index"],
                value=value,
                origin=r["origin"],
                source_key=r["source_key"],
                verdict=r["verdict"],
                duration_relation=r["duration_relation"],
                basis=r["basis"],
                product_key=r["product_key"],
                locked=bool(r["locked"]),
                judged_at=r["judged_at"] or r["created_at"],
                written_at=r["created_at"],
                superseded_at=r["superseded_at"],
                payload_sha256=r["payload_sha256"],
                task_id=r["task_id"],
                later_verdicts=later,
            )
        )
    suspects: dict[str, set[str]] = {}
    for row in rows:
        if row.source_key and row.origin == "site" and row.verdict in SUSPECT_VERDICTS:
            suspects.setdefault(row.number, set()).add(row.source_key.split(":", 1)[0])
    return TraceResult(
        rows=rows,
        by_number=dict(Counter(r.number for r in rows)),
        by_field=dict(Counter(r.field for r in rows)),
        truncated=truncated,
        suspect_sites={n: sorted(s) for n, s in suspects.items()},
    )


@dataclass
class SelfCheckIssue:
    number: str
    variant: str
    kind: str
    field: str | None = None
    detail: str = ""


async def _latest_cast_lists(conn: Any) -> dict[tuple[str, str], list[str]]:
    """(fork, Q336) ``(番号, 版本)`` → 名单轨道上发生得最晚那一行的改后名单; 表还没建时为空."""
    async with conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (cc.CAST_CHANGES,)) as cur:
        if await cur.fetchone() is None:
            return {}
    out: dict[tuple[str, str], list[str]] = {}
    async with conn.execute(
        f"SELECT number, variant, after_list FROM {cc.CAST_CHANGES} WHERE track = ? ORDER BY occurred_at, id",
        (str(cc.Track.CAST),),
    ) as cur:
        for number, variant, after_list in await cur.fetchall():
            out[(str(number), str(variant or ""))] = json.loads(after_list)
    return out


async def selfcheck(
    store: LineageStore,
    current: Iterable[Mapping[str, Any]],
    *,
    limit: int = 1000,
    snapshot_hashes: Collection[str] | None = None,
) -> list[SelfCheckIssue]:
    """库里每个当前值都必须有来源记录. ``current`` 是主库当前条目的 ``{number, variant, lineage_judgment_id, <值列>...}``.

    列出: 没有指针 / 指针不是当前判定 / 某字段有值却没有当前记录 / 记录里的值与库里不一致 / 值来自被排除、定不下的站 (存疑不算);
    给了 ``snapshot_hashes`` (来源库里有的影片快照哈希) 时还列出记的快照在来源库找不到的字段.
    (fork, Q336) 另有两类演员表改动记录的问题: ``cast_change_missing`` (现行演员表与这部片名单轨道最近一行的 ``after_list`` 对不上,
    即漏记; 只比有 ``cast_changes`` 行的片, 补记之前的旧片不报) 、``cast_bulk_unrecorded`` (批量语句改过演员表、没逐片记) 与 ``unexplained`` (原因对不上任何信号的行数, 一条汇总).
    """
    conn = await store.connection()
    issues: list[SelfCheckIssue] = []
    judgments = {(r["number"], r["variant"]): r for r in await ao.current_rows(conn, "identity_judgments")}
    by_key: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for r in await ao.current_rows(conn, VALUES):
        by_key.setdefault((r["number"], r["variant"], r["field"]), []).append(r)
    verdicts: dict[tuple[int, str], str] = {
        (r["judgment_id"], r["site_key"]): r["verdict"] for r in await ao.current_rows(conn, VERDICTS)
    }

    latest = await _latest_cast_lists(conn)  # (fork, Q336)
    if count := (await cc.count_by_reason(conn)).get(str(cc.Reason.UNEXPLAINED), 0):
        issues.append(SelfCheckIssue("*", "", "unexplained", "actors", f"{count} 条演员表改动没有对上任何原因"))

    if ("*", "", "actors") in by_key:
        issues.append(
            SelfCheckIssue("*", "", "cast_bulk_unrecorded", "actors", "有批量语句改过演员表, 没有逐片记下改动")
        )

    for meta in current:
        number, variant = str(meta["number"]), str(meta.get("variant") or "")
        recorded = latest.get((number, variant))
        if recorded is not None and "actors" in meta and sorted(recorded) != sorted(meta.get("actors") or []):
            issues.append(
                SelfCheckIssue(number, variant, "cast_change_missing", "actors", "演员表与最近一条改动记录对不上")
            )
        judgment = judgments.get((number, variant))
        pointer = meta.get("lineage_judgment_id")
        if judgment is None or pointer is None:
            issues.append(SelfCheckIssue(number, variant, "no_judgment", detail="没有身份判定记录"))
        elif pointer != judgment["id"]:
            issues.append(
                SelfCheckIssue(number, variant, "stale_pointer", detail=f"指针 {pointer} 不是当前判定 {judgment['id']}")
            )
        for name in sorted(lineage_fields.RECORDED - {"rating"}):
            items = expand(name, meta.get(name))
            rows = by_key.get((number, variant, name), [])
            if not items:
                if rows:
                    issues.append(SelfCheckIssue(number, variant, "recorded_but_empty", name, "记录里有值, 库里为空"))
                continue
            if not rows:
                issues.append(SelfCheckIssue(number, variant, "no_source_record", name, "库里有值, 没有来源记录"))
                continue
            have = sorted(r["value_hash"] for r in rows)
            want = sorted(value_hash(item) for _i, _g, item in items)
            if have != want:
                issues.append(SelfCheckIssue(number, variant, "value_mismatch", name, "库里的值与来源记录对不上"))
            for r in rows:
                v = verdicts.get((r["judgment_id"], r["item_group"] or r["source_key"] or ""))
                if r["origin"] == "site" and v in BARRED_VERDICTS:
                    # 已报问题: 值来自被排除 / 定不下的站 (写入时 recorder 另有 warning), 一键重刮该站后再查
                    issues.append(
                        SelfCheckIssue(number, variant, "barred_source", name, f"值来自 {r['source_key']} (判定 {v})")
                    )
                sha = r["payload_sha256"]
                if snapshot_hashes is not None and sha is not None and sha not in snapshot_hashes:
                    issues.append(
                        SelfCheckIssue(number, variant, "missing_snapshot", name, f"来源库里没有快照 {sha[:12]}")
                    )
                if r["origin"] == "unsourced":
                    issues.append(SelfCheckIssue(number, variant, "unsourced", name, "找不到来源"))
        if len(issues) >= limit:
            break
    return issues[:limit]
