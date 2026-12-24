"""片库筛选: 按合集种类、原片在不在库里、依据查影片 (``movie_compilations``)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

from sqlalchemy import ColumnElement, or_
from sqlmodel import col, select

from ..db.compilation_models import MovieCompilation
from ..db.models import Metadata
from .kinds import LinkLevel, SourcePresence


class CompilationFilterKind(StrEnum):
    CLIPS = "clips"
    SELECTION = "selection"
    RECUT = "recut"
    NONE = "none"
    """不是合集的片."""


@dataclass(frozen=True, slots=True)
class CompilationFilter:
    kinds: tuple[CompilationFilterKind, ...] = ()
    """多个种类之间是「或」."""
    presence: SourcePresence | None = None
    level: LinkLevel | None = None

    @classmethod
    def of(
        cls,
        kinds: Sequence[CompilationFilterKind] | None,
        presence: SourcePresence | None,
        level: LinkLevel | None,
    ) -> CompilationFilter | None:
        """没有任何条件时为空."""
        return cls(tuple(kinds or ()), presence, level) if kinds or presence or level else None

    def condition(self) -> ColumnElement[bool]:
        """其它条件只对合集成立, 「不是合集」与它们同时给出时不受它们约束."""
        rows = select(col(MovieCompilation.metadata_id))
        kinds = [kind.value for kind in self.kinds if kind is not CompilationFilterKind.NONE]
        matching = rows
        if kinds:
            matching = matching.where(col(MovieCompilation.kind).in_(kinds))
        if self.presence is not None:
            matching = matching.where(col(MovieCompilation.presence) == self.presence.value)
        if self.level is not None:
            matching = matching.where(col(MovieCompilation.level) == self.level.value)
        if CompilationFilterKind.NONE not in self.kinds:
            return col(Metadata.id).in_(matching)
        absent = col(Metadata.id).not_in(rows)
        return or_(absent, col(Metadata.id).in_(matching)) if kinds else absent
