"""(fork) 弃置钥匙表的接口模型."""

from __future__ import annotations

from pydantic import BaseModel, Field

from ...config.manager import DiscardPackKind


class DiscardKeyInfo(BaseModel):
    id: str
    added_at: str
    current_for: list[DiscardPackKind] = Field(default_factory=list, description="现在打包用这把钥匙的种类")
    pack_kinds: list[DiscardPackKind] = Field(default_factory=list, description="包登记里哪几种包在用它")
    packs: int = Field(default=0, description="还有多少个包在用它 (按包登记; 删掉弃置片数据后仍计)")


class DiscardKeyList(BaseModel):
    items: list[DiscardKeyInfo] = Field(default_factory=list)
