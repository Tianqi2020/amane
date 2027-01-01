"""FACET_NAMES_SYNC: 片商 / 厂牌显示名映射. 同一个牌子 (r18dev 的 maker_id / label_id) 在库里只留一个名字.

算法与口径见 ``db/facet_names.py``: 一个牌子的名字集合是 {name_ja, name_en}, 显示名按设置里的顺序取
(手动加的名字 > 英文 > 日文 / 厂牌只有手动 > 日文), 其余名字各写一条单跳 alias (``origin=r18dev``, 依据记 r18dev 的表与 id、
数据包导入时间、代码版本); 认不出来或对应不唯一的保持原名, 在「未映射」清单里列出.

只改数据库: 规则整批重算 (只动 ``origin=r18dev`` 的行, 手动行一律不动, 重跑结果不变), 库里已有的影片与实体用现有的
``rename_facet_change`` / ``merge_facets_change`` 改名或合并. **不提交 NFO 同步任务、不触发整理** (未整理片在存储上的旧 NFO
不许改写, 新 NFO 由整理按库内数据写出), 只把已写出的 NFO 标成「需要重写」; 路由里的 ``submit_change_sync`` 不在这里调.

测试模式: 测试模式账本只记媒体库文件系统条目与 ``MediaFile.path``, 数据库里的改名与合并从来不进账本 (用户定: 还原不退回数据库),
本任务只改数据库, 照旧不记; 每部影片的改动由第二层记录 (``lineage_write("facet_names")``) 留前后值.
按片反查: 名字比对认不出来 (none / multiple) 的库内名字, 逐片查 r18dev (``FilmBrandLookup``, 与刮削同一套选行逻辑, 每部片一次、同号缓存),
片全指向同一个牌子写名字级规则 (依据多一项 ``by_film``), 指向两个及以上牌子则每部片各自改成自己牌子的显示名 (不写规则, 每部片一个 lineage 范围);
认不到的保持原名并细分原因 (``not_in_r18`` / ``no_brand_in_r18`` / ``split``). 查询在写任何东西之前做完, r18dev 查询抛错时整个任务失败、规则与库都不动.
真跑的顺序: 先算计划 (规则差、库里要改的实体) → 有改名 / 合并就先做数据库在线备份, 备份不成功就什么也不改 (规则表与库都不动) →
写规则 → 重新读一遍实体 (备份期间刮削可能新建了显示名的实体) → 逐个改名 / 并入 (每个改名 / 并入一个 lineage 范围).
先写规则后改名是有意的: 先改名的话 ``_upsert_alias`` 会新建手动规则. 改名撞上同名实体时改成并入; 被拒绝的计数, 有拒绝任务标为失败.
自动规则要删得太多 (r18dev 读到 0 行, 或要删超过 20% 且超过 50 条) 时拒绝执行, 一条规则也不动.
"""

import asyncio
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal
from weakref import WeakKeyDictionary

import structlog

from ..build_info import code_version
from ..config import DB_FILENAME, FacetNamesConfig, HotSettings
from ..crawlers.r18dev import R18Database
from ..crawlers.r18dev.names import (
    FilmBrandLookup,
    LiveCompare,
    generic_keys,
    load_brand_rows,
    load_dvd_ids,
    same_dvd_film,
)
from ..crawlers.r18dev_version import r18_fingerprint, resolve_imported_at
from ..db.facet_names import (
    R18_TABLES,
    ByFilmPlan,
    ByFilmStats,
    DisplayFallback,
    DmmSpelling,
    FilmChange,
    FilmRef,
    Ids,
    NamePlan,
    NameSource,
    PlannedRule,
    R18Row,
    RawEvidence,
    RawFilm,
    RawGuarded,
    RuleDiff,
    SideEvidenceItem,
    UnmappedReason,
    build_brands,
    classify_library_names,
    classify_sited,
    contested_pairs,
    data_conflicts,
    diff_rules,
    find_twin_groups,
    guard_rules_by_raw,
    kept_japanese_names,
    plan_by_film,
    plan_names,
    side_disagreements,
)
from ..db.maker_lexicon import composite_roundtrip  # (fork)
from ..db.models import FacetKind, TaskType
from ..db.repository import Repository
from ..db.sqlite_migrate import BACKUP_DIRNAME, backup_sqlite_database
from ..enum_text import enum_text  # (fork)
from ..enums import MetadataField, SiteName
from ..lineage.guard import lineage_write
from ..observability import get_task_id
from ..utils.name_key import match_key
from .facet_names_revert import RevertError, revert_sync
from .hot_source import HotSource
from .models import (
    FACET_NAMES_SAMPLE_LIMIT,
    FacetNamesByFilmConflict,
    FacetNamesByFilmRule,
    FacetNamesChange,
    FacetNamesDisplayChange,
    FacetNamesDisplayFallback,
    FacetNamesExtraRule,
    FacetNamesFallbackEvidence,
    FacetNamesFilmChange,
    FacetNamesKindOutcome,
    FacetNamesManualBrand,
    FacetNamesMultiple,
    FacetNamesRawGuarded,
    FacetNamesRejected,
    FacetNamesRemovedTarget,
    FacetNamesRevertedSkip,
    FacetNamesSideEvidence,
    FacetNamesSnapshotMismatch,
    FacetNamesSyncPayload,
    FacetNamesSyncResult,
    FacetNamesTwin,
)
from .nfo_follow import follow_nfo
from .protocol import FollowupTask, TaskHandler, TaskResult

logger = structlog.get_logger()

__all__ = ["FacetNamesSyncHandler", "UnmappedItem", "facet_names_followup", "unmapped_names", "unmapped_report"]

NAME_KINDS = (FacetKind.STUDIO, FacetKind.PUBLISHER)
_BACKUP_KEEP = 5
_BACKUP_SUBDIR = "facet-names"
"""同步的备份放 ``backups/facet-names/``, (fork) 保留规则见 ``db/backup_retention``, 按库计算, 与子目录无关."""
REFUSE_REMOVED_RATIO = 0.2
REFUSE_REMOVED_MIN = 50
"""要删的自动规则超过现有的 20% 且超过 50 条时拒绝执行 (r18dev 数据包被换成不完整的表时不会整批清掉规则)."""


def orders(config: FacetNamesConfig) -> dict[FacetKind, list[NameSource]]:
    return {
        FacetKind.STUDIO: [NameSource(s) for s in config.studio_order],
        FacetKind.PUBLISHER: [NameSource(s) for s in config.publisher_order],
    }


def facet_names_followup() -> FollowupTask:
    """r18dev 导入成功后接着跑的同步任务."""
    return FollowupTask(
        key="facet_names_sync",
        task_type=TaskType.FACET_NAMES_SYNC,
        payload=FacetNamesSyncPayload().model_dump(mode="json"),
    )


@dataclass
class _Op:
    """库里一组要并成同一个显示名的实体."""

    target: str
    sources: list[tuple[str, int, int]] = field(default_factory=list)
    """(旧名, 实体 id, 影片数)."""
    target_entity: int | None = None


@dataclass(frozen=True, slots=True)
class _R18Derived:
    """只取决于 r18dev 数据包 (与库里的名字无关) 的计算结果: 孪生组与泛称的比对键."""

    twins: list[list[Ids]]
    generic: frozenset[str]


_DERIVED_CACHE: WeakKeyDictionary[R18Database, dict[tuple[FacetKind, str], _R18Derived]] = WeakKeyDictionary()
"""按 r18dev 数据包缓存 (库指纹 + ``imported_at``): 数据包换了才重算; 两个都取不到时不缓存."""


async def _r18_derived(db: R18Database, kind: FacetKind, rows: list[R18Row], stamp: str | None) -> _R18Derived:
    """``stamp`` 是导入时间; 缓存键 = r18dev 库指纹 + 导入时间 (任何一个换了都重算), 两个都取不到时不缓存."""
    fingerprint = await r18_fingerprint(db)
    key = (
        None
        if fingerprint is None and stamp is None
        else f"{fingerprint if fingerprint is not None else ''}|{stamp or ''}"
    )
    cache = _DERIVED_CACHE.setdefault(db, {}) if key is not None else None
    if cache is not None and key is not None and (kind, key) in cache:
        return cache[kind, key]
    # 孪生牌子: 比对键争用的牌子对里 dvd_id 重合够多 (同一部片才算) 的并成一个; 只对有争用的牌子对查 (r18dev 只读).
    pairs = contested_pairs(rows)
    twins = (
        find_twin_groups(pairs, await load_dvd_ids(db, kind, {ids for pair in pairs for ids in pair}), same_dvd_film)
        if pairs
        else []
    )
    derived = _R18Derived(twins=twins, generic=await generic_keys(db, kind))
    if cache is not None and key is not None:
        for stale in [k for k in cache if k[1] != key]:
            del cache[stale]  # 数据包换了, 旧的不再需要
        cache[kind, key] = derived
    return derived


async def _dmm_spellings(
    repo: Repository, lookup: FilmBrandLookup, kind: FacetKind, rows: list[R18Row]
) -> dict[str, DmmSpelling]:
    """库里 DMM 快照里的写法 (写法 → 片数与按片认到的牌子). 写法的比对键只属于一个 r18dev 牌子时票直接投给它, 不用查 r18dev;
    属于几个牌子或 r18dev 里没有这个写法 (SODSTAR / 桃色かぞく 这类 DMM 原样的写法) 时逐片认牌子 (每部片一次, 与按片反查共用缓存)."""
    films = await repo.dmm_name_films(kind)
    key_owners: dict[str, int] = defaultdict(int)
    for brand in build_brands(rows):
        for key in dict.fromkeys(match_key(n) for n in brand.names()):
            key_owners[key] += 1
    out: dict[str, DmmSpelling] = {}
    for spelling, refs in sorted(films.items()):
        if key_owners.get(match_key(spelling), 0) == 1:
            out[spelling] = DmmSpelling(len(refs))
            continue
        by_brand: Counter[int] = Counter()
        for ref in refs:
            found = await lookup.brand_id(kind, ref)
            if found.in_r18 and found.brand_id is not None:
                by_brand[found.brand_id] += 1
        out[spelling] = DmmSpelling(len(refs), dict(by_brand))
    return out


def _evidence(
    kind: FacetKind,
    ids: tuple[int, ...],
    *,
    stamp: str | None,
    stamp_basis: str | None,
    version: str,
    twin: bool = False,
    fallback: DisplayFallback | None = None,
    basis: str | None = None,
    votes: tuple[tuple[str, int], ...] = (),
) -> dict[str, object]:
    evidence: dict[str, object] = {
        "source": "r18dev",
        "table": R18_TABLES[kind],
        "ids": list(ids),
        "imported_at": stamp,
        "imported_at_basis": stamp_basis,
        "code_version": version,
    }
    if basis:
        evidence["display_basis"] = basis
    if votes:
        evidence["display_votes"] = dict(votes)
    if twin:
        evidence["twins"] = list(ids)
    if fallback is not None:
        evidence["display_fallback"] = fallback.evidence()
    return evidence


def _desired(
    plan: NamePlan, *, stamp: str | None, stamp_basis: str | None, version: str
) -> dict[str, tuple[str, dict[str, object]]]:
    return {
        name: (
            rule.target,
            _evidence(
                plan.kind,
                rule.ids,
                stamp=stamp,
                stamp_basis=stamp_basis,
                version=version,
                twin=rule.twin,
                fallback=rule.fallback,
                basis=rule.basis,
                votes=rule.votes,
            ),
        )
        for name, rule in plan.rules.items()
    }


def _rule_ids(evidence: Mapping[str, object] | None) -> list[int]:
    """规则依据里记的 r18dev 行 id."""
    ids = (evidence or {}).get("ids")
    return [i for i in ids if isinstance(i, int)] if isinstance(ids, list) else []


def _entity_ops(rules: Mapping[str, str], entities: Mapping[str, tuple[int, int]]) -> list[_Op]:
    """库里有哪些实体要改名或并入显示名. ``rules`` 是来源名 → 显示名 (名字比对的规则加按片的名字级规则),
    来源名在库里有实体的才算; 显示名有实体就并入它, 否则影片最多的先改名."""
    by_target: dict[str, _Op] = {}
    for name, target in sorted(rules.items()):
        found = entities.get(name)
        if found is None:
            continue
        op = by_target.setdefault(target, _Op(target=target))
        op.sources.append((name, found[0], found[1]))
    for op in by_target.values():
        existing = entities.get(op.target)
        op.target_entity = existing[0] if existing else None
        op.sources.sort(key=lambda s: (-s[2], s[1]))
    return sorted(by_target.values(), key=lambda o: o.target)


def _changes(ops: list[_Op]) -> list[FacetNamesChange]:
    out: list[FacetNamesChange] = []
    for op in ops:
        for index, (name, _entity_id, films) in enumerate(op.sources):
            renames = op.target_entity is None and index == 0
            out.append(FacetNamesChange(old=name, new=op.target, films=films, action="rename" if renames else "merge"))
    return out


@dataclass(frozen=True, slots=True)
class SnapshotMismatch:
    """一部片快照里的 r18dev 牌子编号和同步现查的编号不一致、而且重刮会变 (同一牌子的两个编号、刮削与同步选了不同的行都不算): 这部片要重刮."""

    metadata_id: int
    number: str
    snapshot_id: int
    live_id: int
    r18_sourced: bool = False
    """这个字段取自 r18dev (值本身可能就是旧的): 不固定编号, 同步照现查的改."""


def needs_rescrape(plan: NamePlan, compare: LiveCompare) -> bool:
    """快照里的牌子编号和现查的不一致, 重刮之后真会变才算 (提示重刮, 重刮之前这部片按快照里的编号判断、不改片):

    - 现查认不到这部片 / 没有牌子编号 / 年份对不上分不清哪一行: 不提示 (重刮也认不出来; 仍按快照里的编号判断);
    - 两个编号是同一个牌子 (r18dev 同名两行并成一个牌子, 配信 / 通販孪生牌子): 不提示, 名字、规则本来就一样;
    - 快照记的行 (content_id) 和现查选中的主行不是同一行 (刮削按片长重选、可能换到通販行 / 特典版行, 同步只按番号 + 发行年份选): 与换号无关, 重刮不会变, 不提示.
    """
    if compare.live_id is None:
        return False
    snapshot_index, live_index = plan.brand_index(compare.snapshot_id), plan.brand_index(compare.live_id)
    if snapshot_index is not None and snapshot_index == live_index:
        return False
    return not (
        compare.snapshot_content_id
        and compare.live_content_id
        and compare.snapshot_content_id != compare.live_content_id
    )


@dataclass
class KindAnalysis:
    """一类 (片商或厂牌) 的计划: 名字比对 + 按片反查."""

    plan: NamePlan
    in_use: dict[str, int]
    reasons: dict[str, UnmappedReason]
    """名字比对的未映射原因 (按片反查之前)."""
    by_film: ByFilmPlan
    existing: dict[str, tuple[str | None, dict[str, object] | None]]
    """库里已有的自动规则."""
    entities: dict[str, tuple[int, int]] = field(default_factory=dict)
    """分析时实体表里的名字 → (实体 id, 影片数)."""
    guarded: list[RawGuarded] = field(default_factory=list)
    """名字比对写出的名字级规则被原始快照否掉的 (规则没写, 改成逐片处理)."""
    retained: dict[str, PlannedRule] = field(default_factory=dict)
    """被守卫挡下 (名字下有别家的片) 但规则仍然保留的名字级规则; 不参与实体的整体改名 / 并入."""
    side: list[SideEvidenceItem] = field(default_factory=list)
    """旁证不一致: 不是取值站的快照把来源名写成了别的牌子 (不挡规则, 只列出来)."""
    snapshot_mismatches: list[SnapshotMismatch] = field(default_factory=list)
    """快照里的牌子编号和现查的不一致的片: 要重刮; 重刮之前同步按快照里的编号判断它们 (与刮削核对一致), 不跟着现查的编号改名字与规则."""
    kept_japanese: dict[str, UnmappedReason] = field(default_factory=dict)
    """(fork) 库里在用、认得出牌子但没有可用英文名而保持日文的名字 (``kept_japanese_names``); 不在 ``unmapped()`` 里."""

    def kept_japanese_total(self) -> int:
        """(fork) 同步之后还保持日文的名字数: 会被规则并成同一个写法的只算一个."""
        rules = self.rules()
        return len({rules.get(name, name) for name in self.kept_japanese})

    def rules(self) -> dict[str, str]:
        """来源名 → 显示名: 名字比对的规则加按片的名字级规则."""
        return {
            **{name: rule.target for name, rule in self.plan.rules.items()},
            **{name: rule.target for name, rule in self.by_film.all_rules().items()},
        }

    def unmapped(self) -> dict[str, UnmappedReason]:
        """同步之后库里仍认不出来的名字 (按片处理完的不算)."""
        return self.by_film.unmapped_reasons(self.reasons)


async def analyze_kind(
    repo: Repository,
    db: R18Database,
    lookup: FilmBrandLookup,
    kind: FacetKind,
    order: list[NameSource],
    exclude: Collection[str] = (),
    stamp: str | None = None,
) -> KindAnalysis:
    """名字比对出规则与未映射名单, 再对 none / multiple 的名字逐片查 r18dev. 只读; r18dev 查询抛错照常抛出.

    ``stamp`` 是 r18dev 数据包的导入时间 (``imported_at``): 孪生与泛称按它缓存, 数据包不变就不重算.
    """
    # 刮削核对牌子用快照里记的编号, 同步默认用现查的: r18dev 数据包更新之后、片重刮以前两者可能不一样. 快照编号一次读出, 同步查到哪部片才比哪部
    # (按 (类别, 影片 id)); 不一致的片重刮之前按快照里的编号判断 (与刮削核对同一口径, 名字与规则这一轮不来回改).
    lookup.set_snapshots(kind, await repo.r18_snapshot_brand_ids(kind))
    rows = await load_brand_rows(db, kind)
    derived = await _r18_derived(db, kind, rows, stamp)
    manual = await repo.list_manual_rules(kind)
    auto = await repo.list_auto_rules(kind)
    in_use = await repo.in_use_scalar_names(kind)
    entities = await repo.scalar_entity_counts(kind)
    existing_auto = {name: value for name, value in auto.items() if name not in manual}
    # 候选名 = 库里在用的名字 ∪ 实体表里的名字 (含没有影片的孤儿实体) ∪ 已有自动规则的来源名 (实体消失后规则也不会被删, 重跑结果不变).
    plan = plan_names(
        kind,
        rows,
        order,
        manual,
        extra_names={*in_use, *entities, *auto},
        exclude=exclude,
        twins=derived.twins,
        dmm=await _dmm_spellings(repo, lookup, kind, rows) if NameSource.DMM in order else None,
        previous=existing_auto,
        reverted=await repo.reverted_name_keys(kind),
        in_use=in_use,
    )
    reasons = classify_library_names(plan, in_use, manual)
    excluded = {match_key(n) for n in exclude}

    async def raw_evidence_of(candidates: Collection[str], target_of: Mapping[str, str]) -> RawEvidence:
        """原始快照里这个字段出现过这些名字 (按比对键, 同键不同写法也算) 的片, 按「是哪个站写的」分成三类 (``classify_sited``):
        取值站的快照才是证据 (``evidence``); 取值站是 dmm / r18dev 的列冲突 (``conflict``); 别的站只是旁证 (``side``). 都带它们在 r18dev 里的牌子."""
        spellings = await repo.raw_name_spellings(kind, {match_key(n) for n in candidates})
        found = await repo.films_with_sited_raw_names(
            kind, sorted({sp for group in spellings.values() for sp in group})
        )
        out = RawEvidence()
        for name in sorted(candidates):
            target = target_of.get(name)
            for spelling in sorted(spellings.get(match_key(name), ())):
                for row in found.get(spelling, ()):
                    verdict = classify_sited(row, name, target)
                    if verdict is None:
                        continue
                    raw = RawFilm(row.ref, row.current, await lookup.brand_id(kind, row.ref), row.spelling)
                    if verdict == "evidence":
                        out.evidence.setdefault(name, []).append(raw)
                    elif verdict == "conflict":
                        out.conflict.setdefault(name, []).append(raw)
                    else:
                        out.side.setdefault(name, []).append((row.site, raw))
        return out

    # 名字比对直接写出的名字级规则也核对原始快照: 有片的某个站点快照里写着这个来源名、而它在 r18dev 里属于别的牌子的, 不写规则, 改成逐片处理.
    # 证据只看这部片这个字段实际取值的那个站 (``field_sources``) 的快照: 母公司、发行方、没被采用的旧 NFO 不算 (只列旁证); 取值站是 dmm / r18dev 的冲突交人看.
    guard_names = [n for n in plan.rules if match_key(n) not in excluded]
    guard_raw = await raw_evidence_of(guard_names, {n: r.target for n, r in plan.rules.items()})
    planned_rules = dict(plan.rules)
    guarded = guard_rules_by_raw(plan, guard_raw.evidence)
    # 规则本身保留 (刮削核对牌子已把别家的片挡在规则外): 守卫只让这个名字下的片逐片处理, 不整体改名 / 并入实体.
    retained = {g.name: planned_rules[g.name] for g in guarded}
    for item in guarded:
        if item.name in in_use and item.name not in manual:
            reasons[item.name] = UnmappedReason.MULTIPLE  # 名字对应多个牌子: 交给按片反查逐片认

    names = [
        name
        for name, reason in reasons.items()
        if reason in (UnmappedReason.NONE, UnmappedReason.MULTIPLE) and match_key(name) not in excluded
    ]
    films_of = await repo.films_by_scalar_names(kind, names)
    films = {name: [(ref, await lookup.brand_id(kind, ref)) for ref in refs] for name, refs in sorted(films_of.items())}
    rule_names = [
        n
        for n, (_t, evidence) in existing_auto.items()
        if isinstance((evidence or {}).get("by_film"), dict) and match_key(n) not in excluded
    ]
    candidates = sorted({*names, *rule_names, *(g.name for g in guarded)})
    generic = {n for n in candidates if match_key(n) in derived.generic}
    # 名字级规则的证据也看原始快照 (含旧 NFO): 这个字段出现过这个来源名 (按比对键, 同键不同写法也算) 的片在 r18dev 里属于哪个牌子.
    targets_now = {
        **{n: t for n, (t, _e) in existing_auto.items() if t},
        **{n: r.target for n, r in plan.rules.items()},
    }
    raw = await raw_evidence_of(candidates, targets_now)
    raw_films = raw.evidence
    by_film = plan_by_film(
        plan,
        reasons,
        films,
        exclude=exclude,
        existing=existing_auto,
        present=in_use,
        entity_names=entities,
        generic=generic,
        raw_films=raw_films,
        guarded={g.name: g.owner for g in guarded},
    )

    # 要重刮的片 (快照编号和现查的不一致, 重刮会变): 只列出来, 不写片级改动、不进下面的复核. 守卫和规则判断已按快照里的编号做 (不整体改名、不改规则);
    # 重刮之前再按快照编号写片级结论, 重刮之后片按新编号套规则, 旧结论会把它改回去.
    def held(metadata_id: int) -> bool:
        compare = lookup.compare_of(kind, metadata_id)
        return compare is not None and not compare.r18_sourced and needs_rescrape(plan, compare)

    # (fork, A-08) DMM 页写的名字认得出是某一个牌子时, 这部片按它, r18dev 的牌子编号盖不过它 (AEG-003: DMM 写
    # バミューダ/妄想族, r18dev 记 Prestige).
    ruled = {m for m, *_ in await repo.film_rule_states(kind)}
    official: dict[int, int] = {}
    dmm_spellings = await repo.film_raw_spellings(
        kind, ruled | {c.metadata_id for c in by_film.film_changes}, site=SiteName.DMM.value
    )
    for metadata_id, spellings in dmm_spellings.items():
        owners = {index for spelling in spellings for index in plan.owners_of(spelling)}
        if len(owners) == 1:
            official[metadata_id] = owners.pop()

    kept_changes: list[FilmChange] = []
    for change in by_film.film_changes:
        if (own := official.get(change.metadata_id)) is not None and plan.brand_for_ids(change.ids) != own:
            out_name = change.old
            by_film.conflicts[:] = [
                replace(c, moved=max(0, c.moved - 1)) if out_name in (c.name, c.target) else c
                for c in by_film.conflicts
            ]
        elif held(change.metadata_id):
            by_film.conflicts[:] = [
                replace(c, moved=max(0, c.moved - 1)) if change.old in (c.name, c.target) else c
                for c in by_film.conflicts
            ]
        else:
            kept_changes.append(change)
    by_film.film_changes[:] = kept_changes
    # 已有的逐片结论每次同步都重新核对: r18dev 更正了这部片的牌子之后, 结论跟着改 (片改成新牌子的显示名), 不一直锁住旧判断.
    changed = {c.metadata_id for c in by_film.film_changes}
    reverted = {index for index, _brand in plan.reverted_brands}
    for metadata_id, number, year, current, target in await repo.film_rule_states(kind):
        if metadata_id in changed or current != target or match_key(target) in excluded:
            continue  # 已有改动 / 值已被别处改过 (用户或别的规则) / 目标写法在排除名单里: 不碰
        found = await lookup.brand_id(kind, FilmRef(metadata_id, number, year))
        if held(metadata_id):
            continue  # 要重刮的片: 只列出来, 不动它的结论
        index = plan.brand_index(found.brand_id) if found.in_r18 and found.brand_id is not None else None
        index = official.get(metadata_id, index)  # 以前写下的逐片结论和 DMM 页对不上的, 改回 DMM 的牌子
        display = plan.display_of(index) if index is not None and index not in reverted else None
        if index is not None and display is not None and display != target:
            by_film.film_changes.append(FilmChange(metadata_id, number, target, display, plan.brand_of(index).ids))
    # (fork) 目标是复合名 (品牌/上级) 且拆完与来源名同键 (发行商比品牌, 片商比上级) 的: 这个名字已经是拆好的写法, 不写规则、不改名、不写逐片结论.
    lexicon = await repo.maker_lexicon(fresh=True)
    field_name = MetadataField.STUDIO if kind == FacetKind.STUDIO else MetadataField.PUBLISHER

    def brand_names(ids: Sequence[int]) -> tuple[str, ...]:
        """这些 r18dev 行所属牌子的全部名字 (日文 / 英文); 认不出牌子时为空."""
        for row_id in ids:
            index = plan.brand_index(row_id)
            if index is not None:
                return plan.brand_of(index).names()
        return ()

    def settled(source: str, target: str, ids: Sequence[int]) -> bool:
        return composite_roundtrip(lexicon, field_name, source, target, brand_names(ids))

    for rules_map in (plan.rules, by_film.rules, by_film.extra_rules, by_film.retained_rules, retained):
        for name in [n for n, r in rules_map.items() if settled(n, r.target, r.ids)]:
            del rules_map[name]
    by_film.film_changes[:] = [c for c in by_film.film_changes if not settled(c.old, c.new, c.ids)]
    # 最终要写 (或保留) 的名字级规则: 取值站是 dmm / r18dev 的快照和 r18dev 对不上的片交人看 (不挡规则、不改片); 别的站的不一致只是旁证, 单独列.
    final_rules: dict[str, tuple[str, Sequence[int]]] = {
        **{n: (r.target, r.ids) for n, r in plan.rules.items()},
        **{n: (r.target, r.ids) for n, r in by_film.all_rules().items()},
        **{n: (r.target, r.ids) for n, r in retained.items()},
        **{n: (r.target, r.ids) for n, r in by_film.retained_rules.items()},
    }
    side_sources = {n: [*raw.side.get(n, []), *guard_raw.side.get(n, [])] for n in final_rules}
    conflict_sources = {n: [*raw.conflict.get(n, []), *guard_raw.conflict.get(n, [])] for n in final_rules}
    for conflict in data_conflicts(plan, final_rules, conflict_sources):
        if not any(c.name == conflict.name for c in by_film.conflicts):
            by_film.conflicts.append(conflict)
    mismatches = sorted(
        (
            SnapshotMismatch(c.ref.metadata_id, c.ref.number, c.snapshot_id, c.live_id, c.r18_sourced)
            for c in lookup.compares(kind)
            if c.live_id is not None and needs_rescrape(plan, c)
        ),
        key=lambda m: (m.number, m.snapshot_id, m.metadata_id),
    )
    # (fork) 名字比对认得、只是没有可用英文名的; 名字比对没认出来的 (在 reasons 里) 和排除名单里的不重复算.
    recognised = [n for n in in_use if n not in reasons and match_key(n) not in excluded]
    return KindAnalysis(
        kept_japanese=kept_japanese_names(plan, recognised, order, manual),
        plan=plan,
        in_use=in_use,
        reasons=reasons,
        by_film=by_film,
        existing=auto,
        entities=entities,
        guarded=guarded,
        retained=retained,
        side=side_disagreements(plan, final_rules, side_sources),
        snapshot_mismatches=mismatches,
    )


@dataclass(frozen=True, slots=True)
class UnmappedItem:
    name: str
    count: int
    reason: UnmappedReason
    by_film: ByFilmStats | None = None


async def unmapped_report(
    repo: Repository,
    db: R18Database,
    kind: FacetKind,
    order: list[NameSource],
    exclude: Collection[str] = (),
    stamp: str | None = None,
) -> list[UnmappedItem]:
    """库里在用的名字里 r18dev 没有对应、对应不唯一或按片也认不回的, 以及 (fork) 该用英文名却只能保持日文的
    (``kept_japanese_names``): 名字、影片数、原因、按片统计; 影片多的在前.
    ``stamp`` 是 r18dev 数据包的导入时间, 孪生与泛称按它缓存."""
    analysis = await analyze_kind(repo, db, FilmBrandLookup(db), kind, order, exclude, stamp)
    items = [
        UnmappedItem(name, analysis.in_use[name], reason, analysis.by_film.stats.get(name))
        for name, reason in analysis.unmapped().items()
    ]
    items.extend(UnmappedItem(name, analysis.in_use[name], reason) for name, reason in analysis.kept_japanese.items())
    return sorted(items, key=lambda i: (-i.count, i.name))


async def unmapped_names(
    repo: Repository,
    db: R18Database,
    kind: FacetKind,
    order: list[NameSource],
    exclude: Collection[str] = (),
    stamp: str | None = None,
) -> list[tuple[str, int, UnmappedReason]]:
    """``unmapped_report`` 只要 (名字, 影片数, 原因)."""
    return [(i.name, i.count, i.reason) for i in await unmapped_report(repo, db, kind, order, exclude, stamp)]


def excludes(config: FacetNamesConfig) -> dict[FacetKind, list[str]]:
    return {FacetKind.STUDIO: list(config.exclude.studio), FacetKind.PUBLISHER: list(config.exclude.publisher)}


def refusal(kind: FacetKind, rows_read: int, existing: int, removed: int) -> str | None:
    """要删自动规则但数据不可信时的拒绝原因; 没有要删的规则就不拒绝."""
    if removed == 0:
        return None
    if rows_read == 0:
        return f"{enum_text(kind)}: r18dev 读到 0 行, 却要删 {removed} 条自动规则, 拒绝执行 (数据包为空或表被清空?)"
    if removed > REFUSE_REMOVED_MIN and removed > existing * REFUSE_REMOVED_RATIO:
        return (
            f"{enum_text(kind)}: 要删 {removed} 条自动规则 (现有 {existing} 条), 超过 {int(REFUSE_REMOVED_RATIO * 100)}% 且超过"
            f" {REFUSE_REMOVED_MIN} 条, 拒绝执行 (r18dev 数据包不完整?); 确认无误后请先在 r18dev 里补全数据"
        )
    return None


class FacetNamesSyncHandler(TaskHandler[FacetNamesSyncPayload, FacetNamesSyncResult]):
    def __init__(
        self,
        repo: Repository,
        hot: HotSettings,
        *,
        r18_db: R18Database | None,
        state_dir: Path | None = None,
        hot_source: HotSource | None = None,
    ) -> None:
        super().__init__(payload_t=FacetNamesSyncPayload, result_t=FacetNamesSyncResult)
        self._repo = repo
        self._hot = hot
        self._r18_db = r18_db
        self._state_dir = state_dir
        self._hot_source = hot_source

    async def handle(self, payload: FacetNamesSyncPayload) -> TaskResult[FacetNamesSyncResult]:
        hot = self._hot_source.hot() if self._hot_source is not None else self._hot
        result = FacetNamesSyncResult(dry_run=payload.dry_run)
        if payload.revert_task_id is not None:
            # 撤回一次同步: 不需要 r18dev, 设置里关了同步也能撤回 (撤回本身不改设置).
            try:
                result.revert = await revert_sync(
                    self._repo, payload.revert_task_id, dry_run=payload.dry_run, backup=self._backup
                )
            except RevertError as exc:
                logger.warning("facet names revert refused", task_id=payload.revert_task_id, reason=str(exc))
                return TaskResult(success=False, result=result, error=str(exc))
            return TaskResult(success=True, result=result)
        if not hot.facet_names.enabled:
            logger.info("facet names sync skipped: facet_names.enabled is off")
            result.skipped = "disabled"
            return TaskResult(success=True, result=result)
        if self._r18_db is None:
            logger.info("facet names sync skipped: r18dev is not configured")
            result.skipped = "r18_unavailable"
            return TaskResult(success=True, result=result)

        stamp, stamp_basis = await resolve_imported_at(self._r18_db, self._state_dir, persist=not payload.dry_run)
        version = code_version()
        order_of = orders(hot.facet_names)
        exclude_of = excludes(hot.facet_names)
        lookup = FilmBrandLookup(self._r18_db)  # 同一部片只查一次, 片商与厂牌两类共用
        analyses: dict[FacetKind, KindAnalysis] = {}
        diffs: dict[FacetKind, RuleDiff] = {}
        desired: dict[FacetKind, dict[str, tuple[str, dict[str, object]]]] = {}
        entities0: dict[FacetKind, dict[str, tuple[int, int]]] = {}
        for index, kind in enumerate(NAME_KINDS):
            await self.report_progress(index, 4, f"{kind}: 计算规则")
            analysis = await analyze_kind(
                self._repo, self._r18_db, lookup, kind, order_of[kind], exclude_of[kind], stamp
            )
            analyses[kind] = analysis
            existing = analysis.existing
            wanted = _desired(analysis.plan, stamp=stamp, stamp_basis=stamp_basis, version=version)
            # 按片写的名字级规则: 依据多一项 by_film.
            for name, by_film_rule in {**analysis.by_film.all_rules(), **analysis.by_film.retained_rules}.items():
                kept_by_guard = analysis.retained.get(name)
                if kept_by_guard is not None and kept_by_guard.target != by_film_rule.target:
                    # 守卫保留的规则优先: 按片阶段绝不能把名字级规则改指别家 (两家会被并成一个名字).
                    logger.warning(
                        "facet names sync: by-film rule would retarget a guard-kept rule, ignored",
                        kind=str(kind),
                        name=name,
                        kept=kept_by_guard.target,
                        by_film=by_film_rule.target,
                    )
                    continue
                evidence = _evidence(
                    kind,
                    by_film_rule.ids,
                    stamp=stamp,
                    stamp_basis=stamp_basis,
                    version=version,
                    twin=by_film_rule.twin,
                    fallback=by_film_rule.fallback,
                    basis=by_film_rule.basis,
                    votes=by_film_rule.votes,
                )
                if by_film_rule.counts:
                    evidence["by_film"] = by_film_rule.by_film()
                if by_film_rule.contested_with:
                    evidence["contested_with"] = list(by_film_rule.contested_with)
                wanted[name] = (by_film_rule.target, evidence)
            # 显示名来自手动规则却属于别的牌子的牌子, 以及已有按片规则遇到指向别的牌子的片: 不新写规则, 已有的自动规则行原样保留.
            for name, planned in analysis.retained.items():
                wanted.setdefault(
                    name,
                    (
                        planned.target,
                        _evidence(
                            kind,
                            planned.ids,
                            stamp=stamp,
                            stamp_basis=stamp_basis,
                            version=version,
                            twin=planned.twin,
                            fallback=planned.fallback,
                            basis=planned.basis,
                            votes=planned.votes,
                        ),
                    ),
                )
            keep = [
                *analysis.plan.preserve,
                *(c.name for c in analysis.by_film.conflicts if c.keep_rule),
                *analysis.by_film.raw_kept,
            ]
            # 撤回过的牌子: 依据里的 r18dev id 落在这些牌子上的已有规则一律原样保留 (不动规则).
            reverted_ids = {i for _index, brand in analysis.plan.reverted_brands for i in brand.ids}
            keep.extend(name for name, (_target, ev) in existing.items() if reverted_ids & set(_rule_ids(ev)))
            for name in keep:
                kept = existing.get(name)
                if kept is not None and kept[0] is not None and name not in wanted:
                    wanted[name] = (kept[0], dict(kept[1] or {}))
            # (fork) 这个拉丁写法在别的站快照里还写给了别的牌子的片 = 写法对应不止一个牌子, 规则只按牌子编号套用.
            for item in analysis.side:
                if item.name in wanted and unicodedata.normalize("NFKC", item.name).isascii():
                    wanted[item.name][1]["ids_only"] = True
            desired[kind] = wanted
            diffs[kind] = diff_rules(existing, wanted)
            entities0[kind] = await self._repo.scalar_entity_counts(kind)

        result.refused = [
            reason
            for kind in NAME_KINDS
            if (
                reason := refusal(
                    kind, analyses[kind].plan.rows_read, len(analyses[kind].existing), len(diffs[kind].removed)
                )
            )
        ]
        ops: dict[FacetKind, list[_Op]] = {k: _entity_ops(analyses[k].rules(), entities0[k]) for k in NAME_KINDS}
        done: dict[FacetKind, list[FacetNamesChange]] = {}
        film_done: dict[FacetKind, list[FilmChange]] = {}
        film_rules: dict[FacetKind, int] = dict.fromkeys(NAME_KINDS, 0)
        rejected: dict[FacetKind, list[FacetNamesRejected]] = {k: [] for k in NAME_KINDS}
        still: dict[FacetKind, list[FacetNamesMultiple]] = {k: [] for k in NAME_KINDS}

        if result.refused and not payload.dry_run:
            logger.warning("facet names sync refused", reasons=result.refused)
            await self._fill(result, analyses, diffs, desired, entities0, {}, {}, {}, rejected, still, applied=False)
            return TaskResult(success=False, result=result, error="; ".join(result.refused))

        if not payload.dry_run:
            # 备份先于任何写入: 备份不成功规则表与库都不动. 片级改动也算有改动.
            has_changes = any(ops.values()) or any(a.by_film.film_changes for a in analyses.values())
            if has_changes and await self._backup() is False:
                reason = "数据库备份失败, 规则与库里的名字都没有改动"
                result.refused = [reason]
                await self._fill(
                    result, analyses, diffs, desired, entities0, {}, {}, {}, rejected, still, applied=False
                )
                return TaskResult(success=False, result=result, error=reason)
            await self.report_progress(2, 4, "写规则")
            for kind in NAME_KINDS:
                await self._repo.replace_auto_rules(kind, desired[kind], task_id=get_task_id())
            await self.report_progress(3, 4, "改库里的名字")
            for kind in NAME_KINDS:
                # 备份与写规则期间刮削可能新建了显示名的实体, 按现在的实体表重算再改.
                fresh = _entity_ops(analyses[kind].rules(), await self._repo.scalar_entity_counts(kind))
                done[kind], rejected[kind] = await self._apply_ops(kind, fresh)
                film_done[kind], film_rejected = await self._apply_film_changes(
                    kind, analyses[kind].by_film.film_changes
                )
                rejected[kind].extend(film_rejected)
                # 逐片结论存起来 (影片 + 字段 + 来源名 → 显示名): 重刮把站点原样的写法写回来时刮削写入照这条改回去; 绝不是名字级规则.
                # 结果里的条数是实际新增或改动的行数 (``upsert_film_rules`` 的返回值), 不是片数.
                # (fork) 用户锁住而没改的片也记结论: 分类页的「锁住未改」据此列出来, 重刮不会写进锁住的字段 (A-18)
                locked = await self._repo.user_locked_films(
                    kind, [c.metadata_id for c in analyses[kind].by_film.film_changes]
                )
                held = [c for c in analyses[kind].by_film.film_changes if c.metadata_id in locked]
                film_rules[kind] = await self._repo.upsert_film_rules(
                    kind, await self._film_rule_items(kind, [*film_done[kind], *held]), task_id=get_task_id()
                )
                still[kind] = await self._still_multiple(kind, analyses[kind].rules())
        else:
            for kind in NAME_KINDS:
                done[kind] = _changes(ops[kind])
                film_done[kind] = list(analyses[kind].by_film.film_changes)
                # 预演: 按同一个 (片, 来源名) 集合预算要写的结论条数 (不看库里已有哪些, 只是预计, 真跑可能比预演多).
                film_rules[kind] = len(await self._film_rule_items(kind, film_done[kind]))
                for change in done[kind]:
                    logger.info(
                        "facet names sync: planned change (dry run)",
                        kind=str(kind),
                        old=change.old,
                        new=change.new,
                        films=change.films,
                        action=change.action,
                    )
                for film in film_done[kind]:
                    logger.info(
                        "facet names sync: planned film change (dry run)",
                        kind=str(kind),
                        number=film.number,
                        old=film.old,
                        new=film.new,
                    )

        await self._fill(result, analyses, diffs, desired, entities0, done, film_done, film_rules, rejected, still)
        logger.info(
            "facet names sync done",
            dry_run=payload.dry_run,
            studio=result.studio.model_dump(exclude={"changes", "film_change_items"}),
            publisher=result.publisher.model_dump(exclude={"changes", "film_change_items"}),
        )
        refused_total = sum(len(v) for v in rejected.values())
        if refused_total:
            for kind in NAME_KINDS:
                for item in rejected[kind]:
                    logger.warning("facet names sync rejected", kind=str(kind), old=item.old, new=item.new)
            return TaskResult(
                success=False,
                result=result,
                error=f"{refused_total} 个名字没能改名或并入 (已保持原名, 重跑会再试), 详见结果",
            )
        return TaskResult(success=True, result=result)

    async def _fill(
        self,
        result: FacetNamesSyncResult,
        analyses: Mapping[FacetKind, KindAnalysis],
        diffs: Mapping[FacetKind, RuleDiff],
        desired: Mapping[FacetKind, Mapping[str, object]],
        entities: Mapping[FacetKind, Mapping[str, tuple[int, int]]],
        done: Mapping[FacetKind, list[FacetNamesChange]],
        film_done: Mapping[FacetKind, list[FilmChange]],
        film_rules: Mapping[FacetKind, int],
        rejected: Mapping[FacetKind, list[FacetNamesRejected]],
        still: Mapping[FacetKind, list[FacetNamesMultiple]],
        *,
        applied: bool = True,
    ) -> None:
        """``applied`` 为假 (拒绝执行或备份失败) 时规则一条也没写, 规则的增改删数置 0 (计划数只在预演里给)."""
        for kind in NAME_KINDS:
            outcome = await self._summarize(
                kind,
                analyses[kind],
                diffs[kind],
                desired[kind],
                done.get(kind, []),
                film_done.get(kind, []),
                film_rules.get(kind, 0),
                rejected[kind],
                still[kind],
            )
            if not applied:
                outcome.rules_added = outcome.rules_changed = outcome.rules_removed = outcome.rules_stamped = 0
                outcome.by_film_rules = 0
                outcome.by_film_rule_items = []
                outcome.extra_rules = 0
                outcome.extra_rule_items = []
            outcome.removed_targets_in_use = _removed_targets(diffs[kind], analyses[kind].existing, entities[kind])[
                :FACET_NAMES_SAMPLE_LIMIT
            ]
            setattr(result, str(kind), outcome)

    async def _summarize(
        self,
        kind: FacetKind,
        analysis: KindAnalysis,
        diff: RuleDiff,
        desired: Mapping[str, object],
        changes: list[FacetNamesChange],
        film_changes: list[FilmChange],
        film_rules: int,
        rejected: list[FacetNamesRejected],
        still: list[FacetNamesMultiple],
    ) -> FacetNamesKindOutcome:
        plan = analysis.plan
        reasons = analysis.unmapped()
        by_film = analysis.by_film
        written = {*diff.added, *diff.changed}
        rule_items = [
            FacetNamesByFilmRule(
                name=name,
                target=rule.target,
                films=rule.counts.get("films", 0),
                resolved=rule.counts.get("resolved", 0),
                not_in_r18=rule.counts.get("not_in_r18", 0),
                no_brand=rule.counts.get("no_brand", 0),
                contested_with=list(rule.contested_with),
                twins=list(rule.ids) if rule.twin else [],
                display_fallback=(
                    FacetNamesFallbackEvidence(
                        wanted=rule.fallback.wanted,
                        used=rule.fallback.used,
                        contested_with=list(rule.fallback.contested_with),
                    )
                    if rule.fallback is not None
                    else None
                ),
            )
            for name, rule in sorted(by_film.rules.items())
            if name in written and rule.counts
        ]
        extra_items = [
            FacetNamesExtraRule(name=name, target=rule.target, contested_with=list(rule.contested_with))
            for name, rule in sorted(by_film.extra_rules.items())
            if name in written
        ]
        library_keys = {match_key(n) for n in (*analysis.in_use, *analysis.entities)}
        twin_items = [
            FacetNamesTwin(names=list(brand.names()), ids=list(brand.ids), display=plan.display_of(index))
            for index, brand in plan.twin_brands()
            if any(match_key(n) in library_keys for n in brand.names())
        ]
        fallback_items = [
            FacetNamesDisplayFallback(
                names=list(brand.names()),
                display=plan.display_of(index) or "",
                wanted=fallback.wanted,
                used=fallback.used,
                wanted_name=brand.name_en if fallback.wanted == "en" else brand.name_ja,
                contested_with=list(fallback.contested_with),
            )
            for index, brand, fallback in plan.fallback_brands()
            if any(match_key(n) in library_keys for n in brand.names())
        ]
        manual_brands = [
            FacetNamesManualBrand(names=list(b.names), display=b.display, conflict=b.conflict)
            for b in plan.manual_brands
        ]
        display_changes = [
            FacetNamesDisplayChange(
                names=list(c.names),
                old=c.old,
                new=c.new,
                leader=c.leader,
                basis=c.basis,
                votes=dict(c.votes),
                held=c.held,
            )
            for c in plan.display_changes
        ]
        raw_guarded = [
            FacetNamesRawGuarded(
                name=g.name,
                target=g.target,
                others=list(g.others),
                films=g.films,
                samples=list(g.samples),
                moved=sum(1 for f in film_changes if f.number in g.numbers and f.old in (g.name, g.target)),
            )
            for g in analysis.guarded
        ]
        side_items = [
            FacetNamesSideEvidence(name=i.name, target=i.target, site=i.site, films=i.films, samples=list(i.samples))
            for i in analysis.side
        ]
        reverted_skip = [
            FacetNamesRevertedSkip(names=list(b.names()), ids=list(b.ids)) for _i, b in plan.reverted_brands
        ]

        def brand_shown(brand_id: int) -> str | None:
            """牌子的显示名; 没有显示名 (被跳过、争用) 的用它的第一个名字; 现在的数据包里认不出来为空."""
            index = plan.brand_index(brand_id)
            if index is None:
                return None
            return plan.display_of(index) or (plan.brand_of(index).names() or (None,))[0]

        mismatch_items = [
            FacetNamesSnapshotMismatch(
                metadata_id=m.metadata_id,
                number=m.number,
                snapshot_id=m.snapshot_id,
                snapshot_brand=brand_shown(m.snapshot_id),
                live_id=m.live_id,
                live_brand=brand_shown(m.live_id),
                r18_sourced=m.r18_sourced,
            )
            for m in analysis.snapshot_mismatches
        ]
        conflicts = [
            FacetNamesByFilmConflict(
                name=c.name,
                target=c.target,
                others=list(c.others),
                films=c.films,
                contested=c.contested,
                samples=list(c.samples),
                rule_removed=not c.keep_rule,
                moved=c.moved,
                suspect=c.suspect,
                own_films=c.own_films,
            )
            for c in sorted(by_film.conflicts, key=lambda c: not c.suspect)  # 规则牌子可能有误的排最前面
        ]
        return FacetNamesKindOutcome(
            brands=plan.brands,
            skipped_brands=plan.skipped_brands,
            rules_wanted=len(desired),
            rules_added=len(diff.added),
            rules_changed=len(diff.changed),
            rules_removed=len(diff.removed),
            rules_stamped=len(diff.stamped),
            display_changes=display_changes[:FACET_NAMES_SAMPLE_LIMIT],
            display_changes_total=len(display_changes),
            raw_guarded=raw_guarded[:FACET_NAMES_SAMPLE_LIMIT],
            raw_guarded_total=len(raw_guarded),
            side_evidence=side_items[:FACET_NAMES_SAMPLE_LIMIT],
            side_evidence_total=len(side_items),
            reverted_skip=reverted_skip[:FACET_NAMES_SAMPLE_LIMIT],
            reverted_skip_total=len(reverted_skip),
            unmapped_reverted_skip=sum(1 for r in reasons.values() if r is UnmappedReason.REVERTED_SKIP),
            entities_renamed=sum(1 for c in changes if c.action == "rename"),
            entities_merged=sum(1 for c in changes if c.action == "merge"),
            films_changed=sum(c.films for c in changes) + len(film_changes),
            kept_japanese=analysis.kept_japanese_total(),  # (fork)
            unmapped=len(reasons),
            unmapped_multiple=sum(1 for r in reasons.values() if r is UnmappedReason.MULTIPLE),
            unmapped_manual_conflict=sum(1 for r in reasons.values() if r is UnmappedReason.MANUAL_CONFLICT),
            unmapped_not_in_r18=sum(1 for r in reasons.values() if r is UnmappedReason.NOT_IN_R18),
            unmapped_no_brand_in_r18=sum(1 for r in reasons.values() if r is UnmappedReason.NO_BRAND_IN_R18),
            unmapped_contested_in_library=sum(1 for r in reasons.values() if r is UnmappedReason.CONTESTED_IN_LIBRARY),
            unmapped_split=sum(1 for r in reasons.values() if r is UnmappedReason.SPLIT),
            unmapped_by_film_conflict=sum(1 for r in reasons.values() if r is UnmappedReason.BY_FILM_CONFLICT),
            unmapped_owner_mismatch=sum(1 for r in reasons.values() if r is UnmappedReason.OWNER_MISMATCH),
            by_film_rules=len(rule_items),
            by_film_rule_items=rule_items[:FACET_NAMES_SAMPLE_LIMIT],
            extra_rules=len(extra_items),
            extra_rule_items=extra_items[:FACET_NAMES_SAMPLE_LIMIT],
            twin_brands=twin_items[:FACET_NAMES_SAMPLE_LIMIT],
            twin_brands_total=len(twin_items),
            display_fallbacks=fallback_items[:FACET_NAMES_SAMPLE_LIMIT],
            display_fallbacks_total=len(fallback_items),
            film_changes=len(film_changes),
            film_rules=film_rules,
            snapshot_mismatches=mismatch_items[:FACET_NAMES_SAMPLE_LIMIT],
            snapshot_mismatches_total=len(mismatch_items),
            film_change_items=[
                FacetNamesFilmChange(number=f.number, old=f.old, new=f.new)
                for f in film_changes[:FACET_NAMES_SAMPLE_LIMIT]
            ],
            by_film_conflicts=conflicts[:FACET_NAMES_SAMPLE_LIMIT],
            by_film_conflicts_total=len(conflicts),
            changes=changes[:FACET_NAMES_SAMPLE_LIMIT],
            truncated=len(changes) > FACET_NAMES_SAMPLE_LIMIT,
            rejected=len(rejected),
            rejected_items=rejected[:FACET_NAMES_SAMPLE_LIMIT],
            still_multiple=still[:FACET_NAMES_SAMPLE_LIMIT],
            still_multiple_total=len(still),
            manual_display=manual_brands[:FACET_NAMES_SAMPLE_LIMIT],
            manual_display_total=len(manual_brands),
        )

    async def _film_rule_items(self, kind: FacetKind, changes: Sequence[FilmChange]) -> list[tuple[int, str, str]]:
        """这些片级改动要记的逐片结论 (影片 id, 来源名, 显示名): 来源名是改前的名字加这部片各站原始快照里写过的写法 (重刮写回来的是它).
        真跑与预演共用, 预演的条数预算与真跑写的是同一个集合."""
        spellings = await self._repo.film_raw_spellings(kind, {c.metadata_id for c in changes})
        return sorted(
            {
                (c.metadata_id, source, c.new)
                for c in changes
                for source in {c.old, *spellings.get(c.metadata_id, ())}
                if source != c.new
            }
        )

    async def _backup(self) -> Path | bool | None:
        """做数据库在线备份. 没有数据目录 (精简构造) 时跳过返回 ``None``; 做了返回路径; 失败返回 ``False``."""
        if self._state_dir is None:
            return None
        try:
            path = await asyncio.to_thread(
                backup_sqlite_database,
                self._state_dir / DB_FILENAME,
                dest_dir=self._state_dir / BACKUP_DIRNAME / _BACKUP_SUBDIR,
                keep=_BACKUP_KEEP,
                label="facet-names",
            )
        except Exception:
            logger.error("facet names sync backup failed", exc_info=True)
            return False
        return path if path is not None else False

    async def _apply_ops(
        self, kind: FacetKind, ops: list[_Op]
    ) -> tuple[list[FacetNamesChange], list[FacetNamesRejected]]:
        """逐个改名 / 并入, 每次一个 lineage 范围 (已提交的都有第二层记录). 被拒绝的记下原因, 不影响后面的."""
        done: list[FacetNamesChange] = []
        rejected: list[FacetNamesRejected] = []
        for op in ops:
            target_id = op.target_entity
            for name, entity_id, films in op.sources:
                action: Literal["rename", "merge"]
                try:
                    if target_id is None:
                        try:
                            await self._rename(kind, entity_id, op.target)
                            target_id = entity_id
                            action = "rename"
                        except ValueError:
                            # 显示名刚被并发创建了实体 (名称已存在): 按显示名重新取实体, 改成并入.
                            found = (await self._repo.scalar_entity_counts(kind)).get(op.target)
                            if found is None or found[0] == entity_id:
                                raise
                            target_id = found[0]
                            await self._merge(kind, target_id, entity_id, op.target)
                            action = "merge"
                    else:
                        await self._merge(kind, target_id, entity_id, op.target)
                        action = "merge"
                except ValueError as exc:
                    logger.warning(
                        "facet names sync: entity change refused",
                        kind=str(kind),
                        old=name,
                        new=op.target,
                        exc_info=True,
                    )
                    rejected.append(FacetNamesRejected(old=name, new=op.target, reason=str(exc)))
                    continue
                logger.info(
                    "facet names sync: entity changed",
                    kind=str(kind),
                    old=name,
                    new=op.target,
                    films=films,
                    action=action,
                )
                done.append(FacetNamesChange(old=name, new=op.target, films=films, action=action))
        return done, rejected

    async def _apply_film_changes(
        self, kind: FacetKind, changes: list[FilmChange]
    ) -> tuple[list[FilmChange], list[FacetNamesRejected]]:
        """片级改动: 每部片一个 lineage 范围 (记前后值). 这部片的名字已不是旧名 (备份期间被别处改了) 的不覆盖, 记为被拒绝.
        改完把没有影片在用的旧名字实体清掉 (判定与孤儿清理同一套, 收藏过的、在规则里的留着)."""
        done: list[FilmChange] = []
        rejected: list[FacetNamesRejected] = []
        for change in changes:
            async with lineage_write(
                "facet_names", decided_by="system", note=f"{kind} → {change.new} ({change.number})"
            ):
                changed = await self._repo.set_film_scalar_name(kind, change.metadata_id, change.old, change.new)
            if not changed:
                logger.warning(
                    "facet names sync: film change refused", kind=str(kind), number=change.number, old=change.old
                )
                locked = await self._repo.user_locked_films(kind, [change.metadata_id])
                why = "这一字段被你锁住 (分类页「锁住未改」可确认强改)" if locked else f"名字已不是「{change.old}」"
                rejected.append(
                    FacetNamesRejected(old=change.old, new=change.new, reason=f"{change.number} 的{why}, 保持现状")
                )
                continue
            logger.info(
                "facet names sync: film changed",
                kind=str(kind),
                number=change.number,
                old=change.old,
                new=change.new,
            )
            done.append(change)
        if done:
            await self._repo.delete_unused_scalar_entities(kind, {c.old for c in done})
        return done, rejected

    async def _rename(self, kind: FacetKind, entity_id: int, target: str) -> None:
        async with lineage_write("facet_names", decided_by="system", note=f"{kind} → {target}"):
            change = await self._repo.rename_facet_change(kind, entity_id, target, origin="auto")
        if change.item is None:
            raise ValueError("实体已不存在")
        await follow_nfo(self._repo, change, sync_nfo=False, enabled=False)

    async def _merge(self, kind: FacetKind, target_id: int, entity_id: int, target: str) -> None:
        async with lineage_write("facet_names", decided_by="system", note=f"{kind} → {target}"):
            change = await self._repo.merge_facets_change(kind, target_id, [entity_id], origin="auto")
        if change.item is None:
            raise ValueError("合并目标已不存在")
        await follow_nfo(self._repo, change, sync_nfo=False, enabled=False)

    async def _still_multiple(self, kind: FacetKind, rules: Mapping[str, str]) -> list[FacetNamesMultiple]:
        """自检: 同一个显示名 (连同它的自动规则来源名) 在库里是否仍有多个实体."""
        entities = await self._repo.scalar_entity_counts(kind)
        sources: dict[str, list[str]] = defaultdict(list)
        for name, target in rules.items():
            sources[target].append(name)
        out: list[FacetNamesMultiple] = []
        for target, names in sorted(sources.items()):
            present = [n for n in (target, *sorted(names)) if n in entities]
            if len(present) > 1:
                out.append(FacetNamesMultiple(display=target, names=present))
        return out


def _removed_targets(
    diff: RuleDiff,
    existing: Mapping[str, tuple[str | None, dict[str, object] | None]],
    entities: Mapping[str, tuple[int, int]],
) -> list[FacetNamesRemovedTarget]:
    """要删的自动规则里目标在库里仍有实体的: 删规则不会把已改的名字改回去."""
    out: list[FacetNamesRemovedTarget] = []
    for name in diff.removed:
        target = existing[name][0]
        if target is not None and target in entities:
            out.append(FacetNamesRemovedTarget(source=name, target=target, films=entities[target][1]))
    return out
