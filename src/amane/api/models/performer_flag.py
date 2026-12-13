"""变性/伪娘类演员标记 (fork) 的接口模型."""

from typing import Any

from pydantic import BaseModel, Field

from ...performer_flag.kinds import FlagLevel, PerformerCategory


class PerformerFlagBasis(BaseModel):
    source: str = Field(description="依据来源: dmm / av_somurie / nhpedia")
    text: str = Field(description="来源上的原文依据 (日文类目名、定义句片段、文章统计)")
    category: PerformerCategory = Field(description="按映射得到的类别")


class PerformerFlagInfo(BaseModel):
    """一部片或一位演员的标记. 只给出可能含 / 是变性/伪娘类演员的提示和依据, 不代表已核实."""

    level: FlagLevel = Field(description="确认 / 疑似 (仅影片) / 只同名")
    prompted: bool = Field(description="界面是否提示 (单名演员只同名时不提示)")
    categories: list[PerformerCategory] = Field(
        description="类别 (变性人 / 伪娘 / 女装男性 / 伪娘或女装男性 / 类别未知)"
    )
    category_conflict: bool = Field(description="几个来源给出的类别不一致")
    evidence: list[dict[str, Any]] = Field(description="依据: 来源条目与共同番号 / DMM 类目 / 作品 / 演员")
    category_bases: list[PerformerFlagBasis] = Field(description="类别依据的来源原文")


class PerformerFlagSourceStatus(BaseModel):
    source: str
    actors: int
    works: int
    last_success_at: str | None = None
    pages: dict[str, int] = Field(default_factory=dict, description="NHpedia 演员页队列: 状态 -> 页数")


class PerformerFlagStatus(BaseModel):
    enabled: bool
    sources: list[PerformerFlagSourceStatus]
    movie_flags: dict[str, int] = Field(description="影片标记数, 按等级")
    actor_flags: dict[str, int] = Field(description="演员标记数, 按等级")


class PerformerFlagSyncResponse(BaseModel):
    task_id: int = Field(description="提交的 PERFORMER_FLAG_SYNC 任务 id")
