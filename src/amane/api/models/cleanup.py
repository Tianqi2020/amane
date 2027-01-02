"""清理清单的读模型: 面板只读, 删除仍经任务提交."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field

from ...library import (
    IMAGE_TRASH_LIST_LIMIT,
    FootprintNoticeKind,
    InventoryEntryKind,
    InventoryReason,
    RestoreItem,
    RestoreResult,
)


class InventoryNodeResponse(BaseModel):
    """树节点. ``path`` 库内为相对路径, 库外为绝对路径, 一律 `/` 分隔; 子节点按需再取."""

    path: str
    name: str
    kind: InventoryEntryKind
    reason: InventoryReason | None = None
    """仅条目节点有; 容器目录为 None."""
    size: int | None = None
    hardlink: bool = False
    entry_count: int
    """子树内的条目数."""
    entry_bytes: int
    """子树内的条目大小, 同 inode 只算一次."""
    will_be_empty: bool = False
    """清单条目全部删除后该目录是否会空 (含子目录递归)."""
    noise: bool = False
    """系统与同步工具的产物 (`InventoryEntry.noise`); 面板默认折叠这一类, 由用户展开核对."""
    has_children: bool = False
    children: list[InventoryNodeResponse] | None = None


class InventoryNodePage(BaseModel):
    """一个目录的子节点切片. 面板只渲染 ``items``, 滚到底再按 ``offset`` 取下一页."""

    path: str
    """本页展开的目录: 库内相对路径, 库外为绝对路径, 一律 `/` 分隔, 空串为库根."""
    items: list[InventoryNodeResponse]
    total: int
    """该目录的子节点总数, 与 ``items`` 的长度无关."""
    offset: int
    limit: int
    entry_count: int
    """该目录子树内的条目总数; 面板据此算选中量, 而不是把已加载的条目加起来."""
    entry_bytes: int


class InventorySummaryResponse(BaseModel):
    """面板入口: 状态与范围. ``exists`` 为假时其余字段无意义; 节点一律经分页接口另取."""

    exists: bool
    inventory_id: str | None = None
    created_at: datetime | None = None
    scope_path: str | None = None
    """非空表示本次清单只覆盖该子目录, 面板据此标注范围."""
    truncated: bool = False
    dropped: int = 0
    """触顶后未纳入清单的候选数; 截断时面板据此提示还有多少没看到."""
    skipped_dirs: int = 0
    skipped_files: int = 0
    blocked_dirs: int = 0
    """判定为候选但因子树里有无法识别的文件而未登记的目录数, 与「读不到」的 skipped 分开计."""
    scan_running: bool = False
    """该库是否有扫描无效文件任务在跑, 避免重复触发."""
    scan_held: bool = False
    """(fork) 扫描只是排着队、现在认领不了."""
    last_scan_error: str | None = None
    """最近一次扫描的失败原因; 面板在无清单时据此显示错误."""


class TrashSummaryResponse(BaseModel):
    """回收目录历史内容: 展开即产出清单, 面板套用同一套审查与删除."""

    exists: bool
    inventory_id: str | None = None
    path: str | None = None
    """要展开的目录 (清单库根下的回收目录), 交给分页接口."""
    truncated: bool = False
    dropped: int = 0


class SelectionRequest(BaseModel):
    """由选中的媒体文件展开显式来源清单."""

    media_file_ids: list[int] = Field(min_length=1, max_length=1000, description="选中的媒体文件 ID; 必须属于该库")
    include_work_dir: bool = Field(
        default=False, description="连同作品文件夹一起删除; 仅在该目录只含这一条媒体索引且不是库根时提供"
    )


class SelectionNoticeResponse(BaseModel):
    """展开时未能纳入清单的项. 面板按 ``kind`` 用界面语言给出文案, 因此服务端不带文案."""

    kind: FootprintNoticeKind
    path: str | None = None
    """涉及的路径: 库内为相对路径, 库外为绝对路径, 与清单节点同一约定."""
    count: int | None = None
    detail: str | None = None
    """原因: 模板解析失败时是解析器给出的, 作品目录共用时是不独占的原因."""


class SelectionSummaryResponse(BaseModel):
    """展开结果. 条目自库根展开 (库外产物挂在根下), 面板按分页接口读取."""

    exists: bool
    inventory_id: str | None = None
    notices: list[SelectionNoticeResponse] = []
    """未能纳入的部分与原因 (例如作品目录不满足整目录删除的条件)."""
    truncated: bool = False
    dropped: int = 0


class ImageTrashRestoreRequest(BaseModel):
    """还原请求: 条目取自列表接口, 一个请求共用一个还原批次."""

    items: list[RestoreItem] = Field(min_length=1, max_length=IMAGE_TRASH_LIST_LIMIT)


class ImageTrashSummaryResponse(BaseModel):
    """(fork) 回收站里现有的批次数与占用."""

    batches: int
    bytes: int
    names: list[str]
    """这些批次的名字; 清空时原样传回, 只清确认框里列出过的."""
    listed_bytes: int
    """名单里一次清得掉的那部分 (超过清理接口的批次上限时只算前面那些) 的占用."""
    root_missing: bool = False
    """片库目录现在打不开, 上面的数量与占用没有统计 (全为 0, 不代表回收站是空的)."""


class TrashPurgeRequest(BaseModel):
    """永久清理回收站里的批次: 指定批次名, 或按设置清理到期 / 超容量的删除批次."""

    batches: list[str] = Field(default_factory=list, max_length=IMAGE_TRASH_LIST_LIMIT)
    """要永久清理的批次名 (取自列表或占用接口)."""
    expired: bool = False
    """按「回收站」设置 (保留天数、容量上限) 清理删除批次."""


class TrashPurgeResponse(BaseModel):
    batches: int
    """清理掉的批次数."""
    bytes: int
    failed: list[str]
    kept: int = 0
    """(fork) 按批次名清理时, 回收站里没列在请求里、因此没动的批次数."""


class ImageTrashRestoreResponse(BaseModel):
    results: list[RestoreResult]
    restored: int
    missing: int
    failed: int
