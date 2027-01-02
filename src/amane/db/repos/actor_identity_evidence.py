"""演员身份与性别的影片侧证据 (fork): 官方出演者栏、JavLibrary 演员栏、TS 类型标签、变性标记; 以及按演员分组的各站生日 (占位交叉检验用).

只读库里已有的影片来源快照 (``Metadata.raw``) 与演员资料快照 (``Actor.raw``), 不联网. 规则见 ``aggregate/actor_identity_rules``.
"""

import json
from collections import defaultdict
from collections.abc import Collection, Mapping
from typing import Any

from sqlalchemy import Text, func, type_coerce
from sqlmodel import col, select

from ...aggregate.actor_identity import identity_key
from ...aggregate.actor_identity_rules import GenderSignals, IdentityRules, is_virtual_work
from ...aggregate.actor_merge import NON_ACTOR_VOTER_SITES, OFFICIAL_ACTOR_SITES
from ...aggregate.film_name_credits import NameCredit, film_credit
from ...aggregate.name_strength import is_generic_name, is_weak_name
from ...aggregate.official_cast import FilmOfficialView
from ...aggregate.official_conflict import credit_parts, judge_film
from ...aggregate.stale import current_sources
from ...crawlers.parsing import NumberMatch, fold_number, number_match, without_leading_digits
from ...enums import ActorGender
from ...utils.film_page_date import FILM_ENTRY_SITES
from ...utils.name_key import match_key
from ..library_version import library_version
from ..models import Actor, ActorAlias, ActorIdentityRecord, ActorSiteId, Metadata, MetadataActor, SeriesCatalogWork
from ..performer_flag_models import ActorPerformerFlag
from .base import chunks
from .facet_dedup_reviews import FacetDedupReviewsRepoMixin
from .facets import FacetsRepoMixin
from .ownership import library_numbers

_FILMS = 300
"""最多读演员最近这么多部影片的快照."""
_PAGE = 300


def _listed_keys(snapshot: object) -> set[str]:
    entries = snapshot.get("actors") if isinstance(snapshot, Mapping) else None
    if not isinstance(entries, list):
        return set()
    return {
        key
        for entry in entries
        if isinstance(entry, Mapping) and isinstance(entry.get("name"), str)
        if (key := identity_key(entry["name"]))
    }


VIRTUAL_NONE = 0
VIRTUAL_BY_TITLE = 1
"""只有标题关键词命中 (子串匹配, 比类型标签 / 片商弱)."""
VIRTUAL_STRONG = 2
"""官方类型标签或片商命中."""


def film_gender_hits(
    raw: Mapping[str, Any] | None, names: set[str], rules: IdentityRules
) -> tuple[bool, bool, bool, int]:
    """一部影片的来源快照 -> ``(官方出演者栏列了她, JavLibrary 演员栏列了她, 影片带 TS 类型标签, AI 作品的把握: VIRTUAL_NONE / VIRTUAL_BY_TITLE / VIRTUAL_STRONG)``."""
    official = javlibrary = False
    virtual = VIRTUAL_NONE
    tags: set[str] = set()
    for key, snapshot in current_sources(raw).items():
        base = key.split(":", 1)[0]
        if isinstance(snapshot, Mapping):
            film_tags = [str(t) for t in (snapshot.get("tags") or []) if isinstance(t, str)]
            tags.update(film_tags)
            studio = snapshot.get("studio") or snapshot.get("publisher")
            title = snapshot.get("title")
            if virtual < VIRTUAL_STRONG:
                maker = studio if isinstance(studio, str) else None
                if is_virtual_work(genres=film_tags, maker=maker, title=None, rules=rules)[0]:
                    virtual = VIRTUAL_STRONG
                elif (
                    virtual == VIRTUAL_NONE
                    and is_virtual_work(
                        genres=film_tags, maker=maker, title=title if isinstance(title, str) else None, rules=rules
                    )[0]
                ):
                    virtual = VIRTUAL_BY_TITLE
        if base in OFFICIAL_ACTOR_SITES and names & _listed_keys(snapshot):
            official = True
        elif base == "javlibrary" and names & _listed_keys(snapshot):
            javlibrary = True
    ts = any(word and word in tag for word in rules.ts_genres for tag in tags)
    return official, javlibrary, ts, virtual


def female_cast_site(raw: Mapping[str, Any] | None, names: set[str], rules: IdentityRules) -> str | None:
    """(fork) 一部影片的来源快照里, 出演栏列了她的「只收女演员的站」(设置 ``identity_female_only_sites``; 按作品查的来源
    ``<站>_film`` 与它的演员资料来源是同一个站): 返回来源站键, 没有为 ``None``. 来源自己把她标成男性的不算."""
    for key, snapshot in current_sources(raw).items():
        base = key.split(":", 1)[0]
        if base.removesuffix("_film") not in rules.female_only_sites or not isinstance(snapshot, Mapping):
            continue
        entries = snapshot.get("actors")
        kept = [
            e
            for e in (entries if isinstance(entries, list) else [])
            if isinstance(e, Mapping) and e.get("gender") != ActorGender.MALE
        ]
        if names & _listed_keys({"actors": kept}):
            return base
    return None


def _library_spellings(numbers: Collection[str], by_fold: Mapping[str, list[str]]) -> list[str]:
    """(fork, Q319) 页面抄来的番号在库里的写法. 折叠后对不上的, 再按系列数字段写不写认: 页面写着 (``071MXGS-1303``) 库里没写,
    或库里写着 (``390JAC-079``) 页面没写; 两侧都写了数字段却不同的不是同一部 (判法见 ``number_match``)."""
    found: set[str] = set()
    unmatched: dict[str, list[str]] = {}  # 去掉数字段的折叠串 -> 页面写法
    for number in numbers:
        if not number:
            continue
        if same := by_fold.get(fold_number(number)):
            found.update(same)
        else:
            unmatched.setdefault(without_leading_digits(number), []).append(number)
    if not unmatched:
        return sorted(found)
    candidates = {tail: list(by_fold.get(tail, ())) for tail in unmatched}
    for key, spellings in by_fold.items():  # 库里写着数字段的: 只看数字开头的键, 一次扫完
        if key[:1].isdigit() and (tail := without_leading_digits(key)) in unmatched:
            candidates[tail].extend(spellings)
    for tail, written in unmatched.items():
        found.update(
            n for n in candidates[tail] if any(number_match(n, number) is not NumberMatch.NONE for number in written)
        )
    return sorted(found)


class ActorIdentityEvidenceRepoMixin(FacetDedupReviewsRepoMixin):
    async def get_actor_gender_signals(self, actor_id: int, rules: IdentityRules) -> GenderSignals:
        """性别推断用的信号 (``aggregate/actor_identity_rules.infer_gender``)."""
        async with self._session() as session:
            actor = await session.get(Actor, actor_id)
            if actor is None:
                return GenderSignals()
            aliases = (await session.exec(select(ActorAlias.name).where(col(ActorAlias.actor_id) == actor_id))).all()
            names = {key for n in (actor.name, *aliases) if (key := identity_key(n))}
            flag = await session.get(ActorPerformerFlag, actor_id)
            films = (
                await session.exec(
                    select(Metadata.raw)
                    .join(MetadataActor, col(MetadataActor.metadata_id) == col(Metadata.id))
                    .where(col(MetadataActor.actor_id) == actor_id)
                    .order_by(col(Metadata.release).desc())
                    .limit(_FILMS)
                )
            ).all()
        official = jl = ts = virtual = strong = 0
        female_cast: str | None = None  # (fork)
        for raw in films:
            female_cast = female_cast or female_cast_site(raw, names, rules)
            o, j, t, v = film_gender_hits(raw, names, rules)
            official += o
            jl += j
            ts += t
            virtual += v > VIRTUAL_NONE
            strong += v == VIRTUAL_STRONG
        async with self._session() as session:
            site_rows = (
                await session.exec(
                    select(col(ActorSiteId.site), col(ActorSiteId.site_person_id)).where(
                        col(ActorSiteId.actor_id) == actor_id
                    )
                )
            ).all()
        dmm_ids = tuple(sorted({str(pid) for site, pid in site_rows if str(site) == "dmm"}))
        return GenderSignals(
            dmm_actress_ids=dmm_ids,
            official_cast_films=official,
            female_cast_site=female_cast,
            javlibrary_films=jl,
            flag_level=flag.level if flag is not None else None,
            ts_genre_films=ts,
            films=len(films),
            virtual_films=virtual,
            virtual_strong_films=strong,
        )

    async def collect_actor_site_birthdays(self) -> dict[int, dict[str, str]]:
        """演员 id -> 站 -> 该站快照给的生日 (只收非空; 占位交叉检验按人对照各站)."""
        out: dict[int, dict[str, str]] = defaultdict(dict)
        after = 0
        while True:
            async with self._session() as session:
                rows = (
                    await session.exec(
                        select(col(Actor.id), type_coerce(col(Actor.raw), Text))
                        .where(col(Actor.id) > after)
                        .order_by(col(Actor.id))
                        .limit(_PAGE)
                    )
                ).all()
            if not rows:
                return dict(out)
            after = rows[-1][0] or after
            for actor_id, text in rows:
                if actor_id is None:
                    continue
                try:
                    data = json.loads(text) if isinstance(text, str) else None
                except ValueError:
                    continue
                if not isinstance(data, dict):
                    continue
                for site, snap in data.items():
                    if isinstance(snap, dict) and isinstance(snap.get("birthday"), str) and snap["birthday"]:
                        out[int(actor_id)][str(site)] = snap["birthday"]

    async def get_actor_official_views(self, actor_id: int) -> tuple[str, list[str], list[FilmOfficialView]]:
        """``(展示名, 别名, 各片的官方名单视图)``: 官方来源 (DMM 等) 的出演者栏 ``(名字, 女优编号)``、同片别的演员的名字、网上非官方来源剩下的名字.
        只读最近 ``_FILMS`` 部影片的快照; 官方名单取第一个非空的官方来源 (dmm 优先于它的镜像)."""
        async with self._session() as session:
            actor = await session.get(Actor, actor_id)
            if actor is None:
                return "", [], []
            aliases = [
                str(a)
                for a in (await session.exec(select(ActorAlias.name).where(col(ActorAlias.actor_id) == actor_id))).all()
            ]
            films = (
                await session.exec(
                    select(Metadata.id, Metadata.number, Metadata.raw)
                    .join(MetadataActor, col(MetadataActor.metadata_id) == col(Metadata.id))
                    .where(col(MetadataActor.actor_id) == actor_id)
                    .order_by(col(Metadata.release).desc())
                    .limit(_FILMS)
                )
            ).all()
            ids = [int(f[0]) for f in films if f[0] is not None]
            linked: dict[int, set[int]] = {}
            for film_id, other in (
                await session.exec(
                    select(MetadataActor.metadata_id, MetadataActor.actor_id).where(
                        col(MetadataActor.metadata_id).in_(ids), col(MetadataActor.actor_id) != actor_id
                    )
                )
            ).all():
                linked.setdefault(int(film_id), set()).add(int(other))
            owners = sorted(set().union(*linked.values())) if linked else []
            names: dict[int, set[str]] = {}
            for start in range(0, len(owners), 500):
                chunk = owners[start : start + 500]
                for owner, name in (
                    await session.exec(select(Actor.id, Actor.name).where(col(Actor.id).in_(chunk)))
                ).all():
                    if owner is not None:
                        names.setdefault(int(owner), set()).add(str(name))
                for owner, name in (
                    await session.exec(
                        select(ActorAlias.actor_id, ActorAlias.name).where(col(ActorAlias.actor_id).in_(chunk))
                    )
                ).all():
                    if owner is not None:
                        names.setdefault(int(owner), set()).add(str(name))
        own = {match_key(n) for n in (actor.name, *aliases)}
        views: list[FilmOfficialView] = []
        for film_id, number, raw in films:
            if film_id is None:
                continue
            official: tuple[tuple[str, str | None], ...] = ()
            web: set[str] = set()
            for key, snapshot in current_sources(raw).items():
                entries = snapshot.get("actors") if isinstance(snapshot, Mapping) else None
                if not isinstance(entries, list):
                    continue
                base = key.split(":", 1)[0]
                listed = [
                    (str(e["name"]), str(e["source_person_id"]) if e.get("source_person_id") else None)
                    for e in entries
                    if isinstance(e, Mapping) and isinstance(e.get("name"), str) and e.get("name")
                ]
                if base in OFFICIAL_ACTOR_SITES:
                    if not official and listed:
                        official = tuple(listed)
                elif base not in NON_ACTOR_VOTER_SITES:
                    web.update(n for n, _ in listed)
            if not official:
                continue
            others = frozenset(n for o in linked.get(int(film_id), ()) for n in names.get(o, ()))
            other_keys = {match_key(n) for n in others}
            views.append(
                FilmOfficialView(
                    str(number),
                    official,
                    others,
                    frozenset(n for n in web if match_key(n) not in own and match_key(n) not in other_keys),
                )
            )
        return actor.name, aliases, views

    async def get_library_works(self) -> list[tuple[str, str | None, str | None, str | None]]:
        """(fork) 全库影片的 ``(番号, 发行日期, 标题, 片商)``: 认再版时的日期表 (``handlers/actor_work_index.py``).

        影片没有改过时返回同一个列表对象 (调用方不得改它): 每刮一位要读好几次整表."""
        version = library_version()
        cached: tuple[int, list[tuple[str, str | None, str | None, str | None]]] | None
        cached = getattr(self, "_library_works", None)
        if cached is not None and cached[0] == version:
            return cached[1]
        async with self._session() as session:
            rows = await session.exec(select(Metadata.number, Metadata.release, Metadata.title, Metadata.studio))
            works = [(str(number), release, title, studio) for number, release, title, studio in rows.all()]
        self._library_works = (version, works)
        return works

    async def get_catalog_releases(self) -> list[tuple[str, str, str]]:
        """(fork) 系列目录里作品的 ``(番号, 发行日期, 片名)``: 认再版查母片日期、认重新上架用."""
        async with self._session() as session:
            rows = await session.exec(
                select(SeriesCatalogWork.number, SeriesCatalogWork.release, SeriesCatalogWork.title).where(
                    col(SeriesCatalogWork.release).is_not(None)
                )
            )
            return [(str(number), str(release), title or "") for number, release, title in rows.all()]

    async def get_film_entry_releases(self) -> list[tuple[str, str, str]]:
        """(fork) 身份核对已采用的资料页作品表 (``film_entries``) 里写着的 ``(番号, 发行日期, 片名开头)``: 给再版的母片夹范围、认重新上架用."""
        found: list[tuple[str, str, str]] = []
        async with self._session() as session:
            for site in FILM_ENTRY_SITES:
                stmt = (
                    select(func.json_extract(col(Actor.raw), f'$."{site}".film_entries'))
                    .join(ActorIdentityRecord, col(ActorIdentityRecord.actor_id) == col(Actor.id))
                    .where(
                        col(ActorIdentityRecord.site) == site,
                        col(ActorIdentityRecord.status) == "accepted",
                        func.json_type(col(Actor.raw), f'$."{site}".film_entries') == "object",
                    )
                )
                for entries in (await session.exec(stmt)).all():
                    listed = json.loads(entries or "{}")
                    for number, entry in listed.items():
                        day, _, title = str(entry).partition(" ")
                        found.append((number, day, title))
        return found

    async def get_actor_name_credits(self, actor_id: int) -> list[NameCredit]:
        """(fork) 库里影片对这位演员的署名 (``aggregate/film_name_credits``), 最近 ``_FILMS`` 部."""
        async with self._session() as session:
            films = (
                await session.exec(
                    select(Metadata.id, Metadata.number, Metadata.release, Metadata.title)
                    .join(MetadataActor, col(MetadataActor.metadata_id) == col(Metadata.id))
                    .where(col(MetadataActor.actor_id) == actor_id)
                    .order_by(col(Metadata.release).desc())
                    .limit(_FILMS)
                )
            ).all()
            cast: dict[int, set[int]] = {}
            raws: dict[int, Mapping[str, Any]] = {}
            for part in chunks([int(f[0]) for f in films if f[0] is not None]):
                raws.update(
                    (int(film_id), raw)
                    for film_id, raw in (
                        await session.exec(select(Metadata.id, Metadata.raw).where(col(Metadata.id).in_(part)))
                    ).all()
                    if film_id is not None
                )
                for film_id, other in (
                    await session.exec(
                        select(MetadataActor.metadata_id, MetadataActor.actor_id).where(
                            col(MetadataActor.metadata_id).in_(part)
                        )
                    )
                ).all():
                    cast.setdefault(int(film_id), set()).add(int(other))
            keys: dict[int, set[str]] = {}
            for part in chunks(sorted({actor_id, *(a for members in cast.values() for a in members)})):
                for owner, name in (
                    *(await session.exec(select(Actor.id, Actor.name).where(col(Actor.id).in_(part)))).all(),
                    *(
                        await session.exec(
                            select(ActorAlias.actor_id, ActorAlias.name).where(col(ActorAlias.actor_id).in_(part))
                        )
                    ).all(),
                ):
                    if owner is not None:
                        keys.setdefault(int(owner), set()).add(match_key(str(name)))
        found = (
            film_credit(
                str(number),
                release,
                title,
                raws.get(int(film_id)),
                keys.get(actor_id, set()),
                {k for a in cast.get(int(film_id), ()) if a != actor_id for k in keys.get(a, ())},
            )
            for film_id, number, release, title in films
            if film_id is not None
        )
        return [credit for credit in found if credit is not None]

    async def page_official_conflicts(
        self,
        actor_id: int,
        numbers: Collection[str],
        page_names: Collection[str] = (),
        *,
        library_aliases: bool = True,
    ) -> tuple[int, tuple[str, ...]]:
        """(fork, 用户 12-21) 页面作品表 ``numbers`` 里库里有**完整**官方出演者名单的影片 (可核对片, 判法见 ``aggregate/official_conflict``) 里,
        官方名单没有这位演员 (主名 / 别名 / ``page_names``)、列的是库里另一位确认不是同一人的演员的影片. 返回 ``(可核对片数, 冲突片番号)``.

        另一位演员: 官方署名 (整个或括号 / 顿号拆出的各段) 是这部片挂着的、或展示名就是这个署名的库里某演员的名字, 该演员不是 ``actor_id``、
        名字与这位演员互不重合、两人不同在任何一条「可能同一人」待审里 (审查第 3 轮). 她们的名字只认展示名与自己站点快照里的名字: 库里的别名每遍重算都可能变,
        先算谁会改变结果. 通用名 / 弱名 (短假名、罗马字、两个字以下) 的署名多人共用, 说明不了官方列的是谁, 不算冲突.

        ``library_aliases=False`` (fork, 用户 12-21 第 2 轮): 她的名字也只认展示名与 ``page_names`` (调用方给页面名字与已证实的名字), 不读库里她的别名."""
        folded = {fold_number(n) for n in numbers if n}
        if not folded:
            return 0, ()
        async with self._session() as session:
            actor = await session.get(Actor, actor_id)
            if actor is None:
                return 0, ()
            stored_aliases = (
                (await session.exec(select(ActorAlias.name).where(col(ActorAlias.actor_id) == actor_id))).all()
                if library_aliases
                else []
            )
            own_names = [actor.name, *stored_aliases, *page_names]
            own = {key for n in own_names if n and (key := identity_key(str(n)))}
            by_fold = await library_numbers(session)
            wanted = _library_spellings(numbers, by_fold)
            found: dict[int | None, tuple[str, Any, Any]] = {}  # 按影片 id: 只差大小写的写法可能分在两批里
            for part in chunks(wanted):
                rows = await session.exec(
                    select(Metadata.id, Metadata.number, Metadata.title, Metadata.raw).where(
                        col(Metadata.number).collate("NOCASE").in_(part)
                    )
                )
                found.update((film_id, (str(n), t, raw)) for film_id, n, t, raw in rows.all())
            films = list(found.values())
        checkable = 0
        candidates: list[tuple[str, frozenset[str]]] = []
        for number, title, raw in films:
            official: list[tuple[str, ActorGender]] = []
            titles = [title] if isinstance(title, str) and title else []
            tags: set[str] = set()
            for key, snapshot in current_sources(raw).items():
                if not isinstance(snapshot, Mapping):
                    continue
                if isinstance(snapshot.get("title"), str):
                    titles.append(snapshot["title"])
                tags.update(str(t) for t in (snapshot.get("tags") or []) if isinstance(t, str))
                entries = snapshot.get("actors")
                if key.split(":", 1)[0] in OFFICIAL_ACTOR_SITES and not official and isinstance(entries, list):
                    for e in entries:
                        if isinstance(e, Mapping) and isinstance(e.get("name"), str) and e["name"]:
                            try:
                                gender = ActorGender(str(e.get("gender") or "unknown"))
                            except ValueError:
                                gender = ActorGender.UNKNOWN
                            official.append((e["name"], gender))
            verdict = judge_film(titles, official, tags, own)
            if not verdict.checkable:
                continue
            checkable += 1
            if verdict.agrees:
                continue
            credited = frozenset(
                key
                for name in verdict.others
                for part in credit_parts(name)
                if not is_generic_name(part) and not is_weak_name(part) and (key := identity_key(part))
            )
            if credited:
                candidates.append((number, credited))
        if not candidates:
            return checkable, ()
        people = await self._people_of_films(actor_id, candidates)
        pending = set(await self.pending_same_person_ids(actor.name))
        conflicts = [
            number
            for number, credited in candidates
            if any(
                names & credited and not names & own and other not in pending for other, names in people[number].items()
            )
        ]
        return checkable, tuple(sorted(conflicts))

    async def _people_of_films(
        self, actor_id: int, films: Collection[tuple[str, frozenset[str]]]
    ) -> dict[str, dict[int, set[str]]]:
        """影片 -> 可能就是官方所列那一位的别的演员 (片上挂着的, 或展示名的比对键就在署名里的) 与她们的名字 (展示名加自己站点快照里的名字)."""
        out: dict[str, set[int]] = {number: set() for number, _ in films}
        asked: dict[str, list[str]] = {}  # (fork) 番号忽略大小写: 折叠写法 -> 传入的写法
        for number in out:
            asked.setdefault(number.casefold(), []).append(number)
        wanted = sorted({key for _, credited in films for key in credited})
        async with self._session() as session:
            for chunk in chunks(sorted(out)):
                for number, other in (
                    await session.exec(
                        select(Metadata.number, MetadataActor.actor_id)
                        .join(MetadataActor, col(MetadataActor.metadata_id) == col(Metadata.id))
                        .where(col(Metadata.number).collate("NOCASE").in_(chunk))
                    )
                ).all():
                    for written in asked.get(str(number).casefold(), ()):
                        out[written].add(int(other))
            by_name: dict[str, set[int]] = {}
            for chunk in chunks(wanted):
                for owner, key in (
                    await session.exec(select(Actor.id, Actor.match_key).where(col(Actor.match_key).in_(chunk)))
                ).all():
                    if owner is not None:
                        by_name.setdefault(key, set()).add(int(owner))
            for number, credited in films:
                out[number] |= {owner for key in credited for owner in by_name.get(key, ())}
                out[number].discard(actor_id)
            names = await FacetsRepoMixin._costar_name_keys(session, sorted(set().union(*out.values())), aliases=False)
        return {number: {other: names.get(other, set()) for other in others} for number, others in out.items()}
