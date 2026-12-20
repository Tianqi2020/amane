"""名称中文版 (fork 自有; 业务见 ``amane.localized_names``).

原名 (演员展示名、系列 / 片商 / 厂牌名、片名) 是第一层与查找键, 这里只存它的中文版, 一行一个「种类 + 原名 + 目标变体」,
原名改了就是另一行 (旧行留着不用). 只是显示与写 NFO 的第二个选项: 刮削、查重、映射、补全等一切按名字查找的地方都不读这张表.
每次值变化另在 ``lineage.db`` 的 ``localized_name_records`` 追加一行留痕.
"""

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import JSON, Column, UniqueConstraint
from sqlmodel import Field, SQLModel

from ..enums import NameKind


def _utcnow() -> datetime:
    return datetime.now(UTC)


class NameOrigin(StrEnum):
    """中文版从哪来; 取值顺序 手动 > 公认 > 字形 > 机翻, 高的不被低的覆盖."""

    MANUAL = "manual"
    RECOGNIZED = "recognized"
    """至少两个独立来源给出同一个中文名 (``evidence.sources``)."""
    RULE = "rule"
    """不含假名的名字按字形转成中文字形, 或去掉括号里的假名读音."""
    MACHINE = "machine"


class LocalizedNameStatus(StrEnum):
    OK = "ok"
    FAILED = "failed"
    """机翻没拿到可用译文; 显示与 NFO 退回原名, 下次生成重试."""


ORIGIN_RANK: dict[NameOrigin, int] = {
    NameOrigin.MANUAL: 3,
    NameOrigin.RECOGNIZED: 2,
    NameOrigin.RULE: 1,
    NameOrigin.MACHINE: 0,
}


class LocalizedName(SQLModel, table=True):
    __tablename__ = "localized_names"  # type: ignore[assignment]
    __table_args__ = (UniqueConstraint("kind", "source_key", "target", name="uq_localized_names_key"),)

    id: int | None = Field(default=None, primary_key=True)
    kind: NameKind = Field(index=True)
    source_key: str
    """原名的摘要 (``localized_names.keys.source_key``); 片名长, 统一按摘要定位."""
    source_text: str
    target: str
    """目标变体 (``Language`` 的 zh_cn / zh_tw)."""
    value: str | None = None
    origin: NameOrigin
    status: LocalizedNameStatus = Field(default=LocalizedNameStatus.OK)
    evidence: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    """依据: 公认的各来源取值、机翻的模型与提示词摘要、失败原因."""
    attempts: int = 0
    updated_at: datetime = Field(default_factory=_utcnow)
