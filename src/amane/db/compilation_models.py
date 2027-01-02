"""合集识别的结果表 (fork 自有; avbase 的作品关系与声纹在 ``compilations.db``, 见 ``amane.compilation.store``).

``movie_compilations`` 与 ``compilation_links`` 每次重算整批替换. ``compilation_edits`` 只由用户写入, 按番号记、没有外键:
影片删除后重新入库, 之前的确认与去掉仍然有效.
枚举存取值 (``compilation.kinds``), 不用 ``Field(Enum)``: 筛选按等值比较, 不要成员名落库.
"""

from datetime import UTC, datetime

from sqlalchemy import Boolean, Column, ForeignKey, Index, Integer, String, UniqueConstraint
from sqlmodel import JSON, Field, SQLModel


def _utcnow() -> datetime:
    return datetime.now(UTC)


class MovieCompilation(SQLModel, table=True):
    """片库里是合集的影片."""

    __tablename__ = "movie_compilations"  # type: ignore[assignment]
    __table_args__ = (Index("ix_movie_compilations_kind", "kind"),)

    metadata_id: int = Field(foreign_key="metadata.id", primary_key=True, ondelete="CASCADE")
    kind: str = Field(sa_column=Column(String, nullable=False))
    total: int = 0
    """名单部数, 不含「可能」与用户去掉的."""
    in_library: int = 0
    level: str | None = Field(default=None, sa_column=Column(String, nullable=True))
    presence: str | None = Field(default=None, sa_column=Column(String, nullable=True))
    judged_at: datetime = Field(default_factory=_utcnow)


class CompilationLink(SQLModel, table=True):
    """合集收录了一部片. 两边至少一边在库里, 不在库里的一边只有番号 (或片名)."""

    __tablename__ = "compilation_links"  # type: ignore[assignment]
    __table_args__ = (
        Index("ix_compilation_links_keys", "compilation_key", "source_key", unique=True),
        Index("ix_compilation_links_compilation_id", "compilation_id"),
        Index("ix_compilation_links_source_id", "source_id"),
    )

    id: int | None = Field(default=None, primary_key=True)
    compilation_key: str = Field(sa_column=Column(String, nullable=False))
    compilation_number: str = Field(sa_column=Column(String, nullable=False))
    compilation_id: int | None = Field(
        default=None, sa_column=Column(Integer, ForeignKey("metadata.id", ondelete="SET NULL"), nullable=True)
    )
    compilation_kind: str | None = Field(default=None, sa_column=Column(String, nullable=True))
    source_key: str = Field(sa_column=Column(String, nullable=False))
    source_number: str = Field(sa_column=Column(String, nullable=False))
    source_id: int | None = Field(
        default=None, sa_column=Column(Integer, ForeignKey("metadata.id", ondelete="SET NULL"), nullable=True)
    )
    title: str = Field(default="", sa_column=Column(String, nullable=False))
    position: int = 0
    level: str = Field(sa_column=Column(String, nullable=False))
    candidate: bool = Field(default=False, sa_column=Column(Boolean, nullable=False))
    bases: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    removed: bool = Field(default=False, sa_column=Column(Boolean, nullable=False))
    spans: list[list[int]] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    """声纹对上的各段: [合集里的起点, 终点, 原片里的起点], 单位秒."""
    unheard: bool = Field(default=False, sa_column=Column(Boolean, nullable=False))
    """两部的声纹都有, 却没有对上."""


class ContentOverlap(SQLModel, table=True):
    """(fork) 一部片的内容在另一部片里 (``compilation.overlap``); 与合集结果同一事务整批替换. 两边任一弃置的行读的时候滤掉."""

    __tablename__ = "content_overlaps"  # type: ignore[assignment]
    __table_args__ = (
        UniqueConstraint("metadata_id", "other_id", name="uq_content_overlaps_pair"),
        Index("ix_content_overlaps_metadata_id", "metadata_id"),
        Index("ix_content_overlaps_other_id", "other_id"),
        Index("ix_content_overlaps_presence", "presence"),
    )

    id: int | None = Field(default=None, primary_key=True)
    metadata_id: int = Field(foreign_key="metadata.id", ondelete="CASCADE")
    """被标的一部."""
    other_id: int = Field(foreign_key="metadata.id", ondelete="CASCADE")
    other_number: str = Field(sa_column=Column(String, nullable=False))
    presence: str = Field(sa_column=Column(String, nullable=False))
    relation: str = Field(sa_column=Column(String, nullable=False))
    basis: str = Field(sa_column=Column(String, nullable=False))
    unmatched_seconds: float | None = None
    longest_gap_seconds: float | None = None
    covered_ratio: float | None = None
    judged_at: datetime = Field(default_factory=_utcnow)


class MovieForm(SQLModel, table=True):
    """(fork) 影片的形态 (配信短片); 同样整批替换."""

    __tablename__ = "movie_forms"  # type: ignore[assignment]

    metadata_id: int = Field(foreign_key="metadata.id", primary_key=True, ondelete="CASCADE")
    form: str = Field(sa_column=Column(String, nullable=False))
    file_seconds: float | None = None
    judged_at: datetime = Field(default_factory=_utcnow)


class CompilationEdit(SQLModel, table=True):
    """用户对一条收录关系的决定."""

    __tablename__ = "compilation_edits"  # type: ignore[assignment]

    compilation_key: str = Field(primary_key=True)
    source_key: str = Field(primary_key=True)
    compilation_number: str = Field(sa_column=Column(String, nullable=False))
    source_number: str = Field(sa_column=Column(String, nullable=False))
    keep: bool = Field(sa_column=Column(Boolean, nullable=False))
    """真: 确认或手动添加; 假: 去掉."""
    created_at: datetime = Field(default_factory=_utcnow)
