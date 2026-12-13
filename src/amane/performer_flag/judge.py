"""判定 (纯函数, 无 I/O): 名单来源 + 库内影片 / 演员 (+ 可选的 r18dev 署名作品) -> 影片与演员的标记.

证据等级见 ``kinds.FlagLevel``. 比对名字一律用 ``utils.name_key.match_key`` (全仓库的名字比对键), 别名取 ``ActorAlias``.
演员只凭名字相同不算数: 要么名单来源列出的作品与这位演员的出演作品至少有一部相同, 要么 r18dev 里同名演员的署名作品
>= 3 部且 >= 60% 带 DMM 的 ニューハーフ / 男の娘 类目 (与名单来源同名, 两源互证). 单名 (纯假名不超过 3 字或纯罗马字) 只同名时不提示.
库内署名只来自旧 NFO 的演员不当证据 (Q178): 影片的「网上署名」由调用方按各站快照算好传进来 (``LibraryFilm.web_names``, 口径见 ``library``).
证据按「名字」走, 不按演员记录整个走: 演员的别名被并错人时 (Q178 的别名污染), 只有真正对上名单的那个写法算数, 同一演员记录下的其它写法不沾光.
"""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..utils.name_key import match_key
from .categories import dmm_categories, merge, resolve, somurie_categories
from .kinds import CategoryBasis, FlagLevel, ListSource, PerformerCategory, SourceActor, SourceWork

R18_MIN_WORKS = 3
R18_MIN_RATIO = 0.6
_KANA_ONLY = re.compile(r"^[ぁ-ゟ゠-ヿー]+$")
_ROMAJI_ONLY = re.compile(r"^[A-Za-z .'\-]+$")
_SAMPLE = 12
"""证据里列出的共同番号最多几个."""


def is_single_name(name: str) -> bool:
    """单名: 纯假名不超过 3 字, 或纯罗马字 (「ひな」「あおい」「AIKA」这类, 同名的人太多)."""
    text = unicodedata.normalize("NFKC", name).strip()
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
    matched_names: frozenset[str] = frozenset()
    """对上名单的名字 (比对键); 影片的「只同名」只认这些."""
    confirmed_names: frozenset[str] = frozenset()
    """其中有作品证据的名字; 影片的「疑似」只认这些."""
    foreign_keys: Mapping[str, frozenset[str]] = field(default_factory=dict)
    """名字 (比对键) -> 只出现在 r18dev 里 *别的* 同名演员 (没锚定的 id) 作品里的番号;
    这些番号的片即使名字对上也不当疑似 (同名另一个人的片, 不沾锚定那一位的光)."""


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
) -> Judgment:
    """``r18``: 名字比对键 -> r18dev 里叫这个名字的各位演员的署名作品 (没查到的名字不在里面); 只有与库内署名作品有交集的那几位才当证据."""
    index = _index(entries, works)
    r18 = r18 or {}
    result = Judgment()
    name_to_actor: dict[str, LibraryActor] = {}
    for actor in actors:
        for name in actor.all_names:
            name_to_actor.setdefault(match_key(name), actor)
    # 每个署名在库里的出演番号 (只算有网上署名的片).
    keys_by_name: dict[str, set[str]] = defaultdict(set)
    for film in films:
        if film.key is not None:
            for mk in film.web_names:
                keys_by_name[mk].add(film.key)

    for actor in actors:
        flag = _judge_actor(actor, index, keys_by_name, r18)
        if flag is not None:
            result.actors[actor.actor_id] = flag
    actor_by_id = {actor.actor_id: actor for actor in name_to_actor.values()}
    for film in films:
        flag = _judge_film(film, index, name_to_actor, actor_by_id, result.actors)
        if flag is not None:
            result.films[film.metadata_id] = flag
    return result


def _judge_actor(
    actor: LibraryActor, index: _Index, keys_by_name: Mapping[str, set[str]], r18: Mapping[str, Sequence[R18Works]]
) -> Flag | None:
    names: dict[str, str] = {}
    for name in actor.all_names:
        mk = match_key(name)
        if mk and mk in index.entries_by_name:
            names.setdefault(mk, name)
    if not names:
        return None
    evidence: list[dict[str, Any]] = []
    bases: list[CategoryBasis] = []
    confirmed: set[str] = set()
    foreign: dict[str, frozenset[str]] = {}
    used_entries: dict[tuple[str, str], SourceActor] = {}
    for mk, name in names.items():
        library_keys = set(keys_by_name.get(mk, ()))
        # r18dev 同名的人很多: 只认作品与库内署名作品有交集的那几位 (锚定到同一个人), 锚定不到就不用这路证据.
        anchored = [w for w in r18.get(mk, ()) if w.film_keys & library_keys]
        own = library_keys.union(*(w.film_keys for w in anchored))
        remote = max((w for w in anchored if w.mutual), key=lambda w: w.flagged, default=None)
        mutual = remote is not None
        if remote is not None:
            good = [w for w in anchored if w.mutual]
            proven = frozenset().union(*(w.film_keys for w in good))
            other = frozenset().union(*(w.film_keys for w in r18.get(mk, ()) if w not in good))
            listed = frozenset().union(*(_entry_numbers(index, e) for e in index.entries_by_name[mk]))
            if other - proven - listed:
                foreign[mk] = other - proven - listed
        for entry in index.entries_by_name[mk]:
            common = sorted(_entry_numbers(index, entry) & own)
            if not common and not mutual:
                continue
            confirmed.add(mk)
            used_entries[(entry.source, entry.key)] = entry
            item: dict[str, Any] = {"kind": "source_entry", **_entry_ref(entry), "matched_name": name}
            if common:
                item.update(common_numbers=common[:_SAMPLE], common_count=len(common))
            evidence.append(item)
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
    if confirmed:
        level = FlagLevel.CONFIRMED
    else:
        level = FlagLevel.NAME_ONLY
        for mk, name in names.items():
            for entry in index.entries_by_name[mk]:
                used_entries[(entry.source, entry.key)] = entry
                evidence.append(
                    {"kind": "source_entry", **_entry_ref(entry), "matched_name": name, "common_numbers": []}
                )
    for entry in used_entries.values():
        bases.extend(entry_bases(entry, index.works_by_entry.get((entry.source, entry.key), ())))
    resolved = resolve(bases)
    prompted = level is FlagLevel.CONFIRMED or not all(is_single_name(n) for n in names.values())
    return Flag(
        level,
        prompted,
        resolved.categories,
        resolved.conflict,
        evidence,
        resolved.bases,
        matched_names=frozenset(names),
        confirmed_names=frozenset(confirmed),
        foreign_keys=foreign,
    )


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
            names_match = any(match_key(n) in film.web_names for n in entry.names)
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
    # 片里每个网上署名 -> 库里的演员; 疑似只认真有作品证据的那个写法, 只同名只认对上名单的写法.
    strong: dict[int, Flag] = {}
    weak: dict[int, Flag] = {}
    weak_names: list[str] = []
    for mk in film.web_names:
        actor = name_to_actor.get(mk)
        flag = actor_flags.get(actor.actor_id) if actor is not None else None
        if actor is None or flag is None:
            continue
        if mk in flag.confirmed_names and not (film.key is not None and film.key in flag.foreign_keys.get(mk, ())):
            strong[actor.actor_id] = flag
        elif mk in flag.matched_names:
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
    # 只同名要不要提示, 只看本片真正写的那个写法是不是单名 (演员记录下别的写法 / 被并进来的别名不算).
    prompted = level is not FlagLevel.NAME_ONLY or any(
        not is_single_name(film.web_writings.get(mk, mk)) for mk in weak_names
    )
    final = merge(*categories) if categories else (PerformerCategory.UNKNOWN,)
    return Flag(level, prompted, final, conflict, evidence, tuple(bases))
