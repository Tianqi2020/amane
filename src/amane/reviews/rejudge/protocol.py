"""冲突审核「重审」的公共类型: 类别、结果、判定与重审器协议.

重审 = 按现行规则把已有待审行重新判一遍, 只用库里已存的数据 (快照、原始记录、身份记录、NFO 读入记录、审核行自存的比对).
不联网、不调大模型、不碰整理: 离线判不了的行不动, 只计入「需重刮」或「需大模型」.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from ...config import HotSettings
    from ...db.repository import Repository


class RejudgeKind(StrEnum):
    NFO_FIELD = "nfo_field"
    """旧 NFO 字段冲突 (``nfo_field_reviews``)."""
    SERIES_FOLDER = "series_folder"
    DUPLICATE = "duplicate"
    IDENTITY = "identity"
    """视频身份: 片长不符与旧 NFO / 站级差别 (``identity_reviews``)."""
    FACET_DEDUP = "facet_dedup"
    """分类重名 (``facet_dedup_reviews``, 含 sougouwiki 与站点 id 核对来源)."""
    COSTAR = "costar"
    UNMASK = "unmask"
    IMAGE = "image"
    ACTOR_FIELD = "actor_field"
    UNRESOLVED = "unresolved"
    """落盘前确认: 按固定顺序组合调用上面各类 (只清待审行)."""


class RejudgeOutcome(StrEnum):
    AUTO = "auto"
    """按现行规则本来就会自动处理的 (可在审核页撤销)."""
    WITHDRAW = "withdraw"
    """按现行规则已不该待审: 撤回 (不删行, 写明原因)."""
    RETAG = "retag"
    """仍待审, 只改写理由 / 摘要."""
    KEEP = "keep"
    NEEDS_RESCRAPE = "needs_rescrape"
    """离线判不了, 要带缓存重刮才能判 (可选排队)."""
    NEEDS_MODEL = "needs_model"
    """离线判不了, 要大模型裁决 (本功能不调模型, 只计数)."""
    SKIPPED = "skipped"
    """行已不在待审 / 已被别人处理 / 无法读取."""


WRITING_OUTCOMES = frozenset({RejudgeOutcome.AUTO, RejudgeOutcome.WITHDRAW, RejudgeOutcome.RETAG})
"""执行时会写库 (并记日志) 的结果."""


@dataclass(frozen=True)
class RejudgeVerdict:
    """对一条待审行的只读判定 (``judge`` 不写库)."""

    row_id: int
    outcome: RejudgeOutcome
    subject: str
    """给人看的标识 (番号 / 名字组 / 演员名)."""
    reason: str
    detail: dict[str, Any] = field(default_factory=dict)
    """给 ``apply`` 用的判定细节 (JSON 可序列化); 样例里也带出."""
    snapshot: str = ""
    """判定时的行版本; ``apply`` 在写锁内核对, 不一致说明行已被改动, 跳过."""
    metadata_id: int | None = None
    """需重刮时重刮哪部 (``needs_rescrape`` 用)."""


@dataclass(frozen=True)
class RejudgeScope:
    """重审范围: 不给 ids 为该类全部待审行."""

    ids: Sequence[int] | None = None
    metadata_ids: Sequence[int] | None = None
    """只重审这些影片的待审行 (影片页 / 落盘前确认选中的影片); 没有影片列的类别 (分类重名等) 不在其内."""


@dataclass
class RejudgeContext:
    repo: Repository
    hot: HotSettings
    task_id: int | None = None
    sync_nfo: bool = False
    """合并后同步 NFO (会写库目录); 默认关, 重审绝不默认排 ``NFO_FIELD_SYNC``."""


@dataclass
class ApplyResult:
    applied: bool
    """是否真的写了 (False = 行已变 / 不适用, 计入 skipped_changed)."""
    log_ids: list[int] = field(default_factory=list)
    follow_ups: list[dict[str, Any]] = field(default_factory=list)


class Rejudger(Protocol):
    kind: RejudgeKind

    async def candidates(self, scope: RejudgeScope) -> list[int]:
        """待审行 id (升序)."""
        ...

    async def digest(self, scope: RejudgeScope) -> list[tuple[int, str]]:
        """待审行的 ``(id, 行版本)``: 只读行不做判定, 供执行接口轻量核对预估是否过期."""
        ...

    def group_of(self, row_id: int) -> str:
        """组合重审里这条行属于哪个子类别 (按子类别顺序现判现写); 普通类别恒为空串."""
        ...

    async def judge_all(self, ids: Sequence[int]) -> list[RejudgeVerdict]:
        """只读离线判定; 不写库、不联网."""
        ...

    async def apply(self, verdict: RejudgeVerdict, ctx: RejudgeContext) -> ApplyResult:
        """写锁内核对 ``verdict.snapshot`` 后落库并记日志; 行已变返回 ``ApplyResult(applied=False)``."""
        ...
