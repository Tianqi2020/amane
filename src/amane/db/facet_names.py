"""片商 / 厂牌显示名: 按 r18dev 的牌子 (maker_id / label_id) 算出「名字 → 显示名」的单跳 alias. 纯函数, 不碰数据库.

一个牌子的名字集合是 {name_ja, name_en} (空的和重复的去掉). 显示名按设置里的顺序取:
``manual`` 是人手建的 alias (facet_rules 里 origin=manual) 的目标, ``en`` / ``ja`` 是牌子的英文 / 日文名.
牌子里不是显示名的名字各写一条 alias 指向显示名; 对应关系不唯一的一律不处理 (保持原名, 列进未映射):

- 两个牌子各有一个名字的比对键相同 (同一个日文名配不同英文名, 或同一个英文名配不同日文名) 时, 那个名字不当来源;
- 显示名本身对不上唯一的牌子时, 这个牌子整个不处理 (否则两个不同的牌子会被并成一个名字);
- 名字已有手动规则 (任何 action) 的, 不写、不改; 显示名自己有规则 (会形成多跳或被剔除) 的牌子也不处理.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum

from ..utils.name_key import match_key
from .facet_rules import RuleEntry
from .models import FacetKind, FacetRuleAction

#: 片商 / 厂牌各自对应的 r18dev 表.
R18_TABLES: dict[FacetKind, str] = {FacetKind.STUDIO: "derived_maker", FacetKind.PUBLISHER: "derived_label"}


class NameSource(StrEnum):
    """显示名的取值来源, 设置 ``facet_names.studio_order`` / ``publisher_order`` 里按顺序试."""

    MANUAL = "manual"
    EN = "en"
    JA = "ja"


DEFAULT_STUDIO_ORDER: tuple[NameSource, ...] = (NameSource.MANUAL, NameSource.EN, NameSource.JA)
DEFAULT_PUBLISHER_ORDER: tuple[NameSource, ...] = (NameSource.MANUAL, NameSource.JA)


class UnmappedReason(StrEnum):
    NONE = "none"
    """r18dev 里没有这个名字."""
    MULTIPLE = "multiple"
    """名字对应多个牌子 (或所属牌子的显示名对应多个牌子), 对应关系不唯一."""
    MANUAL_CONFLICT = "manual_conflict"
    """所属牌子的显示名来自手动规则, 但这个名字还属于别的牌子 (或显示名自己有手动规则): 不新写规则、不合并, 交人定."""


@dataclass(frozen=True, slots=True)
class R18Row:
    """r18dev 一行 (derived_maker / derived_label)."""

    id: int
    name_ja: str | None
    name_en: str | None


@dataclass(frozen=True, slots=True)
class Brand:
    """一个牌子: 名字写法相同的几行 (同一牌子的重复行) 并在一起."""

    ids: tuple[int, ...]
    name_ja: str | None
    name_en: str | None

    def names(self) -> tuple[str, ...]:
        """名字集合 (空的与重复的去掉), 日文在前."""
        return tuple(dict.fromkeys(n for n in (self.name_ja, self.name_en) if n))


@dataclass(frozen=True, slots=True)
class PlannedRule:
    source: str
    target: str
    ids: tuple[int, ...]
    """规则依据的 r18dev id (同一牌子的几行都列出)."""


@dataclass(frozen=True, slots=True)
class ManualBrand:
    """显示名来自手动规则的牌子 (预演里列给用户看, 因为手动规则可能是迁移前的旧规则或查重自动合并写的)."""

    ids: tuple[int, ...]
    names: tuple[str, ...]
    display: str
    conflict: bool
    """这个牌子不处理 (``manual_conflict``): 显示名的比对键还属于别的牌子, 或显示名自己有手动规则."""


@dataclass
class NamePlan:
    kind: FacetKind
    rules: dict[str, PlannedRule] = field(default_factory=dict)
    brands: int = 0
    skipped_brands: int = 0
    """显示名对不上唯一牌子、或显示名自己有规则而整个不处理的牌子数."""
    contested: dict[str, UnmappedReason] = field(default_factory=dict)
    """对应不唯一而不当来源的名字 (按原写法)."""
    rows_read: int = 0
    """r18dev 读到的行数 (并行前)."""
    displays: set[str] = field(default_factory=set)
    """没被跳过的牌子的显示名 (库里用到它们算认得)."""
    preserve: set[str] = field(default_factory=set)
    """显示名来自手动规则、而其比对键还属于别的牌子的牌子的名字: 不新写规则、不合并, 已有的自动规则行原样保留."""
    manual_brands: list[ManualBrand] = field(default_factory=list)
    """显示名来自手动规则的牌子 (含被判为冲突的), 供预演里给用户看."""
    _owners: dict[str, set[int]] = field(default_factory=dict, repr=False)
    """名字比对键 → 拥有它的牌子序号."""
    _dropped: set[int] = field(default_factory=set, repr=False)
    """整个不处理的牌子序号."""
    _conflicts: set[int] = field(default_factory=set, repr=False)
    """整个不处理、原因要人定 (显示名来自手动规则却属于别的牌子, 或显示名自己有手动规则) 的牌子序号, 是 ``_dropped`` 的子集."""
    _manual_targets: set[str] = field(default_factory=set, repr=False)
    """手动规则的目标名 (库里用到它们算认得)."""
    _brands: list[Brand] = field(default_factory=list, repr=False)

    def classify(self, name: str, manual: Mapping[str, RuleEntry]) -> UnmappedReason | None:
        """库里一个名字的归属: ``None`` 表示认得 (有唯一的牌子、已有手动规则、是手动规则的目标或没被跳过的牌子的显示名);
        否则返回原因."""
        if name in manual or name in self._manual_targets or name in self.displays:
            return None
        owners = self._owners.get(match_key(name), set())
        if len(owners) > 1:
            return UnmappedReason.MULTIPLE
        if not owners:
            return UnmappedReason.NONE
        # 只有一个牌子拥有这个比对键: 写法完全相同或只差全半角 / 标点的写法都算这个牌子的名字.
        (index,) = owners
        if index in self._conflicts:
            return UnmappedReason.MANUAL_CONFLICT
        if index in self._dropped:
            return UnmappedReason.MULTIPLE
        return None


def _key(name: str | None) -> str | None:
    return match_key(name) if name else None


def build_brands(rows: Sequence[R18Row]) -> list[Brand]:
    """名字写法 (按比对键) 完全相同的行并成一个牌子; 其余每行一个牌子. 按最小 id 排序."""
    grouped: dict[tuple[str | None, str | None], list[R18Row]] = defaultdict(list)
    for row in sorted(rows, key=lambda r: r.id):
        ja = (row.name_ja or "").strip() or None
        en = (row.name_en or "").strip() or None
        if ja is None and en is None:
            continue
        grouped[_key(ja), _key(en)].append(R18Row(row.id, ja, en))
    return [
        Brand(ids=tuple(r.id for r in group), name_ja=group[0].name_ja, name_en=group[0].name_en)
        for group in grouped.values()
    ]


def _display_name(
    brand: Brand, order: Sequence[NameSource], manual: Mapping[str, RuleEntry]
) -> tuple[str, bool] | None:
    """按顺序取显示名; 返回 ``(名字, 是否手动名)``, 一个都取不到返回 ``None``.

    手动名: 牌子的任何一个名字有手动 alias 就取它的目标 (几个名字各有不同目标时, 日文名的优先).
    """
    for source in order:
        if source is NameSource.MANUAL:
            for name in brand.names():
                rule = manual.get(name)
                if rule is not None and rule.action == FacetRuleAction.ALIAS and rule.target_name:
                    return rule.target_name, True
        elif source is NameSource.EN and brand.name_en:
            return brand.name_en, False
        elif source is NameSource.JA and brand.name_ja:
            return brand.name_ja, False
    return None


def plan_names(
    kind: FacetKind,
    rows: Sequence[R18Row],
    order: Sequence[NameSource],
    manual: Mapping[str, RuleEntry],
    *,
    extra_names: Collection[str] = (),
    exclude: Collection[str] = (),
) -> NamePlan:
    """算出这一类的全部自动 alias. ``manual`` 是这一类里 origin=manual 的规则 (按来源名).

    ``extra_names``: 库里在用的名字与已有自动规则的来源名; 其中和某个牌子的名字比对键相同、而这个键只属于一个牌子的写法
    (只差全半角、标点)  也并入显示名 (写成这个牌子的 alias), 否则改名之后这些写法在库里没有落点.
    ``exclude``: 用户列出的写法; 它和只差全半角、标点 (比对键相同) 的写法都不写自动规则 (不改名不并入).
    """
    brands = build_brands(rows)
    plan = NamePlan(kind=kind, brands=len(brands), rows_read=len(rows), _brands=brands)
    plan._manual_targets = {r.target_name for r in manual.values() if r.target_name}
    excluded_keys = {match_key(n) for n in exclude}
    for index, brand in enumerate(brands):
        for name in brand.names():
            plan._owners.setdefault(match_key(name), set()).add(index)
    contested_keys = {k for k, owners in plan._owners.items() if len(owners) > 1}
    shown_of: dict[int, str] = {}

    for index, brand in enumerate(brands):
        names = brand.names()
        for name in names:
            if match_key(name) in contested_keys:
                plan.contested[name] = UnmappedReason.MULTIPLE
        shown = _display_name(brand, order, manual)
        if shown is None:
            plan.skipped_brands += 1
            plan._dropped.add(index)
            continue
        display, from_manual = shown
        # 显示名来自手动规则、而它的比对键还属于别的牌子: 不新写规则、不新做合并, 已有的自动规则行原样保留, 交人定.
        owners_of_display = plan._owners.get(match_key(display), set())
        conflict = from_manual and bool(owners_of_display - {index})
        if from_manual:
            # 显示名自己有手动规则的牌子同样整个不处理 (原因也是 manual_conflict), 列表里的标记要和实际一致.
            plan.manual_brands.append(ManualBrand(brand.ids, names, display, conflict or display in manual))
        if conflict:
            plan.skipped_brands += 1
            plan._dropped.add(index)
            plan._conflicts.add(index)
            plan.preserve.update(n for n in names if match_key(n) not in excluded_keys)
            continue
        # 显示名对不上唯一的牌子 (别的牌子也叫这个名字) 或自己有规则: 整个牌子不处理.
        if display in manual or (not from_manual and match_key(display) in contested_keys):
            plan.skipped_brands += 1
            plan._dropped.add(index)
            if display in manual:
                plan._conflicts.add(index)
                # 显示名自己有手动规则: 不新写规则, 已有的自动规则行 (界面改名时压缩到人定名字上的) 原样保留.
                plan.preserve.update(n for n in names if match_key(n) not in excluded_keys)
            continue
        shown_of[index] = display
        plan.displays.add(display)
        for name in names:
            if (
                name == display
                or name in manual
                or match_key(name) in excluded_keys
                or match_key(name) in contested_keys
            ):
                continue
            plan.rules[name] = PlannedRule(source=name, target=display, ids=brand.ids)

    # 同键写法: 库里在用的、或以前写过自动规则的名字里, 和某牌子的名字同键且这个键只属于一个牌子的, 并入这个牌子的显示名.
    for name in sorted(set(extra_names)):
        if name in plan.rules or name in manual or match_key(name) in excluded_keys:
            continue
        owners = plan._owners.get(match_key(name), set())
        if len(owners) != 1:
            continue
        (index,) = owners
        display = shown_of.get(index)
        if display is None or name == display or name in brands[index].names():
            continue
        plan.rules[name] = PlannedRule(source=name, target=display, ids=brands[index].ids)

    # 会形成多跳的规则丢掉. 先丢来源是某条手动规则的目标的 (手动规则不改, 它指向的名字不能再往别处指),
    # 再丢目标自己又是别的自动规则的来源的 (手动显示名恰好撞上别的牌子的名字).
    for source in [s for s in plan.rules if s in plan._manual_targets]:
        del plan.rules[source]
        plan.contested[source] = UnmappedReason.MULTIPLE
    for source in [s for s, rule in plan.rules.items() if rule.target in plan.rules]:
        del plan.rules[source]
        plan.contested[source] = UnmappedReason.MULTIPLE
    return plan


def classify_library_names(
    plan: NamePlan, names: Collection[str], manual: Mapping[str, RuleEntry]
) -> dict[str, UnmappedReason]:
    """库里在用的名字里认不出来或对应不唯一的: 名字 → 原因."""
    out: dict[str, UnmappedReason] = {}
    for name in names:
        reason = plan.classify(name, manual)
        if reason is not None:
            out[name] = reason
    return out


@dataclass(frozen=True, slots=True)
class RuleDiff:
    """库里现有自动规则与算出来的规则的差: 要新增、改、删的来源名."""

    added: tuple[str, ...] = ()
    changed: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()

    @property
    def total(self) -> int:
        return len(self.added) + len(self.changed) + len(self.removed)


def evidence_identity(evidence: Mapping[str, object] | None) -> tuple[object, object]:
    """依据里决定规则是否算「变了」的部分 (表与 id); 导入时间与代码版本每次都不同, 不参与比较, 否则重跑永远有变化."""
    if not evidence:
        return (None, None)
    ids = evidence.get("ids")
    return (evidence.get("table"), tuple(ids) if isinstance(ids, list | tuple) else ())


def diff_rules(
    existing: Mapping[str, tuple[str | None, Mapping[str, object] | None]],
    desired: Mapping[str, tuple[str, Mapping[str, object]]],
) -> RuleDiff:
    """``existing`` / ``desired``: 来源名 → (目标, 依据). ``existing`` 只放 origin=r18dev 的行."""
    added = sorted(n for n in desired if n not in existing)
    changed = sorted(
        n
        for n, (target, evidence) in desired.items()
        if n in existing
        and (existing[n][0] != target or evidence_identity(existing[n][1]) != evidence_identity(evidence))
    )
    removed = sorted(n for n in existing if n not in desired)
    return RuleDiff(tuple(added), tuple(changed), tuple(removed))
