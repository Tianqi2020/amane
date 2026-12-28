"""同步用到的几个类型, 以及「用户批准的决定 → 要写账号的动作」(纯函数).

同步不再按规则自动写 (用户 12-28): 账号与本地不一致的地方列成差异 (``javlibrary_sync.diffs``), 用户决定后
云端写入排进待办 (``javlibrary_decisions``), 同步任务只执行这些.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class StateKind(StrEnum):
    """站点上的三个状态. 同步只写前两个; ``WANTED`` (我想要) 只由「加入下载」的单部写入 (``javlibrary_sync.want``) 使用,
    值同 ``gateway.FAVORITE_TYPE`` 里的键 (``subscribed``)."""

    OWNED = "owned"
    WATCHED = "watched"
    WANTED = "subscribed"


@dataclass(frozen=True, slots=True)
class LibraryFilm:
    """片库里一个番号 (同号多个条目合并)."""

    number: str
    discarded: bool
    video_code: str | None = None
    """库里已记着的 JavLibrary 站内编号 (来自该站快照的详情页地址); 没有为 ``None``."""
    metadata_id: int | None = None
    has_video: bool = False
    """任一条目有在库视频."""
    on_cloud115: bool = False
    """115 盘点索引里有这个番号的视频或压缩包."""
    title: str | None = None

    @property
    def owned(self) -> bool:
        """拥有 (用户 12-28): 有在库视频, 或有资料且 115 上有云端数据. 只有资料不算; 弃置标记不参与判定."""
        return self.has_video or self.on_cloud115


@dataclass(frozen=True, slots=True)
class Action:
    number: str
    """规范化番号 (``number_key``)."""
    kind: StateKind
    add: bool
    decision_ids: tuple[int, ...]
    """要记结果的决定: 同一写入可能被批准了不止一次 (一部片落在两类里, 或重复提交), 只写一次, 一起记."""
