"""(fork) 弃置钥匙表的接口模型."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field, SecretStr

from ...config.manager import DiscardPackKind


class DiscardKeyInfo(BaseModel):
    id: str
    added_at: str
    current_for: list[DiscardPackKind] = Field(default_factory=list, description="现在打包用这把钥匙的种类")
    pack_kinds: list[DiscardPackKind] = Field(default_factory=list, description="包登记里哪几种包在用它")
    packs: int = Field(default=0, description="还有多少个包在用它 (按包登记; 删掉弃置片数据后仍计)")


class DiscardKeyList(BaseModel):
    items: list[DiscardKeyInfo] = Field(default_factory=list)


class DiscardPackInfo(BaseModel):
    id: int
    number: str
    variant: str
    kind: DiscardPackKind
    path: str
    written_at: datetime
    state: str
    retired_at: datetime | None = None


class DiscardPackList(BaseModel):
    items: list[DiscardPackInfo] = Field(default_factory=list)


class DiscardRetireRequest(BaseModel):
    pack_ids: list[int] = Field(default_factory=list, description="要退役的包登记 id; ``all`` 为真时忽略")
    all: bool = Field(default=False, description="这把钥匙的全部未退役包")
    confirm: int = Field(description="要退役的包数; 对不上时 409")


class DiscardRetireResponse(BaseModel):
    retired: int


class DiscardKeyExportRequest(BaseModel):
    master_key: SecretStr = Field(description="主密钥 (Vaultwarden 里生成的长随机密码); 不保存")


class DiscardKeyImportRequest(BaseModel):
    master_key: SecretStr = Field(description="导出时用的主密钥")
    file_base64: str = Field(max_length=16 * 1024 * 1024, description="导出的 rar 文件内容 (base64)")


class DiscardKeyImportResponse(BaseModel):
    keys_added: int
    packs_added: int
