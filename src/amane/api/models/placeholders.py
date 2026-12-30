from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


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
    model_config = ConfigDict(extra="forbid")  # (fork) 写错键名回 422, 不按「没给」执行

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
    calibrated: list[str] = Field(
        default_factory=list, description="按数据自动校准过的图源 (主机|类别); 关了 scraping.placeholder_auto 时为空"
    )
    auto_verdicts: list[PlaceholderAutoVerdict] = Field(
        default_factory=list, description="自动裁决 (小图与同片别站封面比 dHash); mark=true 时已写进清单"
    )


class PlaceholderAutoVerdict(BaseModel):
    rule: str
    sha256: str
    url: str
    verdict: Literal["placeholder", "normal"]
    basis: str


class PlaceholderAutoUndoRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")  # (fork)

    rule: Literal["calibrated", "same_as_other_site", "shared_url"]
    seen: str = Field(description="(fork) ``GET auto-undo`` 给的清单版本; 之后清单变了返回 409")


class PlaceholderAutoUndoPreview(BaseModel):
    """(fork) 撤销这条规则会动多少."""

    verdicts: int
    rows: int
    seen: str


class PlaceholderAutoUndoResponse(BaseModel):
    reverted_verdicts: int = Field(description="从裁决表移回待审清单的条数")
    unmarked_rows: int = Field(description="去掉占位标记的资源行数")
