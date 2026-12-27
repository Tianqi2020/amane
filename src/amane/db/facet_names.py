"""片商 / 厂牌显示名: 按 r18dev 的牌子 (maker_id / label_id) 算出「名字 → 显示名」的单跳 alias. 纯函数, 不碰数据库.

一个牌子的名字集合是 {name_ja, name_en} (空的和重复的去掉). 显示名按设置里的顺序取:
``manual`` 是人手建的 alias (facet_rules 里 origin=manual) 的目标, ``dmm`` 是库里属于这个牌子的片在 DMM 快照里最常见的写法
(r18dev 只用来认牌子; 定下来之后只有新写法明显占多数才换, 见 ``_display_candidates``), ``en`` / ``ja`` 是牌子的英文 / 日文名.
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
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from functools import lru_cache
from itertools import combinations

from ..utils.name_key import has_han_or_kana
from ..utils.name_key import match_key as _match_key
from .facet_rules import PRIMARY_NAME_SITES, RuleEntry
from .models import FacetKind, FacetRuleAction

match_key = lru_cache(maxsize=262144)(_match_key)
"""比对键带缓存: 一次计算对一万多个牌子的每个名字要算十万次 (``zhconv`` 与 NFKC 很慢), 同一个名字只算一次."""

#: 片商 / 厂牌各自对应的 r18dev 表.
R18_TABLES: dict[FacetKind, str] = {FacetKind.STUDIO: "derived_maker", FacetKind.PUBLISHER: "derived_label"}


class NameSource(StrEnum):
    """显示名的取值来源, 设置 ``facet_names.studio_order`` / ``publisher_order`` 里按顺序试."""

    MANUAL = "manual"
    DMM = "dmm"
    EN = "en"
    JA = "ja"


DEFAULT_STUDIO_ORDER: tuple[NameSource, ...] = (NameSource.MANUAL, NameSource.EN, NameSource.JA)
DEFAULT_PUBLISHER_ORDER: tuple[NameSource, ...] = (NameSource.MANUAL, NameSource.DMM, NameSource.JA)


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
    """按片反查: 片指向多个牌子 (或认到的片太少不写名字级规则), 认到牌子的片已按片改了, 但仍剩认不到的片 (r18dev 没有、没牌子编号或牌子被跳过)."""
    BY_FILM_CONFLICT = "by_film_conflict"
    """按片反查: 已有的按片规则的来源名又出现在库里, 却有片指向别的牌子: 规则保留、片不动, 交人看."""
    OWNER_MISMATCH = "owner_mismatch"
    """按片反查: 名字本身属于某些 r18dev 牌子, 而片在 r18dev 里指向的牌子不在其中 (不是这个名字的拥有者): 不猜, 不写不改."""
    REVERTED_SKIP = "reverted_skip"
    """所属牌子的同步被撤回过 (库里有「撤销过」标记): 不动规则、不改名, 清掉标记后才重新处理."""
    NO_EN_NAME = "no_en_name"
    """(fork) 认得出牌子, 但 r18dev 没给英文名: 保持日文, 列出来待补表."""
    EN_NAME_TAKEN = "en_name_taken"
    """(fork) 认得出牌子, 但它的英文名和别的牌子撞了 (对应不唯一): 保持日文, 列出来待补表."""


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
    members: tuple[tuple[str | None, str | None], ...] = ()
    """孪生合并的牌子: 各成员 (日文名, 英文名), dvd_id 多的在前 (``name_ja`` / ``name_en`` 就是第一个成员的, 显示名不一定取它: 按设置顺序的来源先、同一来源里再按成员, 见 ``_display_candidates``); 普通牌子为空."""

    @property
    def twin(self) -> bool:
        return bool(self.members)

    def names(self) -> tuple[str, ...]:
        """名字集合 (空的与重复的去掉), 日文在前; 孪生合并的牌子把各成员的名字依次并进来."""
        pairs = self.members or ((self.name_ja, self.name_en),)
        return tuple(dict.fromkeys(n for pair in pairs for n in pair if n))


@dataclass(frozen=True, slots=True)
class DisplayFallback:
    """显示名退位: 设置顺序里想用的来源的名字, 比对键被别的 (非孪生) r18dev 牌子占着, 退到下一个不被占的写法."""

    wanted: str
    """原来要的来源 (``en`` / ``ja``)."""
    used: str
    """实际用的来源."""
    contested_with: tuple[int, ...]
    """占着原来那个名字的比对键的别的牌子的 r18dev id."""

    def evidence(self) -> dict[str, object]:
        return {"wanted": self.wanted, "used": self.used, "contested_with": list(self.contested_with)}


DMM_SWITCH_SHARE = 2 / 3
"""显示名来自库里的 DMM 写法时, 换成另一种写法要这个写法的票数超过全部票数的这个比例 ..."""
DMM_SWITCH_MIN_FILMS = 3
"""... 并且至少有这么多部片."""
DMM_VOTES_IN_EVIDENCE = 10
"""依据里最多记几种写法的票数."""


@dataclass(frozen=True, slots=True)
class DmmSpelling:
    """库里某个 DMM 写法 (``Metadata.raw`` 的 dmm 快照里这个字段的值): 带它的片数, 以及按片在 r18dev 里认到的牌子 (r18dev 行 id → 片数).

    写法本身的比对键只属于一个牌子时不用逐片认 (``by_brand`` 为空, 票直接投给那个牌子); 否则 (写法 r18dev 里没有、或属于几个牌子) 才逐片认.
    """

    films: int
    by_brand: Mapping[int, int] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class DisplayChange:
    """一个牌子的显示名和上次同步 (规则依据里) 的不一样, 或这次想换却因票数不够而保持: 供结果里列出来."""

    names: tuple[str, ...]
    old: str
    """上次的显示名."""
    new: str
    """这次用的显示名 (保持时等于 ``old``)."""
    leader: str
    """票数最多的 DMM 写法 (没有 DMM 票时同 ``new``)."""
    basis: str
    votes: tuple[tuple[str, int], ...] = ()
    held: bool = False
    """票数最多的写法没超过 2/3 或不足 3 部, 保持原显示名."""


@dataclass(frozen=True, slots=True)
class PlannedRule:
    source: str
    target: str
    ids: tuple[int, ...]
    """规则依据的 r18dev id (同一牌子的几行都列出)."""
    twin: bool = False
    """牌子是两个孪生牌子并成的 (依据里记 ``twins``)."""
    fallback: DisplayFallback | None = None
    basis: str | None = None
    """显示名取自哪种来源 (``manual`` / ``dmm`` / ``en`` / ``ja``), 依据里记 ``display_basis``."""
    votes: tuple[tuple[str, int], ...] = ()
    """基于库里 DMM 写法时, 各写法的票数 (依据里记 ``display_votes``)."""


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
    _fallbacks: dict[int, DisplayFallback] = field(default_factory=dict, repr=False)
    """显示名退位的牌子序号 → 退位说明."""
    _basis: dict[int, tuple[str, tuple[tuple[str, int], ...]]] = field(default_factory=dict, repr=False)
    """没被跳过的牌子序号 → (显示名取自的来源, 各 DMM 写法票数)."""
    display_changes: list[DisplayChange] = field(default_factory=list)
    """显示名和上次不一样 (或想换而保持) 的牌子."""
    reverted_brands: list[tuple[int, Brand]] = field(default_factory=list)
    """同步被撤回过、整个不处理的牌子 (序号, 牌子)."""
    _reverted: set[int] = field(default_factory=set, repr=False)

    def brand_index(self, row_id: int) -> int | None:
        return self._index_of_id.get(row_id)

    def brand_of(self, index: int) -> Brand:
        return self._brands[index]

    def display_of(self, index: int) -> str | None:
        """牌子的显示名; 牌子被跳过 (没有唯一显示名、冲突等) 返回 ``None``."""
        return self._shown.get(index)

    def basis_of(self, index: int) -> tuple[str | None, tuple[tuple[str, int], ...]]:
        """牌子的显示名取自的来源与 DMM 票数; 牌子被跳过时 ``(None, ())``."""
        found = self._basis.get(index)
        return found if found is not None else (None, ())

    def fallback_of(self, index: int) -> DisplayFallback | None:
        """牌子的显示名因比对键被别的牌子占着而退位时的说明; 没退位返回 ``None``."""
        return self._fallbacks.get(index)

    def twin_brands(self) -> list[tuple[int, Brand]]:
        """孪生合并成的牌子 (序号, 牌子)."""
        return [(i, b) for i, b in enumerate(self._brands) if b.twin]

    def fallback_brands(self) -> list[tuple[int, Brand, DisplayFallback]]:
        return [(i, self._brands[i], f) for i, f in sorted(self._fallbacks.items())]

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
        if index in self._reverted:
            return UnmappedReason.REVERTED_SKIP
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


Ids = tuple[int, ...]


def contested_pairs(rows: Sequence[R18Row]) -> list[tuple[Ids, Ids]]:
    """名字比对键争用的牌子对 (两个牌子各有一个名字的比对键相同): 每个牌子用它的全部 r18dev id 表示. 用来挑出要查 dvd_id 重合的牌子对."""
    brands = build_brands(rows)
    owners: dict[str, list[int]] = defaultdict(list)
    for index, brand in enumerate(brands):
        for key in dict.fromkeys(match_key(n) for n in brand.names()):
            owners[key].append(index)
    pairs = {(a, b) for indexes in owners.values() for a, b in combinations(indexes, 2)}
    return [(brands[a].ids, brands[b].ids) for a, b in sorted(pairs)]


@dataclass(frozen=True, slots=True)
class DvdFilm:
    """derived_video 里带某个 dvd_id 的一行 (孪生判定核对「是不是同一部片」用)."""

    title: str | None
    year: int | None
    maker: int | None


type DvdFilms = Mapping[str, Sequence[DvdFilm]]
"""一个牌子下的 dvd_id → 带这个 dvd_id 的行."""
SameFilm = Callable[[DvdFilm, DvdFilm, bool], bool]
"""判断同一个 dvd_id 的两行是不是同一部片; 第三个参数为真时可以只凭发行年相近认定 (较小的牌子 dvd_id 多时才放宽, 见 ``TINY_BRAND_DVD_IDS``)."""
TINY_BRAND_DVD_IDS = 2
"""较小一方的 dvd_id 数不超过这个数时, 孪生判定不凭「发行年相近」单独认定同一部片 (几个番号被另一家同年复用就会误判)."""


def twin_overlap(a: Collection[str] | DvdFilms, b: Collection[str] | DvdFilms, same: SameFilm | None = None) -> bool:
    """两个牌子的 dvd_id 重合 >= 较小一方 dvd_id 数的一半, 且重合 >= 1: 视为同一家的配信 / 通販两套编号.

    给了 ``same`` 且两边都带行信息时, 只数「同一部片」的重合 (被复用的番号不算); 较小一方只有 ``TINY_BRAND_DVD_IDS`` 个以内的 dvd_id 时, 不凭发行年相近单独认定;
    只给 dvd_id 集合时每个共有的 dvd_id 都算.
    """
    films_a: DvdFilms = a if isinstance(a, Mapping) else dict.fromkeys(a, ())
    films_b: DvdFilms = b if isinstance(b, Mapping) else dict.fromkeys(b, ())
    loose = min(len(films_a), len(films_b)) > TINY_BRAND_DVD_IDS
    overlap = sum(
        1
        for dvd_id in films_a.keys() & films_b.keys()
        if same is None
        or not films_a[dvd_id]
        or not films_b[dvd_id]
        or any(same(x, y, loose) for x in films_a[dvd_id] for y in films_b[dvd_id])
    )
    return overlap >= 1 and overlap * 2 >= min(len(films_a), len(films_b))


def find_twin_groups(
    pairs: Sequence[tuple[Ids, Ids]],
    dvd_ids: Mapping[Ids, Collection[str] | DvdFilms],
    same: SameFilm | None = None,
) -> list[list[Ids]]:
    """争用的牌子对里 dvd_id 重合够多 (同一部片才算, 见 ``twin_overlap``) 的并成孪生组 (连带的并在一起): 每组按 dvd_id 数多的在前 (同数按最小 id), 组按首个牌子的最小 id 排."""
    parent: dict[Ids, Ids] = {}

    def find(x: Ids) -> Ids:
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a, b in pairs:
        if twin_overlap(dvd_ids.get(a, ()), dvd_ids.get(b, ()), same):
            parent[find(a)] = find(b)
    groups: dict[Ids, list[Ids]] = defaultdict(list)
    for ids in list(parent):
        groups[find(ids)].append(ids)
    out = [
        sorted(members, key=lambda m: (-len(set(dvd_ids.get(m, ()))), m[0]))
        for members in groups.values()
        if len(members) > 1
    ]
    return sorted(out, key=lambda g: g[0][0])


def _merge_twins(brands: list[Brand], groups: Sequence[Sequence[Ids]]) -> list[Brand]:
    """把孪生组里的牌子并成一个: id 合并, 名字集合取并集, 显示名按设置顺序的来源先、同一来源里再按成员 (组里 dvd_id 多的在前) 取 (见 ``_display_candidates``). 位置放在组里最先出现的牌子处."""
    where = {i: n for n, brand in enumerate(brands) for i in brand.ids}
    group_of: dict[int, int] = {}
    resolved: list[list[int]] = []
    for group in groups:
        members = list(dict.fromkeys(where[ids[0]] for ids in group if ids and ids[0] in where))
        if len(members) < 2 or any(m in group_of for m in members):
            continue
        for member in members:
            group_of[member] = len(resolved)
        resolved.append(members)
    out: list[Brand] = []
    emitted: set[int] = set()
    for n, brand in enumerate(brands):
        g = group_of.get(n)
        if g is None:
            out.append(brand)
        elif g not in emitted:
            emitted.add(g)
            members = resolved[g]
            primary = brands[members[0]]
            out.append(
                Brand(
                    ids=tuple(sorted(i for m in members for i in brands[m].ids)),
                    name_ja=primary.name_ja,
                    name_en=primary.name_en,
                    members=tuple((brands[m].name_ja, brands[m].name_en) for m in members),
                )
            )
    return out


@dataclass(frozen=True, slots=True)
class _Candidate:
    name: str
    source: str
    manual: bool


@dataclass(frozen=True, slots=True)
class _Previous:
    """上次同步 (规则依据里) 这个牌子用的显示名与它取自的来源."""

    target: str
    basis: str | None


@dataclass(frozen=True, slots=True)
class _DmmPick:
    ordered: tuple[str, ...]
    """按顺序排好的 DMM 写法: 第一个是这次用的."""
    leader: str
    """票数最多的写法 (同票按字典序)."""
    held: bool = False
    """票数最多的写法没明显占多数, 保持了上次的显示名."""


def pick_dmm(votes: Mapping[str, int], previous: _Previous | None) -> _DmmPick | None:
    """库里 DMM 写法的票: 票数最多的先 (同票按字典序, 固定一个). 显示名一旦按 DMM 定下来 (上次依据里 ``display_basis`` 是 ``dmm``)
    就不跟着票数来回翻: 只有另一种写法超过全部票数的 2/3 且至少 ``DMM_SWITCH_MIN_FILMS`` 部才换 (上次的写法一票也没有了同样); 一票都没有 (快照过期、抓取失败) 时保持上次的."""
    kept = previous is not None and previous.basis == NameSource.DMM
    if not votes:
        # DMM 快照过期或抓取失败: 没有票不是换写法的理由, 上次按 DMM 定下来的显示名保持不动 (不翻回日文).
        return _DmmPick((previous.target,), previous.target) if kept and previous is not None else None
    ranked = sorted(votes.items(), key=lambda item: (-item[1], item[0]))
    leader, top = ranked[0]
    chosen, held = leader, False
    if kept and previous is not None and previous.target != leader:
        # 上次的写法即使一票也没有了, 别的写法要换上来同样得超过全部票数的 2/3 且至少 DMM_SWITCH_MIN_FILMS 部.
        total = sum(votes.values())
        if not (top * 3 > total * 2 and top >= DMM_SWITCH_MIN_FILMS):
            chosen, held = previous.target, True
    return _DmmPick((chosen, *(sp for sp, _ in ranked if sp != chosen)), leader, held)


def _display_candidates(
    brand: Brand,
    order: Sequence[NameSource],
    manual: Mapping[str, RuleEntry],
    dmm: _DmmPick | None = None,
) -> list[_Candidate]:
    """按设置顺序排出显示名的候选 (第一个就是想用的; 取不到为空).

    手动名: 牌子的任何一个名字有手动 alias 就取它的目标 (按 ``names()`` 的顺序取第一个: 普通牌子日文名在前; 孪生牌子是成员 1 日、成员 1 英、成员 2 日……).
    ``dmm``: 库里属于这个牌子的片在 DMM 快照里的写法 (``pick_dmm``), 已有手动规则的写法不取.
    孪生合并的牌子先按设置顺序的来源、同一来源里再按成员 (dvd_id 多的成员在前): 有英文名的孪生用英文, 而不是主成员的日文名.
    """
    out: list[_Candidate] = []
    pairs = brand.members or ((brand.name_ja, brand.name_en),)
    for source in order:
        if source is NameSource.MANUAL:
            for name in brand.names():
                rule = manual.get(name)
                if rule is not None and rule.action == FacetRuleAction.ALIAS and rule.target_name:
                    out.append(_Candidate(rule.target_name, "manual", True))
                    break
            continue
        if source is NameSource.DMM:
            if dmm is not None:
                out.extend(_Candidate(sp, "dmm", False) for sp in dmm.ordered if sp not in manual)
            continue
        for ja, en in pairs:
            if source is NameSource.EN and en:
                out.append(_Candidate(en, "en", False))
            elif source is NameSource.JA and ja:
                out.append(_Candidate(ja, "ja", False))
    seen: set[str] = set()
    unique: list[_Candidate] = []
    for c in out:
        if c.name not in seen:
            seen.add(c.name)
            unique.append(c)
    return unique


def _dmm_votes(plan: NamePlan, dmm: Mapping[str, DmmSpelling]) -> dict[int, dict[str, int]]:
    """各牌子的 DMM 写法票数: 写法已逐片认过牌子的按片投, 否则写法的比对键只属于一个牌子时整票投给它 (属于几个牌子或没有的不投)."""
    votes: dict[int, dict[str, int]] = defaultdict(dict)
    for spelling, info in dmm.items():
        if info.by_brand:
            for row_id, films in info.by_brand.items():
                index = plan._index_of_id.get(row_id)
                if index is not None:
                    votes[index][spelling] = votes[index].get(spelling, 0) + films
            continue
        owners = plan._owners.get(match_key(spelling), set())
        if len(owners) == 1:
            (index,) = owners
            votes[index][spelling] = votes[index].get(spelling, 0) + info.films
    return votes


def _previous_displays(
    brands: Sequence[Brand],
    previous: Mapping[str, tuple[str | None, Mapping[str, object] | None]],
    in_use: Mapping[str, int] | None = None,
    votes_of: Mapping[int, Mapping[str, int]] | None = None,
) -> dict[int, _Previous]:
    """每个牌子上次同步用的显示名: 已有自动规则依据里的 r18dev id 落在这个牌子上的规则的目标 (同一牌子的规则目标一致)."""
    by_id: dict[int, _Previous] = {}
    for _name, (target, evidence) in sorted(previous.items()):
        ids = (evidence or {}).get("ids")
        if not target or not isinstance(ids, list | tuple):
            continue
        basis = (evidence or {}).get("display_basis")
        for row_id in ids:
            if isinstance(row_id, int):
                by_id.setdefault(row_id, _Previous(target, basis if isinstance(basis, str) else None))
    out: dict[int, _Previous] = {}
    for index, brand in enumerate(brands):
        found = next((by_id[i] for i in brand.ids if i in by_id), None)
        if found is not None:
            out[index] = found
            continue
        # 不需要规则的牌子 (只有一个名字、DMM 写法又等于它) 没有地方记依据: 用库里现在在用的、同时也是它的 DMM 写法的名字当上次的显示名.
        spellings = (votes_of or {}).get(index, {})
        used = [(in_use.get(sp, 0), sp) for sp in spellings] if in_use else []
        used = [item for item in used if item[0] > 0]
        if used:
            out[index] = _Previous(max(used, key=lambda item: (item[0], item[1]))[1], NameSource.DMM)
    return out


def plan_names(
    kind: FacetKind,
    rows: Sequence[R18Row],
    order: Sequence[NameSource],
    manual: Mapping[str, RuleEntry],
    *,
    extra_names: Collection[str] = (),
    exclude: Collection[str] = (),
    twins: Sequence[Sequence[Ids]] = (),
    dmm: Mapping[str, DmmSpelling] | None = None,
    previous: Mapping[str, tuple[str | None, Mapping[str, object] | None]] | None = None,
    reverted: Collection[str] = (),
    in_use: Mapping[str, int] | None = None,
) -> NamePlan:
    """算出这一类的全部自动 alias. ``manual`` 是这一类里 origin=manual 的规则 (按来源名).

    ``extra_names``: 库里在用的名字与已有自动规则的来源名; 其中和某个牌子的名字比对键相同、而这个键只属于一个牌子的写法
    (只差全半角、标点)  也并入显示名 (写成这个牌子的 alias), 否则改名之后这些写法在库里没有落点.
    ``exclude``: 用户列出的写法; 它和只差全半角、标点 (比对键相同) 的写法都不写自动规则 (不改名不并入).
    ``twins``: 孪生组 (``find_twin_groups``): 同一家的配信 / 通販两套编号, 并成一个牌子 (显示名按设置顺序的来源先、同一来源里再按成员取, 见 ``_display_candidates``).
    显示名的比对键被别的 (非孪生) 牌子占着时, 退到设置顺序里下一个不被占的写法 (``DisplayFallback``); 都被占才整个不处理.
    ``dmm``: 库里的 DMM 写法 (写法 → ``DmmSpelling``), 给设置顺序里的 ``dmm`` 来源投票; ``previous``: 库里已有的自动规则 (来源名 → (目标, 依据)),
    显示名不跟着票数来回翻 (见 ``pick_dmm``) 要靠它找回上次的显示名 (``in_use`` 是库里在用的名字 → 影片数, 不需要规则的牌子用它找上次的显示名); ``reverted``: 同步被撤回过的名字 (比对键), 名字属于这些键的牌子整个不处理, 结果里列为 ``reverted_skip``.
    """
    brands = _merge_twins(build_brands(rows), twins)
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
    votes_of = _dmm_votes(plan, dmm or {}) if NameSource.DMM in order else {}
    previous_of = _previous_displays(brands, previous or {}, in_use, votes_of)
    reverted_keys = {match_key(n) for n in reverted}

    # 各牌子想用的 DMM 写法: 两个及以上牌子挑中同一个比对键时按争用处理 (和 r18dev 名字争用一样退到下一个写法), 不让两家共用一个显示名.
    picks: dict[int, _DmmPick | None] = {}
    claims: dict[str, set[int]] = defaultdict(set)
    if NameSource.DMM in order:
        for index, brand in enumerate(brands):
            if reverted_keys and any(match_key(n) in reverted_keys for n in brand.names()):
                continue
            picks[index] = pick_dmm(votes_of.get(index, {}), previous_of.get(index))
            first = _display_candidates(brand, order, manual, picks[index])
            if first and first[0].source == "dmm":
                claims[match_key(first[0].name)].add(index)
    dmm_contested = {key for key, owners in claims.items() if len(owners) > 1}
    contested_keys_all = contested_keys | dmm_contested

    for index, brand in enumerate(brands):
        names = brand.names()
        for name in names:
            if match_key(name) in contested_keys:
                plan.contested[name] = UnmappedReason.MULTIPLE
        if reverted_keys and any(match_key(n) in reverted_keys for n in names):
            # 同步被撤回过: 不新写规则、不改名, 已有的自动规则行原样保留 (交人清掉标记后才重新处理).
            plan.skipped_brands += 1
            plan._dropped.add(index)
            plan._reverted.add(index)
            plan.reverted_brands.append((index, brand))
            plan.preserve.update(n for n in names if match_key(n) not in excluded_keys)
            continue
        pick = picks.get(index)
        candidates = _display_candidates(brand, order, manual, pick)
        if not candidates:
            plan.skipped_brands += 1
            plan._dropped.add(index)
            continue
        display, wanted_source, from_manual = candidates[0].name, candidates[0].source, candidates[0].manual
        # 显示名来自手动规则、而它的比对键还属于别的牌子: 不新写规则、不新做合并, 已有的自动规则行原样保留, 交人定.
        owners_of_display = plan._owners.get(match_key(display), set()) | claims.get(match_key(display), set())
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
        if display not in manual and not from_manual and match_key(display) in contested_keys_all:
            # 想用的名字的比对键被别的牌子占着 (r18dev 名字争用, 或另一个牌子也挑中同一个 DMM 写法): 退到下一个不被占的写法 (手动名最优先, 不在这里退).
            later = next(
                (
                    c
                    for c in candidates[1:]
                    if not c.manual and match_key(c.name) not in contested_keys_all and c.name not in manual
                ),
                None,
            )
            if later is not None:
                rivals = tuple(sorted(i for other in owners_of_display - {index} for i in brands[other].ids))
                plan._fallbacks[index] = DisplayFallback(wanted_source, later.source, rivals)
                display = later.name
        # 显示名对不上唯一的牌子 (别的牌子也叫这个名字) 或自己有规则: 整个牌子不处理.
        if display in manual or (not from_manual and match_key(display) in contested_keys_all):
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
        fallback = plan._fallbacks.get(index)
        used = next((c for c in candidates if c.name == display), None)
        basis = used.source if used is not None else None
        votes = (
            tuple(sorted(votes_of[index].items(), key=lambda item: (-item[1], item[0]))[:DMM_VOTES_IN_EVIDENCE])
            if basis == "dmm"
            else ()
        )
        plan._basis[index] = (basis or "", votes)
        before = previous_of.get(index)
        if before is not None and (before.target != display or (pick is not None and pick.held)):
            plan.display_changes.append(
                DisplayChange(
                    names=names,
                    old=before.target,
                    new=display,
                    leader=pick.leader if pick is not None else display,
                    basis=basis or "",
                    votes=votes,
                    held=pick is not None and pick.held and before.target == display,
                )
            )
        for name in names:
            if (
                name == display
                or name in manual
                or match_key(name) in excluded_keys
                or match_key(name) in contested_keys
            ):
                continue
            plan.rules[name] = PlannedRule(
                source=name,
                target=display,
                ids=brand.ids,
                twin=brand.twin,
                fallback=fallback,
                basis=basis,
                votes=votes,
            )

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
        basis, votes = plan.basis_of(index)
        plan.rules[name] = PlannedRule(
            source=name,
            target=display,
            ids=brands[index].ids,
            twin=brands[index].twin,
            fallback=plan._fallbacks.get(index),
            basis=basis or None,
            votes=votes,
        )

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


def kept_japanese_names(
    plan: NamePlan, names: Collection[str], order: Sequence[NameSource], manual: Mapping[str, RuleEntry]
) -> dict[str, UnmappedReason]:
    """(fork) 该用英文名却只能保持日文的名字 → 原因: 牌子认得出, 显示名退到了日文名. 只用于「未映射」清单, 不影响规则与改名.

    设置顺序里英文排在日文前面时才算 (厂牌默认用日文, 不会列出); 手动名、不含汉字和假名的写法不列.
    """
    if NameSource.EN not in order or NameSource.JA not in order[order.index(NameSource.EN) :]:
        return {}
    manual_targets = {r.target_name for r in manual.values() if r.target_name}
    out: dict[str, UnmappedReason] = {}
    for name in names:
        if name in manual or name in manual_targets or not has_han_or_kana(name):
            continue
        owners = plan.owners_of(name)
        if len(owners) != 1:
            continue
        (index,) = owners
        if plan.basis_of(index)[0] != NameSource.JA:
            continue
        fallback = plan.fallback_of(index)
        out[name] = UnmappedReason.EN_NAME_TAKEN if fallback is not None else UnmappedReason.NO_EN_NAME
    return out


@dataclass(frozen=True, slots=True)
class RuleDiff:
    """库里现有自动规则与算出来的规则的差: 要新增、改、删的来源名."""

    added: tuple[str, ...] = ()
    changed: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    stamped: tuple[str, ...] = ()
    """目标没变、只有依据变了 (显示名取自的来源、按片统计、r18dev id、原来空着的导入时间……): 只更新依据 (不算规则变了, 不计入 ``total``)."""

    @property
    def total(self) -> int:
        return len(self.added) + len(self.changed) + len(self.removed)


def evidence_identity(evidence: Mapping[str, object] | None) -> tuple[object, ...]:
    """依据里决定规则是否算「变了」的部分 (表、id、按片统计、争用、孪生、显示名退位、显示名取自的来源); 导入时间、代码版本与 DMM 票数每次都可能不同, 不参与比较, 否则重跑永远有变化."""
    if not evidence:
        return (None, None, None, None, None, None, None)
    ids = evidence.get("ids")
    by_film = evidence.get("by_film")
    contested = evidence.get("contested_with")
    twins = evidence.get("twins")
    fallback = evidence.get("display_fallback")
    scoped = ("ids_only",) if evidence.get("ids_only") else ()  # (fork)
    return (
        *scoped,
        evidence.get("table"),
        tuple(ids) if isinstance(ids, list | tuple) else (),
        dict(by_film) if isinstance(by_film, Mapping) else None,
        tuple(contested) if isinstance(contested, list | tuple) else None,
        tuple(twins) if isinstance(twins, list | tuple) else None,
        (
            fallback.get("wanted"),
            fallback.get("used"),
            tuple(fallback.get("contested_with") or ()),
        )
        if isinstance(fallback, Mapping)
        else None,
        evidence.get("display_basis"),
    )


def diff_rules(
    existing: Mapping[str, tuple[str | None, Mapping[str, object] | None]],
    desired: Mapping[str, tuple[str, Mapping[str, object]]],
) -> RuleDiff:
    """``existing`` / ``desired``: 来源名 → (目标, 依据). ``existing`` 只放 origin=r18dev 的行."""
    added = sorted(n for n in desired if n not in existing)
    # 「改」只指目标变了; 只有依据变了 (显示名取自的来源、按片统计、r18dev id、导入时间……) 的行算 ``stamped``: 只更新依据, 不记改动、不触发备份.
    changed = sorted(n for n, (target, _evidence) in desired.items() if n in existing and existing[n][0] != target)
    removed = sorted(n for n in existing if n not in desired)
    stamped = sorted(
        n
        for n, (_target, evidence) in desired.items()
        if n in existing
        and n not in changed
        and (
            evidence_identity(existing[n][1]) != evidence_identity(evidence)
            or ((evidence or {}).get("imported_at") is not None and (existing[n][1] or {}).get("imported_at") is None)
        )
    )
    return RuleDiff(tuple(added), tuple(changed), tuple(removed), tuple(stamped))


# --- 按片反查 ---

MIN_RULE_FILMS = 2
"""写名字级按片规则至少要认到的片数 (还要 >= 总片数的一半), 否则只把认到的片做片级改动."""
SAMPLE_NUMBERS = 5
"""冲突里列出的样例番号数."""


@dataclass(frozen=True, slots=True)
class FilmRef:
    """库里带某个名字的一部片: 影片 id、番号、发行年份 (给 ``pick_rows`` 选行用, 取不到为 ``None``)."""

    metadata_id: int
    number: str
    year: int | None


@dataclass(frozen=True, slots=True)
class SnapshotBrandId:
    """一部片 r18dev 快照里记的牌子编号 (刮削核对牌子用的编号), 以及比对「重刮会不会变」要用的信息."""

    ref: FilmRef
    brand_id: int
    """快照里的牌子编号 (maker_id / label_id)."""
    content_id: str | None
    """快照里记的 r18dev 行 (content_id, ``external_id``); 没记为 ``None``."""
    r18_sourced: bool
    """这个字段实际取值的站就是 r18dev: 值本身来自 r18dev, 快照过期时值也旧 (不固定编号, 单独列出); 取值站是 dmm 的不进来."""


@dataclass(frozen=True, slots=True)
class SitedName:
    """某部片某个站点的原始快照里这个字段写着的名字: 它是不是这部片这个字段实际取值的那个站 (``field_sources``) 要分开看."""

    ref: FilmRef
    current: str
    """片现在的值."""
    spelling: str
    """快照里的写法."""
    site: str
    """快照所属的站 (``Metadata.raw`` 的键, 如 ``dmm`` / ``r18dev:jp`` / ``local_nfo``)."""
    source: str | None
    """这部片这个字段实际取值的站 (``Metadata.field_sources``); 没记录为 ``None``."""

    @property
    def sourced(self) -> bool:
        return self.source is not None and self.site == self.source


def classify_sited(row: SitedName, name: str, target: str | None) -> str | None:
    """一部片某个站快照里的写法 (名字 ``name`` 的某个写法) 当哪种证据:

    - ``"evidence"``: 它是这部片这个字段实际取值的站 (旧 NFO 不算: 它只当旁证), 而且规则会改到这部片 (现值还是这个来源名, 或已被规则改成目标), 能挡规则;
    - ``"conflict"``: 取值站是 dmm / r18dev: 它和 r18dev 的牌子编号对不上是数据冲突, 列出来交人看, 不挡规则也不改片;
    - ``"side"``: 不是取值的站 (母公司、发行方、没被采用的旧 NFO): 只是旁证, 不挡规则, 单独列出;
    - ``None``: 快照里的值就是规则目标 (显示名) 本身, 不算证据.
    """
    if target is not None and row.spelling == target:
        return None
    if not row.sourced or row.site.split(":", 1)[0] == "local_nfo":
        # (fork, 2026-12-19) 旧 NFO 不是可信来源: 即使它恰是取值站 (兜底取的) 也只算旁证, 不挡规则也不当数据冲突.
        return "side"
    if row.site.split(":", 1)[0] in PRIMARY_NAME_SITES:
        return "conflict"
    if match_key(row.current) == match_key(name) or (target is not None and row.current == target):
        return "evidence"
    return "side"


@dataclass(frozen=True, slots=True)
class FilmBrandId:
    """一部片在 r18dev 里选中的行指向的牌子编号 (maker_id / label_id): ``in_r18`` 为假说明 r18dev 没有这部片."""

    in_r18: bool
    brand_id: int | None


@dataclass(frozen=True, slots=True)
class RawFilm:
    """某个来源名在这部片的原始快照 (``Metadata.raw``, 含旧 NFO) 里出现过: 片、它现在的值、它在 r18dev 里的牌子编号."""

    ref: FilmRef
    current: str
    found: FilmBrandId
    spelling: str = ""
    """快照里的原写法 (取值站写的来源名, 同键不同写法也各自保留); 没记录为空."""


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
    name_brands: int = 0
    """名字本身在 r18dev 里对应几个牌子 (按比对键; 0 表示 r18dev 没有这个名字)."""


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
    twin: bool = False
    """牌子是两个孪生牌子并成的."""
    fallback: DisplayFallback | None = None
    """牌子的显示名退位了."""
    basis: str | None = None
    """显示名取自的来源 (依据里记 ``display_basis``)."""
    votes: tuple[tuple[str, int], ...] = ()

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
    """有片指向别的牌子: 规则 (或启用的争用牌子的显示名) 保留, 这些片不动 (已有按片规则被原始快照查出的片会按片改成自己牌子的名字), 交人看."""

    name: str
    target: str
    """规则现在指向的显示名."""
    others: tuple[str, ...]
    """那些片指向的别的牌子 (显示名)."""
    films: int
    contested: bool = False
    """那些牌子正是规则的牌子的争用对象 (争用牌子出现在库里了)."""
    samples: tuple[str, ...] = ()
    """样例番号."""
    keep_rule: bool = True
    """已有的规则原样保留 (来自库里的名字核对, 或只因原始快照里别家的片没法按名字并入); 为假: 没有规则可保留 (启用的争用牌子的显示名), 或规则因别的原因 (来源名两家共用、归了别的牌子等) 删掉, 只逐片改."""
    moved: int = 0
    """这条冲突里已按片改成它自己牌子的显示名的片数 (``films`` 里其余的没动)."""
    suspect: bool = False
    """规则牌子可能有误: 名字下指向别家的片 (``films``) 比指向规则牌子的片 (``own_films``) 还多. 只提示, 不改规则."""
    own_films: int = 0
    """本家的片数: 名字下现在指向规则牌子的片, 和规则写下时认到本牌子的片 (改名之后已不在这个名字下) 里取大的."""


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
    retained_rules: dict[str, ByFilmRule] = field(default_factory=dict)
    """要写、但这个名字下的片逐片处理 (不参与实体的整体改名 / 并入) 的名字级规则: 只因原始快照里有别家的片没按名字并入."""
    raw_kept: set[str] = field(default_factory=set)
    """已有的按片规则被原始快照里别家的片挡下、这次不再按名字并入的名字: 规则行原样保留, 别家的片逐片改回自己牌子的名字."""
    _override: dict[str, UnmappedReason] = field(default_factory=dict, repr=False)
    """按片有结论的名字 (仍留在未映射里的) 的新原因."""
    _handled: set[str] = field(default_factory=set, repr=False)
    """按片处理完 (写了规则, 或每部片都改了) 的名字."""

    def unmapped_reasons(self, reasons: Mapping[str, UnmappedReason]) -> dict[str, UnmappedReason]:
        """按名字比对的未映射原因里, 去掉按片处理完的, 换上按片的新原因."""
        return {name: self._override.get(name, reason) for name, reason in reasons.items() if name not in self._handled}

    def all_rules(self) -> dict[str, ByFilmRule]:
        return {**self.extra_rules, **self.rules}


type _Analysis = tuple[Sequence[tuple[FilmRef, FilmBrandId]], dict[int, list[FilmRef]], int, int]


def plan_by_film(
    plan: NamePlan,
    reasons: Mapping[str, UnmappedReason],
    films: Mapping[str, Sequence[tuple[FilmRef, FilmBrandId]]],
    *,
    exclude: Collection[str] = (),
    existing: Mapping[str, tuple[str | None, Mapping[str, object] | None]] | None = None,
    present: Collection[str] = (),
    entity_names: Collection[str] = (),
    generic: Collection[str] = (),
    raw_films: Mapping[str, Sequence[RawFilm]] | None = None,
    guarded: Mapping[str, int] | None = None,
) -> ByFilmPlan:
    """按片反查: ``reasons`` 是名字比对的未映射原因 (``classify_library_names``), ``films`` 是每个名字下每部片查到的牌子编号.

    只处理原因是 none / multiple 且不在排除名单 (按比对键) 里的名字 (手动规则的名字名字比对就认得, 不在 ``reasons`` 里):

    - 认到牌子的片全指向同一个可用的牌子, 且认到的片 >= 2 并 >= 总片数的一半 (名字不是泛称) → 名字级规则 (名字所属的牌子不空时, 片指向的牌子必须在其中,
      否则 ``owner_mismatch``); 认到的片不够多或名字是泛称 (``generic``: 厂牌名和一个有多个厂牌的片商同键, 或反过来) → 只把认到的片做片级改动;
    - 指向两个及以上牌子 → 不写规则, 每部认到可用牌子的片各改成自己牌子的显示名; 仍剩片的名字原因记 ``split``;
    - 一部都认不到 → ``not_in_r18`` (r18dev 都没有) 或 ``no_brand_in_r18`` (有片但没牌子编号);
    - 只指向被跳过的牌子 → 不写、不改, 原因不变.

    「可用」: 牌子没被跳过; 或牌子的所有显示名来源都被别的 r18dev 牌子占着 (争用), 且争用的牌子在库里都不存在 -- 「库里在」指有片指向它, 或库里
    (在用的名字 ∪ 实体表名字, 含孤儿与排除名单里的) 有比对键落在它任何名字上的名字、其下有片没认到本牌子. 这样的牌子规则依据记 ``contested_with``,
    牌子里没被争用的名字一并写规则. 争用的牌子在库里也有时不猜, 原因 ``contested_in_library``.

    ``existing`` 是库里已有的自动规则 (来源名 → (目标, 依据)): 其中带 ``by_film`` 的, 来源名在库里 (``present``) 时重新核对, 片都还指向规则的牌子
    (或认不到) 照旧, 有片指向别的牌子则规则保留、那些片不动、列进 ``conflicts``; 来源名不在库里 (已改名) 时只要依据里的 id 还在同一个牌子就保留,
    目标按当前显示名重算. 对每条带 ``by_film`` 的规则, ``raw_films`` (原始快照里出现过这个来源名的片) 再逐片核对: 指向别的牌子的列进
    ``conflicts``, 认得到可用牌子的按片改成它自己牌子的显示名 (规则保留). 启用的争用牌子的显示名本身: 认到牌子的片都指向这个牌子才算处理完, 否则列冲突,
    别家的片落在这个显示名里而别家有可用的、不同的显示名时逐片改成别家自己的显示名.

    名字级规则只在证据一致时才写 (或保留): 名字的比对键属于两个及以上牌子 (含退位后被让出的写法) 不写, 只逐片改; ``raw_films`` (原始快照里这个字段出现过
    这个来源名 -- 按比对键 -- 的片) 里有片指向别的牌子也不整体改名 / 并入: 规则保留 (只写给片指向的牌子就是名字拥有者的名字, 别家的片绝不写成
    指向别家的规则), 别家的片逐片改成自己牌子的显示名. 已有按片规则的名字, 拥有者就是规则的牌子 (r18dev 不认识这个名字时也一样): 按片阶段的多数票
    绝不把它改指别的牌子 (r18dev 更正了牌子归属时也只逐片改、列冲突交人看). 已有的规则只有在原始快照是唯一拦截原因时才保留 (``raw_kept``),
    别的原因照常删; 保留的规则同样不形成多跳, 牌子的显示名换了时目标按当前显示名重算.
    保留下来的规则 (来源名已不在库里) 每次都核对来源名现在归谁: 被别的牌子占用、或来源名成了某个显示名 / 规则目标 (会形成两跳) 就不保留.

    ``guarded``: 名字比对写的名字级规则被原始快照否掉的名字 (``guard_rules_by_raw``) → 它原来的牌子序号: 这些名字已有的规则 (来源名在
    ``existing`` 里) 原样保留 (``raw_kept``; 规则目标只会是这个牌子), 别家的片按原始快照逐片改回自己牌子的显示名.
    """
    existing = existing or {}
    excluded = {match_key(n) for n in exclude}
    generic_names = set(generic)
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

    # 争用牌子的启用: 以前写过带 by_film 又带 contested_with 的规则的牌子一直启用 (规则不因争用牌子后来出现而变来变去).
    # 但只要启用它的规则这次同步里都没留下, 启用就跟着没有 (见末尾), 补写的规则不拖到下一次才删.
    activated: set[int] = set()  # 这次同步里新用到的 (片级改动 / 新写或保留的规则)
    inherited: dict[int, set[str]] = defaultdict(set)  # 牌子序号 → 以前启用它的规则的来源名
    for source, (_target, evidence) in existing.items():
        if match_key(source) in excluded:
            continue  # 排除名单里的来源名的规则这一次就会被删, 不再维持牌子的启用
        index = rule_index_of(evidence)
        if (
            index is not None
            and plan.contested_of(index) is not None
            and (evidence or {}).get("contested_with")
            and isinstance((evidence or {}).get("by_film"), Mapping)
        ):
            inherited[index].add(source)

    # 第一遍: 每个候选名字的片指向哪些牌子.
    analysed: dict[str, _Analysis] = {}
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

    # 库里在的名字 (按比对键查): 在用的名字 ∪ 实体表里的名字 (含没有影片的孤儿实体).
    names_by_key: dict[str, list[str]] = defaultdict(list)
    for name in {*present, *entity_names}:
        names_by_key[match_key(name)].append(name)

    def unrecognised(name: str, index: int) -> bool:
        """库里这个名字下是否有片没认到牌子 ``index`` (没做按片查询的名字、孤儿一律算有)."""
        found = analysed.get(name)
        return found is None or len(found[0]) > len(found[1].get(index, ()))

    in_library_cache: dict[tuple[int, int], bool] = {}

    def in_library(rival: int, index: int) -> bool:
        """争用方 ``rival`` 算不算「库里在」(对牌子 ``index`` 而言): 有片指向它, 或库里有比对键落在它任何名字上、片没全认到 ``index`` 的名字."""
        key = (rival, index)
        if key not in in_library_cache:
            in_library_cache[key] = rival in pointed or any(
                unrecognised(name, index)
                for rival_key in {match_key(n) for n in plan.brand_of(rival).names()}
                for name in names_by_key.get(rival_key, ())
            )
        return in_library_cache[key]

    def blocked(index: int) -> bool:
        contested = plan.contested_of(index)
        return contested is not None and any(in_library(rival, index) for rival in contested[1])

    def display_for(index: int) -> str | None:
        shown = plan.display_of(index)
        if shown is not None:
            return shown
        contested = plan.contested_of(index)
        if contested is None or blocked(index) or contested[0] in plan._manual_names:
            return None
        return contested[0]

    def contested_with(index: int) -> tuple[int, ...]:
        contested = plan.contested_of(index)
        if contested is None or plan.display_of(index) is not None:
            return ()
        return tuple(sorted(i for other in contested[1] for i in plan.brand_of(other).ids))

    def brand_name(index: int) -> str:
        contested = plan.contested_of(index)
        return plan.display_of(index) or (contested[0] if contested else plan.brand_of(index).names()[0])

    def make_rule(name: str, display: str, index: int, counts: dict[str, int], *, retained: bool = False) -> ByFilmRule:
        brand = plan.brand_of(index)
        basis, votes = plan.basis_of(index)
        return ByFilmRule(
            name,
            display,
            brand.ids,
            counts,
            retained=retained,
            contested_with=contested_with(index),
            twin=brand.twin,
            fallback=plan.fallback_of(index),
            basis=basis,
            votes=votes,
        )

    def samples(refs: Sequence[FilmRef]) -> tuple[str, ...]:
        return tuple(ref.number for ref in refs[:SAMPLE_NUMBERS])

    # 原始快照里出现过来源名的片 (按比对键归并, 同一部片只算一次).
    raw_by_key: dict[str, dict[int, RawFilm]] = defaultdict(dict)
    for raw_name, raw_list in (raw_films or {}).items():
        for raw in raw_list:
            raw_by_key[match_key(raw_name)][raw.ref.metadata_id] = raw

    def raw_found(raw: RawFilm) -> int | None:
        return plan.brand_index(raw.found.brand_id) if raw.found.in_r18 and raw.found.brand_id is not None else None

    def raw_against(name: str, index: int) -> bool:
        """原始快照里出现过这个来源名 (按比对键) 的片, 有没有指向别的牌子."""
        return any(
            (found := raw_found(raw)) is not None and found != index
            for raw in raw_by_key.get(match_key(name), {}).values()
        )

    raw_owner: dict[str, int] = {}
    """要按原始快照核对 (改回被规则改过名的别家的片) 的名字 → 它的牌子序号."""
    raw_blocked: dict[str, str | None] = {}
    """已有规则的名字里, 只因原始快照里有别家的片才没法按名字并入的 (没有别的拦截原因): 规则原样保留, 别家的片逐片改.
    值是规则的牌子现在的显示名 (显示名换了时规则目标按它重算); 守卫挡下的名字为 None (规则由守卫保留, 目标照名字比对)."""

    activated_displays: dict[str, set[int]] = defaultdict(set)
    for index in inherited:
        contested = plan.contested_of(index)
        if contested is not None:
            activated_displays[contested[0]].add(index)

    def film_level(
        name: str, entries: Sequence[object], by_brand: Mapping[int, Sequence[FilmRef]], usable: list[int]
    ) -> None:
        """认到可用牌子的片各改成自己牌子的显示名; 全改完算处理完, 仍剩片记 split, 一部都没改且被争用挡着记 contested_in_library."""
        changed = 0
        for index in usable:
            display = display_for(index) or ""
            if plan.display_of(index) is None:
                activated.add(index)
            for ref in by_brand[index]:
                if display != name:
                    out.film_changes.append(
                        FilmChange(ref.metadata_id, ref.number, name, display, plan.brand_of(index).ids)
                    )
                changed += 1
        if not changed:
            if any(blocked(i) for i in by_brand):
                out._override[name] = UnmappedReason.CONTESTED_IN_LIBRARY
        elif changed == len(entries):
            out._handled.add(name)
        else:
            out._override[name] = UnmappedReason.SPLIT

    for name, (entries, by_brand, not_in, no_brand) in analysed.items():
        resolved = sum(len(v) for v in by_brand.values())
        out.stats[name] = ByFilmStats(
            films=len(entries),
            resolved=resolved,
            not_in_r18=not_in,
            no_brand=no_brand,
            name_brands=len(plan.owners_of(name)),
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
        activated_here = activated_displays.get(name)
        if activated_here:
            # 启用的争用牌子的显示名本身: 认到牌子的片都指向这个牌子 (或它的孪生, 已并成同一个牌子) 才算处理完;
            # 有片指向别的牌子 (争用方的片落进了这个名字) 就列冲突, 规则保留、片不动.
            others = sorted(set(by_brand) - activated_here)
            # 这个牌子的片正用着它的显示名 (争用方不在库里): 与普通路径 (名字就是显示名) 一样就此启用, 不因启用它的旧规则这次删掉而先删后写.
            activated.update(i for i in activated_here if i in by_brand and display_for(i) is not None)
            if not others:
                out._handled.add(name)
            else:
                # 别家有可用的、不同于本显示名的显示名: 它的片逐片改成别家自己的显示名 (与 raw 核对同一做法); 分不清的 (显示名相同) 只列不动.
                moved = 0
                for i in others:
                    own = display_for(i)
                    if own is None or own == name:
                        continue
                    if plan.display_of(i) is None:
                        activated.add(i)
                    for ref in by_brand[i]:
                        out.film_changes.append(
                            FilmChange(ref.metadata_id, ref.number, name, own, plan.brand_of(i).ids)
                        )
                        moved += 1
                if moved == sum(len(by_brand[i]) for i in others):
                    out._handled.add(name)
                else:
                    out._override[name] = UnmappedReason.CONTESTED_IN_LIBRARY
                out.conflicts.append(
                    ByFilmConflict(
                        name=name,
                        target=name,
                        others=tuple(brand_name(i) for i in others),
                        films=sum(len(by_brand[i]) for i in others),
                        contested=True,
                        samples=samples([ref for i in others for ref in by_brand[i]]),
                        keep_rule=False,
                        moved=moved,
                    )
                )
            continue
        counts = {"films": len(entries), "resolved": resolved, "not_in_r18": not_in, "no_brand": no_brand}

        rule_row = existing.get(name) if name not in generic_names else None
        rule_index = rule_index_of(rule_row[1]) if rule_row is not None else None
        rule_shown = (
            rule_display(rule_index, rule_row[1])
            if rule_row is not None
            and rule_index is not None
            and isinstance((rule_row[1] or {}).get("by_film"), Mapping)
            else None
        )
        shared = len(plan.owners_of(name)) > 1  # 名字的比对键属于两个及以上牌子: 不写 (也不留) 名字级规则, 只逐片改
        if (
            rule_row is not None
            and rule_index is not None
            and rule_shown is not None
            and not shared
            and not raw_against(name, rule_index)
        ):
            others = sorted(set(by_brand) - {rule_index})
            if others:
                contesters = plan.contested_of(rule_index)
                foreign_films = sum(len(by_brand[i]) for i in others)
                # 本家的片数取三者里最大的 (它们可能是同一批片, 不相加): 名字下现在指向规则牌子的片; 规则写下时认到本牌子的片 (改名之后已不在这个名字下);
                # 原始快照 (取值站的) 里写着这个来源名、在 r18dev 里属于规则牌子的片 (规则写下之后新来的本家片被规则直接改成显示名, 既不在名字下也不在上一项里).
                recorded = (rule_row[1] or {}).get("by_film")
                own_films = max(
                    len(by_brand.get(rule_index, ())),
                    int(recorded.get("resolved", 0)) if isinstance(recorded, Mapping) else 0,
                    sum(1 for raw in raw_by_key.get(match_key(name), {}).values() if raw_found(raw) == rule_index),
                )
                out.conflicts.append(
                    ByFilmConflict(
                        name=name,
                        target=rule_row[0] or rule_shown,
                        others=tuple(brand_name(i) for i in others),
                        films=foreign_films,
                        contested=contesters is not None and any(i in contesters[1] for i in others),
                        samples=samples([ref for i in others for ref in by_brand[i]]),
                        suspect=foreign_films > own_films,
                        own_films=own_films,
                    )
                )
                out._override[name] = UnmappedReason.BY_FILM_CONFLICT
                continue
            if plan.display_of(rule_index) is None:
                activated.add(rule_index)
            out.rules[name] = make_rule(name, rule_shown, rule_index, counts)
            out._handled.add(name)
            continue

        if (
            rule_row is not None
            and rule_index is not None
            and rule_shown is not None
            and not shared
            and not (plan.owners_of(name) and rule_index not in plan.owners_of(name))
            and raw_against(name, rule_index)
        ):
            # 没有别的拦截原因 (牌子还在、显示名算得出、名字不是多家共用), 只有原始快照里别家的片
            raw_blocked[name] = rule_shown
        if not by_brand:
            out._override[name] = UnmappedReason.NO_BRAND_IN_R18 if no_brand else UnmappedReason.NOT_IN_R18
            continue
        owners = plan.owners_of(name)
        if (
            owners and not set(by_brand) <= owners and name not in (guarded or {})
        ):  # 守卫挡下的名字: 别家的片有原始快照作证, 逐片改成它自己牌子的显示名
            out._override[name] = UnmappedReason.OWNER_MISMATCH  # 片指向的牌子不是这个名字的拥有者: 不猜
            continue
        usable = [i for i in sorted(by_brand) if display_for(i) is not None]
        if len(by_brand) == 1:
            if not usable:
                if blocked(next(iter(by_brand))):
                    out._override[name] = UnmappedReason.CONTESTED_IN_LIBRARY
                continue
            (index,) = usable
            display = display_for(index) or ""
            # 片指向的牌子不是这个名字的拥有者 (含守卫挡下的名字: 拥有者就是 guarded[name]; 已有按片规则的名字: 拥有者就是规则的牌子,
            # r18dev 不认识这个名字时也一样): 别家的片只逐片改, 绝不写指向别家的名字级规则. r18dev 更正了牌子归属时规则也不跟过去, 只逐片改、列冲突交人看.
            foreign = (
                (bool(owners) and index not in owners)
                or (guarded is not None and guarded.get(name, index) != index)
                or (rule_index is not None and index != rule_index)
            )
            if name == display:
                if plan.display_of(index) is None:
                    activated.add(index)
                out._handled.add(name)
            elif (
                resolved >= MIN_RULE_FILMS
                and resolved * 2 >= len(entries)
                and name not in generic_names
                and not shared
                and not foreign
                and not raw_against(name, index)
            ):
                if plan.display_of(index) is None:
                    activated.add(index)
                out.rules[name] = make_rule(name, display, index, counts)
                out._handled.add(name)
            else:
                if (
                    resolved >= MIN_RULE_FILMS
                    and resolved * 2 >= len(entries)
                    and name not in generic_names
                    and not shared
                    and not foreign
                ):
                    # 只因原始快照里有别家的片没按名字并入: 规则照写 (刮削核对牌子把别家的片挡在规则外), 但这个名字下的片逐片处理.
                    out.retained_rules[name] = make_rule(name, display, index, counts)
                film_level(name, entries, by_brand, usable)  # 证据不够 / 泛称: 只改认到的片
            continue
        film_level(name, entries, by_brand, usable)

    # 已有规则但这次没有保留 (证据不一致、来源名被别家占用等): 被它改过名的别家的片, 在下面按原始快照改回去.
    for name, (_target, evidence) in existing.items():
        index = rule_index_of(evidence)
        if (
            index is not None
            and name not in out.rules
            and name not in raw_owner
            and match_key(name) not in excluded
            and isinstance((evidence or {}).get("by_film"), Mapping)
        ):
            raw_owner[name] = index

    for name, owner in (guarded or {}).items():
        if name not in out.rules and name in existing:
            if rule_index_of(existing[name][1]) in (None, owner):
                # 守卫挡下的名字: 名字比对本来要写的规则只被原始快照否掉. 已有的行是指向别的牌子的旧按片规则时不算 (它因别的原因作废, 不再维持那个牌子的启用).
                raw_blocked[name] = None
            raw_owner.setdefault(name, owner)

    # 来源名已不在库里 (已改名) 的按片规则: 牌子还在、显示名算得出就保留.
    for name, (_target, evidence) in sorted(existing.items()):
        by_film = (evidence or {}).get("by_film")
        index = rule_index_of(evidence)
        if (
            name in out.rules
            or name in plan.rules
            or name in present
            or name in generic_names
            or match_key(name) in excluded
            or not isinstance(by_film, Mapping)
            or index is None
        ):
            continue
        display = rule_display(index, evidence)
        if display is None:
            continue
        owners = plan.owners_of(name)
        if len(owners) > 1 or (owners and index not in owners):
            continue  # 来源名现在属于别的牌子 (新数据包里出了同名牌子): 不保留, 否则会把别家的片并过来
        if raw_against(name, index):
            raw_owner[name] = index
            raw_blocked[name] = display  # 来源名没被别家占用, 唯一的拦截原因是原始快照
            continue  # 原始快照证明来源名两家共用: 不保留名字级规则, 只逐片改
        if plan.display_of(index) is None:
            activated.add(index)
        out.rules[name] = make_rule(name, display, index, {str(k): int(v) for k, v in by_film.items()}, retained=True)

    raw_kept_now = {name for name in raw_blocked if name in raw_owner and name in existing and name not in out.rules}

    # 会形成多跳的规则丢掉 (与名字比对同一套): 来源名是手动规则的目标的; 目标又是别的自动规则的来源的.
    plan_targets = {rule.target for rule in plan.rules.values()}
    for name in [n for n in out.rules if n in plan._manual_targets or n in plan.displays or n in plan_targets]:
        del out.rules[name]
        out._handled.discard(name)
    for name in [n for n, rule in out.rules.items() if rule.target in plan.rules or rule.target in out.rules]:
        del out.rules[name]
        out._handled.discard(name)
    # 原样保留的规则 (raw_kept) 同样不能形成多跳: 来源名成了手动规则的目标 / 某个显示名 / 名字比对规则的目标的不保留;
    # 牌子的显示名换了的 (旧目标可能已是别的规则的来源), 目标按当前显示名重算 (与来源名已不在库里的保留规则同一做法), 仍只逐片处理、不整体改名.
    for name in sorted(raw_kept_now):
        if name in plan._manual_targets or name in plan.displays or name in plan_targets:
            raw_kept_now.discard(name)
            continue
        shown = raw_blocked[name]
        old_target, evidence = existing[name]
        index = rule_index_of(evidence)
        by_film = (evidence or {}).get("by_film")
        if (
            shown is not None
            and old_target != shown
            and name not in out.retained_rules  # 按片阶段已按现在的片重写过 (同一个牌子)
            and index is not None
            and isinstance(by_film, Mapping)
        ):
            out.retained_rules[name] = make_rule(
                name, shown, index, {str(k): int(v) for k, v in by_film.items()}, retained=True
            )

    # 名字级规则 (含刚被证据挡下、已删掉的) 再按原始快照核对: 规则写进去之后新刮 / 导入的片会被规则直接改成目标, 库里已看不出原来的写法, 只有 raw 里还留着.
    # 来源名按比对键找片; 值等于规则目标 (规则改的) 且指向别的牌子的片按片改成它自己牌子的显示名, 值是别的 (用户或别的规则改过) 的不碰.
    out.raw_kept = raw_kept_now
    changed_ids = {c.metadata_id for c in out.film_changes}
    fix_names: dict[str, tuple[int, set[str]]] = {}
    for name, rule in out.rules.items():
        owner = plan.brand_for_ids(rule.ids)
        if rule.counts and owner is not None:
            fix_names[name] = (owner, {rule.target})
    for name, owner in raw_owner.items():
        targets = fix_names.get(name, (owner, set()))[1]
        if (old := existing.get(name)) is not None and old[0]:
            targets = {*targets, old[0]}
        fix_names[name] = (owner, targets)
    for name, (rule_index, targets) in sorted(fix_names.items()):
        away: dict[int, list[RawFilm]] = defaultdict(list)
        for raw in raw_by_key.get(match_key(name), {}).values():
            if raw.current in (name, "") or raw.current not in targets:
                continue  # 还是来源名的片已在上面按名字核对过; 值不是规则目标的 (用户改过等) 不碰
            found = raw_found(raw)
            if found is not None and found != rule_index:
                away[found].append(raw)
        if not away:
            continue
        conflict_at = next((n for n, c in enumerate(out.conflicts) if c.name == name), None)
        if conflict_at is None:
            conflict_at = len(out.conflicts)
            out.conflicts.append(
                ByFilmConflict(
                    name=name,
                    target=out.rules[name].target if name in out.rules else min(targets),
                    others=tuple(brand_name(i) for i in sorted(away)),
                    films=sum(len(v) for v in away.values()),
                    samples=samples([raw.ref for i in sorted(away) for raw in away[i]]),
                    keep_rule=name in out.rules or name in out.raw_kept,
                )
            )
        moved_raw = 0
        for index in sorted(away):
            display = display_for(index)
            if display is None:
                # 别家的牌子没有显示名 (被跳过、争用): 片停在规则目标上, 改回它取值站快照里的原写法 (不退回套规则目标), 冲突清单照列.
                for raw in away[index]:
                    original = raw.spelling or name
                    if original != raw.current and raw.ref.metadata_id not in changed_ids:
                        changed_ids.add(raw.ref.metadata_id)
                        moved_raw += 1
                        out.film_changes.append(
                            FilmChange(
                                raw.ref.metadata_id, raw.ref.number, raw.current, original, plan.brand_of(index).ids
                            )
                        )
                continue
            if plan.display_of(index) is None:
                activated.add(index)
            for raw in away[index]:
                if display != raw.current and raw.ref.metadata_id not in changed_ids:
                    changed_ids.add(raw.ref.metadata_id)
                    moved_raw += 1
                    out.film_changes.append(
                        FilmChange(raw.ref.metadata_id, raw.ref.number, raw.current, display, plan.brand_of(index).ids)
                    )
        if moved_raw:
            out.conflicts[conflict_at] = replace(
                out.conflicts[conflict_at], moved=out.conflicts[conflict_at].moved + moved_raw
            )

    # 以前靠已有规则启用的牌子: 启用它的规则这次留下 (规则在 out.rules, 或冲突里规则原样保留) 才继续启用.
    kept_sources = {*out.rules, *out.raw_kept, *(c.name for c in out.conflicts if c.keep_rule)}
    activated |= {index for index, sources in inherited.items() if sources & kept_sources}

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
                or name in plan._manual_targets
                or name in out.rules
                or name in plan.rules
                or contested[0] in plan.rules
            ):
                continue
            out.extra_rules[name] = make_rule(name, contested[0], index, {})
    return out


@dataclass(frozen=True, slots=True)
class RawGuarded:
    """名字比对写出的名字级规则被原始快照否掉: 库里有片的某个站点快照 (含旧 NFO) 里这个字段写的是这个来源名、而这部片在 r18dev 里属于别的牌子."""

    name: str
    target: str
    """规则本来要并进的显示名."""
    owner: int
    """规则本来的牌子序号."""
    others: tuple[str, ...]
    """那些片指向的别的牌子 (显示名; 牌子被跳过时是牌子的第一个名字)."""
    films: int
    samples: tuple[str, ...]
    numbers: tuple[str, ...] = ()
    """那些片的番号 (全部)."""


def guard_rules_by_raw(plan: NamePlan, raw_films: Mapping[str, Sequence[RawFilm]]) -> list[RawGuarded]:
    """名字级规则 (名字比对直接写出的, ``plan.rules``) 也核对原始快照: 库里各站快照 (含旧 NFO ``local_nfo``) 里这个字段出现过来源名
    (按比对键, 同键不同写法也算) 的片, 按番号在 r18dev 里认牌子, 只要有片属于别的牌子就不让它整体改名 / 并入 (从 ``plan.rules`` 删掉, 由调用方原样保留成规则),
    改成按片处理 (``plan_by_film``: 名字归类为对应不唯一, 规则本身保留, 别家的片逐片改成自己牌子的显示名). 返回被挡下的规则 (按来源名排序).

    例: 厂牌「縛激」的英文名 SHIGEKI 写成了规则, 可 SGKI-010 的旧 NFO 里厂牌写的就是 SHIGEKI、r18dev 里它属于「職業女子」.
    """
    by_key: dict[str, dict[int, RawFilm]] = defaultdict(dict)
    for raw_name, raw_list in raw_films.items():
        for raw in raw_list:
            by_key[match_key(raw_name)][raw.ref.metadata_id] = raw
    out: list[RawGuarded] = []
    for name, rule in sorted(plan.rules.items()):
        owner = plan.brand_for_ids(rule.ids)
        if owner is None:
            continue
        away: dict[int, list[RawFilm]] = defaultdict(list)
        for raw in by_key.get(match_key(name), {}).values():
            if not raw.found.in_r18 or raw.found.brand_id is None:
                continue
            found = plan.brand_index(raw.found.brand_id)
            if found is not None and found != owner:
                away[found].append(raw)
        if not away:
            continue
        refs = [raw.ref for i in sorted(away) for raw in away[i]]
        out.append(
            RawGuarded(
                name=name,
                target=rule.target,
                owner=owner,
                others=tuple(plan.display_of(i) or plan.brand_of(i).names()[0] for i in sorted(away)),
                films=len(refs),
                samples=tuple(ref.number for ref in refs[:SAMPLE_NUMBERS]),
                numbers=tuple(ref.number for ref in refs),
            )
        )
    for guard in out:
        del plan.rules[guard.name]
    return out


@dataclass(frozen=True, slots=True)
class RawEvidence:
    """原始快照里出现过某些来源名的片, 按站点的角色分三类 (``classify_sited``); 都带它们在 r18dev 里的牌子."""

    evidence: dict[str, list[RawFilm]] = field(default_factory=dict)
    """取值站的快照: 能挡名字级规则."""
    conflict: dict[str, list[RawFilm]] = field(default_factory=dict)
    """取值站是 dmm / r18dev: 和 r18dev 的牌子对不上算数据冲突, 交人看."""
    side: dict[str, list[tuple[str, RawFilm]]] = field(default_factory=dict)
    """别的站 (站名, 片): 旁证."""


@dataclass(frozen=True, slots=True)
class SideEvidenceItem:
    """旁证不一致: 不是这些片取值的站 (母公司、发行方、没被采用的旧 NFO) 在快照里把规则的来源名写成了别的牌子的片 (不挡规则, 只列出来)."""

    name: str
    target: str
    site: str
    films: int
    samples: tuple[str, ...]


def side_disagreements(
    plan: NamePlan, rules: Mapping[str, tuple[str, Sequence[int]]], side: Mapping[str, Sequence[tuple[str, RawFilm]]]
) -> list[SideEvidenceItem]:
    """``rules``: 来源名 → (目标, r18dev id). 对每条规则, 取值站以外的站快照里写着这个来源名、而它在 r18dev 里属于别的牌子的片, 按 (名字, 站) 汇总."""
    out: list[SideEvidenceItem] = []
    for name, (target, ids) in sorted(rules.items()):
        owner = plan.brand_for_ids(ids)
        if owner is None:
            continue
        per_site: dict[str, dict[str, None]] = defaultdict(dict)  # 番号去重 (按插入顺序, 查重 O(1))
        for site, raw in side.get(name, ()):
            if not raw.found.in_r18 or raw.found.brand_id is None:
                continue
            found = plan.brand_index(raw.found.brand_id)
            if found is not None and found != owner:
                per_site[site][raw.ref.number] = None
        out.extend(
            SideEvidenceItem(name, target, site, len(numbers), tuple(list(numbers)[:SAMPLE_NUMBERS]))
            for site, numbers in sorted(per_site.items())
        )
    return out


def data_conflicts(
    plan: NamePlan, rules: Mapping[str, tuple[str, Sequence[int]]], conflict: Mapping[str, Sequence[RawFilm]]
) -> list[ByFilmConflict]:
    """取值站是 dmm / r18dev 的片: 站点快照里的来源名和 r18dev 对牌子的说法不一致, 是两边数据的冲突. 规则与片都不动, 列进冲突清单交人看."""
    out: list[ByFilmConflict] = []
    for name, (target, ids) in sorted(rules.items()):
        owner = plan.brand_for_ids(ids)
        if owner is None:
            continue
        away: dict[int, dict[int, RawFilm]] = defaultdict(dict)
        for raw in conflict.get(name, ()):
            if not raw.found.in_r18 or raw.found.brand_id is None:
                continue
            found = plan.brand_index(raw.found.brand_id)
            if found is not None and found != owner:
                away[found][raw.ref.metadata_id] = raw
        if not away:
            continue
        refs = [raw.ref for i in sorted(away) for raw in away[i].values()]
        out.append(
            ByFilmConflict(
                name=name,
                target=target,
                others=tuple(plan.display_of(i) or plan.brand_of(i).names()[0] for i in sorted(away)),
                films=len(refs),
                samples=tuple(ref.number for ref in refs[:SAMPLE_NUMBERS]),
                keep_rule=True,
            )
        )
    return out
