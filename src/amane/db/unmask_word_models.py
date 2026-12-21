"""(fork) 打码还原的全库人工判定 (第二层): 几个整词都能填的打码按「候选整词」归成一个键, 用户在审核页选「这一组全部」时写一行.

规则与先后见 ``aggregate/unmask_word.py``; 单部的判定 (``unmask_decisions``) 优先于这里. 只追加: 改判时新起一行, 旧行补 ``superseded_at``
与 ``superseded_by`` (新行 id, 撤销记 0); ``superseded_at`` 为空的是当前判定. 刮削与离线重审读当前判定套进还原, 不改 ``metadata.raw``.
"""

from datetime import UTC, datetime

from sqlalchemy import Index, text
from sqlmodel import Field, SQLModel

from ..enums import UnmaskDecisionAction


def _utcnow() -> datetime:
    return datetime.now(UTC)


class UnmaskWordDecision(SQLModel, table=True):
    __tablename__ = "unmask_word_decisions"  # type: ignore[assignment]
    __table_args__ = (
        # 一个键至多一条当前判定.
        Index("uq_unmask_word_decisions_current", "word_key", unique=True, sqlite_where=text("superseded_at IS NULL")),
    )

    id: int | None = Field(default=None, primary_key=True)
    word_key: str = Field(index=True)
    """候选整词排序后以 ``/`` 相连 (``aggregate/unmask_word.word_key``)."""
    action: UnmaskDecisionAction
    """``fill`` 填某个候选整词 / ``keep_masked`` 保留打码."""
    word: str | None = None
    """只在 ``action=fill`` 时有值: 选定的整词 (各处按自己的候选填对应的字)."""
    decided_by: str = "user"
    note: str | None = None
    code_version: str = ""
    created_at: datetime = Field(default_factory=_utcnow)
    superseded_at: datetime | None = Field(default=None, index=True)
    superseded_by: int | None = None
    """取代它的新行 id; 撤销 (回到大模型判定) 为 0."""
