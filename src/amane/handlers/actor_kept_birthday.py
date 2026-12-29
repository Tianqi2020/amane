"""(fork) 演员库内生日里的占位日期: 表决没有改动它时也不能当确切日期留着.

站点给的占位生日在计票前已降精度 (``aggregate/birthday_precision``), 但计票冲突、没有票、或胜者只来自填空来源时, 库内值照旧保留:
以前靠抄占位的站采用的 ``YYYY-11-30`` 会一直留下. 这里在计票前把库内值本身降精度, 库内一票、单一来源核对与留空兜底用的都是降过的值.

锁定的与人工定过的 (手填、待审里确认保留) 不动.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import structlog

from ..aggregate.actor_basis import KIND_MANUAL, LEGACY_NFO_SOURCE, MANUAL_ORIGIN, basis_key, parse_basis
from ..aggregate.actor_identity import LibraryValue, source_group
from ..aggregate.birthday_precision import demote_kept, lone_new_year, new_year_reduced
from ..db.actor_person import locked_fields_of
from ..enums import ActorField

if TYPE_CHECKING:
    from collections.abc import Mapping

    from ..aggregate.birthday_precision import PlaceholderTable
    from ..crawlers.actor import ActorMetadata
    from ..db.models import Actor

logger = structlog.get_logger()

__all__ = ["kept_birthday_of", "page_birthdays", "page_snapshots", "with_kept_birthday"]


def page_snapshots(raw: Mapping[str, object] | None) -> dict[str, dict[str, object]]:
    """各站快照 (旧 NFO 的不算)."""
    return {
        site: snapshot
        for site, snapshot in (raw or {}).items()
        if site != LEGACY_NFO_SOURCE and isinstance(snapshot, dict)
    }


def page_birthdays(raw: Mapping[str, object] | None) -> dict[str, str]:
    """各站快照里写的生日 (旧 NFO 的不算)."""
    return {
        site: value
        for site, snapshot in page_snapshots(raw).items()
        if isinstance(value := snapshot.get("birthday"), str)
    }


def kept_birthday_of(
    actor: Actor, by_site: Mapping[str, ActorMetadata | None], placeholders: PlaceholderTable
) -> str | None:
    """演员的库内生日; 给出它的站都把它当占位写时返回降精度后的值. 旧 NFO 写了同一日期不算有站给出."""
    value = actor.birthday
    sources = actor.field_sources or {}
    origin = (sources.get("birthday") or "").split(":", 1)[0]
    basis = parse_basis(sources.get(basis_key("birthday")))
    manual = origin == MANUAL_ORIGIN or (basis is not None and basis[0] == KIND_MANUAL and basis[2] == value)
    if not value or manual or ActorField.BIRTHDAY in locked_fields_of(actor):
        return value
    given = {site: meta.birthday for site, meta in by_site.items() if meta is not None and site != LEGACY_NFO_SOURCE}
    reduced = demote_kept(placeholders, value, given, origin)
    if reduced == value and value in lone_new_year(given, source_group).values():
        reduced = new_year_reduced(value)  # 只有一个独立来源写的 1 月 1 日: 只留年份
    if reduced != value:
        logger.info("actor kept birthday demoted", actor_id=actor.id, raw=value, kept=reduced)
    return reduced


def with_kept_birthday(values: Mapping[str, LibraryValue], birthday: str | None) -> dict[str, LibraryValue]:
    """把表决用的库内生日换成 ``kept_birthday_of`` 的结果 (没有生日这一项时不加)."""
    out = dict(values)
    if birthday and (stored := out.get("birthday")) is not None:
        out["birthday"] = LibraryValue(birthday, stored.origin)
    return out
