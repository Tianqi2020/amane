"""(fork) 库里影片的署名: 哪个艺名最近还在用. 防止把旧艺名当成最新艺名 (sougouwiki 的页面名常停在旧名).

只看按发行时的署名列出演者的来源: 官方来源 (``OFFICIAL_ACTOR_SITES``) 与 avbase 影片页. 不看:

- javdb、javbus、javlibrary 等索引站: 整位演员只有一个写法, 老片也写成现在的名字, 看不出先后;
- r18dev: DMM 的镜像, 女优改名后仍写旧名;
- 旧 NFO.

官方署名写成 ``新名（旧名）`` 时, 括号外的名字就是官方认的现名 (``NameCredit.replaced``), 不用比日期.

纯函数, 不读库. 调用方: ``aggregate/latest_stage_name.py``; 影片由 ``db/repos/actor_identity_evidence.py::get_actor_name_credits`` 取.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date

from ..crawlers.actor.avbase_credits import is_compilation_title
from ..enums import ActorGender, SiteName
from ..parsing.actor_name import split_actor_aliases
from ..utils.name_key import match_key
from .actor_merge import OFFICIAL_ACTOR_SITES
from .stale import current_sources

__all__ = [
    "MAX_CREDIT_CAST",
    "MIN_CREDITS",
    "MIN_NEWER_DAYS",
    "NameCredit",
    "NewestCredit",
    "film_credit",
    "newest_credit",
]

MAX_CREDIT_CAST = 4
"""名单超过这么多位非男优的影片不看: 合集多在五人以上, 署的是原片当时的名字, 日期却是新的."""

MIN_CREDITS = 2
"""一个名字至少署在这么多部影片上才单凭署名认作现名; 只有一部的要有资料站的主名也是它 (``newest_credit`` 的 ``vouched``)."""

MIN_NEWER_DAYS = 180
"""最近一次署名要比另一个名字的最近一次晚这么多天, 才算那个名字已经不用; 两个名字交替着用的跨度超过这么多天也不下结论."""

_CREDIT_SITES = (OFFICIAL_ACTOR_SITES - {str(SiteName.R18DEV)}) | {str(SiteName.AVBASE)}


@dataclass(frozen=True)
class NameCredit:
    """一部影片对这位演员的署名."""

    number: str
    release: date
    name: str | None = None
    """各来源一致的署名 (括号外的写法); 不一致、合集、人数多的为 ``None``."""
    replaced: tuple[tuple[str, str], ...] = ()
    """官方署名 ``新名（旧名）`` 给出的 ``(新名, 旧名)``."""
    solo: bool = False
    """单人作品: 各来源列出的非男优出演者都只有她一位, 片名不是合集."""


@dataclass(frozen=True)
class NewestCredit:
    name: str
    basis: str


def film_credit(
    number: str,
    release: str | None,
    title: str | None,
    raw: Mapping[str, object] | None,
    own: Collection[str],
    others: Collection[str] = (),
) -> NameCredit | None:
    """``own`` / ``others``: 这位演员 / 同片别的演员的全部名字的比对键. 没有日期或没署她的名字时 ``None``."""
    try:
        when = date.fromisoformat((release or "")[:10])
    except ValueError:
        return None
    written: dict[str, str] = {}
    replaced: list[tuple[str, str]] = []
    crowded = is_compilation_title(title)
    most = 0
    for key, snapshot in current_sources(raw).items():
        site = key.split(":", 1)[0]
        entries = snapshot.get("actors") if isinstance(snapshot, Mapping) else None
        if site not in _CREDIT_SITES or not isinstance(entries, list):
            continue
        cast = [
            split_actor_aliases(e["name"])
            for e in entries
            if isinstance(e, Mapping) and isinstance(e.get("name"), str) and e.get("gender") != ActorGender.MALE
        ]
        crowded = crowded or len(cast) > MAX_CREDIT_CAST
        most = max(most, len(cast))
        for head, olds in cast:
            keys = {match_key(head), *(match_key(old) for old in olds)}
            if match_key(head) not in own or keys & set(others):
                continue  # 不是她, 或这个写法也是同片另一位的名字: 分不清署的是谁
            written.setdefault(match_key(head), head)
            if site in OFFICIAL_ACTOR_SITES:
                replaced.extend(
                    (head, old) for old in olds if match_key(old) in own and match_key(old) != match_key(head)
                )
    if not written:
        return None
    agreed = next(iter(written.values())) if len(written) == 1 and not crowded else None
    solo = most == 1 and not is_compilation_title(title)
    return NameCredit(number, when, agreed, tuple(dict.fromkeys(replaced)), solo)


def newest_credit(
    credits: Iterable[NameCredit], beaten: Collection[str], vouched: Collection[str]
) -> NewestCredit | None:
    """影片署名看出的现名, 且能证明它比 ``beaten`` 里每个名字都新 (同一个名字算过); 证明不了时 ``None``.

    ``beaten``: 要被取代的名字 (当前展示名、sougouwiki 的页面名); 没在影片署名里出现过的名字可能是更晚才改的, 证明不了.
    ``vouched``: 可信资料站的主名."""
    films = list(credits)
    goals = [n for n in beaten if n]
    return _by_brackets(films, goals) or _by_dates(films, goals, {match_key(n) for n in vouched if n})


def _by_brackets(films: Sequence[NameCredit], beaten: Sequence[str]) -> NewestCredit | None:
    pairs = {(match_key(new), match_key(old)): (new, film) for film in films for new, old in film.replaced}
    if any((old, new) in pairs for new, old in pairs):
        return None  # 两部片写反了: 不下结论
    heads = {new for new, _ in pairs}
    for head in sorted(heads):
        if beaten and all(match_key(n) == head or (head, match_key(n)) in pairs for n in beaten):
            name, film = next(value for (new, _), value in pairs.items() if new == head)
            return NewestCredit(name, f"官方在 {film.number} 把旧名写在「{name}」后面的括号里")
    return None


def _by_dates(films: Sequence[NameCredit], beaten: Sequence[str], vouched: Collection[str]) -> NewestCredit | None:
    credited = [f for f in films if f.name]
    if not credited:
        return None
    first: dict[str, NameCredit] = {}
    last: dict[str, NameCredit] = {}
    for film in sorted(credited, key=lambda f: f.release):
        first.setdefault(match_key(film.name or ""), film)
        last[match_key(film.name or "")] = film
    counts = Counter(match_key(f.name or "") for f in credited)
    top = max(last, key=lambda key: last[key].release)
    newest = last[top]
    if counts[top] < MIN_CREDITS and top not in vouched:
        return None
    if any((newest.release - film.release).days < MIN_NEWER_DAYS for key, film in last.items() if key != top):
        return None  # 两个名字并用
    if any((film.release - first[top].release).days > MIN_NEWER_DAYS for key, film in last.items() if key != top):
        return None  # 用上新名之后很久还署过别的名字: 交替着用, 最近一部署哪个是碰巧
    if any(match_key(n) not in last for n in beaten):
        return None
    olds = "、".join(f"「{f.name}」{f.number} ({f.release})" for key, f in last.items() if key != top)
    against = f", 晚于 {olds}" if olds else ""
    return NewestCredit(newest.name or "", f"影片最近署名「{newest.name}」{newest.number} ({newest.release}){against}")
