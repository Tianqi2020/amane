"""影片来源快照里署名带的女优站点编号 -> ``(展示名, 站, 编号)``; 纯函数, 不联网、不碰库.

只取 DMM (``dmm``) 与 r18dev (``r18dev:jp`` / ``r18dev:en``, 站记为 ``r18dev``) 的快照. 按**这部片里署名实际归到的条目**记 (改过名的署名、
带括号的写法也记); 同一个条目在同一站拿到两个编号 (DMM 重复登记, 或名下混了两个人) 时两个都记.
"""

from collections.abc import Collection, Iterator, Mapping, Sequence

from ..parsing.actor_name import normalize_actor_name, split_actor_aliases, year_marked_base
from ..utils.name_key import match_key
from .stale import REASON_NOT_FETCHED, STALE_MARK, current_sources, is_identity_marked

__all__ = ["actor_site_id_entries", "credit_parts", "person_credits", "person_ids_by_name", "signed_person_ids"]

_SITE_OF = {"dmm": "dmm", "r18dev": "r18dev"}


def credit_parts(name: str) -> tuple[str, ...]:
    """署名 ``甲（乙）`` -> ``("甲", "乙")``, 主名在前."""
    head, aliases = split_actor_aliases(normalize_actor_name(name))
    return tuple(dict.fromkeys(n for n in (head, *aliases) if n))


def person_credits(raw: object) -> Iterator[tuple[str, str, str]]:
    """影片 ``raw`` 里带编号的署名: ``(站, 署名原文, 编号)``."""
    if not isinstance(raw, Mapping):
        return
    for key, snapshot in raw.items():
        site = _SITE_OF.get(str(key).split(":", 1)[0])
        if site is None or not isinstance(snapshot, Mapping):
            continue
        actors = snapshot.get("actors")
        if not isinstance(actors, list):
            continue
        for item in actors:
            if not isinstance(item, Mapping):
                continue
            name, pid = item.get("name"), item.get("source_person_id")
            if isinstance(name, str) and name and pid not in (None, ""):
                yield site, name, str(pid)


def person_ids_by_name(raw: object) -> dict[str, set[str]]:
    """署名里的每个写法 (含括号内的) -> 给过它的编号."""
    out: dict[str, set[str]] = {}
    for _site, name, pid in person_credits(raw):
        for part in credit_parts(name):
            out.setdefault(part, set()).add(pid)
    return out


def _still_counts(snapshot: object) -> bool:
    """最近一次只是没有再查 (留着的是上次真正取到的); 身份未放行的不算."""
    if not isinstance(snapshot, Mapping) or is_identity_marked(snapshot):
        return False
    mark = snapshot.get(STALE_MARK)
    return isinstance(mark, Mapping) and mark.get("reason") == REASON_NOT_FETCHED


def signed_person_ids(raw: Mapping[str, object] | None, display_name: str, *, site: str = "r18dev") -> set[str]:
    """(fork) 这部片里 ``site`` 以 ``display_name`` 署名 (含 ``甲（乙）`` 括号内的写法) 给过的编号; 过期与身份未放行的快照不算.

    展示名末尾的年份括号 (``甲(2013)``) 不参与比对."""
    wanted = match_key(year_marked_base(display_name) or display_name)
    if not wanted:
        return set()
    usable = current_sources(raw)
    usable |= {key: snapshot for key, snapshot in (raw or {}).items() if _still_counts(snapshot)}
    return {
        pid
        for found_site, name, pid in person_credits(usable)
        if found_site == site and any(match_key(part) == wanted for part in credit_parts(name))
    }


def _owner(name: str, cast: Mapping[str, Collection[str]]) -> str | None:
    """署名归到片上哪个条目: 整个署名或主名就是展示名的优先; 否则各段 (展示名或别名) 只命中一个条目时归她."""
    if name in cast:
        return name
    parts = credit_parts(name)
    if parts and parts[0] in cast:
        return parts[0]
    found = [shown for shown, names in cast.items() if any(p == shown or p in names for p in parts)]
    return found[0] if len(found) == 1 else None


def actor_site_id_entries(
    raw: Mapping[str, object], cast: Mapping[str, Collection[str]] | Sequence[str]
) -> list[tuple[str, str, str]]:
    """``cast``: 片上挂着的条目, 展示名 -> 它的别名 (只给展示名清单时按没有别名算)."""
    known = cast if isinstance(cast, Mapping) else dict.fromkeys(cast, ())
    found = {
        (shown, site, pid) for site, name, pid in person_credits(raw) if (shown := _owner(name, known)) is not None
    }
    return sorted(found)
