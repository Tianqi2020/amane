from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, Field

from ...db.models import DuplicateResolution, DuplicateReviewStatus
from ...organize.duplicates import ContentDifference, DuplicateVersion, NfoSummary, VersionSource


class DuplicateFileInfo(BaseModel):
    """重复审核里一份文件的详情, 取自文件行的当前值."""

    media_file_id: int
    path: str
    library_id: int
    library_name: str | None
    size: int | None
    definition: str | None
    video_width: int | None
    video_height: int | None
    duration: float | None
    has_subtitle: bool
    version: DuplicateVersion
    version_source: VersionSource
    cd: int | None
    nfo: NfoSummary | None
    """文件旁 Amane 写的 NFO 的摘要 (旧 NFO 不读); 没有或读不到为空. 只展示, 不参与重复判定."""
    created_at: datetime


class KeepBothNames(BaseModel):
    """选「两个都留」后两份的文件名."""

    original: str
    second: str


class DuplicateReviewItem(BaseModel):
    id: int
    metadata_id: int
    number: str
    title: str | None
    status: DuplicateReviewStatus
    resolution: DuplicateResolution | None
    path: str
    other_path: str
    """两份文件的路径快照; 文件行已删除时 (处理后移走) 仍可显示."""
    file: DuplicateFileInfo | None
    """本次整理被拦下的文件; 文件行已不在库里时为空."""
    other: DuplicateFileInfo | None
    """库里已有的文件; 文件行已不在库里时为空."""
    differences: list[ContentDifference]
    """两个文件内容上不符的项 (只看实测时长); 任一侧文件行已不在库里时为空."""
    looks_different: bool
    """内容明显不同, 可能是同番号的两部片."""
    web_runtimes: list[int]
    """判「内容不同」时参照的网上片长 (分钟, 只有网上资料; 同作品不同商品的片长也在内); 没判内容不同时为空."""
    product_differences: list[str]
    """两份 Amane 写的 NFO 里商品编号不同的元素名 (或 ``website``: 来源地址同站不同页)."""
    web_year: int | None
    """按网上资料推断的「分别录入」年份 (被拦文件吻合、已在库那份不吻合的商品的发行年); 推断不出为空."""
    created_at: datetime
    updated_at: datetime
    looks_same: bool = False
    """两份大小一字节不差且时长一致, 看起来是同一个文件."""
    keep_both_names: KeepBothNames | None = None
    """两份整理后会撞名时, 「两个都留」各叫什么; 只给待确认项."""


class DuplicateReviewListResponse(BaseModel):
    items: list[DuplicateReviewItem]
    total: int


class DuplicateAction(StrEnum):
    REPLACE = "replace"
    """库里已有的文件移入回收目录, 被拦下的文件继续整理."""
    KEEP_OLD = "keep_old"
    """被拦下的文件移入回收目录."""
    KEEP_BOTH = "keep_both"
    """两个都留, 被拦下的文件继续整理."""
    DIFFERENT_FILMS = "different_films"
    """两部都是真的, 分别录入: 被拦下的文件绑到同号的另一个条目 (没有就新建), 两个文件都重新刮削."""


class DuplicateResolveRequest(BaseModel):
    action: DuplicateAction
    year: int | None = Field(default=None, ge=1900, le=2100)
    """仅 ``different_films``: 被拦下的这部片的年份. 它旁边的旧 NFO 读不出年份时必须给, 否则 409; 给了就以它为准."""


class DuplicateResolveResponse(BaseModel):
    review: DuplicateReviewItem
    organize_task_ids: list[int]
    """放行后为被拦下的文件入队的整理任务; ``keep_old`` 与 ``different_films`` 时为空
    (后者的整理由刮削成功后的自动整理接上)."""
    scrape_task_ids: list[int] = []
    """``different_films`` 为两个文件入队的刮削任务; 其余动作为空."""
    organize_manual: bool = False
    """该放行后接着整理, 但所在库没开自动整理: 没有排整理, 要整理请用户自己发起 (Q130, 整理只由用户发起)."""


class DuplicateMismatchResponse(BaseModel):
    """409 的响应体: 原因与刷新后的待确认项."""

    detail: str
    review: DuplicateReviewItem
