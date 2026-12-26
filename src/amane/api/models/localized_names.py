"""名称中文版的接口模型 (fork; 业务见 ``amane.localized_names``)."""

from pydantic import BaseModel, ConfigDict, Field

from ...db.localized_name_models import LocalizedNameStatus, NameOrigin
from ...enums import NameKind

__all__ = [
    "LocalizedNameGenerateRequest",
    "LocalizedNameItem",
    "LocalizedNameKindStats",
    "LocalizedNameLookupRequest",
    "LocalizedNameManualRequest",
    "LocalizedNameMap",
    "LocalizedNameStats",
]


class LocalizedNameItem(BaseModel):
    value: str | None
    """中文版; 机翻失败时为空 (界面退回原名)."""
    origin: NameOrigin
    status: LocalizedNameStatus


class LocalizedNameMap(BaseModel):
    target: str
    items: dict[NameKind, dict[str, LocalizedNameItem]] = Field(default_factory=dict)
    """种类 -> 原名 -> 中文版."""


class LocalizedNameLookupRequest(BaseModel):
    kind: NameKind
    names: list[str] = Field(max_length=500)


class LocalizedNameManualRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")  # (fork) 写错键名回 422, 不按「没给」执行

    kind: NameKind
    name: str = Field(min_length=1, description="原名")
    value: str | None = Field(default=None, description="手动中文版; 为空表示撤销手动, 按规则重新生成")


class LocalizedNameGenerateRequest(BaseModel):
    kinds: list[NameKind] = Field(default_factory=list)
    machine: bool = Field(default=True, description="连同机翻一起跑 (跑满设置里的时限就停)")


class LocalizedNameKindStats(BaseModel):
    names: int
    """现在用着的原名数."""
    counts: dict[str, int] = Field(default_factory=dict)
    """来历 (manual / recognized / rule / machine / failed) -> 个数."""


class LocalizedNameStats(BaseModel):
    enabled: bool
    target: str
    kinds: dict[NameKind, LocalizedNameKindStats] = Field(default_factory=dict)
