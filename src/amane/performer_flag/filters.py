"""片库筛选: 按标记等级与类别查影片 (``movie_performer_flags``)."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from sqlalchemy import ColumnElement, String, and_, cast, false, or_
from sqlmodel import col, select

from ..db.models import Metadata
from ..db.performer_flag_models import MoviePerformerFlag
from .kinds import CROSSDRESS_FAMILY, FlagLevel, PerformerCategory


class FlagFilterLevel(StrEnum):
    CONFIRMED = "confirmed"
    SUSPECTED = "suspected"
    NAME_ONLY = "name_only"
    ANY = "any"
    """全部会提示的: 确认 + 疑似 + 会提示的只同名 (界面上看得到提示的影片)."""


@dataclass(frozen=True)
class PerformerFlagFilter:
    level: FlagFilterLevel | None = None
    categories: tuple[PerformerCategory, ...] = ()
    """多个类别之间是「或」; ``crossdress_any`` (伪娘或女装男性) 同时命中伪娘 / 女装男性 / 未细分的."""

    @property
    def active(self) -> bool:
        return self.level is not None or bool(self.categories)

    def condition(self) -> ColumnElement[bool]:
        flags = MoviePerformerFlag
        conditions: list[ColumnElement[bool]] = []
        if self.level is FlagFilterLevel.ANY or self.level is None:
            # 只选类别不选等级时同样只要会提示的 (不提示的单名只同名只能在「只同名」里查到).
            conditions.append(col(flags.prompted).is_(True))
        else:
            conditions.append(col(flags.level) == FlagLevel(self.level.value))
        if self.categories:
            wanted: set[PerformerCategory] = set()
            for category in self.categories:
                wanted.add(category)
                if category is PerformerCategory.CROSSDRESS_ANY:
                    wanted |= CROSSDRESS_FAMILY
            # categories 是 JSON 数组文本, 取值带引号, 不会把一个取值当成另一个的子串.
            conditions.append(
                or_(*(cast(col(flags.categories), String).like(f'%"{c.value}"%') for c in sorted(wanted)))
            )
        if not conditions:
            return false()
        subquery = select(col(flags.metadata_id)).where(and_(*conditions))
        return col(Metadata.id).in_(subquery)
