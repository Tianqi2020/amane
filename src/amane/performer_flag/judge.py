"""判定 (纯函数, 无 I/O): 名单来源 + 库内影片 / 演员 (+ 可选的 r18dev 署名作品) -> 影片与演员的标记.

证据等级见 ``kinds.FlagLevel``. 比对名字一律用 ``utils.name_key.match_key`` (全仓库的名字比对键), 别名取 ``ActorAlias``.
演员只凭名字相同不算数: 要么名单来源列出的作品与这位演员的出演作品对得上 (默认至少 2 部且占比达标; 条目列得很少的要全部重合且主名一致,
门槛见 ``FlagRules``), 要么 r18dev 里同名演员的署名作品
>= 3 部且 >= 60% 带 DMM 的 ニューハーフ / 男の娘 类目 (与名单来源同名, 两源互证). 只同名时, 单名、已分出是同名别人的、没在库内影片署过名的别名都不提示.
库内署名只来自旧 NFO 的演员不当证据 (Q178): 影片的「网上署名」由调用方按各站快照算好传进来 (``LibraryFilm.web_names``, 口径见 ``library``).
证据按「名字」走, 不按演员记录整个走: 演员的别名被并错人时 (Q178 的别名污染), 只有真正对上名单的那个写法算数, 同一演员记录下的其它写法不沾光.
同名的不同人只能靠 r18dev 的 actress id 分开: 「哪些片是同名别人的」按名字算一次 (``person_split``), 不管名字靠哪条路判的确认, 影片的「疑似」都先扣掉这些片.
"""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence, Set
from dataclasses import dataclass, field, replace
from typing import Any

from ..utils.name_key import match_key
from .categories import dmm_categories, merge, resolve, somurie_categories
from .kinds import CategoryBasis, FlagLevel, ListSource, PerformerCategory, SourceActor, SourceWork

R18_MIN_WORKS = 3
R18_MIN_RATIO = 0.6
R18_OTHER_MAX_RATIO = 0.1
"""带类目的比例不超过这么多算「别人」: 作品多的女优会有几部多人合集带着类目."""
_KANA_ONLY = re.compile(r"^[ぁ-ゟ゠-ヿー]+$")
_ROMAJI_ONLY = re.compile(r"^[A-Za-z .'\-]+$")
_SAMPLE = 12
"""证据里列出的共同番号最多几个."""


@dataclass(frozen=True)
class FlagRules:
    """确认演员的阈值 (默认值与 ``PerformerFlagConfig`` 一致; 由配置传入)."""

    min_common_works: int = 2
    min_common_ratio: float = 0.3
    small_entry_max_works: int = 2
    short_name_max_len: int = 2


def is_single_name(name: str, rules: FlagRules | None = None) -> bool:
    """单名: 纯假名不超过 3 字, 纯罗马字, 或任何写法不超过 ``short_name_max_len`` 字 (「ひな」「AIKA」「杏」「美咲」这类, 同名的人太多)."""
    text = unicodedata.normalize("NFKC", name).strip()
    if len(text.replace(" ", "")) <= (rules or FlagRules()).short_name_max_len:
        return True
    if _KANA_ONLY.match(text):
        return len(text) <= 3
    return bool(_ROMAJI_ONLY.match(text))


@dataclass(frozen=True)
class LibraryActor:
    actor_id: int
    name: str
    aliases: tuple[str, ...] = ()

    @property
    def all_names(self) -> tuple[str, ...]:
        return (self.name, *self.aliases)


@dataclass(frozen=True)
class LibraryFilm:
    metadata_id: int
    number: str
    key: str | None
    """``numbers.key_of_number(number)``; 认不出为 ``None``."""
    web_names: frozenset[str]
    """网上来源给出的署名 (比对键), 不含只来自旧 NFO 的署名; 有官方署名时只含官方署名 (口径见 ``library.film_from_row``)."""
    web_writings: Mapping[str, str] = field(default_factory=dict)
    """比对键 -> 本片上的原写法 (判断单名要看本片真正写的是什么)."""
    unofficial_names: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    """只有众包站列出、官方署名里没有的名字 (比对键 -> 站点); 不当证据, 对上名单时只记进依据."""
    unofficial_writings: Mapping[str, str] = field(default_factory=dict)
    """``unofficial_names`` 各名字的原写法 (依据里显示原写法, 不显示比对键)."""
    dmm_names: tuple[str, ...] = ()
    """DMM 系站快照里的原始类目名 (``categories.DMM_CATEGORIES`` 命中的才有用)."""
    bracket_mains: Mapping[str, frozenset[str]] = field(default_factory=dict)
    """``web_names`` 里只在括号里出现过的名字 -> 它跟的主名 (比对键). 括号里可能是剧中角色名, 见 ``_credited_names``."""


@dataclass(frozen=True)
class R18Works:
    """r18dev 里一位演员 (``actress_id``) 的署名作品; 同名的不同人各是一份, 判定时按库内作品锚定到同一个人."""

    actress_id: int
    film_keys: frozenset[str]
    total: int
    flagged: int
    category_names: tuple[str, ...] = ()
    """带标记类目的作品里出现的类目 (日文名)."""

    @property
    def mutual(self) -> bool:
        return self.total >= R18_MIN_WORKS and self.flagged / self.total >= R18_MIN_RATIO


@dataclass
class Flag:
    level: FlagLevel
    prompted: bool
    categories: tuple[PerformerCategory, ...]
    category_conflict: bool
    evidence: list[dict[str, Any]] = field(default_factory=list)
    category_bases: tuple[CategoryBasis, ...] = ()


@dataclass
class Judgment:
    actors: dict[int, Flag] = field(default_factory=dict)
    films: dict[int, Flag] = field(default_factory=dict)


def _som_stats(works: Sequence[SourceWork]) -> list[CategoryBasis]:
    nh_posts: set[str] = set()
    crossdress_posts: set[str] = set()
    otokonoko: set[str] = set()
    crossdresser: set[str] = set()
    for work in works:
        if PerformerCategory.NEWHALF in work.cats:
            nh_posts.add(work.ref)
        if PerformerCategory.CROSSDRESS_ANY in work.cats:
            crossdress_posts.add(work.ref)
            if PerformerCategory.OTOKONOKO in work.words:
                otokonoko.add(work.ref)
            if PerformerCategory.CROSSDRESSER in work.words:
                crossdresser.add(work.ref)
    return somurie_categories(len(nh_posts), len(crossdress_posts), len(otokonoko), len(crossdresser))


def entry_bases(entry: SourceActor, works: Sequence[SourceWork]) -> list[CategoryBasis]:
    """名单来源条目自己给出的类别依据 (NHpedia 定义句 / av-somurie 文章统计)."""
    if entry.source is ListSource.AV_SOMURIE:
        return _som_stats(works)
    return list(entry.bases)


@dataclass
class _Index:
    entries_by_name: dict[str, list[SourceActor]]
    works_by_entry: dict[tuple[str, str], list[SourceWork]]
    entries_by_id: dict[tuple[str, str], SourceActor]
    works_by_number: dict[str, list[SourceWork]]


def _index(entries: Iterable[SourceActor], works: Iterable[SourceWork]) -> _Index:
    by_name: dict[str, list[SourceActor]] = defaultdict(list)
    by_id: dict[tuple[str, str], SourceActor] = {}
    for entry in entries:
        by_id[(entry.source, entry.key)] = entry
        for name in {match_key(n) for n in entry.names if n.strip()}:
            if name:
                by_name[name].append(entry)
    by_entry: dict[tuple[str, str], list[SourceWork]] = defaultdict(list)
    by_number: dict[str, list[SourceWork]] = defaultdict(list)
    for work in works:
        by_entry[(work.source, work.actor_key)].append(work)
        if work.number_key:
            by_number[work.number_key].append(work)
    return _Index(by_name, by_entry, by_id, by_number)


def _entry_numbers(index: _Index, entry: SourceActor) -> set[str]:
    return {w.number_key for w in index.works_by_entry.get((entry.source, entry.key), ()) if w.number_key}


def _entry_ref(entry: SourceActor) -> dict[str, Any]:
    return {"source": str(entry.source), "url": entry.url, "name": entry.name}


def candidate_names(entries: Sequence[SourceActor], actors: Sequence[LibraryActor]) -> list[str]:
    """名字 (含别名) 与某个名单来源条目对得上的库内写法: 只有这些需要去 r18dev 查署名作品."""
    wanted = {match_key(name) for entry in entries for name in entry.names if name.strip()}
    return sorted({name for actor in actors for name in actor.all_names if match_key(name) in wanted})


def judge(
    entries: Sequence[SourceActor],
    works: Sequence[SourceWork],
    actors: Sequence[LibraryActor],
    films: Sequence[LibraryFilm],
    r18: Mapping[str, Sequence[R18Works]] | None = None,
    rules: FlagRules | None = None,
) -> Judgment:
    """``r18``: 名字比对键 -> r18dev 里叫这个名字的各位演员的署名作品 (没查到的名字不在里面); 只有与库内署名作品有交集的那几位才当证据.

    先按「名字」判 (``_judge_name``: 这个名字对不对得上名单里的人、有没有作品证据、r18dev 里同名的别人是谁), 再汇总到演员、传到影片.
    同名的不同人只能靠 r18dev 的 actress id 分开, 所以「哪些片属于同名的别人」是名字自己的属性 (``person_split``),
    与这个名字是靠哪条路判的确认无关.
    """
    index = _index(entries, works)
    r18 = r18 or {}
    rules = rules or FlagRules()
    result = Judgment()
    primary = {match_key(a.name) for a in actors}
    name_to_actor: dict[str, LibraryActor] = {}
    for actor in actors:
        for name in actor.all_names:
            name_to_actor.setdefault(match_key(name), actor)
    films = [replace(film, web_names=_credited_names(film, name_to_actor)) for film in films]
    # 每个署名在库里的出演番号 (只算有网上署名的片).
    keys_by_name: dict[str, set[str]] = defaultdict(set)
    for film in films:
        if film.key is not None:
            for mk in film.web_names:
                keys_by_name[mk].add(film.key)
    verdicts = {
        mk: _judge_name(mk, index, keys_by_name.get(mk, set()), r18.get(mk, ()), rules, mk in primary)
        for mk in name_to_actor
        if mk in index.entries_by_name
    }
    credited = {mk for film in films for mk in film.web_names}
    undecided = {mk for film in films for mk in film.web_names if mk in verdicts and not verdicts[mk].is_other(film)}

    for actor in actors:
        own = match_key(actor.name)
        worth = undecided if own in credited else undecided | {own}
        flag = _judge_actor(actor, index, verdicts, rules, worth)
        if flag is not None:
            result.actors[actor.actor_id] = flag
    actor_by_id = {actor.actor_id: actor for actor in name_to_actor.values()}
    for film in films:
        flag = _judge_film(film, index, name_to_actor, actor_by_id, result.actors, verdicts, rules)
        if flag is not None:
            result.films[film.metadata_id] = flag
    return result


def _credited_names(film: LibraryFilm, name_to_actor: Mapping[str, LibraryActor]) -> frozenset[str]:
    """本片真正算作署名的名字: 只在括号里出现过的名字, 要与它跟的主名在演员库里是同一个人 (旧艺名 / 别名) 才算;
    否则多半是剧中角色名 (``紗々原ゆり(りょうこ)``), 对上名单里同名的人也不当证据."""
    if not film.bracket_mains:
        return film.web_names
    kept: set[str] = set()
    for mk in film.web_names:
        mains = film.bracket_mains.get(mk)
        actor = name_to_actor.get(mk)
        if mains is None or (actor is not None and any(name_to_actor.get(main) is actor for main in mains)):
            kept.add(mk)
    return frozenset(kept)


@dataclass(frozen=True)
class _NameVerdict:
    """一个名字 (比对键) 的判定; 与库里哪位演员挂着这个名字无关."""

    entries: tuple[SourceActor, ...]
    """名单里叫这个名字的条目."""
    hits: tuple[tuple[SourceActor, tuple[str, ...]], ...]
    """判确认用到的条目及其与这个名字出演作品的共同番号 (两源互证确认时可以没有共同番号)."""
    remote: R18Works | None
    """锚定到库内作品、且带类目比例达标的 r18dev 演员 (两源互证); 没有为 ``None``."""
    costars: tuple[tuple[SourceActor, tuple[str, ...]], ...]
    """有共同作品但不够确认的条目 (共同作品太少 / 比例太低 / 小条目没全部重合): 只算同台合演, 不给演员打标记; 只记进依据."""
    foreign: frozenset[str]
    """r18dev 里同名的 *别的人* 的署名番号: 库里这些番号的片即使署名是这个名字也不当疑似 (见 ``person_split``)."""

    @property
    def confirmed(self) -> bool:
        return bool(self.hits)

    def is_other(self, film: LibraryFilm) -> bool:
        """本片是同名别人的作品."""
        return film.key is not None and film.key in self.foreign


def _union(works: Iterable[R18Works]) -> frozenset[str]:
    return frozenset().union(*(w.film_keys for w in works))


def _looks_flagged(works: R18Works) -> bool:
    """作品太少不够互证、但带类目的比例达标 (同一个人在 DMM 被拆成几个 id 时的小号): 不当「别人」."""
    return works.total > 0 and works.flagged / works.total >= R18_MIN_RATIO


def _clearly_other(works: R18Works) -> bool:
    """署名作品够多 (>= ``R18_MIN_WORKS``) 却几乎都不带类目: 即使认不出名单里的那位是哪个 id, 也能断定这位是别人."""
    return works.total >= R18_MIN_WORKS and works.flagged / works.total <= R18_OTHER_MAX_RATIO


def _listed_works(works: R18Works, listed: Sequence[frozenset[str]], rules: FlagRules) -> bool:
    """署名作品与某个名单条目所列的番号对得上. 作品几乎都不带类目的, 重合要占两边较少者的 ``min_common_ratio`` 以上:
    零星几部是多人合集里同台, 或 DMM 把合集里的署名挂到了同名别人的编号下."""
    for numbers in listed:
        common = len(works.film_keys & numbers)
        if common and (
            not _clearly_other(works) or common / min(len(numbers), len(works.film_keys)) >= rules.min_common_ratio
        ):
            return True
    return False


def person_split(
    same_name: Sequence[R18Works], listed: Sequence[frozenset[str]], rules: FlagRules | None = None
) -> frozenset[str]:
    """r18dev 里同名的各位演员中「不是名单里那位」的人的作品番号 (减去名单那位的作品与名单列出的番号).

    ``listed``: 名单里叫这个名字的各条目所列的番号.

    - 认定是名单里那位 (proven): 署名作品与名单列出的番号对得上 (``_listed_works``), 或带类目比例互证达标.
    - 有 proven 时, 其余各位除了「作品少但比例达标」的小号, 都算别人.
    - 没有 proven (名单那位不在 r18dev 里, 或番号对不上) 时, 只把「作品够多却几乎不带类目」的算别人, 其余拿不准的不降级.

    不管名字是靠「名单作品 ∩ 库内作品」「名单作品 ∩ r18dev 锚定作品」还是「两源互证」判的确认, 一律按这里分人.
    """
    rules = rules or FlagRules()
    proven = [w for w in same_name if w.mutual or _listed_works(w, listed, rules)]
    proven_ids = {w.actress_id for w in proven}
    others = [
        w
        for w in same_name
        if w.actress_id not in proven_ids and not _looks_flagged(w) and (proven or _clearly_other(w))
    ]
    return _union(others) - _union(proven) - frozenset().union(*listed)


def _works_confirm(
    entry: SourceActor,
    mk: str,
    common: tuple[str, ...],
    listed: set[str],
    own: set[str],
    rules: FlagRules,
    is_primary: bool,
) -> bool:
    """名单条目与这个名字的共同作品够不够确认是同一个人 (阈值见 ``FlagRules``).

    - 条目所列作品不超过 ``small_entry_max_works`` 部: 主名与库内主名完全一致 (不能靠别名), 且所列作品全部重合.
    - 否则: 共同作品 >= ``min_common_works`` 部, 且占「条目所列作品数」与「库内这个名字的出演作品数」中较小者的比例 >= ``min_common_ratio``.
    """
    if not common:
        return False
    if len(listed) <= rules.small_entry_max_works:
        return is_primary and match_key(entry.name) == mk and set(common) >= listed
    if len(common) < rules.min_common_works:
        return False
    return len(common) / max(1, min(len(listed), len(own))) >= rules.min_common_ratio


def _judge_name(
    mk: str,
    index: _Index,
    library_keys: set[str],
    same_name: Sequence[R18Works],
    rules: FlagRules,
    is_primary: bool,
) -> _NameVerdict:
    entries = tuple(index.entries_by_name[mk])
    listed = [frozenset(_entry_numbers(index, e)) for e in entries]
    # r18dev 同名的人很多: 只认作品与库内署名作品有交集的那几位 (锚定到同一个人), 锚定不到就不用这路证据.
    anchored = [w for w in same_name if w.film_keys & library_keys]
    own = set(library_keys).union(*(w.film_keys for w in anchored))
    remote = max((w for w in anchored if w.mutual), key=lambda w: w.flagged, default=None)
    hits: list[tuple[SourceActor, tuple[str, ...]]] = []
    costars: list[tuple[SourceActor, tuple[str, ...]]] = []
    for entry in entries:
        entry_keys = _entry_numbers(index, entry)
        common = tuple(sorted(entry_keys & own))
        if _works_confirm(entry, mk, common, entry_keys, own, rules, is_primary) or remote is not None:
            hits.append((entry, common))
        elif common:
            costars.append((entry, common))
    return _NameVerdict(entries, tuple(hits), remote, tuple(costars), person_split(same_name, listed, rules))


def _judge_actor(
    actor: LibraryActor, index: _Index, verdicts: Mapping[str, _NameVerdict], rules: FlagRules, worth: Set[str]
) -> Flag | None:
    """``worth``: 只同名时值得提示的名字 (比对键): 库内有片这样署名且分不出是同名别人的; 主名没在任何一部片上署过名的也算."""
    names: dict[str, str] = {}
    for name in actor.all_names:
        mk = match_key(name)
        if mk and mk in verdicts:
            names.setdefault(mk, name)
    if not names:
        return None
    evidence: list[dict[str, Any]] = []
    bases: list[CategoryBasis] = []
    used_entries: dict[tuple[str, str], SourceActor] = {}
    confirmed = any(verdicts[mk].confirmed for mk in names)
    for mk, name in names.items():
        verdict = verdicts[mk]
        for entry, common in verdict.hits:
            used_entries[(entry.source, entry.key)] = entry
            item: dict[str, Any] = {"kind": "source_entry", **_entry_ref(entry), "matched_name": name}
            if common:
                item.update(common_numbers=list(common[:_SAMPLE]), common_count=len(common))
            evidence.append(item)
        remote = verdict.remote
        if remote is not None:
            evidence.append(
                {
                    "kind": "r18dev_stats",
                    "actress_id": remote.actress_id,
                    "name": name,
                    "works": remote.total,
                    "flagged": remote.flagged,
                    "categories": list(remote.category_names),
                }
            )
            bases.extend(dmm_categories(remote.category_names))
        if not confirmed:
            costar = {(e.source, e.key): c for e, c in verdict.costars}
            for entry in verdict.entries:
                used_entries[(entry.source, entry.key)] = entry
                common = costar.get((entry.source, entry.key), ())
                evidence.append(
                    {
                        "kind": "source_entry",
                        **_entry_ref(entry),
                        "matched_name": name,
                        "common_numbers": list(common[:_SAMPLE]),
                        "costar_only": bool(common),
                    }
                )
    level = FlagLevel.CONFIRMED if confirmed else FlagLevel.NAME_ONLY
    for entry in used_entries.values():
        bases.extend(entry_bases(entry, index.works_by_entry.get((entry.source, entry.key), ())))
    resolved = resolve(bases)
    prompted = confirmed or any(mk in worth and not is_single_name(n, rules) for mk, n in names.items())
    # (fork) 只是同名的谈不上「几个来源说法不一」: 那些说法不一定是在说这个人
    conflict = resolved.conflict and level is not FlagLevel.NAME_ONLY
    return Flag(level, prompted, resolved.categories, conflict, evidence, resolved.bases)


def _work_categories(works: Iterable[SourceWork]) -> list[PerformerCategory]:
    """作品所在顶层分类的类别; 「女装・男の娘」的作品标题里有更具体的词时取词."""
    out: list[PerformerCategory] = []
    specific_words = (PerformerCategory.OTOKONOKO, PerformerCategory.CROSSDRESSER)
    for work in works:
        specific = [w for w in work.words if w in specific_words]
        for category in work.cats:
            if category is PerformerCategory.CROSSDRESS_ANY and specific:
                out.extend(specific)
            else:
                out.append(category)
    return out


def _judge_film(
    film: LibraryFilm,
    index: _Index,
    name_to_actor: Mapping[str, LibraryActor],
    actor_by_id: Mapping[int, LibraryActor],
    actor_flags: Mapping[int, Flag],
    verdicts: Mapping[str, _NameVerdict],
    rules: FlagRules,
) -> Flag | None:
    evidence: list[dict[str, Any]] = []
    categories: list[Iterable[PerformerCategory]] = []
    bases: list[CategoryBasis] = []
    conflict = False
    own = dmm_categories(film.dmm_names)
    evidence.extend({"kind": "dmm_category", "name": b.text, "category": str(b.category)} for b in own)
    if own:
        categories.append([b.category for b in own])
        bases.extend(own)
    hit_works: list[SourceWork] = []
    if film.key is not None:
        for work in index.works_by_number.get(film.key, ()):
            entry = index.entries_by_id.get((work.source, work.actor_key))
            if entry is None:
                continue
            # 影片级标记只来自确认的演员、官方类型标签、或来源记明这部片只有这一位演员; 只同台 / 只同名的不算.
            names_match = any(
                match_key(n) in film.web_names and (v := verdicts.get(match_key(n))) is not None and v.confirmed
                for n in entry.names
            )
            if names_match or work.cast_size == 1:
                hit_works.append(work)
                evidence.append(
                    {
                        "kind": "source_work",
                        "source": str(work.source),
                        "url": work.url,
                        "number": film.number,
                        "actor": entry.name,
                        "by": "name" if names_match else "sole_actor",
                    }
                )
    # 片里每个网上署名 -> 库里的演员; 疑似只认有作品证据的名字 (且本片不是 r18dev 里同名别人的作品), 其余对上名单的名字只算只同名.
    strong: dict[int, Flag] = {}
    weak: dict[int, Flag] = {}
    weak_names: list[str] = []
    for mk in film.web_names:
        verdict = verdicts.get(mk)
        actor = name_to_actor.get(mk)
        flag = actor_flags.get(actor.actor_id) if actor is not None else None
        if verdict is None or actor is None or flag is None:
            continue
        if verdict.confirmed and not verdict.is_other(film):
            strong[actor.actor_id] = flag
        else:
            weak[actor.actor_id] = flag
            weak_names.append(mk)
    if own or hit_works:
        level = FlagLevel.CONFIRMED
        categories.append(_work_categories(hit_works))
    elif strong:
        level = FlagLevel.SUSPECTED
    elif weak:
        level = FlagLevel.NAME_ONLY
    else:
        return None
    for aid, flag in strong.items():
        categories.append(flag.categories)
        conflict = conflict or flag.category_conflict
        bases.extend(flag.category_bases)
    if level is FlagLevel.NAME_ONLY:
        categories.extend(flag.categories for flag in weak.values())
    for aid, flag in {**weak, **strong}.items():
        evidence.append({"kind": "actor", "actor_id": aid, "name": actor_by_id[aid].name, "level": str(flag.level)})
    for mk, sites in film.unofficial_names.items():
        if mk in index.entries_by_name:
            evidence.append(
                {"kind": "unofficial_name", "name": film.unofficial_writings.get(mk, mk), "sites": list(sites)}
            )
    # 只同名要不要提示, 只看本片真正写的那个写法是不是单名 (演员记录下别的写法 / 被并进来的别名不算); 同名别人的作品不提示.
    prompted = level is not FlagLevel.NAME_ONLY or any(
        not is_single_name(film.web_writings.get(mk, mk), rules) and not verdicts[mk].is_other(film)
        for mk in weak_names
    )
    final = merge(*categories) if categories else (PerformerCategory.UNKNOWN,)
    return Flag(level, prompted, final, conflict, evidence, tuple(bases))
