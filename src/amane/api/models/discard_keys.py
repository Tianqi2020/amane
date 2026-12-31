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
    state: str = Field(
        description="active / writing 正在写 / replaced 同一位置换钥匙重写过 / restore_pending 缓存待补还原"
    )
    retired_at: datetime | None = None
    size: int | None = Field(default=None, description="字节数")
    sha1: str | None = Field(default=None, description="大写十六进制; 旧包没有")
    remote_id: str | None = Field(default=None, description="115 上的文件 id, 上传后才有")
    remote_path: str | None = Field(default=None, description="115 上的完整路径, 上传后才有")
    uploaded_at: datetime | None = Field(default=None, description="上传到 115 并核对完的时间")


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


class DiscardKeysSavedRequest(BaseModel):
    """(fork) 导出的文件存好了."""

    key_ids: list[str] = Field(max_length=1000, description="导出响应头 X-Amane-Key-Ids 里的钥匙编号")


class DiscardKeyImportRequest(BaseModel):
    master_key: SecretStr = Field(description="导出时用的主密钥")
    file_base64: str = Field(max_length=16 * 1024 * 1024, description="导出的 rar 文件内容 (base64)")


class DiscardKeyImportResponse(BaseModel):
    keys_added: int
    packs_added: int
