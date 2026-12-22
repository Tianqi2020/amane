"""(fork) 「暂停处理」标记的接口模型."""

from datetime import datetime

from pydantic import BaseModel, Field, field_validator

from ...db.holds import HoldListState, HoldReason


class ProcessingHoldItem(BaseModel):
    id: int
    number: str
    reason: HoldReason
    note: str | None = None
    created_at: datetime
    released_at: datetime | None = None
    release_basis: str | None = None


class ProcessingHoldList(BaseModel):
    state: HoldListState = Field(description="清单是否就绪; 未就绪时 115 / 论坛下载不执行")
    import_error: str | None = Field(
        default=None, description="启动时清单文件没能导入的原因; 有值时刮削、整理等会停下报错"
    )
    items: list[ProcessingHoldItem]


class ProcessingHoldAddRequest(BaseModel):
    numbers: list[str] = Field(min_length=1, max_length=2000, description="番号; 片库里没有的也收")
    reason: HoldReason = HoldReason.AGE_UNVERIFIED
    note: str | None = Field(default=None, max_length=500)


class ProcessingHoldAddResponse(BaseModel):
    added: int = Field(description="新加的条数; 已有没解除的同号跳过")


class ProcessingHoldReleaseRequest(BaseModel):
    basis: str = Field(min_length=1, max_length=2000, description="核实依据, 必填")

    @field_validator("basis")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("必须填写核实依据")
        return value.strip()
