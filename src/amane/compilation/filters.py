"""片库筛选: 按合集种类、原片在不在库里、依据查影片 (``movie_compilations``), 以及内容已在库的标记与形态."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

from sqlalchemy import ColumnElement, and_, or_
from sqlalchemy.orm import aliased
from sqlmodel import col, select

from ..db.compilation_models import ContentOverlap, MovieCompilation, MovieForm
from ..db.models import Metadata, metadata_not_discarded
from .kinds import FilmForm, LinkLevel, OverlapPresence, SourcePresence


class CompilationFilterKind(StrEnum):
    CLIPS = "clips"
    SELECTION = "selection"
    RECUT = "recut"
    NONE = "none"
    """不是合集的片."""


class CompilationOverlapFilter(StrEnum):
    CANDIDATE = "candidate"
    """内容已在库: 可弃置候选, 以及内容相同的."""
    POSSIBLE = "possible"
    """可能已在库."""


_OVERLAP_PRESENCES = {
    CompilationOverlapFilter.CANDIDATE: (OverlapPresence.CANDIDATE, OverlapPresence.SAME),
    CompilationOverlapFilter.POSSIBLE: (OverlapPresence.POSSIBLE,),
}


@dataclass(frozen=True, slots=True)
class CompilationFilter:
    kinds: tuple[CompilationFilterKind, ...] = ()
    """多个种类之间是「或」."""
    presence: SourcePresence | None = None
    level: LinkLevel | None = None
    overlap: CompilationOverlapFilter | None = None
    form: FilmForm | None = None

    @classmethod
    def of(
        cls,
        kinds: Sequence[CompilationFilterKind] | None,
        presence: SourcePresence | None,
        level: LinkLevel | None,
        overlap: CompilationOverlapFilter | None = None,
        form: FilmForm | None = None,
    ) -> CompilationFilter | None:
        """没有任何条件时为空."""
        if not (kinds or presence or level or overlap or form):
            return None
        return cls(tuple(kinds or ()), presence, level, overlap, form)

    def condition(self) -> ColumnElement[bool]:
        """合集的条件、内容标记、形态各自独立, 之间是「且」; 后两个筛的片不必是合集."""
        parts: list[ColumnElement[bool]] = []
        if self.kinds or self.presence is not None or self.level is not None:
            parts.append(self._compilation())
        if self.overlap is not None:
            parts.append(self._overlapping(self.overlap))
        if self.form is not None:
            shaped = select(col(MovieForm.metadata_id)).where(col(MovieForm.form) == self.form.value)
            parts.append(col(Metadata.id).in_(shaped))
        return and_(*parts)

    def _overlapping(self, overlap: CompilationOverlapFilter) -> ColumnElement[bool]:
        """本片被标的; 两边任一弃置的不算."""
        other = aliased(Metadata)
        presences = [presence.value for presence in _OVERLAP_PRESENCES[overlap]]
        rows = (
            select(col(ContentOverlap.metadata_id))
            .join(other, col(other.id) == col(ContentOverlap.other_id))
            .where(col(ContentOverlap.presence).in_(presences), metadata_not_discarded(other))
        )
        return and_(metadata_not_discarded(), col(Metadata.id).in_(rows))

    def _compilation(self) -> ColumnElement[bool]:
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
