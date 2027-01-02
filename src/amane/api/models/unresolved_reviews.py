from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from ...compilation.kinds import OverlapRelation
from ...compilation.placement import DiscardProblem
from ...db.models import FacetKind, ImageReviewKind, ImageReviewResolution, ImageReviewStatus, UnresolvedKind
from ...handlers.organize_preflight import OrganizeGate
from ...organize.duplicates import DuplicateVersion


class UnresolvedItemResponse(BaseModel):
    kind: UnresolvedKind
    detail: str
    tab: str
    """处理入口: 审核页的标签键 (nfo / facetDedup / costars / unmask / images / unresolved)."""
    ref_id: int | None = None
    """对应审核行的 id, 跳转后定位到这一条."""
    subject: str | None = None
    split: bool = False
    """(fork) 演员「可能混了两个人」的待审: 操作是拆开 / 就是一个人."""
    alias_review: bool = False
    """(fork) 演员按别名认的片的待审: 操作是保留 / 不是她的."""
    after_release: bool = False
    """放行之后才出现的未决项 (不在放行快照里), 有它整理就照样被搁置."""


class UnresolvedReleaseState(StrEnum):
    NONE = "none"
    """没放行过: 有未决项就挡落盘."""
    RELEASED = "released"
    """已人工放行: 当前未决项都在放行快照里, 整理不会被搁置."""
    REOPENED = "reopened"
    """放行过, 但放行后出现了新的未决项, 照样挡落盘 (可以再放行一次)."""


class UnresolvedReleaseFilter(StrEnum):
    BLOCKED = "blocked"
    RELEASED = "released"


class UnresolvedFilm(BaseModel):
    metadata_id: int
    number: str
    title: str | None
    items: list[UnresolvedItemResponse]
    release: UnresolvedReleaseState = UnresolvedReleaseState.NONE
    release_note: str = ""
    released_at: datetime | None = None


class UnresolvedGateHit(BaseModel):
    """待审项以外的门拦下的一个文件."""

    gate: OrganizeGate
    metadata_id: int
    media_file_id: int
    number: str
    path: str
    folder: str | None = None
    series: str | None = None
    detail: str = ""
    version: DuplicateVersion | None = None
    """``version_mismatch``: 片源文件夹定的版本."""
    name_version: DuplicateVersion | None = None
    """``version_mismatch``: 文件名写的版本."""


class UnresolvedNonBlocking(BaseModel):
    """不挡整理的「写法或同一人」待审, 以及落盘后再合并会标成过期要重写 NFO 的影片."""

    reviews: int
    by_kind: dict[FacetKind, int]
    films: int
    film_numbers: list[str]
    """按番号排序, 全部列出."""


class UnresolvedCountResponse(BaseModel):
    blocked_films: int = Field(description="有未决项且没被放行的影片数 (标签徽标用, 不跑落盘前推演)")


class UnresolvedDiscardFilm(BaseModel):
    """(fork) 下次整理会移进或移出待弃置的一个文件."""

    metadata_id: int
    number: str
    path: str
    relation: OverlapRelation | None = None
    """移进时: 最强的一条依据里的关系 (从这部片看)."""
    other_number: str | None = None
    """移进时: 包含它的那一部."""
    home: str | None = None
    """移回时: 目标库的根目录; 为空表示找不到原来的媒体库, 会留在原处."""


class UnresolvedDiscard(BaseModel):
    """(fork) 待弃置的进出; 一部片有几个文件就有几条."""

    entering: list[UnresolvedDiscardFilm]
    leaving: list[UnresolvedDiscardFilm]
    """按媒体库记录推算, 不看磁盘; 实际以整理时为准."""
    problem: DiscardProblem | None = None
    """出错或整理会拒绝时上面两项没有算; ``mapping_timeout`` 时照常列出, 但可能不准."""
    problem_libraries: list[str] = Field(default_factory=list)
    """``library_in_use`` 时: 这些媒体库."""


class UnresolvedSummaryResponse(BaseModel):
    blocked_films: int
    """有未决项、整理时会被搁置的影片数 (已人工放行的不算)."""
    released_films: int = 0
    """有未决项、但已人工放行的影片数."""
    ready_films: int
    """有还没整理过的文件、整理时哪一道门都不会拦的影片数 (可以落盘)."""
    pending_films: int = 0
    """有还没整理过的文件的影片数, 等于 ``ready_films + held_back_films``."""
    held_back_films: int = 0
    """其中整理时会被拦的 (待审项或别的门, 一部只算一次)."""
    gate_films: dict[OrganizeGate, int] = Field(default_factory=dict)
    """待审项以外的各道门影响的影片数; 一部片可能同时属于几类."""
    gate_hits: list[UnresolvedGateHit] = Field(default_factory=list)
    nonblocking: UnresolvedNonBlocking | None = None
    by_kind: dict[UnresolvedKind, int]
    """各类未决项影响的影片数."""
    gate_kinds: list[UnresolvedKind]
    """当前会挡落盘的类别 (全部减去 ``nfo.gate_disabled_kinds``); 汇总与列表只算这些."""
    discard: UnresolvedDiscard | None = None
    """(fork) 两个待弃置文件夹都没设时为空."""


class UnresolvedListResponse(BaseModel):
    summary: UnresolvedSummaryResponse
    films: list[UnresolvedFilm]
    total: int


class UnresolvedReleaseRequest(BaseModel):
    metadata_ids: list[int] = Field(min_length=1, max_length=2000)
    note: str = Field(default="", max_length=200)


class UnresolvedReleaseResponse(BaseModel):
    released: list[int]
    skipped: list[int]
    """没有未决项 (现在就不挡) 或不存在的影片, 没记放行."""


class UnresolvedUnreleaseResponse(BaseModel):
    metadata_id: int


class UnresolvedRequeueRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")  # (fork) 写错键名回 422, 不按「没给」执行

    media_file_ids: list[int] | None = Field(
        default=None,
        description="真排时必填: 预演里数到的文件 (用户在确认框里看到的那一批), 之后才放行的不动",
    )


class UnresolvedRequeueResponse(BaseModel):
    queued_files: int
    """新排进整理队列的文件数 (已被排队中的整理覆盖的不算); ``dry_run`` 时是会排的文件数 (没扣除已在排队的)."""
    films: int = 0
    """涉及的影片数 (只在 ``dry_run`` 时给)."""
    media_file_ids: list[int] = Field(default_factory=list)
    """(fork) 会排的文件 (只在 ``dry_run`` 时给); 真排时原样带回."""
    dry_run: bool = False
    organize_held: bool
    """整理现在搁置着 (worker 暂停或 held_types 含 organize): 排进去的任务要到任务页放行才会跑."""


class ImageCandidate(BaseModel):
    url: str
    site: str
    role: str
    """``primary`` 主选封面 / ``other`` 别的站的封面 / ``local`` 本地已有的图 (url 是路径)."""
    width: int | None = None
    height: int | None = None
    distance: int | None = None
    """与主选封面的哈希距离 (0 ~ 64, 越大越不像)."""


class ImageReviewItem(BaseModel):
    id: int
    metadata_id: int
    number: str
    title: str | None
    kind: ImageReviewKind
    status: ImageReviewStatus
    resolution: ImageReviewResolution | None
    reason: str
    candidates: list[ImageCandidate]
    chosen_url: str | None
    note: str
    updated_at: datetime


class ImageReviewListResponse(BaseModel):
    items: list[ImageReviewItem]
    total: int


class ImageGroupCandidate(ImageCandidate):
    review_id: int
    """候选出自的审核行 (本地图经 ``/images/{review_id}/local`` 由后端只读返回)."""


class ImageGroupIssue(BaseModel):
    """一部片的一条封面问题 (一行审核)."""

    id: int
    kind: ImageReviewKind
    status: ImageReviewStatus
    resolution: ImageReviewResolution | None
    reason: str
    note: str


class ImageReviewGroup(BaseModel):
    """同一部片的封面待审合成的一张卡: 全部问题与全部候选 (主选、各站、本地, 同一张图只列一次)."""

    metadata_id: int
    number: str
    title: str | None
    status: ImageReviewStatus
    """``pending``: 还有待审的问题; ``resolved``: 都已结案."""
    issues: list[ImageGroupIssue]
    candidates: list[ImageGroupCandidate]
    rejudge_undoable: bool
    """这部片有还没撤销的重审改动: 可整组恢复待审 (``/reviews/rejudge-log/undo-film``)."""
    updated_at: datetime


class ImageReviewGroupListResponse(BaseModel):
    items: list[ImageReviewGroup]
    total: int
    """片数 (不是审核行数)."""


class ImageReviewAction(StrEnum):
    CHOOSE = "choose"
    """用选中的一张作封面 (封面字段随之锁定, 从旧封面裁出的海报一并清掉, 整理时从新封面重裁); 「与已有图片不同」里就是「用新图」."""
    KEEP = "keep"
    """保持现状 (封面和海报都不动), 结案; 「与已有图片不同」不适用, 要选「用新图」或「保留本地图」."""
    KEEP_LOCAL = "keep_local"
    """只用于「与已有图片不同」: 保留本地图, 整理这部片时按「保留已有图片」处理 (不替换本地图), 结案."""


class ImageReviewResolveRequest(BaseModel):
    action: ImageReviewAction
    url: str | None = None
    """``choose`` 时必填: 候选里的网址."""


class ImageReviewResolveResponse(BaseModel):
    id: int
    status: ImageReviewStatus
    resolution: ImageReviewResolution | None


class ImageGroupResolveResponse(BaseModel):
    metadata_id: int
    resolved: list[int]
    """这次结案的审核行编号 (这部片所有待审行)."""


class ActorFieldResolveResponse(BaseModel):
    id: int
    status: str
    batch_id: str | None = None  # (fork) 拆分的纠正批次号, 撤销用
