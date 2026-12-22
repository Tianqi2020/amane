"""(fork) 演员刮削请求各站之前, 整理出「库里已知的她」交给按名字查人的来源 (``crawlers/actor/known_person.py``)."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from ..aggregate.actor_basis import LEGACY_NFO_SOURCE, is_verified
from ..aggregate.name_strength import is_generic_name
from ..crawlers.actor.known_person import KnownPerson
from ..enums import SiteName

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable

    from ..db.models import Actor

_FULL_DATE = re.compile(r"\d{4}-(?!00)\d{2}-(?!00)\d{2}")
_SELF_PROVING = frozenset({SiteName.WIKIPEDIA.value, SiteName.WIKIDATA.value, SiteName.TMDB.value})
"""这几个来源就是按名字查人得来的, 只由它们给出的生日不能反过来证明查对了人."""


def known_person_of(actor: Actor, names: Iterable[str], *, locked: Collection[str] = ()) -> KnownPerson:
    return KnownPerson(
        display_name=actor.name,
        birthday=_trusted_birthday(actor, locked),
        generic_names=frozenset(n for n in names if is_generic_name(n)),
    )


def _trusted_birthday(actor: Actor, locked: Collection[str]) -> str | None:
    """完整的生日, 且锁定过、核对过, 或来自维基一系之外的站; 旧 NFO 与来源不明的不用."""
    if not actor.birthday or not _FULL_DATE.fullmatch(actor.birthday):
        return None
    sources = actor.field_sources or {}
    if "birthday" in locked or is_verified("birthday", actor.birthday, sources):
        return actor.birthday
    origin = (sources.get("birthday") or "").split(":", 1)[0]
    return actor.birthday if origin and origin != LEGACY_NFO_SOURCE and origin not in _SELF_PROVING else None
