"""演员资料的存量身份核对 (台账 Q108): 用库里已存的站点原始结果 (``actors.raw``) 重新算每个演员的身份证据.

规则与刮削同一套 (``amane.aggregate.actor_identity``): 站点结果带作品列表且与库里该演员的影片零重合 = 无效; 无作品列表 = 无证据;
无证据又与别的独立来源冲突且页面名字孤立 = 疑似错人; 生日与身材按独立来源计票. **不联网**: 没存作品列表的站点结果
(旧版本刮的 minnano / avbase / javdb) 只能判「无证据」, 报告里标「需重刮」, 重刮后才有作品证据.

另外核对 ``actor_aliases`` 里「名字等于另一个演员展示名」的别名: 两人在同一部影片共同出演 = 不可能是同一人, 判错挂.

默认只读: 数据库以 ``mode=ro`` 打开, 只在 ``--out-dir`` 下写 CSV. ``--apply`` 才写库, 只做三件事, 都可重复执行:
删除来源已被判无效的别名 (``--include-suspect`` 时连疑似错人的一并删)、把生日与身材回退为独立来源的多数值 (锁定字段不动)、
``--include-pairs`` 时删除同片共演判为错挂的别名. 别名被锁的演员不动别名.

写库 (``--apply`` / ``--revert``) 走 ``amane.db.script_writes``: 应用要先停掉 (脚本从头到尾持有独占锁), 要带 ``--operator`` 与 ``--approval`` (用户原话),
写前自动备份到库旁的 ``backups/``, 开写前与写完后记进修改记录.

用法::

    uv run python scripts/audit_actor_identity.py --db <amane.db> --out-dir <目录>
    uv run python scripts/audit_actor_identity.py --db <amane.db> --out-dir <目录> --apply --operator <名字> --approval "<用户原话>" [--include-suspect] [--include-pairs]
"""

import argparse
import asyncio
import csv
import json
import sqlite3
import sys
import uuid
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable
from contextlib import closing, nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from amane.aggregate.actor_identity import (
    NUMERIC_TOLERANCE,
    Assessment,
    Evidence,
    FieldVote,
    Resolution,
    SiteStatus,
    build_film_refs,
    cast_list_keys,
    known_name_origins,
    listed_apart,
    page_entity_names,
    resolve_site_results,
)
from amane.crawlers.actor import ActorMetadata
from amane.crawlers.site_roles import ACTOR_PROFILE_SITES
from amane.db import Repository
from amane.db.repos import ActorCorrectionDraft, ActorIdentityDraft
from amane.db.script_writes import Gate, add_gate_arguments, gated_write, open_gate
from amane.handlers.actor_stage_name import MIN_MERGE_FILMS
from amane.utils.name_key import has_han_or_kana, match_key

# 站点页面会列作品的演员来源: 存档里没有作品列表就说明是旧版本刮的, 需要重刮才有身份证据.
_SITES_WITH_WORKS = frozenset({"minnano", "avbase", "javdb", "sougouwiki"})
_CSV_HEADER = ["演员", "字段或别名", "当前值", "来源站", "判定", "建议"]
_PAIR_HEADER = [
    "演员A",
    "A名下的别名(=B的展示名)",
    "演员B",
    "A片数",
    "B片数",
    "共同出演片数",
    "共同出演样例",
    "A站点作品命中B的影片数",
    "B站点作品命中A的影片数",
    "互挂组",
    "判定",
    "建议",
]
_SCALAR_COLUMNS = ("birthday", "height", "bust", "waist", "hip")


@dataclass
class Film:
    number: str
    titles: list[str]
    release: str | None
    actor_ids: set[int] = field(default_factory=set)
    cast_lists: list[frozenset[str]] = field(default_factory=list)


@dataclass
class Fix:
    """``--apply`` 要做的一个改动."""

    kind: str  # "alias" | "field"
    actor_id: int
    name: str  # 别名, 或字段名
    value: Any = None
    source: str | None = None
    suspect: bool = False
    pair: bool = False
    reason: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)


IdentityRow = tuple[int, str, Assessment, str, str, str | None]


@dataclass
class Report:
    rows: list[list[str]] = field(default_factory=list)
    pair_rows: list[list[str]] = field(default_factory=list)
    fixes: list[Fix] = field(default_factory=list)
    stats: Counter[str] = field(default_factory=Counter)
    pair_verdicts: Counter[str] = field(default_factory=Counter)
    pair_verdicts_unordered: dict[tuple[int, int], str] = field(default_factory=dict)
    pairs_seen: set[tuple[int, int]] = field(default_factory=set)
    identity_rows: list[IdentityRow] = field(default_factory=list)
    """(演员, 站点, 作品核对, 处置, 原因, 快照取得时间): ``--apply`` 时写进 ``actor_identity_records``."""


@dataclass
class Library:
    actors: dict[int, dict[str, Any]]
    aliases: dict[int, list[str]]
    films: dict[int, Film]  # metadata id -> film
    films_of: dict[int, list[int]]  # actor id -> metadata ids
    name_keys: dict[int, set[str]]  # 演员 -> 展示名与别名的比对键
    key_index: dict[str, set[int]]  # 比对键 -> 展示名或别名命中的演员 (只含汉字假名的名字)


def load_library(con: sqlite3.Connection) -> Library:
    con.row_factory = sqlite3.Row
    actors = {int(r["id"]): dict(r) for r in con.execute("SELECT * FROM actors")}
    aliases: dict[int, list[str]] = defaultdict(list)
    for r in con.execute("SELECT actor_id, name FROM actor_aliases ORDER BY position, id"):
        aliases[int(r["actor_id"])].append(r["name"])
    films: dict[int, Film] = {}
    films_of: dict[int, list[int]] = defaultdict(list)
    for r in con.execute(
        "SELECT m.id, m.number, m.title, m.raw, m.release, ma.actor_id "
        "FROM metadata m JOIN metadata_actors ma ON ma.metadata_id = m.id"
    ):
        film = films.get(int(r["id"]))
        if film is None:
            raw = _json(r["raw"], {})
            titles = [r["title"], *(s.get("title") for s in raw.values() if isinstance(s, dict))]
            film = films[int(r["id"])] = Film(
                r["number"], [t for t in titles if isinstance(t, str)], r["release"], cast_lists=cast_list_keys(raw)
            )
        film.actor_ids.add(int(r["actor_id"]))
        films_of[int(r["actor_id"])].append(int(r["id"]))
    key_index: dict[str, set[int]] = defaultdict(set)
    for actor_id, row in actors.items():
        for name in (row["name"], *aliases.get(actor_id, [])):
            if name and has_han_or_kana(name) and (key := match_key(name)):
                key_index[key].add(actor_id)
    name_keys = {
        actor_id: {match_key(n) for n in (row["name"], *aliases.get(actor_id, [])) if n}
        for actor_id, row in actors.items()
    }
    return Library(actors, dict(aliases), films, dict(films_of), name_keys, dict(key_index))


def _json(text: str | None, default: Any) -> Any:
    if not text:
        return default
    try:
        return json.loads(text)
    except ValueError:
        return default


def _snapshots(raw: dict[str, Any]) -> dict[str, ActorMetadata]:
    out: dict[str, ActorMetadata] = {}
    for site, payload in raw.items():
        if not isinstance(payload, dict):
            continue
        try:
            out[site] = ActorMetadata.model_validate(payload)
        except ValueError:
            continue
    return out


def _refs_for(lib: Library, actor_id: int, meta: ActorMetadata, page_names: list[str]) -> Any:
    """该演员的影片, 去掉与「页面那位」(名字命中页面名字的别的实体) 出现在同一份出演名单里的; 与刮削同一口径."""
    others: set[int] = set()
    for name in page_names:
        others.update(lib.key_index.get(match_key(name), ()))
    others.discard(actor_id)
    other_keys = set().union(*(lib.name_keys[o] for o in others)) if others else set()
    mine = lib.name_keys[actor_id]
    rows = []
    shared = 0
    for film_id in lib.films_of.get(actor_id, []):
        film = lib.films[film_id]
        if film.actor_ids & others and listed_apart(film.cast_lists, mine, other_keys):
            shared += 1
            continue
        rows.append((film.number, film.titles, film.release))
    refs = build_film_refs(rows)
    if shared and not rows:
        return replace(refs, shared_only=True, excluded_ids=tuple(sorted(others)))
    return replace(refs, excluded_ids=tuple(sorted(others)))


def _within(field_name: str, a: object, b: object) -> bool:
    tolerance = NUMERIC_TOLERANCE.get(field_name, 0)
    if a == b:
        return True
    return bool(tolerance and isinstance(a, int) and isinstance(b, int) and abs(a - b) <= tolerance)


def _verdict_text(site: str, meta: ActorMetadata, resolution: Resolution) -> tuple[str, str]:
    status = resolution.status.get(site)
    assessment = resolution.assessments.get(site)
    reason = resolution.reasons.get(site, assessment.reason if assessment else "")
    if status is SiteStatus.FOREIGN:
        return f"无效: {reason}", "丢弃该站资料、别名与头像"
    if status is SiteStatus.HELD:
        return f"未采用 (页面主名无佐证): {reason}", "建议重刮核对或人工确认; 在此之前不采用该站资料"
    if status is SiteStatus.SUSPECT:
        return f"疑似错人: {reason}", "建议重刮核对; 在此之前不采用该站资料"
    if assessment is not None and assessment.evidence is Evidence.CONFIRMED:
        return f"有效: {reason}", "保留"
    if site in _SITES_WITH_WORKS and not (meta.film_numbers or meta.film_titles):
        return "无证据: 存档里没有作品列表, 需要重刮", "重刮后重新核对"
    return f"无证据: {reason or '页面没有作品列表'}", "不能单独覆盖其它来源"


def audit_actor(lib: Library, actor_id: int, report: Report, *, order: list[str]) -> None:
    actor = lib.actors[actor_id]
    name = actor["name"]
    snapshots = _snapshots(_json(actor["raw"], {}))
    if not snapshots:
        return
    present = list(snapshots.values())
    refs = {
        site: _refs_for(lib, actor_id, meta, page_entity_names(meta, present))
        for site, meta in snapshots.items()
        if meta.film_numbers or meta.film_titles
    }
    resolution = resolve_site_results(
        dict(snapshots),
        refs,
        display_name=name,
        order=[s for s in order if s in snapshots],
        known_names=known_name_origins(lib.aliases.get(actor_id, []), snapshots),
    )
    for site, assessment in resolution.assessments.items():
        status = resolution.status.get(site)
        report.identity_rows.append(
            (
                actor_id,
                site,
                assessment,
                status.value if status else "",
                resolution.reasons.get(site) or assessment.reason,
                snapshots[site].fetched_at,
            )
        )
    locked = set(_json(actor["locked_fields"], []))
    field_sources: dict[str, str] = _json(actor["field_sources"], {})

    # 站点结果.
    for site, meta in snapshots.items():
        verdict, advice = _verdict_text(site, meta, resolution)
        status = resolution.status.get(site)
        report.stats[f"站点结果.{verdict.split(':')[0]}"] += 1
        if "需要重刮" in verdict:
            report.stats["需重刮的站点结果"] += 1
        if status in (SiteStatus.FOREIGN, SiteStatus.SUSPECT, SiteStatus.HELD) or "需要重刮" in verdict:
            report.rows.append([name, f"站点结果:{site}", meta.name or "", site, verdict, advice])

    report.stats["页面名字没有佐证(不采用, 待审)"] += len(resolution.unvouched_sites)

    bad_sites = {
        s for s, st in resolution.status.items() if st in (SiteStatus.FOREIGN, SiteStatus.SUSPECT, SiteStatus.HELD)
    }

    # 别名: 只看有站点来源的别名行; 来源全部被丢弃的列出.
    listed_by: dict[str, list[str]] = defaultdict(list)
    for site, meta in snapshots.items():
        for alias in ([meta.name] if meta.name else []) + list(meta.aliases):
            listed_by[alias].append(site)
    for alias in lib.aliases.get(actor_id, []):
        sites = listed_by.get(alias, [])
        if not sites or alias == name:
            continue
        if any(s not in bad_sites for s in sites):
            continue
        only_foreign = all(resolution.status.get(s) is SiteStatus.FOREIGN for s in sites)
        if all(s in resolution.unvouched_sites for s in sites):
            # 来源页面只是主名没佐证 (常见于改名、中文译名的页面), 不等于错人: 只列出待人工核实, 不给删除建议.
            report.stats["待核实别名"] += 1
            report.rows.append(
                [name, f"别名:{alias}", alias, "、".join(sites), "待核实别名: 来源页面主名没有佐证", "人工确认"]
            )
            continue
        verdict = "无效别名: 来源站点结果作品零重合" if only_foreign else "疑似错误别名: 来源站点结果疑似错人"
        report.stats["错误别名" if only_foreign else "疑似错误别名"] += 1
        report.rows.append([name, f"别名:{alias}", alias, "、".join(sites), verdict, "删除"])
        if "别名" not in locked and "aliases" not in locked:
            report.fixes.append(
                Fix(
                    "alias",
                    actor_id,
                    alias,
                    source=",".join(sites),
                    suspect=not only_foreign,
                    reason=verdict,
                    evidence={
                        "sites": sites,
                        "statuses": {s: resolution.status[s].value for s in sites if s in resolution.status},
                    },
                )
            )

    # 生日与身材.
    for fname in _SCALAR_COLUMNS:
        current = actor[fname]
        vote: FieldVote | None = resolution.votes.get(fname)
        source = field_sources.get(fname)
        if current in (None, ""):
            continue
        if vote is None:
            if source in bad_sites:
                report.stats["来自无效结果的字段"] += 1
                report.rows.append(
                    [name, fname, str(current), source or "", "来自无效站点结果, 没有别的来源给值", "重刮后覆盖"]
                )
            continue
        if vote.conflict:
            report.stats["字段待审(两组来源冲突)"] += 1
            cands = "; ".join(f"{v}←{'/'.join(s)}" for v, s in vote.candidates.items())
            report.rows.append(
                [name, fname, str(current), source or "", f"待审: 独立来源各执一词 ({cands})", "保留原值, 待审"]
            )
            continue
        if _within(fname, current, vote.winner):
            continue
        invalid = source in bad_sites
        report.stats["来自无效结果的字段" if invalid else "与多数来源不一致的字段"] += 1
        winners = "/".join(vote.candidates[str(vote.winner)])
        verdict = "来自无效站点结果" if invalid else "与独立来源多数值不一致"
        report.rows.append([name, fname, str(current), source or "", verdict, f"回退为 {vote.winner} (来源 {winners})"])
        if fname not in locked:
            report.fixes.append(
                Fix(
                    "field",
                    actor_id,
                    fname,
                    vote.winner,
                    vote.winner_site,
                    suspect=resolution.status.get(source or "") in (SiteStatus.SUSPECT, SiteStatus.HELD),
                    reason=verdict,
                    evidence={"source": source, "candidates": {k: list(v) for k, v in vote.candidates.items()}},
                )
            )

    # 其它字段来自被丢弃站点.
    for fname, source in field_sources.items():
        if fname in _SCALAR_COLUMNS or source not in bad_sites:
            continue
        report.stats["来自无效结果的字段"] += 1
        report.rows.append([name, fname, "", source, "来自无效站点结果", "重刮后覆盖"])


def audit_alias_pairs(lib: Library, report: Report) -> None:
    """别名等于另一个演员展示名的 (A 名下别名 X, X 是 B 的展示名): 同片共演判错挂."""
    by_key: dict[str, list[int]] = defaultdict(list)
    for aid, row in lib.actors.items():
        by_key[match_key(row["name"])].append(aid)
    pairs = [
        (a, x, b) for a, names in lib.aliases.items() for x in names for b in by_key.get(match_key(x), []) if b != a
    ]
    # 互挂组: 并查集.
    parent: dict[int, int] = {}

    def find(i: int) -> int:
        parent.setdefault(i, i)
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for a, _x, b in pairs:
        parent[find(a)] = find(b)
    groups: dict[int, list[int]] = defaultdict(list)
    for node in list(parent):
        groups[find(node)].append(node)

    def listed_hits(source_id: int, target_id: int) -> int:
        """source 的站点结果列出的作品命中 target 的影片数 (番号或标题)."""
        snaps = _snapshots(_json(lib.actors[source_id]["raw"], {}))
        listed_numbers = {n.casefold().replace("-", "") for s in snaps.values() for n in s.film_numbers}
        listed_titles = {match_key(t) for s in snaps.values() for t in s.film_titles}
        hits = 0
        for film_id in lib.films_of.get(target_id, []):
            film = lib.films[film_id]
            if film.number.casefold().replace("-", "") in listed_numbers or any(
                match_key(t) in listed_titles for t in film.titles
            ):
                hits += 1
        return hits

    for a, alias, b in sorted(pairs):
        films_a = set(lib.films_of.get(a, []))
        films_b = set(lib.films_of.get(b, []))
        co_all = sorted(films_a & films_b)
        # 只有两人的名字出自同一个来源快照的同一份出演名单, 才算「不是同一人」的反证; 并列在合并名单 / 旧 NFO 里的只是可能同一人.
        keys_a, keys_b = {match_key(lib.actors[a]["name"])}, {match_key(lib.actors[b]["name"])}
        co = [lib.films[f].number for f in co_all if listed_apart(lib.films[f].cast_lists, keys_a, keys_b)]
        loose = [lib.films[f].number for f in co_all if lib.films[f].number not in co]
        hits_ab, hits_ba = listed_hits(a, b), listed_hits(b, a)
        report.pairs_seen.add((min(a, b), max(a, b)))
        group = groups[find(a)]
        group_names = "、".join(sorted(lib.actors[g]["name"] for g in group))
        mutual = any(a in by_key.get(match_key(x), []) for x in lib.aliases.get(b, []))
        if co:
            verdict, advice = "错挂: 两人在同一来源的同一份出演名单里并列, 不可能是同一人", "移出 A 名下的这条别名"
            report.fixes.append(
                Fix("alias", a, alias, source="同片共演", pair=True, reason=verdict, evidence={"with": b, "films": co})
            )
        elif loose or max(hits_ab, hits_ba) >= MIN_MERGE_FILMS:  # 两个方向取大: 一对人只出一个判定
            verdict, advice = (
                "疑为同一人: 一方的站点作品列出了另一方的影片"
                if not loose
                else "疑为同一人: 同片并列但不在同一来源的名单里",
                "走演员合并审核 (不自动)",
            )
        else:
            verdict, advice = "无法判定: 没有共同出演、站点作品也不指向对方", "待审"
            if len(group) > 2 or mutual:
                advice = "待审 (互挂: 若是同一人应合并这几个演员, 否则互相删掉别名)"
        report.pair_verdicts[verdict.split(":")[0]] += 1
        report.pair_verdicts_unordered[(min(a, b), max(a, b))] = verdict.split(":")[0]
        report.pair_rows.append(
            [
                lib.actors[a]["name"],
                alias,
                lib.actors[b]["name"],
                str(len(films_a)),
                str(len(films_b)),
                str(len(co)),
                " ".join(co[:5]),
                str(hits_ab),
                str(hits_ba),
                group_names if len(group) > 2 or mutual else "",
                verdict,
                advice,
            ]
        )
        report.rows.append(
            [
                lib.actors[a]["name"],
                f"别名:{alias}",
                alias,
                f"= 演员「{lib.actors[b]['name']}」的展示名",
                verdict,
                advice,
            ]
        )


def build_report(db: Path, con: sqlite3.Connection | None = None) -> Report:
    """``con``: 写库时传持锁的连接 (那时别的连接读不了库)."""
    report = Report()
    with closing(con if con is not None else sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)) as source:
        lib = load_library(source)
    order = [str(s) for s in ACTOR_PROFILE_SITES]
    for actor_id in sorted(lib.actors):
        audit_actor(lib, actor_id, report, order=order)
    audit_alias_pairs(lib, report)
    report.stats["演员数"] = len(lib.actors)
    return report


def write_csv(path: Path, header: list[str], rows: list[list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(header)
        writer.writerows(rows)


_APPLIED_BY = "audit_actor_identity"


async def _with_repo(gate: Gate, work: Callable[[Repository], Awaitable[Any]]) -> Any:
    """经仓库层写库: 写锁、``updated_at`` 与应用一致; 只用持锁的连接 (版本已由 ``open_gate`` 核对)."""
    async with gate.engine() as engine:
        return await work(Repository(engine))


def apply_fixes(
    gate: Gate, fixes: list[Fix], *, include_suspect: bool, include_pairs: bool, batch_id: str | None = None
) -> tuple[str, dict[str, int], list[str]]:
    """执行 ``fixes``; 只动第二层: 别名行移进 ``actor_corrections``, 字段回退记下原值与依据 (``--revert --batch`` 可还原).

    站点原始结果 (``actors.raw``) 不改. 返回 (批次号, 各类完成数, 跳过项). 可重复执行.
    """
    batch = batch_id or f"audit-{datetime.now(UTC):%Y%m%d%H%M%S}-{uuid.uuid4().hex[:6]}"
    drafts = [
        ActorCorrectionDraft(
            kind=fix.kind,
            actor_id=fix.actor_id,
            target=fix.name,
            new_value=fix.value,
            reason=fix.reason,
            evidence={**fix.evidence, "source": fix.source},
            new_source=fix.source,
        )
        for fix in fixes
        if not (fix.suspect and not include_suspect)
        and not (fix.pair and not include_pairs)
        and (fix.kind == "alias" or fix.name in _SCALAR_COLUMNS)
    ]
    result = asyncio.run(
        _with_repo(gate, lambda repo: repo.apply_actor_corrections(batch, drafts, applied_by=_APPLIED_BY))
    )
    kinds = Counter(d.kind for d in drafts)
    return batch, {"别名": kinds["alias"], "字段": kinds["field"], "完成": result.done}, result.skipped


def revert_corrections(gate: Gate, batch_id: str) -> tuple[int, list[str]]:
    """还原一个批次; 当前值已不是当时写入的值的项跳过并报告."""
    result = asyncio.run(_with_repo(gate, lambda repo: repo.revert_actor_corrections(batch_id)))
    return result.done, result.skipped


def save_identity_records(gate: Gate, rows: list[IdentityRow]) -> int:
    """第二层: 把核对结论存进 ``actor_identity_records`` (按演员整组替换, 可重复执行)."""
    by_actor: dict[int, list[ActorIdentityDraft]] = defaultdict(list)
    for actor_id, site, assessment, status, reason, fetched in rows:
        by_actor[actor_id].append(
            ActorIdentityDraft(
                site=site,
                evidence=assessment.evidence.value,
                status=status,
                common_films=assessment.common,
                listed_films=assessment.listed,
                reason=reason,
                detail=dict(assessment.detail),
                snapshot_fetched_at=fetched,
            )
        )

    async def work(repo: Repository) -> None:
        for actor_id, drafts in by_actor.items():
            await repo.replace_actor_identity_records(actor_id, drafts)

    asyncio.run(_with_repo(gate, work))
    return len(rows)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", type=Path, required=True, help="amane.db 路径")
    parser.add_argument("--out-dir", type=Path, required=True, help="CSV 输出目录")
    parser.add_argument("--apply", action="store_true", help="真的写库 (默认只出报告)")
    parser.add_argument(
        "--include-suspect",
        action="store_true",
        help="--apply 时连疑似错人的别名一并删除 (页面主名只是没有佐证的来源不在其列, 只列为待核实), 来源是疑似错人或未采用 (held) 站的字段也回退到已采用站的值; 重刮拿到作品之前慎用: 存档里没有作品列表的站点结果无法核实, 改名同一人可能被误判",
    )
    parser.add_argument("--include-pairs", action="store_true", help="--apply 时删除同片共演判为错挂的别名")
    parser.add_argument("--revert", action="store_true", help="还原一个批次的纠正 (须同时给 --batch)")
    parser.add_argument("--batch", help="--revert 要还原的批次号 (``--apply`` 结束时打印)")
    add_gate_arguments(parser)  # (fork, Q468)
    args = parser.parse_args(argv)
    if args.revert and not args.batch:
        parser.error("--revert 需要 --batch")
    params = [f"--revert --batch {args.batch}" if args.revert else "--apply"]
    flags = (("--include-suspect", args.include_suspect), ("--include-pairs", args.include_pairs))
    params += [flag for flag, on in flags if on]
    with (  # (fork, Q468) 要写库的先过检查, 不满足时什么都不做; 出 with 前一直持锁
        open_gate(
            args.db,
            script="audit_actor_identity",
            params=" ".join(params),
            operator=args.operator,
            approval=args.approval,
        )
        if args.apply or args.revert
        else nullcontext()
    ) as gate:
        _run(args, gate)
    return 0


def _run(args: argparse.Namespace, gate: Gate | None) -> None:
    report = build_report(args.db, gate.connection if gate is not None else None)
    write_csv(args.out_dir / "actor_identity_audit.csv", _CSV_HEADER, report.rows)
    write_csv(args.out_dir / "actor_alias_pairs.csv", _PAIR_HEADER, report.pair_rows)
    for key, count in sorted(report.stats.items()):
        print(f"{key}: {count}")  # noqa: T201
    for key, count in sorted(Counter(report.pair_verdicts_unordered.values()).items()):
        print(f"别名对判定(按人对 {len(report.pair_verdicts_unordered)} 对).{key}: {count}")  # noqa: T201
    for key, count in sorted(report.pair_verdicts.items()):
        print(f"别名对判定(按别名行 {sum(report.pair_verdicts.values())} 行).{key}: {count}")  # noqa: T201
    print(f"CSV: {args.out_dir / 'actor_identity_audit.csv'} ({len(report.rows)} 行)")  # noqa: T201
    print(f"CSV: {args.out_dir / 'actor_alias_pairs.csv'} ({len(report.pair_rows)} 行)")  # noqa: T201
    if gate is not None and args.revert:
        with gated_write(gate) as log:
            done, skipped = revert_corrections(gate, args.batch)
            log.notes += [f"批次 {args.batch}", f"还原 {done} 项", f"跳过 {len(skipped)} 项"]
        print(f"已还原 {done} 项 (批次 {args.batch}); 跳过 {len(skipped)} 项")  # noqa: T201
        for line in skipped:
            print(f"  跳过: {line}")  # noqa: T201
    elif gate is not None:
        with gated_write(gate) as log:
            saved = save_identity_records(gate, report.identity_rows)
            print(f"身份判定记录 {saved} 条 (actor_identity_records)")  # noqa: T201
            batch, counts, skipped = apply_fixes(
                gate, report.fixes, include_suspect=args.include_suspect, include_pairs=args.include_pairs
            )
            log.notes += [f"批次 {batch}", f"身份记录 {saved} 条", f"纠正 {counts['完成']} 项"]
        print(  # noqa: T201
            f"已写库: 批次 {batch}; 别名移出 {counts['别名']} 条、字段回退 {counts['字段']} 个 (计划), 实际完成 {counts['完成']} 项;"
            " 原值记在 actor_corrections, 可 --revert --batch 还原"
        )
        for line in skipped:
            print(f"  跳过: {line}")  # noqa: T201
        print("原始结果 (actors.raw) 未改; 回退后的字段需重新推送到媒体服务器才会生效, 建议随后重刮受影响的演员")  # noqa: T201
    else:
        print(f"只读报告; 加 --apply 才会写库 (待做: 别名/字段改动 {len(report.fixes)} 项)")  # noqa: T201


if __name__ == "__main__":
    sys.exit(main())
