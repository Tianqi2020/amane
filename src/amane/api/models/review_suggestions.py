from pydantic import BaseModel, ConfigDict, Field

from ...db.models import ReviewSuggestionKind

__all__ = [
    "ReviewSuggestionAskResponse",
    "ReviewSuggestionBatchConfirmRequest",
    "ReviewSuggestionBatchConfirmResponse",
    "ReviewSuggestionBatchList",
    "ReviewSuggestionItem",
    "ReviewSuggestionKind",
    "ReviewSuggestionPick",
]


class ReviewSuggestionAskResponse(BaseModel):
    asked: int
    """这次问了大模型的待审行数."""
    suggested: int
    """得到建议 (大模型给出了结论) 的条数."""
    failed: int
    """请求失败 / 答复无法解析的条数."""
    unavailable: bool = False
    """没配大模型 (或没启用): 什么也没问."""


class ReviewSuggestionItem(BaseModel):
    ref_id: int
    """待审行 id (共演记录 / 演员字段待审)."""
    subject: str
    choice: str
    """共演 ``adopt`` / ``reject``; 演员来源 ``same`` / ``other``."""
    confidence: float
    reason: str
    applies: bool
    """一键确认会执行它 (演员来源的 ``same`` 没有对应的批量动作, 仍逐条看)."""


class ReviewSuggestionBatchList(BaseModel):
    threshold: float
    total: int
    items: list[ReviewSuggestionItem]


class ReviewSuggestionPick(BaseModel):
    """(fork) 用户在清单上看到的一条建议."""

    model_config = ConfigDict(extra="forbid")

    ref_id: int
    choice: str


class ReviewSuggestionBatchConfirmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")  # (fork) 写错键名回 422, 不按「没给」执行

    items: list[ReviewSuggestionPick] = Field(
        min_length=1,
        description="只处理这些 (用户看到的清单项) 里仍是建议批量确认项、结论没变的待审行, 之后新出的建议不动",
    )


class ReviewSuggestionBatchConfirmResponse(BaseModel):
    done: list[int]
    failed: dict[int, str]
    skipped: list[int] = Field(default_factory=list)
    """(fork) 请求里点名但没处理的待审行 id: 已处理过或不再是建议批量确认项."""
