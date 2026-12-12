from typing import Literal

from pydantic import BaseModel, Field


class SuspectedPlaceholder(BaseModel):
    url: str
    kind: str | None = Field(default=None, description="图片类别: cover / poster / fanart / actor / other")
    size: int
    sha256: str
    seen_at: str
    reason: str = Field(
        description=(
            "min_bytes (小于类别下限, 未采用) / ratio (重下时远小于旧文件, 未替换) / "
            "uncalibrated_small (未校准主机的小图, 已照常采用, 请裁决) / shared_hash (同一哈希出现在不同番号 / 演员名下, 线索)"
        )
    )
    old_size: int | None = None


class ConfirmedHash(BaseModel):
    sha256: str
    at: str
    url: str | None = None
    size: int | None = Field(default=None, description="确认时疑似项的字节数 (HEAD 只拿到长度时判断用)")


class PlaceholderReview(BaseModel):
    suspects: list[SuspectedPlaceholder]
    confirmed_placeholder: list[ConfirmedHash]
    confirmed_normal: list[ConfirmedHash]


class PlaceholderVerdictRequest(BaseModel):
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    verdict: Literal["placeholder", "normal"] = Field(
        description="placeholder: 之后按占位图处理 (不采用、已存的行当作没有); normal: 白名单, 之后不再算疑似"
    )


class PlaceholderVerdictResponse(BaseModel):
    removed_suspects: int


class PlaceholderScanRequest(BaseModel):
    mark: bool = Field(default=False, description="为真才打标记 / 记进待审清单; 默认只出清单")


class PlaceholderUsage(BaseModel):
    kind: str
    field: str
    number: str | None = None
    actor: str | None = None


class PlaceholderScanHit(BaseModel):
    url: str
    why: str = Field(
        description="known_placeholder (哈希命中占位表) / min_bytes (小于所属类别的下限, 疑似) / shared_hash (同一哈希用在不同番号 / 演员名下, 线索)"
    )
    kind: str | None = None
    size: int | None = None
    sha256: str | None = None
    usages: list[PlaceholderUsage]
    marked: bool = False


class PlaceholderScanResponse(BaseModel):
    scanned: int
    placeholders: list[PlaceholderScanHit]
    suspects: list[PlaceholderScanHit]
    shared_hash: list[PlaceholderScanHit] = Field(
        description="同一哈希出现在不同番号 / 演员名下的行 (占位图的典型特征, 待审线索)"
    )
    truncated: bool = Field(description="清单超过 500 条时只返回前 500 条")
