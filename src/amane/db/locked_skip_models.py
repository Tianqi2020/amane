"""(fork) 被用户锁挡下的统一写法改动 (要求清单 A-18). 逻辑见 ``repos/facet_locks.py`` 与 ``repos/locked_pending.py``.

只放推不回来的那些: 不写分类规则的收敛 / 改名 / 修复, 之后按规则重算看不到.
"""

from datetime import datetime

from sqlalchemy import Column
from sqlmodel import JSON, Field, SQLModel

from .models import FacetKind
from .repo_types import _utcnow


class FacetLockedSkip(SQLModel, table=True):
    __tablename__ = "facet_locked_skips"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    metadata_id: int = Field(index=True)
    kind: FacetKind
    removed: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    """要换掉的名字: 影片现值里都还在, 这条改动才算数."""
    added: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    """换成的名字 (空 = 去掉)."""
    source: str
    """挡下的是哪一步: 任务类型或 ``manual``."""
    nfo_renames: list[dict] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    """那一步本来要同步进 NFO 的改动 (``FacetRename``); 空 = 只改库. 强改时只同步这些."""
    created_at: datetime = Field(default_factory=_utcnow)
