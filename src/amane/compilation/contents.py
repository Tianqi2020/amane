"""合集收录的番号写成一行, 供 NFO 的简介用."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .kinds import TAG_LEVELS
from .models import is_tentative

if TYPE_CHECKING:
    from ..db.models import Metadata
    from ..db.repository import Repository

__all__ = ["contents_line"]


async def contents_line(repo: Repository, metadata: Metadata) -> str | None:
    """只列网站写明的与已证实的; 没有这样的来源时为空. 附赠总集编碟的两碟装不算合集, 它查实的收录照样列."""
    if metadata.id is None:
        return None
    links = (await repo.compilation_view(metadata.id)).sources
    numbers = [
        link.source_number or link.title for link in links if not is_tentative(link) and link.level in TAG_LEVELS
    ]
    return f"收录: {', '.join(numbers)}" if numbers else None
