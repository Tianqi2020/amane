"""演员名单的多源合成 (台账 Q69).

名单按「站点组」投票: 同一组的来源共用数据 (dmm 与 r18dev 的数据都来自 DMM; 同站点不同语言节点是同一个站), 只算一票.
规则见 ``merge_actor_lists``; 本模块不碰数据库, 演员库的别名与性别经 ``ActorEntity`` 传入.
"""

import re
import unicodedata
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from ..crawlers.cast_names import clean_cast_names  # (fork)
from ..crawlers.models import FilmActor
from ..enums import ActorGender, SiteName
from ..parsing.actor_name import normalize_actor_name, split_actor_aliases
from ..parsing.actor_scrub import scrub_actor_name
from ..utils.name_key import match_key
from .actor_identity_rules import is_anonymous_name

# javlibrary 每部最多只列 10 位演员 (实测 DAZD-323 实际 53 人、KWBD-446 实际 64 人, 页面没有「更多」); 恰为这个数时名单可能被截断.
JAVLIBRARY_ACTOR_DISPLAY_CAP = 10
# 互不包含的名单里, 不在主名单的人至少要被这么多个站点组给出才补入.
ACTOR_MIN_INDEPENDENT_SOURCES = 2

# 数据同源的站点: 这些站点合成一个站点组.
# - dmm 与 r18dev 的数据都来自 DMM; 网页存档里的 DMM 旧页 / 官网旧页与 dmm / official 是同一份数据.
# - 同一网站的演员资料来源与影片来源是一个站: 演员页作品列表 (身份核对的 ``confirmed_by``) 与该站的影片结果不能算两个独立来源
#   (``sougouwiki_film`` 本身就是读 sougouwiki 的演员页, ``minnano_film`` 与 ``minnano`` 同是みんなのAV).
#   avbase / javdb / theporndb 的演员来源与影片来源同名, 本来就在一组; wikipedia / gfriends 没有影片来源.
_SITE_GROUPS = {
    "dmm": "dmm",
    "dmm_probed": "dmm_probed",  # 按 DVD 商品图规律探测来的封面 (media/dmm_dvd_cover): 自成一组, 不替 dmm 投票也不并入 dmm
    "r18dev": "dmm",
    "wayback_dmm": "dmm",
    "wayback_official": "official",
    "wayback_mgstage": "mgstage",
    "sougouwiki": "sougouwiki_film",
    "minnano": "minnano_film",
}


OFFICIAL_ACTOR_SITES: frozenset[str] = frozenset(
    str(site)
    for site in (
        SiteName.DMM,
        SiteName.R18DEV,
        SiteName.WAYBACK_DMM,
        SiteName.OFFICIAL,
        SiteName.WAYBACK_OFFICIAL,
        SiteName.MGSTAGE,
        SiteName.PRESTIGE,
        SiteName.DEEPS,
        SiteName.GLORYQUEST,
        SiteName.NAGAE,
        SiteName.WAAP,
        SiteName.MOUSOUZOKU,
        SiteName.AURORA,
        SiteName.SOD_SELECT,
    )
)
"""官方来源 (发行方 DMM 与它的镜像 r18dev、片商官网): 它们列了名单时是出演者的依据. 只收爬虫会核对品番的站: deeps / gloryquest / nagae /
waap / mousouzoku / aurora / sod_select 核对页面自报的品番, mgstage / prestige 逐档按番号核对; giga 的检索可能退回首条结果、faleno / dahlia 只按番号
拼出的地址取页面而不核对页面自报的品番, 不算. 聚合 / 索引站 (javbus、javdb、javlibrary、avbase 等)
抄录 / 收录而来, 不算 (用户 2026-12-15 定)."""

NON_ACTOR_VOTER_SITES = frozenset({"local_nfo"})
"""官方有名单时, 补入非官方站独有的人不计这些来源的票: 旧 NFO 多半是 MDCx 从 javbus、javdb 抄来的, 不是独立来源."""


CORROBORATE_ONLY_SITES: frozenset[str] = frozenset({str(SiteName.HMV)})
"""(fork) 出演者只作佐证的站 (清单 A-39: HMV 零售站): 只给别的来源也列了的人加一票, 单独列的人不进名单, 它的名单不当主选."""


def corroborate_only(key: str) -> bool:
    """来源键 (``site`` 或 ``site:lang``) 的出演者只作佐证 (``CORROBORATE_ONLY_SITES``)."""
    return key.split(":", 1)[0] in CORROBORATE_ONLY_SITES


def live_official_lists(snapshots: Mapping[str, Mapping[str, object]]) -> dict[str, list[str]]:
    """各站快照 (站键 -> 快照) 里官方来源 (``OFFICIAL_ACTOR_SITES``) 给出的非空演员名单, 与主合并同一口径只取「活」的快照:
    身份未定 (``held``) / 降级 (``demoted``) / 被排除的、过期的 (``_stale``) 不算 (与 ``_live_web_actor_names`` 一致)."""
    out: dict[str, list[str]] = {}
    for key, snapshot in snapshots.items():
        if (
            key.split(":", 1)[0] not in OFFICIAL_ACTOR_SITES
            or not isinstance(snapshot, Mapping)
            or "_stale" in snapshot
        ):
            continue
        identity = snapshot.get("_identity")
        if isinstance(identity, Mapping) and identity.get("state") != "released":
            continue
        actors = snapshot.get("actors")
        if isinstance(actors, list):
            names = _snapshot_actor_names(actors)
            if names:
                out[key] = names
    return out


def has_official_list(
    official_lists: Mapping[str, Sequence[str]], online_names: Sequence[str], same: Callable[[str, str], bool]
) -> bool:
    """有官方来源给了「有资格」的名单: ``official_lists`` 是活的官方名单 (``live_official_lists``), 且与 ``online_names`` (合并后的网上名单)
    至少一人相同 (``same`` 与主合并的 ``eligible`` 同一个比对: 零交集的官方快照当误配, 不算有官方名单)."""
    return any(names and any(same(n, o) for n in names for o in online_names) for names in official_lists.values())


@dataclass(frozen=True)
class ActorEntity:
    """演员库里按展示名或别名命中的实体. ``ids`` 为空表示没命中或命中多个实体 (歧义不猜); ``gender`` 取实体已知性别."""

    ids: frozenset[int] = frozenset()
    gender: ActorGender = ActorGender.UNKNOWN
    ambiguous: bool = False
    """名字在演员库里命中了多个实体 (同名异人): 单凭这个名字定不下是谁."""
    protected: bool = False
    """实体带变性者 / 伪娘标记 (``performer_flag``): 无论来源把性别标成什么, 都不当男优从名单里去掉."""
    gender_confirmed: bool = False
    """实体的性别经演员资料站证实 (不是只来自影片出演名单 ``film_cast`` / 旧 NFO): 只有这样的男性别才够用来从名单里去人."""
    placeholder: bool = False
    """唯一命中的实体是占位: 没有资料项 / 头像、除本片外没有出演过别的影片 (多半是这次刮削刚建的): 当作库里查不到."""
    lone: bool = False
    """唯一命中的实体除本片外, 库里没有别的影片 (名单来自网上来源的) 列了他, 不论资料齐不齐: 资料可能是系统按本片写进库的名字刮来的,
    不是他出演本片的证据 (``_has_film_evidence``)."""
    established: bool = False
    """唯一命中的实体有资料项、且在库里出演不少于 ``rescue.ESTABLISHED_MIN_FILMS`` 部 (只数网上来源): 名字再短也不会是同名的另一个人, 单站短名可直接用."""
    candidates: frozenset[int] = frozenset()
    """名字 (展示名或别名) 命中的全部实体 id. 同名异人时 ``ids`` 为空、候选在这里 (短名换全名写法要核全名的实体在不在里面);
    只命中一个实体时与 ``ids`` 相同. 没查到为空."""
    settled_by: tuple[str, ...] = ()
    """同名异人按本片证据定出了实体 (``settle_by_film_pages``) 时的依据: 演员页作品列表列了本片、身份核对已采用的站. 这时 ``ids`` 是定出的那一个."""
    display: str = ""
    """``settled_by`` 非空时定出的实体的展示名: 名单里这个人改写成它 (``_settle_resolved_names``), 落库按展示名精确挂到这个实体上,
    不会因为名字仍是几个实体共用的别名而另建一个实体."""
    film_pages: tuple[str, ...] = ()
    """``ids`` 里的实体有哪些演员资料站 (身份核对已采用) 的作品列表列了本片; 只在给了本片番号时查 (``load_actor_identity``)."""
    known_names: tuple[str, ...] = ()
    """(fork) 实体的展示名、别名与各资料页的主名和别名 (认改名, ``cast_ruling``); 只在给了本片番号时查."""
    identity_verified: bool = False
    """(fork) 唯一命中的实体有身份核对已采用的资料页 (``cast_ruling`` 整份采用名单时要它); 只在给了本片番号时查."""
    birthday: str = ""
    """(fork) 唯一命中的实体的生日 (``cast_ruling`` 分两个名相同的人用); 只在给了本片番号时查."""
    first_work: str = ""
    """(fork) 唯一命中的实体除本片外已知最早作品日 (``YYYY-MM-DD``, ``get_actor_work_spans``); 只在给了本片番号时查."""
    last_work: str = ""
    """(fork) 同上, 已知最晚作品日."""


def settle_by_film_pages(
    candidates: Collection[int], pages: Mapping[int, Collection[str]], persons: Sequence[Collection[int]] = ()
) -> frozenset[int] | None:
    """同名异人的候选实体里定出本片是谁: 演员页作品列表列了本片 (``pages``: 实体 id -> 这样的站, 身份核对已采用) 的独立站点组数最多、
    且严格多于其余每个候选的那一个 (STSK-143: 一个候选有三个资料站的作品列表列了本片, 另一个只有一个站). ``persons`` 是重复建档的同一人分组
    (站点 id 一致, ``Repository.get_actor_person_groups``): 同一人的几个实体合起来算一个候选 (STSK-112: 「れおな」与「冨安れおな」两个实体是同一人).
    返回定出的那个人的实体 id (同一人的几个实体都在里面); 都没有、或并列时定不下, 返回 ``None``."""
    wanted = set(candidates)
    groups: list[frozenset[int]] = []
    for person in persons:
        members = frozenset(person) & wanted
        if members:
            groups.append(members)
    grouped = {i for g in groups for i in g}
    groups.extend(frozenset({i}) for i in sorted(wanted - grouped))
    counts = [(g, len({site_group(site) for i in g for site in pages.get(i, ())})) for g in groups]
    best = max((n for _, n in counts), default=0)
    if best < 1:
        return None
    winners = [g for g, n in counts if n == best]
    return winners[0] if len(winners) == 1 else None


def library_linked(identity: Mapping[str, ActorEntity]) -> Callable[[str, str], bool]:
    """(fork) 两个写法在演员库里连得上: 一方 (或其括号写法) 是同名异人, 命中的实体里有另一方的实体.

    ``_Matcher`` 对同名异人不给实体 (歧义不猜); 同一部片里官方写了另一个名字、位置上就是她时, 拿它认歧义名是谁
    (``official_cast.reconcile_official_cast``)."""
    matcher = _Matcher(identity)

    def entities(name: str) -> frozenset[int]:
        found: set[int] = set()
        for piece in matcher.pieces(name):
            entity = identity.get(piece)
            if entity is not None:
                found |= entity.ids | entity.candidates
        return frozenset(found)

    def ambiguous(name: str) -> bool:
        return any((entity := identity.get(piece)) is not None and entity.ambiguous for piece in matcher.pieces(name))

    return lambda a, b: (ambiguous(a) or ambiguous(b)) and bool(entities(a) & entities(b))


def site_group(key: str) -> str:
    """来源键 (``site`` 或 ``site:lang``) 所在的站点组: 数据同源的站合成一组 (``_SITE_GROUPS``: dmm 与 r18dev、存档旧页与原站、
    同一网站的演员资料来源与影片来源), 其余按站点名, 各语言节点同组."""
    base = key.split(":", 1)[0]
    return _SITE_GROUPS.get(base, base)


def independent_count(keys: Iterable[str]) -> int:
    """来源键里独立的站点组数 (dmm 与 r18dev 同源只算一个): 「几个站站在旧 NFO 一边」按它数, 不按站数."""
    return len({site_group(k) for k in keys})


def is_capped_javlibrary(key: str, actors: Sequence[object]) -> bool:
    """来源是 javlibrary 且名单恰为它每部的展示上限 (10 人): 名单可能被站点截断, 不能单独定名单."""
    return key.split(":", 1)[0] == "javlibrary" and len(actors) == JAVLIBRARY_ACTOR_DISPLAY_CAP


def gender_key(name: str) -> str:
    """名字比较键: 全半角与空格差异 (``成瀬 心美`` / ``成瀬心美``) 不当成两个人."""
    return "".join(unicodedata.normalize("NFKC", name).split()).casefold()


@dataclass
class _Matcher:
    identity: Mapping[str, ActorEntity]
    _keys: dict[str, frozenset[str]] = field(default_factory=dict)

    def pieces(self, name: str) -> list[str]:
        canonical, aliases = split_actor_aliases(normalize_actor_name(name))
        return [piece for piece in (name, canonical, *aliases) if piece]

    def keys(self, name: str) -> frozenset[str]:
        """一个名字的比较键: 名字写法 (规范名与括号别名) 加演员库实体 id (``#id``); 任一键相同即同一人."""
        cached = self._keys.get(name)
        if cached is None:
            found = {key for key in (gender_key(piece) for piece in self.pieces(name)) if key}
            for piece in self.pieces(name):
                entity = self.identity.get(piece)
                if entity is not None:
                    found.update(f"#{i}" for i in entity.ids)
            cached = self._keys[name] = frozenset(found)
        return cached

    def same(self, a: str, b: str) -> bool:
        return bool(self.keys(a) & self.keys(b))


def name_matcher(identity: Mapping[str, ActorEntity]) -> _Matcher:
    """(fork) 同一人判断器 (写法、括号别名与演员库实体), 供本模块之外用."""
    return _Matcher(identity)


def person_keys(identity: Mapping[str, ActorEntity]) -> Callable[[str], frozenset[str]]:
    """(fork) 名字 -> 同一人比较键 (写法、括号别名与演员库实体 ``#id``), 与主名单合并同一口径: 两个名字有共同的键即同一人.

    兜底来源之间的一致性 (``rescue.consensus_actors``) 也按它比, 一个站写艺名、另一个站写她的另一个艺名时不判成互相矛盾."""
    return _Matcher(identity).keys


class _Genders:
    """名字 → 已知性别: 跨所有来源与演员库建表, 任一处标男即按男; 没有男的标记时有女即女; 否则未知."""

    def __init__(self, sources: Sequence[tuple[str, Sequence[FilmActor]]], matcher: _Matcher) -> None:
        self._matcher = matcher
        self._seen: dict[str, set[ActorGender]] = {}
        for _, actors in sources:
            for item in actors:
                self._add(item.name, item.gender)
        for entity_name, entity in matcher.identity.items():
            self._add(entity_name, entity.gender)

    def _add(self, name: str, gender: ActorGender) -> None:
        if gender == ActorGender.UNKNOWN:
            return
        for key in self._matcher.keys(name):
            self._seen.setdefault(key, set()).add(gender)

    def of(self, name: str) -> ActorGender:
        genders: set[ActorGender] = set()
        for key in self._matcher.keys(name):
            genders |= self._seen.get(key, set())
        if ActorGender.MALE in genders:
            return ActorGender.MALE
        return ActorGender.FEMALE if ActorGender.FEMALE in genders else ActorGender.UNKNOWN


def _find(matcher: _Matcher, actor: FilmActor, among: Sequence[FilmActor]) -> int | None:
    return next((i for i, other in enumerate(among) if matcher.same(actor.name, other.name)), None)


def _shares_person(matcher: _Matcher, base: Sequence[FilmActor], other: Sequence[FilmActor]) -> bool:
    return any(_find(matcher, item, other) is not None for item in base)


@dataclass(frozen=True)
class ReplacedName:
    """主选名单里被演员库已知实体换掉的单站写法 (``_replace_single_site_names``)."""

    name: str
    """被换掉的写法."""
    replaced_by: str
    """换上的写法."""
    written: dict[str, str]
    """来源键 -> 该来源里的写法 (只有给出被换掉那个名字的来源)."""
    groups: tuple[str, ...]


@dataclass
class ActorMerge:
    source: str
    actors: list[FilmActor]
    primary_source: str
    primary_actors: list[FilmActor]
    added_by: dict[str, list[str]] = field(default_factory=dict)
    """补入的人 (展示名) → 给出他的来源 (排序后的来源键)."""
    warnings: list[str] = field(default_factory=list)
    """合并时遇到分不清的情形 (如平票分不出谁是改名), 不猜而记下的提示."""
    replaced: list[ReplacedName] = field(default_factory=list)
    """被演员库已知实体换掉的单站写法: 名字不进名单, 由调用方记待审."""
    unsettled: list[UnsettledName] = field(default_factory=list)
    """名单里同名异人、本片证据定不出实体、各站写法又不同的人 (``_unsettled_names``): 名单照旧, 由调用方记待审交人指认."""


@dataclass
class _Context:
    """合成过程里共用的只读材料: 各来源名单、同一人判断、性别表与主选名单 (资格判定一律以主选名单为准)."""

    sources: Sequence[tuple[str, Sequence[FilmActor]]]
    matcher: _Matcher
    genders: _Genders
    primary: Sequence[FilmActor]

    def eligible(self, actors: Sequence[FilmActor]) -> bool:
        """名单与主选名单至少一人相同. 不用扩张后的当前名单: 资格不能靠已补入的人一路传递."""
        return _shares_person(self.matcher, self.primary, actors)

    def keys_containing(self, names: Sequence[str], *, excluding: str) -> set[str]:
        """除 ``excluding`` 组外, 名单有资格且包含全部 ``names`` 的来源键 (佐证站)."""
        found: set[str] = set()
        for key, actors in self.sources:
            if site_group(key) == excluding or not self.eligible(actors):
                continue
            if all(_find(self.matcher, FilmActor(name=n), actors) is not None for n in names):
                found.add(key)
        return found

    def is_male(self, actor: FilmActor) -> bool:
        return self.genders.of(actor.name) == ActorGender.MALE

    @property
    def has_official(self) -> bool:
        """有官方来源 (``OFFICIAL_ACTOR_SITES``) 给了有资格的名单."""
        return any(
            key.split(":", 1)[0] in OFFICIAL_ACTOR_SITES and self.eligible(actors) for key, actors in self.sources
        )

    def groups_listing(self, name: str) -> set[str]:
        """有资格的来源里列了 ``name`` 的站点组."""
        person = FilmActor(name=name)
        return {
            site_group(key)
            for key, actors in self.sources
            if key.split(":", 1)[0] not in NON_INDEPENDENT_SITES
            and self.eligible(actors)
            and _find(self.matcher, person, actors) is not None
        }

    def enough_groups(self, groups: Collection[str]) -> bool:
        """某个不在当前名单里的人, 被这些站点组列了, 够不够补入: 至少 ``ACTOR_MIN_INDEPENDENT_SOURCES`` 个.

        官方有名单、而列他的组里没有官方组时 (只有聚合站列了他), 旧 NFO 的票不计: 要至少两个非官方、非旧 NFO 的独立站点组."""
        counted = set(groups)
        if self.has_official and not any(_is_official_group(g) for g in counted):
            counted = {g for g in counted if g not in NON_ACTOR_VOTER_SITES}
        return len(counted) >= ACTOR_MIN_INDEPENDENT_SOURCES


def _is_official_group(group: str) -> bool:
    return group in {site_group(site) for site in OFFICIAL_ACTOR_SITES}


def _extend_to_superset(
    ctx: _Context, current: list[FilmActor], source: str, support: dict[str, set[str]]
) -> tuple[str, dict[str, set[str]]]:
    """超集步骤 (规则 3): 返回最后补人的来源, 并把补入者的来源写进 ``support``."""
    matcher = ctx.matcher
    while True:
        for key, actors in ctx.sources:
            group = site_group(key)
            if group == site_group(source) or not ctx.eligible(actors):
                continue
            # 当前名单里已知男优不要求在候选里找到.
            if any(_find(matcher, item, actors) is None for item in current if not ctx.is_male(item)):
                continue
            # 多出来的人 = 候选里没有任何当前名单成员与之同一人的. 不能按「候选里的下标是否被当前成员首个命中」算: 候选把同一个人列了两种
            # 写法 (如「短名坂」「演员坂甲」) 时, 补入后第二种写法的下标永远没被命中, 会一直当作「多出来的」补下去.
            extras = [
                item for item in actors if item.name and not ctx.is_male(item) and _find(matcher, item, current) is None
            ]
            if not extras:
                continue
            # 多出来的人必须有第二个独立站点组也列了他才并进来: 单站的超集可能是误配或站点自己的错 (REAL-923: javbus 多列了一位
            # 没出演的人). 只有一个站点组给的人不在这里采用, 交给共演核实 (``find_extra_costars``) 走演员页作品列表等证据.
            backing = ctx.keys_containing([item.name for item in extras], excluding=group)
            if not backing:
                continue
            # 官方有名单时, 只有聚合站 (或旧 NFO) 列的人要两个非官方、非旧 NFO 的独立站点组 (REAL-923 的 javbus + 旧 NFO 不够).
            if not all(ctx.enough_groups(ctx.groups_listing(item.name)) for item in extras):
                continue
            current.extend(item.model_copy() for item in extras)
            source = key
            for item in extras:
                support.setdefault(item.name, set()).update({key, *backing})
            break
        else:
            return source, support


def _known_entity(matcher: _Matcher, actor: FilmActor) -> bool:
    """名字 (含括号别名) 在演员库里命中了一个明确的实体 (占位实体 ``ActorEntity.placeholder`` 当查不到)."""
    return any(
        (entity := matcher.identity.get(piece)) is not None and bool(entity.ids) and not entity.placeholder
        for piece in matcher.pieces(actor.name)
    )


def _has_film_evidence(matcher: _Matcher, actor: FilmActor) -> bool:
    """名字 (含括号别名) 命中的明确实体有「出演本片」的证据: 她本人的演员资料站作品列表列了本片 (``ActorEntity.film_pages``), 或库里本片以外
    还有别的影片 (网上来源的名单) 列了她 (``ActorEntity.lone`` 为假). 只因本片而存在的实体 (系统按本片写进库的名字建档、刮了资料) 不算:
    系统自己写进库的值不能反过来挡住纠错 (DVDES-940)."""
    return any(
        (entity := matcher.identity.get(piece)) is not None
        and bool(entity.ids)
        and not entity.placeholder
        and (bool(entity.film_pages) or not entity.lone)
        for piece in matcher.pieces(actor.name)
    )


def _listed_together(ctx: _Context, a: FilmActor, b: FilmActor) -> bool:
    """有任一来源的同一份名单同时列了两人."""
    return any(
        _find(ctx.matcher, a, actors) is not None and _find(ctx.matcher, b, actors) is not None
        for _, actors in ctx.sources
    )


def _could_be_rename(ctx: _Context, candidate: FilmActor, lost: FilmActor) -> bool:
    """多出的 ``candidate`` 有没有可能是没对上的 ``lost`` 的改名 / 别名差异. 不可能的情形:

    - 有任一来源同时列出两人: 同一份名单里的两个人是两个人, 不是一个人的两种写法;
    - 候选在演员库里是已知实体, 而 ``lost`` 只有一个站点组给出 (库里没有它的其它佐证), 且候选也没有至少两个独立站点组作证: 单站对单站, 谁对都
      定不下, 更可能是该站自己多列 / 误配 (CLUB-656 这类). 候选有两个以上独立组作证、``lost`` 库里又查不到时是改名: 由 ``_replace_single_site_names``
      在名单里换上候选 (DVDES-940), 不走这里.
    """
    if _listed_together(ctx, candidate, lost):
        return False
    return not (_known_entity(ctx.matcher, candidate) and len(ctx.groups_listing(lost.name)) <= 1)


def _pick_renamed(
    ctx: _Context,
    group: str,
    extras: Sequence[tuple[FilmActor, set[str]]],
    backing: Callable[[FilmActor], int],
    unmatched: Sequence[FilmActor],
    warnings: list[str],
) -> set[int]:
    """从该组的多出者里挑出与没对上的当前名单人 (``unmatched``) 一一对应的改名者, 返回下标集合.

    只有「可能是改名」的配对才算 (``_could_be_rename``): 没有任何没对上的人可配的多出者不是改名, 照常投票; 没有任何多出者可配的
    没对上的人不占名额. 其余的先取被别的组佐证最少的; 平票时看有没有任何来源 (不限组) 同时列出「没对上的人」和候选人 ——
    同时出现过就不可能是改名, 排除; 仍分不出谁是改名就整批平票者都不投票并记一条 warning (不猜).
    """
    pool = [i for i, (item, _) in enumerate(extras) if any(_could_be_rename(ctx, item, lost) for lost in unmatched)]
    unmatched = [lost for lost in unmatched if any(_could_be_rename(ctx, extras[i][0], lost) for i in pool)]
    k = len(unmatched)
    if k >= len(pool):
        return set(pool)
    if k == 0:
        return set()
    ranked = sorted(pool, key=lambda i: (backing(extras[i][0]), i))
    cutoff = backing(extras[ranked[k - 1]][0])
    sure = [i for i in ranked if backing(extras[i][0]) < cutoff]
    tie = [i for i in ranked if backing(extras[i][0]) == cutoff]
    need = k - len(sure)
    if need == len(tie):
        return {*sure, *tie}

    def listed_together(item: FilmActor) -> bool:
        return any(
            _find(ctx.matcher, item, actors) is not None
            and any(_find(ctx.matcher, other, actors) is not None for other in unmatched)
            for _, actors in ctx.sources
        )

    candidates = [i for i in tie if not listed_together(extras[i][0])]
    if len(candidates) == need:
        return {*sure, *candidates}
    names = "、".join(extras[i][0].name for i in tie)
    lost = "、".join(item.name for item in unmatched)
    warnings.append(f"演员合并: {group} 多出 {names} 与未对上的 {lost} 分不清哪个是改名, 这些人都没有补入")
    return {*sure, *tie}


def _vote_extras(
    ctx: _Context,
    current: Sequence[FilmActor],
    warnings: list[str],
    renamed_out: list[tuple[FilmActor, set[str], set[str], set[str]]] | None = None,
) -> list[tuple[FilmActor, set[str], set[str]]]:
    """当前名单之外的人按站点组投票的结果 (规则 4 的前半): (人, 给出他的站点组, 给出他的来源键), 不看票数够不够.

    每个组里先排除与「没对上的当前名单人数」一一对应的改名 / 别名差异 (``_pick_renamed``), 只让多出的部分上榜.
    (fork) ``renamed_out`` 给了时, 被当成改名排除的人也记下来: (人, 站点组, 来源键, 可能是谁的改名), 在任何一组上了榜的不记.
    """
    matcher = ctx.matcher
    per_group: dict[str, list[tuple[str, FilmActor]]] = {}
    for key, actors in ctx.sources:
        if ctx.eligible(actors):
            per_group.setdefault(site_group(key), []).extend((key, item) for item in actors)
    # 各组名单里不在当前名单的人 (按同一人去重, ``C`` 与 ``C（D）`` 算一个), 保持该组名单里的顺序.
    group_extras: dict[str, list[tuple[FilmActor, set[str]]]] = {}
    for group, entries in per_group.items():
        extras: list[tuple[FilmActor, set[str]]] = []
        for key, item in entries:
            if not item.name or ctx.is_male(item) or _find(matcher, item, current) is not None:
                continue
            for known, keys in extras:
                if matcher.same(known.name, item.name):
                    keys.add(key)
                    break
            else:
                extras.append((item, {key}))
        group_extras[group] = extras

    def backing(item: FilmActor) -> int:
        return sum(
            1 for extras in group_extras.values() if any(matcher.same(item.name, other.name) for other, _ in extras)
        )

    pending: list[tuple[FilmActor, set[str], set[str]]] = []  # 人, 站点组, 来源键
    for group, entries in per_group.items():
        group_actors = [item for _, item in entries]
        # 与没对上的当前名单人数一一对应的部分视为改名 / 别名差异, 只让多出的部分投票.
        unmatched = [item for item in current if not ctx.is_male(item) and _find(matcher, item, group_actors) is None]
        renamed = _pick_renamed(ctx, group, group_extras[group], backing, unmatched, warnings)
        for i, (item, keys) in enumerate(group_extras[group]):
            if i in renamed:
                if renamed_out is not None:
                    lost = {other.name for other in unmatched if _could_be_rename(ctx, item, other)}
                    _note_renamed(matcher, renamed_out, item, group, keys, lost)
                continue
            for known, groups, known_keys in pending:
                if matcher.same(known.name, item.name):
                    groups.add(group)
                    known_keys.update(keys)
                    break
            else:
                pending.append((item, {group}, set(keys)))
    if renamed_out is not None:
        renamed_out[:] = [
            entry for entry in renamed_out if not any(matcher.same(entry[0].name, p.name) for p, *_ in pending)
        ]
    return pending


def _note_renamed(
    matcher: _Matcher,
    out: list[tuple[FilmActor, set[str], set[str], set[str]]],
    item: FilmActor,
    group: str,
    keys: set[str],
    lost: set[str],
) -> None:
    """(fork) 把一组里被当成改名排除的人并进 ``out`` (同一人按同一口径并成一条)."""
    for known, groups, known_keys, known_lost in out:
        if matcher.same(known.name, item.name):
            groups.add(group)
            known_keys.update(keys)
            known_lost.update(lost)
            return
    out.append((item, {group}, set(keys), set(lost)))


def _listed_by_official(ctx: _Context, person: FilmActor) -> bool:
    """有官方来源 (``OFFICIAL_ACTOR_SITES``) 的名单列了他: 官方名单对账 (``reconcile_official_cast``) 会把他补回来, 不能换掉."""
    return any(
        key.split(":", 1)[0] in OFFICIAL_ACTOR_SITES and _find(ctx.matcher, person, actors) is not None
        for key, actors in ctx.sources
    )


def _replace_single_site_names(
    ctx: _Context, current: list[FilmActor], support: dict[str, set[str]], replaced: list[ReplacedName]
) -> None:
    """单站的写法换成演员库已知实体 (DVDES-940: 只有 javdb 列「月島杏奈」, javlibrary 与 avbase 用同一实体的两种写法列了另一人).

    条件缺一不可: 名单里某人只有一个独立站点组列了、没有出演本片的证据 (演员库里查不到, 或实体只因本片而存在: ``_has_film_evidence``); 至少两个独立站点组各用名单里没有的一个人替下她 (每个组里「没对上的当前名单人」
    与「多出的人」都恰好一人, 一一对应), 而且那个人是演员库里唯一命中的已知实体、没有任何来源把两人列在同一份名单里 (同一份名单里的是两个人).
    成立时在原位置换上后者 (取第一个给出的来源里的写法), 被换掉的名字进 ``replaced`` 交人工; 不成立的配对照旧由 ``_pick_renamed`` 处理."""
    matcher = ctx.matcher
    per_group: dict[str, list[FilmActor]] = {}
    for key, actors in ctx.sources:
        if key.split(":", 1)[0] not in NON_INDEPENDENT_SITES and ctx.eligible(actors):
            per_group.setdefault(site_group(key), []).extend(item for item in actors if item.name)
    votes: dict[int, dict[str, tuple[FilmActor, set[str]]]] = {}
    for group, actors in per_group.items():
        unmatched = [
            i for i, item in enumerate(current) if not ctx.is_male(item) and _find(matcher, item, actors) is None
        ]
        extras: list[FilmActor] = []
        for item in actors:
            if ctx.is_male(item) or _find(matcher, item, current) is not None:
                continue
            if not any(matcher.same(item.name, seen.name) for seen in extras):
                extras.append(item)
        if len(unmatched) != 1 or len(extras) != 1:
            continue
        slot = votes.setdefault(unmatched[0], {})
        # 同一人的不同写法 (演员库别名) 并成一票
        name = next((n for n, (seen, _) in slot.items() if matcher.same(seen.name, extras[0].name)), extras[0].name)
        entry = slot.setdefault(name, (extras[0], set()))
        entry[1].add(group)
    for index, candidates in votes.items():
        if len(candidates) != 1:
            continue
        ((cand, groups),) = candidates.values()
        lost = current[index]
        if (
            len(groups) < ACTOR_MIN_INDEPENDENT_SOURCES
            or not _known_entity(matcher, cand)
            or _has_film_evidence(matcher, lost)
            or len(ctx.groups_listing(lost.name)) > 1
            or _listed_together(ctx, cand, lost)
            or _listed_by_official(ctx, lost)
        ):
            continue
        listed = {
            key: next(item.name for item in actors if matcher.same(item.name, lost.name))
            for key, actors in ctx.sources
            if key.split(":", 1)[0] not in NON_INDEPENDENT_SITES
            and ctx.eligible(actors)
            and _find(matcher, lost, actors) is not None
        }
        replaced.append(ReplacedName(lost.name, cand.name, listed, tuple(sorted({site_group(k) for k in listed}))))
        current[index] = cand.model_copy()
        support[cand.name] = set(ctx.keys_containing([cand.name], excluding=""))


def _entity_ids(matcher: _Matcher, name: str) -> frozenset[int]:
    return frozenset(
        i for piece in matcher.pieces(name) if (e := matcher.identity.get(piece)) is not None for i in e.ids
    )


def _single_entity(matcher: _Matcher, name: str) -> bool:
    """名字在演员库里恰好对应一个实体."""
    return len(_entity_ids(matcher, name)) == 1


def _widen_short_names(ctx: _Context, current: list[FilmActor], support: dict[str, set[str]]) -> None:
    """只有一个独立站点组写的短名 (只有名没有姓的假名), 别的独立站点组都写了含这个名的全名、且按演员库认作同一人时, 换成全名写法.

    短名在演员库里常对应多个实体 (SGA-125: prestige 写「ほのか」, avbase 与 avwiki 都写「辻井ほのか」), 光写短名分不出是谁; 两个以上独立站点组写的是
    同一个全名 (以短名结尾、演员库里只对应一个实体), 全名才是这个人的署名. 短名对应多个实体时演员库不给实体 id, 改按候选实体核 (``ActorEntity.candidates``):
    短名在演员库里有实体时, 全名的那个实体必须在短名的候选里 (短名「ほのか」是好几个实体的别名, 其中有「辻井ほのか」), 或者全名实体自己的演员资料站
    作品列表列了本片 (``ActorEntity.film_pages``; SGA-144: 短名「ゆら」只对应一个没有作品资料的同名实体, 「最上ゆら」的实体在 sougouwiki 的作品列表有本片),
    或者短名是好几个实体共用的、而写全名的名单里没有其中任何一个 (MVG-056: 「かな」是好几个实体的别名, 演员库没把它记成「森沢かな」的别名; 写「森沢かな」的
    两份完整名单里没有这些人). 短名只对应一个实体、全名是另一个实体又没有作品证据的, 是另一个人, 不换. 短名在演员库里完全查不到时只按「全名以短名结尾」认. 只在原位置换写法, 不是换人 (同一个人的另一种写法), 不进待审."""
    from .actor_dup import is_short_kana  # noqa: PLC0415  # 成环: aggregate.actor_dup 依赖回本模块

    matcher = ctx.matcher
    for index, item in enumerate(current):
        if ctx.is_male(item) or not is_short_kana(item.name):
            continue
        writers = {  # 照字面写了这个短名的独立站点组 (按演员库认同一人的全名写法不算)
            site_group(key)
            for key, actors in ctx.sources
            if key.split(":", 1)[0] not in NON_INDEPENDENT_SITES
            and ctx.eligible(actors)
            and any(other.name == item.name for other in actors)
        }
        if len(writers) != 1:
            continue
        short_candidates = _candidates(matcher, item.name)
        found: dict[str, tuple[FilmActor, set[str]]] = {}
        for key, actors in ctx.sources:
            if key.split(":", 1)[0] in NON_INDEPENDENT_SITES:
                continue  # 没有「资格」限制: 短名与全名对不上, 按资格 (与主选至少一人相同) 会把写全名的来源整份排除
            for other in actors:
                if (
                    other.name
                    and other.name != item.name
                    and not is_short_kana(other.name)
                    and other.name.endswith(item.name)
                    and _single_entity(matcher, other.name)
                    and (
                        not short_candidates
                        or _entity_ids(matcher, other.name) <= short_candidates
                        or _lists_film(matcher, other.name)
                        # 短名是好几个人共用的 (演员库的别名收不全, 「森沢かな」没有「かな」这个别名): 写全名的这份名单里没有短名的任何一个候选, 就不是另一个人
                        or (
                            len(short_candidates) > 1
                            and not any(_entity_ids(matcher, x.name) & short_candidates for x in actors)
                        )
                    )
                ):
                    found.setdefault(other.name, (other, set()))[1].add(site_group(key))
        full = [(name, entry) for name, entry in found.items() if len(entry[1]) >= ACTOR_MIN_INDEPENDENT_SOURCES]
        if len(full) != 1 or any(matcher.same(other.name, full[0][0]) for other in current if other is not item):
            continue
        name, (person, _) = full[0]
        current[index] = person.model_copy()
        support[name] = set(ctx.keys_containing([name], excluding=""))


def _lists_film(matcher: _Matcher, name: str) -> bool:
    """名字对应的实体有演员资料站的作品列表列了本片 (``ActorEntity.film_pages``)."""
    return any((e := matcher.identity.get(piece)) is not None and e.film_pages for piece in matcher.pieces(name))


def _settled_display(matcher: _Matcher, name: str) -> str:
    """名字 (含括号别名) 在演员库里是同名异人、按本片证据定出了实体 (``ActorEntity.settled_by``) 时, 那个实体的展示名; 否则空串."""
    for piece in matcher.pieces(name):
        entity = matcher.identity.get(piece)
        if entity is not None and entity.settled_by and entity.display:
            return entity.display
    return ""


def settle_display_names(actors: Sequence[FilmActor], identity: Mapping[str, ActorEntity]) -> list[FilmActor]:
    """名单里同名异人、按本片证据定出了实体的人改写成那个实体的展示名 (``_settle_resolved_names`` 的名单版, 第三段补入共演后也走一遍)."""
    out = [item.model_copy() for item in actors]
    _settle_resolved_names(_Matcher(identity), out, {})
    return _dedup_names(out)


def _settle_resolved_names(matcher: _Matcher, current: list[FilmActor], support: dict[str, set[str]]) -> None:
    """名字在演员库里对应几个互不相干的实体 (同名异人), 按本片证据 (演员页作品列表) 定出了是谁时 (``ActorEntity.settled_by``):
    改写成定出的实体的展示名 (STSK-143: javdb 写的「香月みお」与别的站写的「菜月れな」两个实体都有, 三个资料站的作品列表把本片列在其中一个实体名下).

    不是换人, 是同一个人的写法统一到演员库: 落库时名字按展示名精确挂到这个实体 (仍写几个实体共用的别名的话, 落库认不出是谁, 会另建一个实体).
    同一人的另一种写法已在名单里时不改 (由 ``_dedup_names`` 收拢). 不进待审."""
    for index, item in enumerate(current):
        display = _settled_display(matcher, item.name)
        if not display or display == item.name:
            continue
        current[index] = item.model_copy(update={"name": display})
        if item.name in support:
            support.setdefault(display, set()).update(support.pop(item.name))


def collapse_short_duplicates(
    actors: Sequence[FilmActor],
    sources: Sequence[tuple[str, Sequence[FilmActor]]],
    identity: Mapping[str, ActorEntity],
) -> tuple[list[FilmActor], dict[str, str]]:
    """名单里同一人的两种写法同时在: 只留认得出唯一实体的那个 (现艺名), 放在两者里靠前的位置. 返回 (新名单, 去掉的写法 -> 留下的写法).

    去掉的一方是短名 (只有假名的名, STSK-112 的「れおな」与「冨安れおな」), 或本片证据定不出是谁的同名异人写法 (SBNS-012 的「白坂ゆり」:
    是另一个实体的展示名、又是「白坂百合」的别名). 认同一人看演员库, 不只看写法: 这一方命中的实体 (``ActorEntity.candidates``;
    本片证据定出了是谁时只看定出的 ``ids``) 包含留下一方的实体, 且没有任何来源的同一份名单把两者同时列出 (同一份名单里的是两个人).
    在演员库里查不到、或留下一方的实体不在候选里的不动."""
    from .actor_dup import is_short_kana  # noqa: PLC0415  # 成环: aggregate.actor_dup 依赖回本模块

    matcher = _Matcher(identity)
    out = [item.model_copy() for item in actors]
    dropped: dict[str, str] = {}
    changed = True
    while changed:
        changed = False
        for i, short in enumerate(out):
            if not (is_short_kana(short.name) or _ambiguous(matcher, short.name)):
                continue
            settled = _entity_ids(matcher, short.name)
            allowed = settled or _candidates(matcher, short.name)
            if not allowed:
                continue
            j = next(
                (
                    j
                    for j, full in enumerate(out)
                    if j != i
                    and not is_short_kana(full.name)
                    and not _ambiguous(matcher, full.name)
                    and (fids := _entity_ids(matcher, full.name))
                    and fids <= allowed
                    and not any(
                        any(item.name == short.name for item in listed)
                        and any(item.name != short.name and _entity_ids(matcher, item.name) & fids for item in listed)
                        for _, listed in sources
                    )
                ),
                None,
            )
            if j is None:
                continue
            full = out[j]
            dropped[short.name] = full.name
            keep = min(i, j)
            out = [item for k, item in enumerate(out) if k not in (i, j)]
            out.insert(keep, full)
            changed = True
            break
    return out, dropped


@dataclass(frozen=True)
class UnsettledName:
    """名单里同名异人、本片证据定不出是谁、而别的站点组对同一人写了另一个同样指向这些候选实体的名字 (``_unsettled_names``): 交人指认."""

    name: str
    """名单里的写法."""
    written: dict[str, str]
    """来源键 -> 该来源里对这个人的写法."""
    groups: tuple[str, ...]
    candidates: frozenset[int]
    """候选实体 id."""


def _candidates(matcher: _Matcher, name: str) -> frozenset[int]:
    return frozenset(
        i for piece in matcher.pieces(name) if (e := matcher.identity.get(piece)) is not None for i in e.candidates
    )


def _ambiguous(matcher: _Matcher, name: str) -> bool:
    return any(
        (e := matcher.identity.get(piece)) is not None and e.ambiguous and not e.settled_by
        for piece in matcher.pieces(name)
    )


def _rival_writing(matcher: _Matcher, name: str, mine: frozenset[int]) -> bool:
    """别的站对同一位置写的 ``name`` 落在同名异人的候选实体 ``mine`` 里、又定不出是谁: 它同样是几个候选共有的名字, 或者只对应其中一个实体
    而那个实体没有本片证据 (SBNS-012: 名单「白坂ゆり」两个实体共有, DMM 写的「白坂百合」只是其中一个的展示名, 那个实体的作品表没有本片 ——
    主选写了谁的展示名不等于本片就是谁)."""
    cand = _candidates(matcher, name)
    if len(cand & mine) >= 2:
        return True
    return len(cand) == 1 and cand < mine and not _lists_film(matcher, name)


def _unsettled_names(ctx: _Context, current: Sequence[FilmActor]) -> list[UnsettledName]:
    """名单里同名异人 (演员库几个实体都有这个名字)、本片证据又定不出是谁 (``settle_by_film_pages``) 的人, 别的独立站点组对同一位置写了另一个名字、
    那个名字同样落在这些候选实体里 (STSK-143 定不下时: javdb 写「香月みお」, javlibrary 写「菜月れな」, 两个名字都是两个实体共有): 各站写法不同、
    演员库也分不出是谁, 记下交人指认 (名单照旧, 不换人). 只有一种写法、没有别的站写法可比的不记 (那是名字本身的歧义, 落库按展示名挂)."""
    matcher = ctx.matcher
    out: list[UnsettledName] = []
    for item in current:
        if ctx.is_male(item) or not _ambiguous(matcher, item.name):
            continue
        mine = _candidates(matcher, item.name)
        if len(mine) < 2:
            continue
        written: dict[str, str] = {}
        for key, actors in ctx.sources:
            if key.split(":", 1)[0] in NON_INDEPENDENT_SITES or not ctx.eligible(actors):
                continue
            for other in actors:
                if other.name == item.name or (
                    other.name and _find(matcher, other, current) is None and _rival_writing(matcher, other.name, mine)
                ):
                    written.setdefault(key, other.name)
        if len(set(written.values())) < 2:
            continue
        groups = tuple(dict.fromkeys(site_group(key) for key in written))
        out.append(UnsettledName(item.name, written, groups, mine))
    return out


def _split_entity_writings(ctx: _Context, current: list[FilmActor]) -> list[UnsettledName]:
    """名单里的写法只对应一个实体 X, 别的独立站点组对同一人写的另一个名字却是几个实体共有的 (X 也在其中)、本片证据又定不出是谁 (SBNS-012:
    DMM 写「白坂百合」, javdb / javlibrary / 片商写「白坂ゆり」, 「白坂ゆり」既是另一个实体的展示名, 又是「白坂百合」的别名, 两个实体的作品表都没有本片):
    写法不同、演员库分不出是谁, 不能因为主选来源恰好用了 X 的展示名就把人挂到 X 上. 名单这一位改写成独立站点组最多的写法 (并列时不动), 记下交人指认
    (``UnsettledName``). X 自己的作品表列了本片时有证据, 不在此列."""
    matcher = ctx.matcher
    out: list[UnsettledName] = []
    for index, item in enumerate(current):
        if ctx.is_male(item) or _ambiguous(matcher, item.name) or _lists_film(matcher, item.name):
            continue
        mine = _entity_ids(matcher, item.name)
        if len(mine) != 1:
            continue
        written: dict[str, str] = {}
        rival = False
        for key, actors in ctx.sources:
            if key.split(":", 1)[0] in NON_INDEPENDENT_SITES or not ctx.eligible(actors):
                continue
            for other in actors:
                if not other.name:
                    continue
                split = (
                    other.name != item.name
                    and _ambiguous(matcher, other.name)
                    and mine < _candidates(matcher, other.name)
                )
                if other.name == item.name or matcher.same(other.name, item.name):
                    written.setdefault(key, other.name)
                    rival = rival or split
                    break
                if split and _find(matcher, other, current) is None:
                    # 同一位置的另一种写法: 几个实体共有、其中有 X, 名单里又没有别人对得上它
                    written.setdefault(key, other.name)
                    rival = True
                    break
        if not rival or len(set(written.values())) < 2:
            continue
        votes: dict[str, set[str]] = {}
        for key, name in written.items():
            votes.setdefault(name, set()).add(site_group(key))
        ranked = sorted(votes.items(), key=lambda kv: -len(kv[1]))
        if len(ranked) > 1 and len(ranked[0][1]) > len(ranked[1][1]) and ranked[0][0] != item.name:
            current[index] = item.model_copy(update={"name": ranked[0][0]})
        groups = tuple(dict.fromkeys(site_group(key) for key in written))
        candidates = frozenset().union(*(_candidates(matcher, name) for name in written.values()))
        out.append(UnsettledName(current[index].name, written, groups, candidates))
    return out


def replace_single_site_in_list(
    current: Sequence[FilmActor],
    sources: Sequence[tuple[str, Sequence[FilmActor]]],
    identity: Mapping[str, ActorEntity] | None = None,
) -> tuple[list[FilmActor], list[ReplacedName], dict[str, set[str]]]:
    """已定名单 (``current``) 上再按全部来源 (含第三段才取到的兜底来源) 做一次单站写法换人 (``_replace_single_site_names``):
    第三段来源补齐后, 两个独立站点组才凑得出同一个已知实体 (DVDES-940: avbase 是兜底来源). 返回 (新名单, 被换掉的, 换上者 -> 给出他的来源键)."""
    matcher = _Matcher(identity or {})
    ctx = _Context(sources, matcher, _Genders(sources, matcher), current)
    out = [item.model_copy() for item in current]
    support: dict[str, set[str]] = {}
    replaced: list[ReplacedName] = []
    _replace_single_site_names(ctx, out, support, replaced)
    _widen_short_names(ctx, out, support)
    _settle_resolved_names(matcher, out, support)
    return _dedup_names(out), replaced, support


def _cross_validate(ctx: _Context, current: list[FilmActor], support: dict[str, set[str]], warnings: list[str]) -> None:
    """交叉验证步骤 (规则 4): 把被至少两个有资格的站点组独立给出的、当前名单之外的人补进 ``current``."""
    for item, groups, keys in _vote_extras(ctx, current, warnings):
        if ctx.enough_groups(groups):
            current.append(item.model_copy())
            support.setdefault(item.name, set()).update(keys)


def _is_javlibrary(key: str) -> bool:
    return key.split(":", 1)[0] == "javlibrary"


def _japanese_spellings(
    matcher: _Matcher, sources: Sequence[tuple[str, Sequence[FilmActor]]], picked: Sequence[FilmActor]
) -> dict[str, str]:
    """名单里只有 javlibrary 的 (中文) 写法、而别的来源给了对得上的同一人的写法时: 返回 中文写法 -> 别的来源的写法 (B10 C6).

    「对得上」按 ``_Matcher`` 判 (名字写法、演员库别名)."""
    others = [item for key, actors in sources if not _is_javlibrary(key) for item in actors if item.name]
    spelled = {item.name for item in others}
    out: dict[str, str] = {}
    for item in picked:
        if item.name in spelled or item.name in out:
            continue
        match = next((other.name for other in others if matcher.same(item.name, other.name)), None)
        if match is not None:
            out[item.name] = match
    return out


def _has_simplified_only_char(name: str) -> bool:
    """名字里有简体专用字 (「饭」「冈」这类): 日本汉字都能编进 shift_jis_2004, 简体专用字编不进去."""
    for ch in name:
        if "\u4e00" <= ch <= "\u9fff":
            try:
                ch.encode("shift_jis_2004")
            except UnicodeEncodeError:
                return True
    return False


_ROLE_NAME = re.compile(r"[ァ-ヴー]{2,}ー[一-龯々]{1,4}")
"""角色名的形态: 片假名串 + 长音符「ー」+ 汉字 (``トキトメー松本`` = 系列里「时间停止男」这个角色, 不是演员的艺名). 只有在
``_role_name_lists`` 的其它条件 (名单只有这一个人、演员库没有、别的来源另有名单) 都满足时才用, 不单凭形态判."""
ROLE_NAME_WARNING = "role_name_list"
"""某来源的名单只有一个角色名形态、对不上演员库的名字, 没有当权威名单 (warnings 里 ``前缀:来源键:名字``)."""


def is_role_name(name: str) -> bool:
    """名字是角色名形态 (``_ROLE_NAME``)."""
    return _ROLE_NAME.fullmatch(unicodedata.normalize("NFKC", name).strip()) is not None


def _verified_person(matcher: _Matcher, name: str) -> bool:
    """演员库里有这个人、且性别经演员资料站证实 (不是只来自影片出演名单 / 旧 NFO): 才算「查得到的真人」.

    查过但没命中的名字在 ``identity`` 里是空实体 (``ActorEntity()``), 命中过却没有资料站证实的 (只靠影片名单建的实体, 没有头像 / 资料)
    同样不算: FKN-457 的「テストー甲」就是这样, 之前的刮削把它建成了演员, 实体里什么资料都没有."""
    return any(
        (entity := matcher.identity.get(piece)) is not None and bool(entity.ids) and entity.gender_confirmed
        for piece in matcher.pieces(name)
    )


def _role_name_lists(
    matcher: _Matcher, sources: Sequence[tuple[str, Sequence[FilmActor]]]
) -> list[tuple[str, FilmActor]]:
    """只有一个人、名字是角色名形态 (``_ROLE_NAME``)、演员库里查不到 (没有、或只有没有资料站证实的空壳实体, ``_verified_person``)、
    与别的独立来源的名单一个人都不重合时, 这份名单不是演员名单 (R1d: FKN-457 / 543 的 DMM 只列了角色名「テストー甲」, javbus 与旧 NFO
    列了真正的女优). 返回 (来源键, 那个人). 旧 NFO 自己的名单不在此列; 非角色名形态的名单不动 (见下)."""
    out: list[tuple[str, FilmActor]] = []
    for key, actors in sources:
        named = [item for item in actors if item.name]
        if not named or key.split(":", 1)[0] in NON_INDEPENDENT_SITES:
            continue
        if any(_verified_person(matcher, item.name) for item in named):
            continue  # 演员库里查得到这个人: 是个真艺名
        others = [
            other
            for other_key, other in sources
            if other_key != key and other and other_key.split(":", 1)[0] not in NON_INDEPENDENT_SITES
        ]
        if not others or any(_find(matcher, item, other) is not None for item in named for other in others):
            continue
        shaped = len(named) == 1 and is_role_name(named[0].name)
        # 只认角色名形态: 不是角色名形态的名单 (如合集 / 同号别片给的另一批人) 查不到时, 不能单凭别的来源的多数去掉官方名单 ——
        # 那样会把「官方与别的站演员对不上」这条真冲突 (同号撞片、合集) 一并抹掉, 身份核对问不出来. 这类交给站点对照与审核.
        if shaped:
            out.append((key, named[0].model_copy(update={"name": "、".join(item.name for item in named)})))
    return out


SHORT_DUPLICATE_WARNING = "short_name_duplicate"
"""名单里同一人的短名与全名同时在, 去掉了短名 (warnings 里 ``前缀:短名:全名``, 见 ``collapse_short_duplicates``)."""
SIMPLIFIED_NAME_WARNING = "javlibrary_simplified"
"""javlibrary 的简体写法没有别的来源也没有演员库作证, 没有进名单 (warnings 里 ``前缀:名字``)."""
SIMPLIFIED_SINGLE_WARNING = "single_source"
"""javlibrary 的简体写法是名单里仅有的人, 只能留下, 标单一来源待核 (warnings 里 ``前缀:名字``)."""


def _drop_unbacked_simplified(
    matcher: _Matcher,
    sources: Sequence[tuple[str, Sequence[FilmActor]]],
    current: list[FilmActor],
    primary: list[FilmActor],
    support: dict[str, set[str]],
    warnings: list[str],
) -> tuple[list[FilmActor], list[FilmActor]]:
    """javlibrary 取的是中文页, 给出的简体写法不能当新的演员名进名单 (B11 C6 遗漏, AP-718 的「饭冈加奈子」= 旧名飯岡かなこ).

    名单里的人只由 javlibrary 给出、写法含简体专用字、别的来源对不上、演员库里也没有这个写法时去掉; 链上没有别的来源、或去掉后名单会空的
    才留下, 并记 ``single_source`` 待核 (之后兜底来源有名单的话, 引擎再去掉, 见 ``drop_unbacked_simplified``)."""
    others = [item for key, actors in sources if not _is_javlibrary(key) for item in actors if item.name]

    def unbacked(item: FilmActor) -> bool:
        return (
            _has_simplified_only_char(item.name)
            and item.name not in matcher.identity
            and not any(matcher.same(item.name, other.name) for other in others)
        )

    bad = [item.name for item in current if unbacked(item)]
    if not bad:
        return current, primary
    kept = [item for item in current if item.name not in bad]
    if not others or not kept:  # 没有别的来源作证: 先留下 (兜底来源有名单时由引擎再去, 见 ``drop_unbacked_simplified``)
        warnings.extend(f"{SIMPLIFIED_SINGLE_WARNING}:{name}" for name in bad)
        return current, primary
    warnings.extend(f"{SIMPLIFIED_NAME_WARNING}:{name}" for name in bad)
    for name in bad:
        support.pop(name, None)
    return kept, [item for item in primary if item.name not in bad]


def _nameless_list(actors: Sequence[FilmActor]) -> bool:
    """名单里没有一个能当人名的写法: 全是占位词、人数 (``素人4名``)、描述词或首字母匿名 (``N・Yさん``)."""
    return all(not scrub_actor_name(item.name, item.gender).names or is_anonymous_name(item.name) for item in actors)


def merge_actor_lists(
    sources: Sequence[tuple[str, Sequence[FilmActor]]], identity: Mapping[str, ActorEntity] | None = None
) -> ActorMerge:
    """按链序给出的各来源演员名单 (非空) 合成最终名单. 规则按顺序:

        0. 名单全是占位 / 人数 / 匿名写法 (``_nameless_list``) 的来源当作没有名单.
        1. 主选: 链上第一个非空来源, 佐证站 (``corroborate_only``, 清单 A-39 的 HMV) 不当主选, 只有它给了名单时没有人能进. javlibrary 每部最多只列 10 人, 恰为 10 人时不单独定名单, 链上有别的来源给出演员就以别的为准.
        2. 有资格的来源: 名单与主选名单至少一人相同; 零交集的当误配, 既不投票也不能当超集 (资格只看主选名单, 不随补入传递).
        3. 超集 (``_extend_to_superset``): 别的站点组 (不同于当前名单来源所在的组) 的名单把当前名单 (已知男优不计)
           整个包含且多出非男优时, 改用它, 取链上优先级最高的, 迭代到不能再扩. 多出的人要另一个站点组也包含这些人才换
           (单站的超集可能是误配, 如 REAL-923 的 javbus 多列了没出演的人); 只有一个站点组给的人留给共演核实 (``find_extra_costars``).
           来源记为最后补人的那个.
    4. 交叉验证 (``_cross_validate``): 在当前名单之外的人, 被至少两个有资格的站点组给出才补入 (只在一个组出现的不采用).
           每个组里先排除与「没对上的当前名单人数」一一对应的改名 / 别名差异 (取被别的组佐证最少的, 同样多取该组名单靠前的),
           只让多出的部分投票;
           ``C`` 与 ``C（D）`` 算同一人.
        5. 男优 (任一来源或演员库标男) 不因 3、4 补入; 性别未知的人补入前同样要两个站点组.
        6. 顺序: 主选来源的顺序在前, 补进的人按来源链序接在后面.

           平票时看有没有任何来源同时列出「没对上的人」和候选人, 同时出现即非改名; 仍分不出就都不补入并记 warning.

        名字是否同一人按名字写法加演员库别名表判断 (``_Matcher``). ``added_by`` 记补入者的来源键 (超集来源、
        投票的各组来源), 佐证站一并在内.
    """
    if not sources:
        raise ValueError("no actor sources")
    if all(corroborate_only(key) for key, _ in sources):  # (fork) 只有佐证站给了名单: 没有人能进
        return ActorMerge(source=sources[0][0], actors=[], primary_source=sources[0][0], primary_actors=[])
    # 名单里全是占位 / 人数 / 匿名写法 (「素人4名」「N・Yさん」) 的来源等于没有名单: 不当主选、不参与投票 (全都是这种写法时照旧).
    named = [(key, actors) for key, actors in sources if not _nameless_list(actors)]
    if any(not corroborate_only(key) for key, _ in named):  # (fork) 只剩佐证站写了名字时不扔别的来源
        sources = named
    matcher = _Matcher(identity or {})
    roles = _role_name_lists(matcher, sources)
    if roles and len(roles) < len(sources):
        role_keys = {key for key, _ in roles}
        sources = [(key, actors) for key, actors in sources if key not in role_keys]
    else:
        roles = []
    usable = [(key, actors) for key, actors in sources if not is_capped_javlibrary(key, actors)]
    # javlibrary 取的是中文页 (``/cn/``), 名字是中文写法 (旧艺名还会按当时的名字列): 链上有别的来源给了名单时不当主选 (B10 C6).
    # (fork) 佐证站不当主选 (清单 A-39)
    pool = [item for item in usable if not corroborate_only(item[0])] or [
        item for item in sources if not corroborate_only(item[0])
    ]
    if not pool:
        return ActorMerge(source=sources[0][0], actors=[], primary_source=sources[0][0], primary_actors=[])
    primary_key, primary_list = next(((key, actors) for key, actors in pool if not _is_javlibrary(key)), pool[0])
    ctx = _Context(sources, matcher, _Genders(sources, matcher), primary_list)
    current = [item.model_copy() for item in primary_list]
    support: dict[str, set[str]] = {}
    warnings: list[str] = []
    source, _ = _extend_to_superset(ctx, current, primary_key, support)
    replaced: list[ReplacedName] = []
    _replace_single_site_names(ctx, current, support, replaced)
    _widen_short_names(ctx, current, support)
    unsettled = _unsettled_names(ctx, current)
    unsettled.extend(_split_entity_writings(ctx, current))
    _cross_validate(ctx, current, support, warnings)
    primary_actors = [item.model_copy() for item in primary_list]
    renames = _japanese_spellings(matcher, sources, [*current, *primary_actors])
    if renames:
        for item in (*current, *primary_actors):
            item.name = renames.get(item.name, item.name)
        merged: dict[str, set[str]] = {}
        for name, keys in support.items():
            merged.setdefault(renames.get(name, name), set()).update(keys)  # 改名后同名的合并佐证站
        support = merged
        # 改名后可能与名单里已有的人撞名 (中文写法与日文写法同时在名单里): 只留第一个
        current = _dedup_names(current)
        primary_actors = _dedup_names(primary_actors)
    # 同名异人按本片证据定出了实体的人写那个实体的展示名 (放在 javlibrary 中文写法换成别的来源写法之后: 否则又被换回几个实体共有的写法)
    _settle_resolved_names(matcher, current, support)
    _settle_resolved_names(matcher, primary_actors, {})
    current, primary_actors = _dedup_names(current), _dedup_names(primary_actors)
    # 同一人的短名与全名同时在名单里 (演员库认得出是同一实体): 只留全名
    current, collapsed = collapse_short_duplicates(current, sources, matcher.identity)
    primary_actors, _ = collapse_short_duplicates(primary_actors, sources, matcher.identity)
    for short, full in collapsed.items():
        if short in support:
            support.setdefault(full, set()).update(support.pop(short))
        warnings.append(f"{SHORT_DUPLICATE_WARNING}:{short}:{full}")
    current, primary_actors = _drop_unbacked_simplified(matcher, sources, current, primary_actors, support, warnings)
    # 佐证站: 同样列了补入者的其他来源也记进去 (超集来源之外的站点).
    for name, keys in support.items():
        person = FilmActor(name=name)
        keys.update(key for key, actors in sources if _find(matcher, person, actors) is not None)
    warnings.extend(f"{ROLE_NAME_WARNING}:{key}:{sole.name}" for key, sole in roles)
    return ActorMerge(
        source=source,
        actors=current,
        primary_source=primary_key,
        primary_actors=primary_actors,
        added_by={name: sorted(keys) for name, keys in support.items()},
        warnings=warnings,
        replaced=replaced,
        unsettled=[u for u in unsettled if any(item.name == u.name for item in current)],
    )


def _dedup_names(actors: list[FilmActor]) -> list[FilmActor]:
    """按名字去重保序 (C6 改名后可能撞名)."""
    seen: set[str] = set()
    out: list[FilmActor] = []
    for item in actors:
        if item.name not in seen:
            seen.add(item.name)
            out.append(item)
    return out


@dataclass(frozen=True)
class MaleDispute:
    """一个来源标男、另一个来源把同一个人列为女演员: 不去掉, 转待审."""

    name: str
    male_in: tuple[str, ...]
    female_in: tuple[str, ...]


@dataclass
class MaleScreen:
    sources: list[tuple[str, list[FilmActor]]]
    """去掉男演员后的各来源名单; 名单空了的来源不在其中 (只剩男演员 = 这个来源没有演员)."""
    removed: list[str] = field(default_factory=list)
    """去掉的男演员 (名字写法, 去重, 按来源顺序)."""
    disputed: list[MaleDispute] = field(default_factory=list)
    trans_review: list[str] = field(default_factory=list)
    """变性题材片里标男、却没有确认是男优 (或名单里没有别的受保护 / 女演员作依据) 的人: 保留, 转待审."""
    unconfirmed: list[str] = field(default_factory=list)
    """只在一个来源标男、别的来源没标性别的人 (名单里已从标男的来源去掉, 别处未标性别的写法保留): 留痕用."""


TRANS_FILM_WORDS = (
    "ニューハーフ",
    "男の娘",
    "女装",
    "伪娘",
    "偽娘",
    "变性",
    "變性",
    "シーメール",
    "トランスジェンダー",
    "トランス女性",
    "ふたなり実写",
    "人妖",
)
"""变性题材片的标签 / 标题用词 (用户 12-16 定): 这类片里标男的演员可能是主演的伪娘 / 变性演员, 不能照普通片当男优去掉."""
_TRANS_FILM_TS = re.compile(r"(?<![A-Za-z])TS(?![A-Za-z])")
PROTECTED_MARKS = frozenset({"TS", "ニューハーフ", "男の娘"})
"""名字后带这样的方括号标记 (``名字[TS]``, 来源的演员标记, 见 ``MediaMetadata.placeholder_values['actor_marks']``) 的演员受保护."""
TRANS_REVIEW_REASON = "变性题材片，标男演员是否为主演待确认"


def is_trans_film(texts: Iterable[str]) -> bool:
    """标签 / 标题里含变性题材用词的片."""
    return any(word in text for text in texts for word in TRANS_FILM_WORDS) or any(
        _TRANS_FILM_TS.search(text) for text in texts
    )


_NAME_MARK = re.compile(r"[\[［(（]\s*(?:" + "|".join(sorted(PROTECTED_MARKS)) + r")\s*[\]］)）]")


def has_protected_mark(name: str) -> bool:
    """名字本身带 ``[TS]`` 之类受保护标记 (``れおな[TS]``)."""
    return _NAME_MARK.search(name) is not None


def protected_names_from_marks(marks: Iterable[str]) -> frozenset[str]:
    """``actor_marks`` 里 (``名字:标记``) 带受保护标记的名字."""
    out: set[str] = set()
    for mark in marks:
        name, _, tag = mark.rpartition(":")
        if name and tag in PROTECTED_MARKS:
            out.add(name)
    return frozenset(out)


def costar_is_protected(
    names: Iterable[str], identity: Mapping[str, ActorEntity], *, marks: Iterable[str], texts: Iterable[str]
) -> bool:
    """(fork) 判男的共演候选是不是受保护 (刮削与待审重审共用这一个函数): 名字带 ``[TS]`` 之类标记 / 来源的演员标记里带受保护标记 (``marks``,
    ``名字:标记``) / 演员库实体带变性者标记 (``ActorEntity.protected``) / 本片是变性题材 (``texts`` 是全部快照的标签与标题).

    有意比 ``screen_male_actors`` 更保守: 变性题材片里的人一律转待审 (``screen_male_actors`` 还要演员资料站确认是男才去掉); 这里没有资料站证据可用."""
    marked = protected_names_from_marks(marks)
    return any(_is_protected_person(name, identity, marked) for name in names) or is_trans_film(texts)


def _is_protected_person(name: str, identity: Mapping[str, ActorEntity], marked: Collection[str]) -> bool:
    """(fork) 这个写法指的是受保护的人: 名字带 ``[TS]`` 之类标记, 或名字及其括号拆出的各写法 (``X（Y）``) 之一在 ``marked`` 里 / 演员库实体带变性者标记.
    去男 (``screen_male_actors``) 与判共演 (``costar_is_protected``) 共用."""
    if has_protected_mark(name):
        return True
    canonical, aliases = split_actor_aliases(normalize_actor_name(name))
    for piece in (name, canonical, *aliases):
        if not piece:
            continue
        entity = identity.get(piece)
        if piece in marked or (entity is not None and entity.protected):
            return True
    return False


MALE_MIN_GROUPS = 2
"""没有自己标男的写法, 要这么多个独立站点组在别处标了男才去掉."""


def screen_male_actors(
    sources: Sequence[tuple[str, Sequence[FilmActor]]],
    identity: Mapping[str, ActorEntity] | None = None,
    *,
    marked: Collection[str] = (),
    trans_film: bool = False,
) -> MaleScreen:
    """片库名单里不留男演员 (用户 12-16 定): 合并名单**之前**逐来源去掉男演员, 再由调用方在剩下的来源之间比较、挑名单.

    - 来源自己标了男: 从这个来源的名单里去掉 (不要求第二个来源). 例外: 别的来源把同一个人列为女演员时不去掉, 记 ``disputed`` 转待审.
    - 没标性别的写法 (``unknown``) 只在两种情形去掉: 至少 ``MALE_MIN_GROUPS`` 个独立站点组把同一个人标了男; 或演员库里这个名字
      (展示名或别名, 写法完全一致) 唯一对应一个性别为男、且性别经演员资料站证实 (``ActorEntity.gender_confirmed``) 的实体, 而且没有来源把他列为女.
    - 库里同名实体是男、但来源没标、也没满足上面条件的人保留.
    - 受保护的人 (演员库实体带变性者标记 ``ActorEntity.protected``, 或名字在 ``marked`` 里: 快照带 ``[TS]`` 之类标记) 不管来源怎么标性别都保留.
    - ``trans_film`` (变性题材片, ``is_trans_film``): 要去掉的人只在同时满足两条时才去: 演员资料站确认他是男 (``gender_confirmed``),
      且名单里还有别的受保护演员或女演员; 否则保留并记 ``trans_review``.
    """
    matcher = _Matcher(identity or {})
    flat = [(key, item) for key, actors in sources for item in actors]

    def same(a: FilmActor, b: FilmActor) -> bool:
        return matcher.same(a.name, b.name)

    result = MaleScreen(sources=[])
    marked_set = set(marked)

    def protected(item: FilmActor) -> bool:
        return _is_protected_person(item.name, identity or {}, marked_set)

    removed: dict[str, None] = {}
    disputes: dict[str, MaleDispute] = {}
    for key, actors in sources:
        kept: list[FilmActor] = []
        for item in actors:
            others = [(k, o) for k, o in flat if same(item, o) and not (k == key and o is item)]
            females = tuple(sorted({k for k, o in others if o.gender == ActorGender.FEMALE}))
            male_groups = {site_group(k) for k, o in [(key, item), *others] if o.gender == ActorGender.MALE}
            drop = False
            if item.gender == ActorGender.MALE:
                if females:
                    disputes.setdefault(
                        item.name,
                        MaleDispute(
                            item.name,
                            tuple(sorted({k for k, o in [(key, item), *others] if o.gender == ActorGender.MALE})),
                            females,
                        ),
                    )
                else:
                    drop = True
            elif item.gender == ActorGender.UNKNOWN and not females:
                entity = (identity or {}).get(item.name)
                confirmed_male = (
                    entity is not None
                    and entity.gender == ActorGender.MALE
                    and entity.gender_confirmed
                    and not entity.ambiguous
                )
                drop = len(male_groups) >= MALE_MIN_GROUPS or confirmed_male
                if not drop and male_groups:
                    result.unconfirmed.append(item.name)
            if drop and protected(item):
                drop = False
            elif drop and trans_film:
                entity = (identity or {}).get(item.name)
                others_cover = any(
                    (protected(o) or o.gender == ActorGender.FEMALE) and not same(item, o) for _, o in flat
                )
                if not (
                    entity is not None
                    and entity.gender_confirmed
                    and entity.gender == ActorGender.MALE
                    and others_cover
                ):
                    drop = False
                    result.trans_review.append(item.name)
            if drop:
                removed.setdefault(item.name)
            else:
                kept.append(item)
        if kept:
            result.sources.append((key, kept))
    result.removed = list(removed)
    result.disputed = list(disputes.values())
    result.unconfirmed = list(dict.fromkeys(result.unconfirmed))
    result.trans_review = list(dict.fromkeys(result.trans_review))
    return result


def lists_overlap(a: Sequence[str], b: Sequence[str]) -> bool:
    """两份名单 (名字) 是否至少有一人相同 (名字写法与括号别名, 不含演员库别名表)."""
    matcher = _Matcher({})
    return any(matcher.same(x, y) for x in a for y in b)


# 不算独立来源的站: 旧 MDCx 的 NFO 是用户自己的旧数据, 不是对影片的独立陈述.
NON_INDEPENDENT_SITES = frozenset({"local_nfo"})


_NOTE_WORDS = frozenset(
    {"仮名", "仮", "素人", "別名義", "別名", "旧名", "旧芸名", "本名", "源氏名", "通称", "自称", "推定", "不明"}
)
_AGE_NOTE = re.compile(r"^[0-9０-９]+(歳|才|岁|代)?$")
MIN_ALIAS_LENGTH = 2
"""括号别名至少这么长才拿来连人: 单个字符不是艺名; 两个字的艺名 (``葵つかさ（葵司）``) 照常算. 年龄与「仮名」之类另按词表与数字判断."""


def is_alias_note(piece: str) -> bool:
    """括号里的注记 (``is_note_word``, 或不足 ``MIN_ALIAS_LENGTH`` 个字符): 不是艺名, 不拿来连人.

    共演核实 (``_LinkedMatcher``) 与共演记录按同一人去重 (``db/repos/costars.py``) 用同一个口径.
    """
    text = unicodedata.normalize("NFKC", piece).strip(" \t()（）[]【】")
    return len(text) < MIN_ALIAS_LENGTH or is_note_word(text)


def is_note_word(piece: str) -> bool:
    """(fork) 括号里只是年龄或「仮名」「素人」「別名義」之类的说明词: 不是写法, 署名定人与别名都不用 (单字照算写法)."""
    text = unicodedata.normalize("NFKC", piece).strip(" \t()（）[]【】")
    return text in _NOTE_WORDS or bool(_AGE_NOTE.match(text))


def costar_pieces(name: str) -> list[str]:
    """共演比对用的名字片段: 原写法、规范名与括号别名 (注记不算, ``is_alias_note``)."""
    canonical, aliases = split_actor_aliases(normalize_actor_name(name))
    return [piece for piece in (name, canonical, *(a for a in aliases if not is_alias_note(a))) if piece]


def _own_keys(name: str) -> frozenset[str]:
    """名字本身 (原写法与规范名, 不含括号别名与演员库实体) 的比较键: 繁简、标点、全半角与空格不计."""
    canonical, _ = split_actor_aliases(normalize_actor_name(name))
    return frozenset(
        key for piece in (name, canonical) if piece for key in (match_key(piece), gender_key(piece)) if key
    )


def _dedupe_writings(names: Sequence[str]) -> dict[str, str]:
    """一份名单里同一个人的几种写法 (名字本身的比较键相同: ``波多野結衣`` / ``波多野结衣``, ``成瀬 心美`` / ``成瀬心美``,
    ``Nia`` / ``Nia（伊東める）``) 归到第一次出现的写法: 写法 -> 代表写法."""
    rep: dict[str, str] = {}
    seen: list[tuple[frozenset[str], str]] = []
    for name in dict.fromkeys(names):
        own = _own_keys(name)
        first = next((head for keys, head in seen if keys & own), None)
        if first is None:
            seen.append((own, name))
            first = name
        rep[name] = first
    return rep


class _LinkedMatcher(_Matcher):
    """共演核实用的同一人比对: 在 ``_Matcher`` 之上补三件事, 用于「名单之外的人是不是其实已在名单里」.

    - 繁简异体、标点与全半角按 ``utils/name_key.match_key`` 折叠 (波多野结衣 / 波多野結衣);
    - 任一来源里的括号别名都当作同一人的证据: ``X（Y）`` 出现过, 别处单写 ``Y`` 就是 ``X`` (传递); 括号里是注记 (``is_alias_note``) 的不算;
    - 演员库实体 id 沿用 ``identity`` (展示名与别名命中的 id 已由查询合并).

    同一份来源名单里的两个人任何情况下都不会被连成同一个人: 两人共用的键 (共同的括号别名、同一演员库实体) 不用来连人,
    连接 (并查集) 若会让同一份名单里的两个人落进一类也不连. 同一个人在一份名单里出现两种写法 (名字本身的比较键相同, 见
    ``_dedupe_writings``) 算一个人, 不触发这两条. 名字本身的比较键 (``_own_keys``) 永远不被剔除, 每个写法至少能和自己对上.
    """

    def __init__(self, identity: Mapping[str, ActorEntity], lists: Sequence[Sequence[str]]) -> None:
        super().__init__(identity)
        self._parent: dict[str, str] = {}
        self._members: dict[str, set[tuple[int, str]]] = {}
        # 同一份名单里两个不同的人共用的键 (共同的括号别名、同一演员库实体) 不用来连人: 不然这两个人经它就成了一个.
        self._poison: set[str] = set()
        reps = [_dedupe_writings(names) for names in lists]
        for rep in reps:
            owner: dict[str, str] = {}
            for name, head in rep.items():
                for key in self._raw_keys(name):
                    if owner.setdefault(key, head) != head:
                        self._poison.add(key)
        for list_id, rep in enumerate(reps):
            for name, head in rep.items():
                tag = (list_id, head)
                found = sorted(self._base_keys(name))
                for key in found:
                    self._members.setdefault(self._root(key), set()).add(tag)
                for other in found[1:]:
                    self._union(found[0], other)

    def pieces(self, name: str) -> list[str]:
        return costar_pieces(name)

    def _base_keys(self, name: str) -> frozenset[str]:
        return frozenset(self._raw_keys(name) - (self._poison - _own_keys(name)))

    def _raw_keys(self, name: str) -> frozenset[str]:
        pieces = self.pieces(name)
        found = {key for piece in pieces for key in (match_key(piece), gender_key(piece)) if key}
        for piece in pieces:
            entity = self.identity.get(piece)
            if entity is not None:
                found.update(f"#{i}" for i in entity.ids)
        return frozenset(found)

    def _root(self, key: str) -> str:
        while (parent := self._parent.get(key, key)) != key:
            self._parent[key] = self._parent.get(parent, parent)
            key = parent
        return key

    def _union(self, a: str, b: str) -> None:
        ra, rb = self._root(a), self._root(b)
        if ra == rb:
            return
        merged = self._members.get(ra, set()) | self._members.get(rb, set())
        seen: dict[int, str] = {}
        for list_id, name in merged:
            if seen.setdefault(list_id, name) != name:
                return  # 会把同一份名单里的两个人连成一个
        self._parent[rb] = ra
        self._members[ra] = merged
        self._members.pop(rb, None)

    def keys(self, name: str) -> frozenset[str]:
        cached = self._keys.get(name)
        if cached is None:
            cached = self._keys[name] = frozenset(self._root(key) for key in self._base_keys(name))
        return cached


def costar_matcher(identity: Mapping[str, ActorEntity], lists: Sequence[Sequence[FilmActor]]) -> _Matcher:
    """共演核实用的同一人比对 (``_LinkedMatcher``): ``lists`` 是这次用到的各份名单 (当前名单与各来源; 旧 NFO 由调用方剔除).

    「这个人是不是用户采纳过的那个」「采纳过的人在不在名单里」与找多出的共演用同一套口径 (繁简、括号别名、演员库实体).
    """
    return _LinkedMatcher(identity, [[item.name for item in actors if item.name] for actors in lists])


@dataclass(frozen=True)
class ExtraCostar:
    """主名单之外、某些来源列了的非男共演 (``find_extra_costars``)."""

    actor: FilmActor
    """第一个给出他的来源里的写法."""
    written: dict[str, str]
    """来源键 -> 该来源里的写法 (按来源顺序)."""
    groups: tuple[str, ...]
    """给出他的站点组 (独立来源数 = 组数)."""
    ambiguous: bool = False
    """名字在演员库里对应多个互不相干的实体 (同名异人), 身份核对定不下."""
    renamed_from: tuple[str, ...] = ()
    """(fork) 不为空时: 他在给出他的每一组里都与名单上没对上的人人数相等, 被当成这些人的改名 / 别名差异 (``_pick_renamed``);
    只在 ``find_extra_costars(include_renamed=True)`` 时出现. 是不是另一个人定不下, 不自动补."""

    @property
    def sources(self) -> tuple[str, ...]:
        return tuple(self.written)


UNLINKED_LIST_MIN_SHARED = ACTOR_MIN_INDEPENDENT_SOURCES
"""与当前名单一人不共有的来源名单, 至少要与另一个独立站点组的有资格名单共有这么多人, 才拿来给共演候选作第二个来源 (``_corroborate_from_unlinked_lists``)."""


def _corroborate_from_unlinked_lists(
    ctx: _Context,
    usable: Sequence[tuple[str, Sequence[FilmActor]]],
    voted: list[tuple[FilmActor, set[str], set[str]]],
) -> None:
    """与当前名单一人不共有的来源名单 (``_Context.eligible`` 为假, 平时当误配不计) 只用来给已在候选里的人作第二个独立来源:
    它与另一个独立站点组的有资格名单共有至少 ``UNLINKED_LIST_MIN_SHARED`` 人 (说明两份名单写的是同一批人, 不是另一部片碰巧撞上一个名字) 时,
    候选人也在这份名单里, 就把这份名单的站点组记进他的来源 (就地改 ``voted``). 只在这份名单里的人不新增候选 (仍不计), 一组都没有佐证的照旧单一来源待审.

    HUNTA-010: 当前名单只有 javbus 列的一人; avbase 列的四人与 javbus 不共有, 但与 sougouwiki 的名单共有四人, 其中两人只靠 sougouwiki 一组 ——
    两个独立组一致、作品表没有反证, 按「两个以上独立来源一致就自动处理」补入 (依据记在来源里, 用户撤回即不再补)."""
    matcher = ctx.matcher
    eligible = [(key, actors) for key, actors in usable if ctx.eligible(actors)]
    for key, actors in usable:
        if ctx.eligible(actors):
            continue
        group = site_group(key)
        linked = any(
            site_group(other_key) != group
            and sum(1 for item in actors if item.name and _find(matcher, item, other) is not None)
            >= UNLINKED_LIST_MIN_SHARED
            for other_key, other in eligible
        )
        if not linked:
            continue
        for item, groups, keys in voted:
            if group in groups or _find(matcher, item, actors) is None:
                continue
            groups.add(group)
            keys.add(key)


def find_extra_costars(
    current: Sequence[FilmActor],
    sources: Sequence[tuple[str, Sequence[FilmActor]]],
    identity: Mapping[str, ActorEntity] | None = None,
    ignore: Sequence[str] = (),
    *,
    include_renamed: bool = False,
) -> list[ExtraCostar]:
    """名单已定 (``current``) 之后, 各来源 (``sources``, 按顺序) 里「真多出来」的非男共演.

    分组与改名配对直接用主合并的 ``_vote_extras``: 来源名单里没对上的名单人数与多出的人数一一对应时是改名 / 别名差异
    (如 dmm 写 木下ひまり、别的站写 花沢ひまり), 这些人不当候选. 其余沿用主合并的资格与男优口径:

    - 旧 NFO (``NON_INDEPENDENT_SITES``) 不算来源; 与 ``current`` 一个人都不共有的名单当误配, 不计 (资格只看 ``current``, 不随补入传递).
    - 男优 (任一来源或演员库标男) 不列; 已在名单里的不列 (``_LinkedMatcher``: 写法、繁简、括号别名、演员库实体).
    - ``groups`` 按站点组 (``site_group``) 计: dmm 与 r18dev 一组, 同站各语言节点一组.
    - ``ambiguous``: 任一写法在演员库里命中多个互不相干的实体.
    - ``ignore``: 不再列出的名字 (用户撤回过的补入), 按同一人比对.
    - (fork) ``include_renamed``: 被当成改名排除的人也列出 (排在后面, ``renamed_from`` 记可能是谁的改名), 由调用方决定记不记待审.
    """
    usable = [(key, actors) for key, actors in sources if key.split(":", 1)[0] not in NON_INDEPENDENT_SITES]
    lists = [[item.name for item in actors if item.name] for actors in (current, *(a for _, a in usable))]
    matcher = _LinkedMatcher(identity or {}, lists)
    genders = _Genders([*usable, ("current", current)], matcher)
    ctx = _Context(usable, matcher, genders, current)
    renamed: list[tuple[FilmActor, set[str], set[str], set[str]]] = []
    voted = _vote_extras(ctx, current, [], renamed if include_renamed else None)
    _corroborate_from_unlinked_lists(ctx, usable, voted)
    entries = [
        *((item, keys, ()) for item, _, keys in voted),
        *((item, keys, tuple(sorted(lost))) for item, _, keys, lost in renamed),
    ]
    out: list[ExtraCostar] = []
    for item, keys, lost in entries:
        if any(matcher.same(item.name, name) for name in ignore):
            continue
        written: dict[str, str] = {}
        for key, actors in usable:
            if key in keys:
                written[key] = next((a.name for a in actors if matcher.same(a.name, item.name)), item.name)
        out.append(
            ExtraCostar(
                actor=item.model_copy(),
                written=written,
                groups=tuple(dict.fromkeys(site_group(key) for key in written)),
                ambiguous=any(
                    (entity := matcher.identity.get(piece)) is not None and entity.ambiguous
                    for name in written.values()
                    for piece in matcher.pieces(name)
                ),
                renamed_from=lost,
            )
        )
    return out


# 只收女优的演员资料站: 演员资料里有它们的快照, 说明该站按女优收录过此人.
FEMALE_ONLY_ACTOR_SITES = frozenset({"minnano", "gfriends"})


def name_keys(name: str) -> frozenset[str]:
    """名字的比较键 (规范名与括号别名, 全半角与空格不计), 不含演员库别名表; 跨影片对演员标注用."""
    matcher = _Matcher({})
    return frozenset(key for key in (gender_key(piece) for piece in matcher.pieces(name)) if key)


def film_gender_labels(raw: Mapping[str, object]) -> list[tuple[str, str, ActorGender]]:
    """一部片各站快照里明确标了性别的演员 (来源键, 名字, 性别); 不含旧 NFO 导入的名单 (那里的性别来自演员库, 不是来源).

    某站快照里一个女性都没标时, 它的男性标注不算: javdb 只按 ``actor-female`` class 区分, 改版换了 class 名时整栏会被标成男,
    这道检查让整批误标不至于变成「男优证据」(代价是只列了男优的那一份快照不作数).
    """
    out: list[tuple[str, str, ActorGender]] = []
    for key, snapshot in raw.items():
        if key.split(":", 1)[0] == "local_nfo" or not isinstance(snapshot, Mapping):
            continue
        items = snapshot.get("actors")
        labelled: list[tuple[str, ActorGender]] = []
        for item in items if isinstance(items, list) else []:
            name = item.get("name") if isinstance(item, Mapping) else None
            if not isinstance(name, str) or not name:
                continue
            try:
                gender = ActorGender(item.get("gender") or ActorGender.UNKNOWN)
            except ValueError:
                continue
            if gender != ActorGender.UNKNOWN:
                labelled.append((name, gender))
        has_female = any(gender == ActorGender.FEMALE for _, gender in labelled)
        out.extend((key, name, gender) for name, gender in labelled if has_female or gender != ActorGender.MALE)
    return out


@dataclass
class GenderEvidence:
    """一个名字的性别证据, 每条记出处 (如 ``javdb@JUR-247``、``actor#12:avbase``), 只用于写出判断."""

    male: set[str] = field(default_factory=set)
    female: set[str] = field(default_factory=set)

    @property
    def is_male(self) -> bool:
        """有男性证据且没有任何女性证据: 女性证据一票否决."""
        return bool(self.male) and not self.female


LEGACY_NFO_KEY = "local_nfo"
"""``Metadata.raw`` 里旧 NFO 导入留下的快照键 (``SiteName.LOCAL_NFO``)."""


CAST_CLEANED_SITES = frozenset({"sougouwiki_film", "sougouwiki"})
"""(fork) 演员名带编辑备注 / 连写 / 括号役名的来源: 进入聚合前、判只在旧 NFO 时都过一遍 ``clean_cast_names``."""


def live_web_cast_lists(raw: Mapping[str, object]) -> list[list[str]]:
    """各网上来源快照 (不含旧 NFO、过期的、身份未放行的) 里各自的演员名单 (一个来源一份; 没有名单的来源不出现)."""
    out: list[list[str]] = []
    for key, snapshot in raw.items():
        if key.split(":", 1)[0] == LEGACY_NFO_KEY or not isinstance(snapshot, Mapping):
            continue
        if "_stale" in snapshot:
            continue
        identity = snapshot.get("_identity")
        if isinstance(identity, Mapping) and identity.get("state") != "released":
            continue
        actors = snapshot.get("actors")
        if not isinstance(actors, list) or not actors:
            continue
        names = _snapshot_actor_names(actors)
        if key.split(":", 1)[0] in CAST_CLEANED_SITES:  # (fork, Q535) 连写、备注同聚合前一样拆开
            names = [clean for name in names for clean in clean_cast_names(name, known=names)]
        out.append(names)
    return out


def _live_web_actor_names(raw: Mapping[str, object]) -> list[str] | None:
    """各网上来源快照 (不含旧 NFO、过期的、身份未放行的) 里的演员名; 没有任何来源给出名单时返回 ``None``."""
    lists = live_web_cast_lists(raw)
    return [name for names in lists for name in names] if lists else None


def _snapshot_actor_names(actors: Iterable[object]) -> list[str]:
    return [
        name
        for item in actors
        if (name := item.get("name") if isinstance(item, Mapping) else item) and isinstance(name, str)
    ]


def legacy_only_names(raw: Mapping[str, object] | None, names: Iterable[str]) -> set[str]:
    """``names`` (影片的出演名单) 里只出现在旧 NFO 快照、网上来源的名单里一个都没有的名字 (Q185).

    只在至少有一个网上来源给出了名单时才算: 所有来源都没有名单 (旧 NFO 是唯一依据) 时返回空, 这些人照常建实体.
    比对用名字写法 (规范名与括号别名) 的比对键, 全半角与空格差异不算不同. 这样的名字不新建演员实体 (见
    ``db/repos/facet_helpers.py``): 它们留在影片的演员名单 (``Metadata.actors``, NFO 照写), 不丢信息; 之后有网上来源写了这个人,
    或用户手动建了实体, 下一次写入就按展示名正常挂上.
    """
    if not raw:
        return set()
    web = _live_web_actor_names(raw)
    nfo = raw.get(LEGACY_NFO_KEY)
    if web is None or not isinstance(nfo, Mapping) or not isinstance(nfo.get("actors"), list):
        return set()
    matcher = _Matcher({})
    web_keys = {key for name in web for key in matcher.keys(name)}
    nfo_keys = {key for name in _snapshot_actor_names(nfo["actors"]) for key in matcher.keys(name)}
    return {name for name in names if (keys := matcher.keys(name)) and keys & nfo_keys and not keys & web_keys}
