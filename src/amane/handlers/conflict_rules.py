"""演员相关的辅助: 演员库认人 (``load_actor_identity``)、男演员筛查、用户采纳过的共演并入.

(fork, 2026-12-19) 旧 NFO 不是可信来源 (用户 12-15 / 12-19): 这里**没有**任何「保留 NFO」的规则了. 原先的规则 1 (别名归一后两边相同保留 NFO)、
规则 2 / 3 (兜底: 只有一个来源冲突 / 与 NFO 一致的站数不少于不一致的保留 NFO)、带打码的旧 NFO 简介「期间沿用 NFO」、旧 NFO 独有演员筛选与
「转待审期间沿用旧 NFO」都已删除: 演员名单只取网上来源, 旧 NFO 里只有它写过的人不留 (网上完全没有名单时名单留空、标 ``actors_unknown``).
唯一例外是用户在共演待审里亲手采纳过的人 (``adopted_extras``): 那是用户的决定, 不是旧 NFO 的判断.
"""

from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..aggregate.actor_dup import is_short_kana
from ..aggregate.actor_merge import ActorEntity, _Matcher, costar_matcher, costar_pieces, settle_by_film_pages
from ..crawlers.models import FilmActor
from ..enums import ActorGender
from ..parsing.actor_name import year_marked_base
from ..performer_flag.kinds import FlagLevel
from ..utils.name_key import match_key

type ActorIdentity = Callable[[Collection[str]], Awaitable[Mapping[str, ActorEntity]]]
"""名字 → 演员库实体 (展示名与别名命中的 id 合并, 与聚合同一口径: ``ScrapeHandler._load_actor_identity``)."""
type ActorKeyIds = Callable[[Collection[str]], Awaitable[Mapping[str, frozenset[int]]]]
"""名字比对键 (``match_key``) -> 演员库里展示名或别名的比对键与它相同的演员 id: 名字只差繁简 / 全半角时仍认得出 (``绀野光`` 与别名 ``紺野光``)."""
type ActorMales = Callable[[Sequence[str]], Awaitable[Collection[str]]]
"""名字 -> 其中有男性证据的名字 (演员库性别与全库影片快照的男性标注, ``Repository.actor_male_names``)."""


def genders_from_raw(raw: Mapping[str, Any]) -> dict[str, ActorGender]:
    """各站快照里演员的性别 (与刮削写入 ``Actor.gender`` 空位同一来源)."""
    genders: dict[str, ActorGender] = {}
    for snapshot in raw.values():
        actors = snapshot.get("actors") if isinstance(snapshot, dict) else None
        for actor in actors or []:
            if not isinstance(actor, dict):
                continue
            try:
                gender = ActorGender(actor.get("gender"))
            except ValueError:
                continue
            name = actor.get("name")
            if isinstance(name, str) and gender != ActorGender.UNKNOWN:
                genders.setdefault(name, gender)
    return genders


@dataclass
class RuleContext:
    raw_genders: Mapping[str, ActorGender] = field(default_factory=dict)
    """本片各站快照里的演员性别."""
    actor_key_ids: ActorKeyIds | None = None
    actor_identity: ActorIdentity | None = None
    """认人用 (``_identity_matcher``); None 时只按名字写法."""
    actor_males: ActorMales | None = None
    """男演员筛查用 (``male_actor_names``); None 时只认 ``raw_genders``."""


NOTE_MALE = "legacy_actor_male"
"""写进 ``field_notes["actors"]`` (第二层 ``steps``) 的前缀, 后面接 ``:<名字>``."""

NOTE_ADOPTED = "adopted"
"""写进 ``field_notes["actors"]`` 的前缀, 后面接 ``:<名字>``: 因为用户采纳过才在最终名单里的人."""
NOTE_ADOPTED_MALE = "adopted_male"
"""用户采纳过、但有男性证据而没补进名单的人 (``adopted_male:<名字>``)."""


async def _identity_matcher(
    ctx: RuleContext | None,
    nfo_names: Sequence[str],
    online_names: Sequence[str],
    site_lists: Mapping[str, Sequence[str]],
) -> _Matcher:
    """旧 NFO 演员筛选与最终名单去重共用的认人 (演员库实体 + 比对键 + 括号别名), 与聚合同一口径."""
    identity: Mapping[str, ActorEntity] = {}
    if ctx is not None and ctx.actor_identity is not None:
        pieces = {
            p
            for n in (*nfo_names, *online_names, *(n for lst in site_lists.values() for n in lst))
            for p in costar_pieces(n)
        }
        identity = dict(await ctx.actor_identity(pieces))
        if ctx.actor_key_ids is not None:
            by_key = await ctx.actor_key_ids({match_key(p) for p in pieces})
            for piece in pieces:
                extra = by_key.get(match_key(piece), frozenset())
                known = identity.get(piece)
                # 比对键命中多个实体 (同名异人) 不猜; 精确命中的实体已有 id 时并上 (繁简写法对上别名).
                if len(extra) == 1 and (known is None or not known.ambiguous):
                    ids = (known.ids if known is not None else frozenset()) | extra
                    identity[piece] = ActorEntity(
                        ids=ids, gender=known.gender if known else ActorGender.UNKNOWN, candidates=ids
                    )
    return costar_matcher(identity, [[FilmActor(name=n) for n in nfo_names], [FilmActor(name=n) for n in online_names]])


def _name_keys(name: str) -> set[str]:
    return {k for piece in costar_pieces(name) if (k := match_key(piece))}


def is_adopted(adopted: Collection[str]) -> Callable[[str], bool]:
    """名字是不是用户采纳过的人 (比对键相同, 含括号里的写法)."""
    adopted_keys = {k for name in adopted for k in _name_keys(name)}
    return lambda name: bool(_name_keys(name) & adopted_keys)


async def male_actor_names(names: Sequence[str], ctx: RuleContext | None) -> list[str]:
    """名字里有男性证据的 (演员库性别 / 全库影片快照 / 本片各站快照标的性别): 「NFO 只收女演员」, 这些人不进旧 NFO 的比对名单."""
    if ctx is None:
        return []
    males = {n for n in names if ctx.raw_genders.get(n) == ActorGender.MALE}
    if ctx.actor_males is not None:
        males |= set(await ctx.actor_males(list(names)))
    return [n for n in names if n in males]


def adopted_extras(
    adopted: Collection[str], nfo_names: Sequence[str], males: Collection[str], online: Sequence[str]
) -> tuple[list[str], list[str]]:
    """用户采纳过的旧 NFO 演员在任何裁决下都要进名单 (人工决定优先于自动判定): 返回 (要补进名单的, 因有男性证据而不补的).

    只看旧 NFO 里写着的人 (``nfo_names`` 是完整名单); 已在网上名单里 (比对键相同) 的不用补. 调用方在取值之后把前者追加到名单末尾.
    """

    approved = is_adopted(adopted)
    online_keys = {k for name in online for k in _name_keys(name)}
    extra: list[str] = []
    blocked: list[str] = []
    for name in nfo_names:
        if not approved(name) or _name_keys(name) & online_keys:
            continue
        (blocked if name in males else extra).append(name)
    return extra, blocked


async def load_actor_identity(
    repo: Any, names: Collection[str], *, exclude_metadata_id: int | None = None, number: str | None = None
) -> dict[str, ActorEntity]:
    """名字 -> 演员库实体 (id、已知性别、资料站是否确认是男、是否受保护), 与聚合同一口径; 刮削 (``ScrapeHandler._load_actor_identity``) 与审核页重试 / 重审共用.

    只有 CONFIRMED 级的变性者标记才算受保护 (NAME_ONLY 只凭名字猜, 不能拿来留住男演员); 无歧义的再查资料站是否确认性别 (男演员去人要它, 官方名单里的人查不查得到也看它).

    同名异人 (名字是几个互不相干的实体的展示名 / 别名) 不给 ``ids``, 候选实体放进 ``candidates``; 给了本片番号 ``number`` 时再按本片证据定:
    候选实体的演员资料站里, 作品列表列了本片、身份核对已采用的独立站点组最多且严格多于别的候选的那个就是本片的这个人 (``settle_by_film_pages``),
    ``ids`` 取它、``settled_by`` 记依据、``display`` 记它的展示名. 定不下的仍是 ``ambiguous``."""
    found = dict(await repo.actor_entities_with_ambiguity(names))
    ambiguous_names = [name for name, (_, _, ambiguous) in found.items() if ambiguous]
    holders: Mapping[str, Mapping[int, str]] = (
        await repo.get_actor_name_holders(ambiguous_names) if ambiguous_names else {}
    )
    settled: dict[str, tuple[frozenset[int], tuple[str, ...], str]] = {}
    pages: Mapping[int, frozenset[str]] = {}
    if number:
        every = sorted({i for ids in holders.values() for i in ids} | {i for ids, _, _ in found.values() for i in ids})
        pages = await repo.get_actor_page_film_sites(every, number) if every else {}
    if number and holders:
        every = sorted({i for ids in holders.values() for i in ids})
        persons = await repo.get_actor_person_groups(every) if pages else []
        # (fork) 同名几位里官方女优编号指得出是哪一位的, 先按编号; 再看各位的资料页谁列了本片
        by_official = await repo.get_film_official_actor_ids(number, list(holders))
        for name, by_id in holders.items():
            official = by_official.get(name)
            if official in by_id:
                settled[name] = (
                    frozenset({official}),
                    ("official_person_id",),
                    _current_name({official: by_id[official]}),
                )
                continue
            winner = settle_by_film_pages(by_id.keys(), pages, persons)
            if winner is not None:
                basis = tuple(sorted({site for i in winner for site in pages.get(i, ())}))
                settled[name] = (winner, basis, _current_name({i: by_id[i] for i in winner}))
    await _settle_year_marked_names(repo, found, settled)
    for name, (winner, _, _) in settled.items():
        _, gender, _ = found[name]
        found[name] = (winner, gender, False)
    # 不止男演员: 同号撞角色名时, 官方名单里的人「查不到」要靠资料站有没有证实过他 (任何性别) 来判 (``actor_merge._verified_person``)
    confirmed = await repo.actor_gender_confirmed_names(
        [name for name, (_, _, ambiguous) in found.items() if not ambiguous and name not in settled]
    )
    flagged = {
        actor_id
        for actor_id, flag in (
            await repo.actor_performer_flags(sorted({i for ids, _, _ in found.values() for i in ids}))
        ).items()
        if flag.level == FlagLevel.CONFIRMED
    }
    single_ids = sorted({i for ids, _, ambiguous in found.values() if not ambiguous for i in ids})
    # 「出演部数」不含正在判断的这一部 (``exclude_metadata_id``), 也不数已弃置的影片
    established = await repo.established_actor_ids(single_ids, exclude_metadata_id)
    placeholders = await repo.placeholder_actor_ids(single_ids, exclude_metadata_id)
    lone = await repo.lone_actor_ids(single_ids, exclude_metadata_id)
    known_names: Mapping[int, tuple[str, ...]] = {}
    verified: set[int] = set()
    birthdays: Mapping[int, str] = {}
    spans: Mapping[int, tuple[str, str]] = {}
    if number and single_ids:  # (fork) 出演名单收尾裁定用 (``aggregate/cast_ruling.py``)
        known_names = await repo.get_actor_known_names(single_ids)
        verified = await repo.get_identity_verified_actor_ids(single_ids)
        birthdays = await repo.get_actor_birthdays(single_ids)
        spans = await repo.get_actor_work_spans(single_ids, exclude_metadata_id=exclude_metadata_id, number=number)
    out: dict[str, ActorEntity] = {}
    for name, (ids, gender, ambiguous) in found.items():
        _, basis, display = settled.get(name, (frozenset(), (), ""))
        worked = [spans[i] for i in ids if i in spans] if not ambiguous else []
        out[name] = ActorEntity(
            ids=ids,
            gender=gender,
            ambiguous=ambiguous,
            gender_confirmed=name in confirmed,
            protected=bool(ids & flagged),
            established=not ambiguous and bool(ids) and ids <= established,
            placeholder=not ambiguous and bool(ids) and ids <= placeholders,
            lone=not ambiguous and bool(ids) and ids <= lone,
            candidates=frozenset(holders[name]) if name in holders else ids,
            settled_by=basis,
            display=display,
            film_pages=tuple(sorted({site for i in ids for site in pages.get(i, ())})),
            known_names=tuple(dict.fromkeys(n for i in sorted(ids) for n in known_names.get(i, ()))),  # (fork)
            identity_verified=not ambiguous and bool(ids) and ids <= verified,  # (fork)
            birthday=next((birthdays[i] for i in ids if i in birthdays), "") if len(ids) == 1 else "",  # (fork)
            first_work=min((first for first, _ in worked), default=""),  # (fork)
            last_work=max((last for _, last in worked), default=""),  # (fork)
        )
    for name, (winner, _, display) in settled.items():
        # 名单会改写成定出的实体的展示名: 它也要认得出是这个实体 (没在这批名字里查过时补一条; 查过的不动)
        out.setdefault(display, ActorEntity(ids=winner, gender=found[name][1], candidates=winner))
    return out


YEAR_MARKER_BASIS = ("year_marker",)
"""``ActorEntity.settled_by`` 的依据: 带年份括号的署名只指向一个实体, 名单改写成它的展示名."""


async def _settle_year_marked_names(
    repo: Any,
    found: Mapping[str, tuple[frozenset[int], ActorGender, bool]],
    settled: dict[str, tuple[frozenset[int], tuple[str, ...], str]],
) -> None:
    """(fork, 用户 12-20 第 18 条) 带年份括号的署名 (``佐々木玲奈(2013)``, sougouwiki 用出道年份区分同名的人) 在演员库里只指向一个实体、而实体的展示名不带年份 (已按
    ``drop_year_marker`` 去掉, 旧写法留作别名) 时, 名单里写实体的展示名, 别名只用来认人, 不进名单. 指向多个实体、没命中的不动."""
    marked = [
        name
        for name, (ids, _, ambiguous) in found.items()
        if name not in settled and not ambiguous and len(ids) == 1 and year_marked_base(name) is not None
    ]
    if not marked:
        return
    holders = await repo.get_actor_name_holders(marked)
    for name in marked:
        by_id = holders.get(name, {})
        if len(by_id) == 1:
            ids = frozenset(by_id)
            display = next(iter(by_id.values()))
            if display != name and year_marked_base(display) is None:
                settled[name] = (ids, YEAR_MARKER_BASIS, display)


def _current_name(displays: Mapping[int, str]) -> str:
    """定出的人 (可能是重复建档的几个实体) 名单里写哪个展示名: 优先不是短假名的全名 (现艺名), 再取长的, 再取 id 小的."""
    return min(displays.items(), key=lambda kv: (is_short_kana(kv[1]), -len(kv[1]), kv[0]))[1]
