"""合集识别 (fork) 的详情与修改接口模型; 与列表徽标分开, 因为它要用列表条目, 列表条目又带徽标."""

from enum import StrEnum

from pydantic import BaseModel, Field

from ...compilation.kinds import CompilationKind, LinkBasis, LinkLevel, SoundPhase
from .compilations import CompilationBadge
from .metadata import MetadataListItem


class SoundSpan(BaseModel):
    """声纹对上的一段, 单位秒."""

    start: int = Field(description="合集里的起点")
    end: int = Field(description="合集里的终点")
    source_start: int = Field(description="原片里的起点")


class CompilationLinkItem(BaseModel):
    """一条收录关系里对方的那一部."""

    key: str = Field(description="修改这条关系时传回的标识")
    number: str = Field(description="番号; 只知道片名时为空")
    title: str = Field(description="不在库里时显示的片名, 可能为空")
    kind: CompilationKind | None = Field(default=None, description="合集的种类; 收录名单里的条目与不知道种类的为空")
    level: LinkLevel
    bases: list[LinkBasis] = Field(description="依据")
    spans: list[SoundSpan] = Field(default_factory=list)
    unheard: bool = Field(default=False, description="两部的声纹都有, 却没有对上")
    movie: MetadataListItem | None = Field(default=None, description="库里的条目; 不在库里为空")


class MovieCompilationDetail(BaseModel):
    badge: CompilationBadge | None = Field(description="这部片是合集时的概况")
    sources: list[CompilationLinkItem] = Field(description="它收录的")
    candidates: list[CompilationLinkItem] = Field(description="可能收录的: 只有一部分条件吻合, 不计入部数")
    removed: list[CompilationLinkItem] = Field(description="用户去掉的")
    containers: list[CompilationLinkItem] = Field(description="收录了它的合集")
    listening: bool = Field(default=False, description="用户要求用声纹重新核对, 还没做完")


class LinkDecision(StrEnum):
    KEEP = "keep"
    """确认这一条, 或手动添加."""
    REMOVE = "remove"
    CLEAR = "clear"
    """撤销之前的决定."""


class CompilationLinkEdit(BaseModel):
    source: str = Field(min_length=1, max_length=300, description="番号, 或已有条目的 ``key``")
    decision: LinkDecision


class CompilationStatus(BaseModel):
    enabled: bool
    kinds: dict[str, int] = Field(description="各种合集的部数")
    works: int = Field(description="已知收录关系的 avbase 作品数")
    pending: int = Field(description="上次补查没查完的条数")
    last_run: str | None = Field(description="上次重算的时间")


class CompilationSoundFailure(BaseModel):
    """(fork, Q422) 取不出声纹的一个文件."""

    number: str = Field(description="番号 (比对用的键)")
    part: int
    reason: str
    tried_at: str


class CompilationSoundStatus(BaseModel):
    """声纹现在做到哪."""

    phase: SoundPhase
    number: str | None = Field(description="正在取或正在比的影片")
    films: int = Field(description="取过声纹的影片数")
    size: int = Field(description="声纹占多少字节")
    waiting: int = Field(description="片库里现有的影片还要取几个文件")
    asked: int = Field(description="用户要求核对、还没做完的合集数")
    failed: list[CompilationSoundFailure] = Field(default_factory=list, description="取不出声纹的文件与原因")


class CompilationSyncResponse(BaseModel):
    task_id: int = Field(description="提交的 COMPILATION_SYNC 任务 id")
