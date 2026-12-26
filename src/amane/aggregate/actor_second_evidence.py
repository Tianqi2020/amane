"""分类重名 (sougouwiki 标题里的另一个艺名) 的「第二条独立证据」: 纯函数, 不读库, 不联网.

sougouwiki 页面标题把两个演员列成同一人, 但各自只有 1 部独立作品时 (``MIN_MERGE_FILMS`` = 2), 光靠它不够自动合并.
这里在库里**已存的其它站点快照** (``Actor.raw``) 里找第二条证据; 与 sougouwiki 不同站点组 (``source_group``) 的任一站成立即可:

- ``alias``: 某站的页面 (主名 / 现名 / 别名) 同时列出两边的展示名 (页面那位同时叫这两个名字);
- ``site_id``: 两边在同一个站里是同一个站点 id (同一个人的页面);
- ``films``: 一方在某站的页面作品表里, 列出另一方独有的影片 (那站把两边的作品署成同一个人).

只认**可信的快照**: 身份核对记录 (``actor_identity_records``) 里该站不是 ``held`` / ``suspect`` / ``foreign`` / ``unchecked``
(没有记录的站不算: 离线判不出它说的是不是这个人). sougouwiki 自己、gfriends (只按名字找图, 不是独立站)、旧 NFO 不当证据.
站点 id 与作品表还要「页面确实是这一方」: 该站身份核对有作品重合, 或页面上列着这一方自己的名字.
javdatabase 的 id 是按名字的罗马字生成的 (每个艺名一条, 同一个人的两个艺名 id 不同), 不参与 id 比对;
(fork) 罗马字相同的几个人又落在同一页, 它的作品表与主名也不当证据. 站给两人各立一页时, 一方的页面列着另一方的名字只是「用过这个名字」, 不当 ``alias`` 证据;
页面列着两个名字、作品表里却没有本人的片时, 列出对方的片只说明那是对方的页面, 不当 ``films`` 证据.

反证优先 (有就一律不自动处理, 仍交人工): 两边在同一个站里站点 id 明确不同 (两个页面, 不是同一个人).
(fork) 站点 id 不同是软反证 (有的站给每个艺名各建一页): 至少 ``SOFT_OVERRIDE_GROUPS`` 个独立站点组有证据、身材没有相差很大, 并且满足其一时被推翻, 写进 ``id_note``:
两人在另一个站采信的是同一页, 主名与现名正好是两人的展示名 (站点写明改过名); 分开两人的只有一个独立站点组, 而两人在另一个站采信的同一页列着两个名字,
或两人的身高三围至少 ``CLOSE_BODY_FIELDS`` 项相近.
被当证据的名字本身是短假名 / 多人共用别名 (``weak_names``, 调用方按现行口径给出) 时, ``alias`` 不成立.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Literal, NamedTuple

from ..crawlers.actor import ActorMetadata
from ..crawlers.parsing import fold_number
from ..enum_text import enum_text  # (fork)
from ..enums import ActorGender, SiteName
from ..utils.name_key import match_key
from ..utils.name_variants import latin_name_fits
from .actor_dup import is_group_name, normalize_id
from .actor_identity import source_group
from .name_keyed_pages import NAME_KEYED_SITES

__all__ = [
    "EXCLUDED_SITES",
    "SITE_ID_KEYS",
    "UNTRUSTED_STATUSES",
    "Evidence2",
    "PairCast",
    "SecondEvidence",
    "Side",
    "find_second_evidence",
    "trusted_snapshots",
]

UNTRUSTED_STATUSES: frozenset[str] = frozenset({"held", "suspect", "foreign", "unchecked", "unused"})
"""身份核对记录里不可信的状态 (与 ``reviews/rejudge/facet_dedup.py`` 同一口径)."""

EXCLUDED_SITES: frozenset[str] = frozenset({str(SiteName.SOUGOUWIKI), str(SiteName.GFRIENDS), "local_nfo"})
"""不当第二条证据的站: sougouwiki 是被补强的那一条; gfriends 只按名字找图; 旧 NFO 不是可靠来源."""

SITE_ID_KEYS: Mapping[str, str] = {
    "minnano": "minnano",
    "javdb": "javdb",
    "avbase": "avbase",
    "theporndb": "theporndb",
    "wikipedia": "wikidata",
}
"""站 -> 该站快照里代表「同一个页面」的 provider_ids 键."""

SPLIT_ID_KEYS: Mapping[str, str] = {**SITE_ID_KEYS, "javstash": "javstash", "stashdb": "stashdb"}
"""(fork) 看站点有没有给两人各立一页的站; javstash / stashdb 编号不同只用于判断「不构成证据」, 不当合并的反证."""

_MAX_SHOWN = 3

SOFT_OVERRIDE_GROUPS = 2
"""名单分列 (软反证) 被推翻至少要有几个独立站点组的别名互列."""

CLOSE_BODY_FIELDS = 3
"""(fork) 站点 id 不同要靠身材推翻时, 身高三围至少几项相近."""

SOFT_OVERRIDE_HARD_SOURCES = 2
"""同一部片有几个来源都把两人分开列, 就是硬反证 (只有一个来源分列、其它来源只列其中一人才允许被推翻)."""


class PairCast(NamedTuple):
    """两个演员名下影片的出演名单情况 (``Repository.get_pair_cast_context``)."""

    apart: list[str]
    """某个来源的出演名单把两人分开列的番号."""
    multi: list[str]
    """库里挂着多名演员的番号 (名单可能不全, 作品证据不采)."""
    hard: list[str]
    """``apart`` 里 >=2 个来源都分开列的番号 (硬反证)."""


@dataclass(frozen=True)
class Side:
    """比对的一方: 展示名、可信的站点快照 (站 -> 快照)、库里出演的影片 (折叠后的番号)."""

    name: str
    snapshots: Mapping[str, ActorMetadata]
    films: frozenset[str] = frozenset()
    confirmed: frozenset[str] = frozenset()
    """身份核对里有作品重合的站 (页面确实是这一方)."""
    gender: str | None = None
    """``female`` / ``male`` / ``unknown`` (未知或没给按未知)."""


@dataclass(frozen=True)
class Evidence2:
    kind: Literal["alias", "site_id", "films"]
    site: str
    detail: str

    @property
    def group(self) -> str:
        return source_group(self.site)

    def describe(self) -> str:
        return f"{self.site}: {self.detail}"


@dataclass(frozen=True)
class SecondEvidence:
    items: tuple[Evidence2, ...] = ()
    contradictions: tuple[str, ...] = ()
    """反证 (有则不自动处理)."""
    groups: frozenset[str] = field(default_factory=frozenset)
    snapshot_count: int = 0
    """比对用的可信快照份数 (两边合计); 为 0 说明没有其它站的快照可比."""
    note: str = ""
    """名单分列被多站别名推翻时的说明 (写进合并理由)."""
    id_note: str = ""
    """(fork) 站点 id 不同被同页改名推翻时的说明 (写进合并理由)."""
    apart_sites: frozenset[str] = frozenset()
    """(fork) 两人各有一页 (站点 id 不同) 的站; 弱名一方只认有作品重合的站 (``aggregate/actor_pair_settle.py`` 用)."""
    split: bool = False
    """(fork) 有站的站点 id 不同, 不论名字强弱."""
    listed_apart: tuple[str, ...] = ()
    """(fork) 给两人各立一页、又在一方的页面上列着另一方名字的站: 站点知道两人用过同一个名字, 仍当成两个人."""
    main_named: tuple[str, ...] = ()
    """(fork) 一方采信的页面以另一方的展示名 (弱名不算) 作主名或现名的站."""

    @property
    def ok(self) -> bool:
        """有至少一个独立站点组的证据, 且没有反证."""
        return bool(self.groups) and not self.contradictions

    @property
    def strong(self) -> bool:
        """(fork) 不靠 sougouwiki 也成立: 至少 ``SOFT_OVERRIDE_GROUPS`` 个独立站点组, 且没有反证."""
        return self.ok and len(self.groups) >= SOFT_OVERRIDE_GROUPS

    def summary(self) -> str:
        shown = "; ".join(e.describe() for e in self.items[:_MAX_SHOWN])
        more = f" 等共 {len(self.items)} 条" if len(self.items) > _MAX_SHOWN else ""
        return f"{shown}{more}" + "".join(f"; {n}" for n in (self.note, self.id_note) if n)


def trusted_snapshots(
    raw: Mapping[str, object] | None, statuses: Mapping[str, str], fill_only: Collection[str] = ()
) -> dict[str, ActorMetadata]:
    """``Actor.raw`` 里可信的站点快照 (见模块说明); 解析失败或不是字典的忽略. ``statuses``: 站 -> 身份核对状态;
    ``fill_only``: (fork) 只填空采用的站, 当证据时不算数."""
    out: dict[str, ActorMetadata] = {}
    for site, payload in (raw or {}).items():
        status = statuses.get(site)
        if site in fill_only:
            continue
        if site in EXCLUDED_SITES or status is None or status in UNTRUSTED_STATUSES or not isinstance(payload, dict):
            continue
        try:
            out[site] = ActorMetadata.model_validate(payload)
        except ValueError:
            continue
    return out


def _page_names(meta: ActorMetadata) -> set[str]:
    return {k for n in (meta.name, meta.current_name, *meta.aliases) if n and (k := match_key(n))}


def _main_keys(meta: ActorMetadata) -> set[str]:
    """(fork) 页面主名与现名的比对键."""
    return {k for n in (meta.name, meta.current_name) if n and (k := match_key(n))}


def _site_id(site: str, meta: ActorMetadata, keys: Mapping[str, str] = SITE_ID_KEYS) -> str | None:
    key = keys.get(site)
    if key is None or is_group_name(meta.name):
        return None
    return normalize_id(key, meta.provider_ids.get(key))


def gender_contradiction(a: Side, b: Side) -> str | None:
    """两边性别都已知且不同 (一方男一方女): 不是同一个人."""
    known = {"female", "male"}
    if a.gender in known and b.gender in known and a.gender != b.gender:
        sides = " / ".join(f"{side.name}: {enum_text(ActorGender(side.gender))}" for side in (a, b))
        return f"性别不同 ({sides})"
    return None


def find_second_evidence(
    a: Side,
    b: Side,
    *,
    weak_names: Collection[str] = (),
    apart: Collection[str] = (),
    multi_cast: Collection[str] = (),
    apart_hard: Collection[str] = (),
    far: Collection[str] = (),
    close: Collection[str] = (),
) -> SecondEvidence:
    """两个演员之间的第二条独立证据 (规则见模块说明).

    ``weak_names``: 弱名 (短假名 / 多人共用 / 太短或不含汉字假名), 不当名字互认的证据, 且这一方的站点 id / 作品表要有作品重合才算页面是它;
    ``apart``: 某个来源的出演名单把两人分开列的影片番号 (软反证: 站点常把新旧艺名都列进名单, 有 >=2 个独立站点组的页面互列两名时被推翻, 否则算反证); ``multi_cast``: 库里挂着多名演员、名单可能不全的影片番号, 不当作品证据;
    ``far`` / ``close``: (fork) 差别很大 / 相近的身高三围, 只用于推翻站点 id 不同;
    ``apart_hard``: ``apart`` 里被 >=2 个来源都分开列的影片 (硬反证: 多个来源各自把两人分开列, 不是单个站点的写法习惯, 别名互列也推翻不了).
    """
    items: list[Evidence2] = []
    contradictions: list[str] = []
    if (gender := gender_contradiction(a, b)) is not None:
        contradictions.append(gender)
    weak = {k for n in weak_names if (k := match_key(n))}

    keys = {a.name: match_key(a.name), b.name: match_key(b.name)}

    def is_side(side: Side, site: str, meta: ActorMetadata) -> bool:
        """这个站的页面确实是 ``side``: 核对有作品重合, 或页面上列着它自己的名字 (弱名只认作品重合: 按名搜到的页面说明不了什么)."""
        if site in side.confirmed:
            return True
        return keys[side.name] not in weak and keys[side.name] in _page_names(meta)

    # (fork) 站点给两人各立一页的站
    split = {
        site
        for site in a.snapshots.keys() & b.snapshots.keys()
        if (one := _site_id(site, a.snapshots[site], SPLIT_ID_KEYS))
        and (two := _site_id(site, b.snapshots[site], SPLIT_ID_KEYS))
        and one != two
    }
    listed_apart = {
        site
        for owner, other in ((a, b), (b, a))
        for site in split
        if keys[other.name] and keys[other.name] in _page_names(owner.snapshots[site])
    }

    # alias: 某站的页面同时列出两边的名字
    if keys[a.name] and keys[b.name] and not ({keys[a.name], keys[b.name]} & weak):
        for owner, other in ((a, b), (b, a)):
            for site, meta in owner.snapshots.items():
                names = _page_names(meta)
                if site not in split and keys[owner.name] in names and keys[other.name] in names:
                    items.append(
                        Evidence2("alias", site, f"{owner.name} 的页面同时列出「{owner.name}」「{other.name}」")
                    )

    # (fork) 已有站写出两个名字时, 别的站组只写了对方名字的罗马字 (「叶ライラ」写成 Raira Kano) 也算互列
    if explicit := {e.group for e in items}:
        for owner, other in ((a, b), (b, a)):
            for site, meta in owner.snapshots.items():
                if site in split or source_group(site) in explicit or keys[owner.name] not in _page_names(meta):
                    continue
                if latin := next((n for n in meta.aliases if latin_name_fits(other.name, n)), None):
                    items.append(
                        Evidence2(
                            "alias",
                            site,
                            f"{owner.name} 的页面同时列出「{owner.name}」与「{other.name}」的罗马字写法「{latin}」",
                        )
                    )

    # site_id: 同一个站的站点 id 一致 (证据) / 不同 (反证)
    id_conflicts: list[str] = []
    apart_sites = {
        site for site in split if all(keys[side.name] not in weak or site in side.confirmed for side in (a, b))
    }
    apart_groups = {source_group(site) for site in apart_sites}
    for site in sorted(a.snapshots.keys() & b.snapshots.keys()):
        id_a, id_b = (_site_id(site, side.snapshots[site]) for side in (a, b))
        if id_a is None or id_b is None:
            continue
        if id_a != id_b:
            id_conflicts.append(f"{site} 的站点 id 不同 ({a.name}: {id_a} / {b.name}: {id_b})")
        elif is_side(a, site, a.snapshots[site]) and is_side(b, site, b.snapshots[site]):
            items.append(Evidence2("site_id", site, f"站点 id 一致 ({id_a})"))

    # films: 一方的页面作品表里有另一方独有的影片
    for owner, other in ((a, b), (b, a)):
        solo = other.films - owner.films - fold_all(multi_cast)
        if not solo:
            continue
        for site, meta in owner.snapshots.items():
            listed = {fold_number(n) for n in meta.film_numbers if n}
            hit = sorted(solo & listed)
            # (fork) 按罗马字归页的站; 或页面列着两个名字而没有本人的片, 那是对方的页面
            if site in NAME_KEYED_SITES or (keys[other.name] in _page_names(meta) and not owner.films & listed):
                continue
            if hit and is_side(owner, site, meta):
                items.append(
                    Evidence2("films", site, f"{owner.name} 的作品表列出 {other.name} 的 {len(hit)} 部 ({hit[0]})")
                )

    note = ""
    if apart_hard:
        contradictions.append(
            f"出演名单被 {SOFT_OVERRIDE_HARD_SOURCES} 个以上来源都分开列 ({len(apart_hard)} 部, 例 {min(apart_hard)}), 别名互列也推翻不了"
        )
    elif apart:
        alias_groups = sorted({e.group for e in items if e.kind == "alias"})
        if len(alias_groups) >= SOFT_OVERRIDE_GROUPS:
            note = f"名单分列 ({len(apart)} 部, 例 {min(apart)}) 被 {len(alias_groups)} 站别名推翻 ({'、'.join(alias_groups)})"
        else:
            contradictions.append(
                f"出演名单把两人分开列 ({len(apart)} 部, 例 {min(apart)}), 别名互列的独立站点组不足 {SOFT_OVERRIDE_GROUPS} 个"
            )
    groups = frozenset(e.group for e in items)
    # (fork) 站点 id 不同: 有站写明两个名字是同一个人改名前后, 又有别的站作证时推翻, 否则仍是反证
    pair_keys = set(keys.values())
    main_named = sorted(
        {
            site
            for owner, other in ((a, b), (b, a))
            for site, meta in owner.snapshots.items()
            if site not in split | NAME_KEYED_SITES
            and keys[other.name] not in weak
            and keys[other.name] in _main_keys(meta)
        }
    )
    id_note = ""
    if id_conflicts and not weak and not far and len(groups) >= SOFT_OVERRIDE_GROUPS:
        same_page = sorted(e.site for e in items if e.kind == "site_id")
        renamed = [site for site in same_page if pair_keys <= _main_keys(a.snapshots[site])]
        both = [s for s in same_page if pair_keys <= _page_names(a.snapshots[s]) | _page_names(b.snapshots[s])]
        why = ""
        if renamed:
            why = f"{'、'.join(renamed)} 的同一页写明改过名"
        elif len(apart_groups) <= 1 and both:
            why = f"{'、'.join(both)} 的同一页列着两个名字"
        elif len(apart_groups) <= 1 and len(close) >= CLOSE_BODY_FIELDS:
            why = f"身材相近 ({'、'.join(close)})"
        if why:
            sites = "、".join(sorted({e.site for e in items}))
            id_note = f"{'; '.join(id_conflicts)}: {why}, {sites} 把两人当成一个人, 按每个艺名各立一页处理"
    if not id_note:
        contradictions = [*id_conflicts, *contradictions]
    return SecondEvidence(
        tuple(items),
        tuple(contradictions),
        groups,
        len(a.snapshots) + len(b.snapshots),
        note,
        id_note=id_note,
        apart_sites=frozenset(apart_sites),
        split=bool(split),
        listed_apart=tuple(sorted(listed_apart)),
        main_named=tuple(main_named),
    )


def fold_all(numbers: Iterable[str]) -> frozenset[str]:
    """库里影片番号折叠成比对键."""
    return frozenset(fold_number(n) for n in numbers)
