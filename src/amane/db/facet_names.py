"""片商 / 厂牌显示名: 按 r18dev 的牌子 (maker_id / label_id) 算出「名字 → 显示名」的单跳 alias. 纯函数, 不碰数据库.

一个牌子的名字集合是 {name_ja, name_en} (空的和重复的去掉). 显示名按设置里的顺序取:
``manual`` 是人手建的 alias (facet_rules 里 origin=manual) 的目标, ``en`` / ``ja`` 是牌子的英文 / 日文名.
牌子里不是显示名的名字各写一条 alias 指向显示名; 对应关系不唯一的一律不处理 (保持原名, 列进未映射):

- 两个牌子各有一个名字的比对键相同 (同一个日文名配不同英文名, 或同一个英文名配不同日文名) 时, 那个名字不当来源;
- 显示名本身对不上唯一的牌子时, 这个牌子整个不处理 (否则两个不同的牌子会被并成一个名字);
- 名字已有手动规则 (任何 action) 的, 不写、不改; 显示名自己有规则 (会形成多跳或被剔除) 的牌子也不处理.

按名字比对认不出来的库内写法 (none / multiple) 再按片反查 (``plan_by_film``): 每部片在 r18dev 里的 maker_id / label_id 指向的牌子
全是同一个 → 名字级自动规则; 指向两个及以上牌子 → 不写规则, 每部认到牌子的片各改成自己牌子的显示名; 认不到的片保持原名,
名字留在未映射清单里 (``not_in_r18`` / ``no_brand_in_r18`` / ``split``). 牌子被跳过、片指向的牌子不是这个名字的拥有者时一律不猜.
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
    NOT_IN_R18 = "not_in_r18"
    """按片反查: 库里带这个名字的片 r18dev 都没有."""
    NO_BRAND_IN_R18 = "no_brand_in_r18"
    """按片反查: r18dev 有这些片, 但没有一部带牌子编号 (maker_id / label_id 为空)."""
    CONTESTED_IN_LIBRARY = "contested_in_library"
    """按片反查: 片指向的牌子只因显示名被别的 r18dev 牌子占着而被跳过, 而争用的牌子在库里也有 (有只属于它的名字, 或有片指向它): 不猜."""
    SPLIT = "split"
    """按片反查: 片指向多个牌子, 认到牌子的片已按片改了, 但仍剩认不到的片 (r18dev 没有、没牌子编号或牌子被跳过)."""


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
    _index_of_id: dict[int, int] = field(default_factory=dict, repr=False)
    """r18dev 行 id → 牌子序号."""
    _shown: dict[int, str] = field(default_factory=dict, repr=False)
    """没被跳过的牌子序号 → 显示名."""
    _contested: dict[int, tuple[str, frozenset[int]]] = field(default_factory=dict, repr=False)
    """只因显示名的比对键还属于别的牌子而整个不处理的牌子序号 → (显示名, 争用的牌子序号). 手动规则冲突、没有显示名的不在内."""
    _contested_keys: set[str] = field(default_factory=set, repr=False)
    _manual_names: set[str] = field(default_factory=set, repr=False)

    def brand_index(self, row_id: int) -> int | None:
        return self._index_of_id.get(row_id)

    def brand_of(self, index: int) -> Brand:
        return self._brands[index]

    def display_of(self, index: int) -> str | None:
        """牌子的显示名; 牌子被跳过 (没有唯一显示名、冲突等) 返回 ``None``."""
        return self._shown.get(index)

    def contested_of(self, index: int) -> tuple[str, frozenset[int]] | None:
        """只因争用被跳过的牌子: (显示名, 争用的牌子序号); 其余牌子返回 ``None``."""
        return self._contested.get(index)

    def owners_of(self, name: str) -> set[int]:
        """比对键与这个名字相同的牌子序号."""
        return set(self._owners.get(match_key(name), ()))

    def brand_for_ids(self, ids: Sequence[object]) -> int | None:
        """一组 r18dev 行 id 属于的牌子序号; 有 id 不在表里、或分属不同牌子返回 ``None``."""
        indexes = {self._index_of_id.get(i) if isinstance(i, int) else None for i in ids}
        if not ids or None in indexes or len(indexes) != 1:
            return None
        (index,) = indexes
        return index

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
    plan._manual_names = set(manual)
    plan._index_of_id = {row_id: index for index, brand in enumerate(brands) for row_id in brand.ids}
    plan._manual_targets = {r.target_name for r in manual.values() if r.target_name}
    excluded_keys = {match_key(n) for n in exclude}
    for index, brand in enumerate(brands):
        for name in brand.names():
            plan._owners.setdefault(match_key(name), set()).add(index)
    contested_keys = {k for k, owners in plan._owners.items() if len(owners) > 1}
    plan._contested_keys = contested_keys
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
            if display not in manual:
                plan._contested[index] = (display, frozenset(owners_of_display - {index}))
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

    plan._shown = shown_of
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


def evidence_identity(evidence: Mapping[str, object] | None) -> tuple[object, ...]:
    """依据里决定规则是否算「变了」的部分 (表、id、按片统计); 导入时间与代码版本每次都不同, 不参与比较, 否则重跑永远有变化."""
    if not evidence:
        return (None, None, None, None)
    ids = evidence.get("ids")
    by_film = evidence.get("by_film")
    contested = evidence.get("contested_with")
    return (
        evidence.get("table"),
        tuple(ids) if isinstance(ids, list | tuple) else (),
        dict(by_film) if isinstance(by_film, Mapping) else None,
        tuple(contested) if isinstance(contested, list | tuple) else None,
    )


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


# --- 按片反查 ---


@dataclass(frozen=True, slots=True)
class FilmRef:
    """库里带某个名字的一部片: 影片 id、番号、发行年份 (给 ``pick_rows`` 选行用, 取不到为 ``None``)."""

    metadata_id: int
    number: str
    year: int | None


@dataclass(frozen=True, slots=True)
class FilmBrandId:
    """一部片在 r18dev 里选中的行指向的牌子编号 (maker_id / label_id): ``in_r18`` 为假说明 r18dev 没有这部片."""

    in_r18: bool
    brand_id: int | None


@dataclass(frozen=True, slots=True)
class FilmBrandStat:
    """一个名字的按片统计里的一个牌子."""

    name: str
    """显示名; 牌子被跳过时是牌子的第一个名字."""
    ids: tuple[int, ...]
    films: int
    usable: bool
    """牌子没被跳过 (有唯一显示名)."""


@dataclass(frozen=True, slots=True)
class ByFilmStats:
    """一个库内名字按片反查的统计."""

    films: int
    resolved: int
    """认到牌子的片数."""
    not_in_r18: int
    no_brand: int
    brands: tuple[FilmBrandStat, ...] = ()


@dataclass(slots=True)
class ByFilmRule:
    """按片写的名字级规则 (名字 → 牌子的显示名)."""

    source: str
    target: str
    ids: tuple[int, ...]
    counts: dict[str, int]
    """依据里的 ``by_film``: 总片数、认到的片数、r18dev 没有的、没牌子编号的; 没有按片依据的规则 (争用牌子里没被占的名字) 为空."""
    retained: bool = False
    """来源名已不在库里 (已改名), 靠以前的按片规则保留; 统计是以前的."""
    contested_with: tuple[int, ...] = ()
    """牌子只因显示名被这些 r18dev 行占着而被跳过, 因它们在库里都不存在才可用."""

    def by_film(self) -> dict[str, int]:
        return dict(self.counts)


@dataclass(frozen=True, slots=True)
class FilmChange:
    """片级改动: 这部片的名字改成它自己牌子的显示名."""

    metadata_id: int
    number: str
    old: str
    new: str
    ids: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class ByFilmConflict:
    """已有的按片规则, 来源名又出现在库里却有片指向别的牌子: 规则保留不删, 这些片不动, 交人看."""

    name: str
    target: str
    """规则现在指向的显示名."""
    others: tuple[str, ...]
    """那些片指向的别的牌子 (显示名)."""
    films: int
    contested: bool = False
    """那些牌子正是规则的牌子的争用对象 (争用牌子出现在库里了)."""


@dataclass
class ByFilmPlan:
    rules: dict[str, ByFilmRule] = field(default_factory=dict)
    """要写 (或保留) 的名字级规则."""
    extra_rules: dict[str, ByFilmRule] = field(default_factory=dict)
    """用到了争用牌子时, 牌子里没被争用的名字也写的规则 (没有按片依据, 库里有没有这个名字都写)."""
    film_changes: list[FilmChange] = field(default_factory=list)
    conflicts: list[ByFilmConflict] = field(default_factory=list)
    stats: dict[str, ByFilmStats] = field(default_factory=dict)
    """每个做过按片反查的名字的统计."""
    _override: dict[str, UnmappedReason] = field(default_factory=dict, repr=False)
    """按片有结论的名字 (仍留在未映射里的) 的新原因."""
    _handled: set[str] = field(default_factory=set, repr=False)
    """按片处理完 (写了规则, 或每部片都改了) 的名字."""

    def unmapped_reasons(self, reasons: Mapping[str, UnmappedReason]) -> dict[str, UnmappedReason]:
        """按名字比对的未映射原因里, 去掉按片处理完的, 换上按片的新原因."""
        return {name: self._override.get(name, reason) for name, reason in reasons.items() if name not in self._handled}

    def all_rules(self) -> dict[str, ByFilmRule]:
        return {**self.extra_rules, **self.rules}


def plan_by_film(
    plan: NamePlan,
    reasons: Mapping[str, UnmappedReason],
    films: Mapping[str, Sequence[tuple[FilmRef, FilmBrandId]]],
    *,
    exclude: Collection[str] = (),
    existing: Mapping[str, tuple[str | None, Mapping[str, object] | None]] | None = None,
    present: Collection[str] = (),
) -> ByFilmPlan:
    """按片反查: ``reasons`` 是名字比对的未映射原因 (``classify_library_names``), ``films`` 是每个名字下每部片查到的牌子编号.

    只处理原因是 none / multiple 且不在排除名单 (按比对键) 里的名字 (手动规则的名字名字比对就认得, 不在 ``reasons`` 里):

    - 认到牌子的片全指向同一个可用的牌子 → 名字级规则 (名字所属的牌子不空时, 片指向的牌子必须在其中, 否则不猜);
    - 指向两个及以上牌子 → 不写规则, 每部认到可用牌子的片各改成自己牌子的显示名; 仍剩片的名字原因记 ``split``;
    - 一部都认不到 → ``not_in_r18`` (r18dev 都没有) 或 ``no_brand_in_r18`` (有片但没牌子编号);
    - 只指向被跳过的牌子、或片指向的牌子不是名字的拥有者 → 不写、不改, 原因不变.

    「可用」: 牌子没被跳过; 或牌子只因显示名被别的 r18dev 牌子占着 (争用) 而被跳过, 且争用的牌子在库里都不存在
    (库里没有只属于它的名字, 按片反查也没有片指向它) -- 这样的牌子也可用, 规则依据记 ``contested_with``, 牌子里没被争用的名字一并写规则.
    争用的牌子在库里也有时不猜, 原因 ``contested_in_library``.

    ``existing`` 是库里已有的自动规则 (来源名 → (目标, 依据)): 其中带 ``by_film`` 的, 来源名在库里 (``present``) 时重新核对, 片都还指向规则的牌子
    (或认不到) 照旧, 有片指向别的牌子则规则保留、那些片不动、列进 ``conflicts``; 来源名不在库里 (已改名) 时只要依据里的 id 还在同一个牌子就保留,
    目标按当前显示名重算. 依据带 ``contested_with`` 的规则, 牌子之后因争用牌子出现在库里而不可用时同样保留 (不删), 只列冲突.
    """
    existing = existing or {}
    excluded = {match_key(n) for n in exclude}
    out = ByFilmPlan()

    def rule_index_of(evidence: Mapping[str, object] | None) -> int | None:
        ids = (evidence or {}).get("ids")
        return plan.brand_for_ids(ids) if isinstance(ids, list | tuple) else None

    def rule_display(index: int, evidence: Mapping[str, object] | None) -> str | None:
        """已有规则的牌子现在的显示名 (依据带 contested_with 的允许用争用牌子的显示名, 不看争用牌子在不在库里)."""
        shown = plan.display_of(index)
        contested = plan.contested_of(index)
        if shown is None and contested is not None and (evidence or {}).get("contested_with"):
            return contested[0]
        return shown

    # 争用牌子的启用: 以前写过带 contested_with 的规则的牌子一直启用 (规则不因争用牌子后来出现而变来变去).
    activated: set[int] = set()
    for _target, evidence in existing.values():
        index = rule_index_of(evidence)
        if index is not None and plan.contested_of(index) is not None and (evidence or {}).get("contested_with"):
            activated.add(index)

    # 第一遍: 每个候选名字的片指向哪些牌子.
    analysed: dict[str, tuple[Sequence[tuple[FilmRef, FilmBrandId]], dict[int, list[FilmRef]], int, int]] = {}
    pointed: set[int] = set()
    for name in sorted(films):
        entries = films[name]
        if (
            reasons.get(name) not in (UnmappedReason.NONE, UnmappedReason.MULTIPLE)
            or match_key(name) in excluded
            or not entries
        ):
            continue
        by_brand: dict[int, list[FilmRef]] = defaultdict(list)
        not_in = no_brand = 0
        for ref, found in entries:
            index = plan.brand_index(found.brand_id) if found.in_r18 and found.brand_id is not None else None
            if not found.in_r18:
                not_in += 1
            elif index is None:
                no_brand += 1
            else:
                by_brand[index].append(ref)
        analysed[name] = (entries, by_brand, not_in, no_brand)
        pointed.update(by_brand)
    # 库里在的牌子: 有片指向它, 或库里有比对键只属于它的名字.
    occupied = set(pointed)
    for name in present:
        owners = plan.owners_of(name)
        if len(owners) == 1:
            occupied.update(owners)

    def blocked(index: int) -> bool:
        contested = plan.contested_of(index)
        return contested is not None and bool(contested[1] & occupied)

    def display_for(index: int) -> str | None:
        shown = plan.display_of(index)
        if shown is not None:
            return shown
        contested = plan.contested_of(index)
        return contested[0] if contested is not None and not blocked(index) else None

    def contested_with(index: int) -> tuple[int, ...]:
        contested = plan.contested_of(index)
        if contested is None or plan.display_of(index) is not None:
            return ()
        return tuple(sorted(i for other in contested[1] for i in plan.brand_of(other).ids))

    def brand_name(index: int) -> str:
        contested = plan.contested_of(index)
        return plan.display_of(index) or (contested[0] if contested else plan.brand_of(index).names()[0])

    activated_displays = {c[0] for i in activated if (c := plan.contested_of(i)) is not None}
    for name, (entries, by_brand, not_in, no_brand) in analysed.items():
        resolved = sum(len(v) for v in by_brand.values())
        out.stats[name] = ByFilmStats(
            films=len(entries),
            resolved=resolved,
            not_in_r18=not_in,
            no_brand=no_brand,
            brands=tuple(
                FilmBrandStat(
                    name=brand_name(i),
                    ids=plan.brand_of(i).ids,
                    films=len(by_brand[i]),
                    usable=display_for(i) is not None,
                )
                for i in sorted(by_brand)
            ),
        )
        if name in activated_displays:
            out._handled.add(name)  # 启用的争用牌子的显示名本身: 已经是统一后的名字
            continue
        counts = {"films": len(entries), "resolved": resolved, "not_in_r18": not_in, "no_brand": no_brand}

        rule_row = existing.get(name)
        rule_index = rule_index_of(rule_row[1]) if rule_row is not None else None
        rule_shown = (
            rule_display(rule_index, rule_row[1])
            if rule_row is not None
            and rule_index is not None
            and isinstance((rule_row[1] or {}).get("by_film"), Mapping)
            else None
        )
        if rule_row is not None and rule_index is not None and rule_shown is not None:
            others = sorted(set(by_brand) - {rule_index})
            if others:
                contesters = plan.contested_of(rule_index)
                out.conflicts.append(
                    ByFilmConflict(
                        name=name,
                        target=rule_row[0] or rule_shown,
                        others=tuple(brand_name(i) for i in others),
                        films=sum(len(by_brand[i]) for i in others),
                        contested=contesters is not None and any(i in contesters[1] for i in others),
                    )
                )
                continue
            if plan.display_of(rule_index) is None:
                activated.add(rule_index)
            out.rules[name] = ByFilmRule(
                name, rule_shown, plan.brand_of(rule_index).ids, counts, contested_with=contested_with(rule_index)
            )
            out._handled.add(name)
            continue

        if not by_brand:
            out._override[name] = UnmappedReason.NO_BRAND_IN_R18 if no_brand else UnmappedReason.NOT_IN_R18
            continue
        owners = plan.owners_of(name)
        if owners and not set(by_brand) <= owners:
            continue  # 片指向的牌子不是这个名字的拥有者: 不猜
        usable = [i for i in sorted(by_brand) if display_for(i) is not None]
        if len(by_brand) == 1:
            if usable:
                (index,) = usable
                display = display_for(index) or ""
                if plan.display_of(index) is None:
                    activated.add(index)
                if name != display:
                    out.rules[name] = ByFilmRule(
                        name, display, plan.brand_of(index).ids, counts, contested_with=contested_with(index)
                    )
                out._handled.add(name)
            elif any(blocked(i) for i in by_brand):
                out._override[name] = UnmappedReason.CONTESTED_IN_LIBRARY
            continue
        changed = 0
        for index in usable:
            display = display_for(index) or ""
            if plan.display_of(index) is None:
                activated.add(index)
            for ref in by_brand[index]:
                out.film_changes.append(
                    FilmChange(ref.metadata_id, ref.number, name, display, plan.brand_of(index).ids)
                )
                changed += 1
        if not changed:
            if any(blocked(i) for i in by_brand):
                out._override[name] = UnmappedReason.CONTESTED_IN_LIBRARY
            continue
        if changed == len(entries):
            out._handled.add(name)
        else:
            out._override[name] = UnmappedReason.SPLIT

    # 来源名已不在库里 (已改名) 的按片规则: 牌子还在、显示名算得出就保留.
    for name, (_target, evidence) in sorted(existing.items()):
        by_film = (evidence or {}).get("by_film")
        index = rule_index_of(evidence)
        if (
            name in out.rules
            or name in plan.rules
            or name in present
            or match_key(name) in excluded
            or not isinstance(by_film, Mapping)
            or index is None
        ):
            continue
        display = rule_display(index, evidence)
        if display is None:
            continue
        if plan.display_of(index) is None:
            activated.add(index)
        out.rules[name] = ByFilmRule(
            name,
            display,
            plan.brand_of(index).ids,
            {str(k): int(v) for k, v in by_film.items()},
            retained=True,
            contested_with=contested_with(index),
        )

    # 用到了的争用牌子: 牌子里没被争用的名字也写规则 (库里有没有都写, 与普通牌子一样).
    for index in sorted(activated):
        contested = plan.contested_of(index)
        if contested is None or plan.display_of(index) is not None:
            continue
        brand = plan.brand_of(index)
        for name in brand.names():
            key = match_key(name)
            if (
                name == contested[0]
                or key in plan._contested_keys
                or key in excluded
                or name in plan._manual_names
                or name in out.rules
                or name in plan.rules
            ):
                continue
            out.extra_rules[name] = ByFilmRule(name, contested[0], brand.ids, {}, contested_with=contested_with(index))
    return out
