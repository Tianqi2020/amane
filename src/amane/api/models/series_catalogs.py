from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from ...crawlers.series_facets import WorkFormat, WorkSource
from ...db.models import SeriesKindSource, SeriesWorkKind, SeriesWorkStatus
from ...db.repos.series_catalog_query import SeriesKindFilter
from .downloads import DownloadBrief


class SeriesCatalogSeries(BaseModel):
    """已关联清单的本地系列实体."""

    id: int
    name: str


class SeriesCatalogCounts(BaseModel):
    owned: int
    """有视频."""
    metadata_only: int
    """只有资料."""
    missing: int
    """没有; 不含来源已无的作品 (它们没法再刮削)."""
    new: int
    """上次刷新后新出现、用户还没标为已看的作品."""
    total: int
    """不含非正片."""
    limited: int
    """非正片的部数 (分割版、合集、重发、各种版本: FANZA 限定版、租赁版、蓝光版等), 不计入以上各项."""
    limited_kinds: dict[SeriesWorkKind, int] = Field(default_factory=dict)
    """``limited`` 按种类分开 (split / compilation / reissue / edition); 其它发行形态记作 edition."""
    unsure: int = 0
    """``total`` 里「拿不准」的部数: 规则判不了、暂按正片显示, 等大模型判定."""


SeriesImageStatus = Literal["cached", "not_found", "failed", "pending"]
"""作品图片的本地缓存状态: 已缓存 / 所有封面候选都确定没有 (占位图、4xx 等, 页面显示「未找到图片」) /
临时下载失败 (连接、超时、5xx 等, 隔一小时再试) / 还没下 (刷新清单时下)."""


class SeriesCatalogCover(BaseModel):
    """(fork) 总览海报模式里清单的一部代表作候选, 取图口径同 ``SeriesWorkItem`` 的封面与剧照字段."""

    number: str
    cover_url: str | None
    library_cover_url: str | None
    library_still_urls: list[str] = []
    image_status: SeriesImageStatus
    cover_local: str | None
    still_urls: list[str] = []


class SeriesCatalogFormats(BaseModel):
    """(fork) 清单里的画面形态 (2D / VR 同级, 都是正片) 与这次显示哪些; 没显示的不计入 ``counts``、新片提醒与「刮削缺的全部」."""

    counts: dict[WorkFormat, int]
    """各形态的正片部数 (清单只有非正片时按全部作品数), 只列出现过的形态; 两种以上时页面才出现形态按钮."""
    shown: list[WorkFormat]
    chosen: bool
    """用户为这个清单选过; 否则 ``shown`` 是部数最多的一种, 每次打开现算."""


class SeriesCatalogSources(BaseModel):
    """(fork) 清单作品出现在哪些网站的系列一览 (DMM / MGSTAGE) 与这次显示哪些; 没显示的不计入 ``counts``、新片提醒与「刮削缺的全部」."""

    counts: dict[WorkSource, int]
    """各网站的正片部数 (两站都有的作品两边都算), 只列出现过的网站; 两个以上时页面才出现来源按钮."""
    shown: list[WorkSource]
    chosen: bool
    """用户为这个清单选过; 否则 ``shown`` 是部数最多的一个, 每次打开现算."""


class SeriesCatalogItem(BaseModel):
    id: int
    dmm_series_id: str
    name: str
    """日文系列名."""
    series: list[SeriesCatalogSeries]
    counts: SeriesCatalogCounts
    refreshed_at: datetime | None
    error: str | None
    """最近一次刷新的错误; 成功则为空."""
    subscribed: bool
    subscribed_at: datetime | None
    covers: list[SeriesCatalogCover] = []
    """(fork) 代表作候选 (见 ``SeriesCatalogSummary.covers``), 页面按序取第一张横版图; 清单没有正片为空."""
    latest_covers: list[SeriesCatalogCover] = []
    """(fork) 关联的本地系列在片库里最新发行的至多 4 部 (新的在前); 有则封面用它们 (满 4 部可拼 2x2), 没有才用 ``covers``."""
    formats: SeriesCatalogFormats
    sources: SeriesCatalogSources
    mgstage_series: str | None
    """(fork) 同一系列在 MGStage 的检索键; 空为还没找到."""


class UnresolvedSeriesItem(BaseModel):
    """名下有影片、却未找到 DMM 系列 ID 的本地系列."""

    series: SeriesCatalogSeries
    error: str
    checked_at: datetime


class SeriesCatalogListResponse(BaseModel):
    items: list[SeriesCatalogItem]
    """当前页. 默认缺口 (没有的部数) 多的在前; ``sort`` / ``order`` 另指定."""
    total: int
    """满足全部筛选条件的清单数 (分页前)."""
    all_total: int
    """不筛选时的清单数 (用来区分「还没有清单」与「筛选后没有」)."""
    filtered_ids: list[int]
    """满足全部筛选条件的全部清单 id (跨页「选全部」用), 与 ``items`` 同序."""
    kind_counts: dict[SeriesKindFilter, int]
    """每个种类选项旁的数: 满足其它条件 (搜索 / 缺口 / 订阅 / 新片 / 出错) 且有该种类作品的清单数; 不受 ``kinds`` 影响."""
    unresolved: list[UnresolvedSeriesItem]


class SeriesWorkEdition(BaseModel):
    """作品的其它发行形态 (蓝光 / DOD / 限定套装等): 内容与基础作品相同, 只是包装或赠品不同."""

    number: str
    content_id: str | None
    title: str | None
    form: str
    """``bluray`` / ``dod`` / ``ec`` / ``limited`` / ``bonus`` / ``rental``."""


class SeriesWorkItem(BaseModel):
    id: int
    """作品 id, 用于手动改种类; ``unlisted`` 的作品不在清单里, 为 0."""
    number: str
    content_id: str | None
    title: str | None
    release: str | None
    """DMM 一览给的日期 (配信开始日)."""
    official_release: str | None = None
    """(fork) 官方资料库的实体发售日."""
    cover_url: str | None
    """来源给的封面网址 (下架片可能已换成占位图); 页面优先用 ``cover_local``."""
    metadata_id: int | None
    """片库里已有同号影片时它的 id (系列补全页点封面可进影片详情)."""
    library_cover_url: str | None
    """片库里那部影片的封面地址 (资源 / 外链地址, 前端按影片封面的方式显示); 有它时页面不用下面的缓存图."""
    library_release: str | None = None
    """(fork) 片库里那部影片自己的发行日."""
    sort_date: str | None = None
    """(fork) 按发售日排序用的日期: 清单日期与官方发售日差得远时是官方的."""
    library_still_urls: list[str] = []
    """(fork) 片库里那部影片的剧照地址 (同 ``library_cover_url`` 的取法); 封面不是横版时卡片拿第一张顶替."""
    image_status: SeriesImageStatus
    cover_local: str | None
    """缓存到本地的封面 (本接口下的 ``/images/{番号}/{文件名}``); 还没缓存或没找到为 None."""
    still_urls: list[str]
    """缓存到本地的剧照, 按序号."""
    actors: list[str]
    status: SeriesWorkStatus
    is_new: bool
    in_source: bool
    """来源 (DMM / r18) 本次仍给出该作品; 否则为已下架或改号."""
    unlisted: bool = False
    """(fork) 网站的系列一览里没有这部, 是片库按影片自己的系列列出的; ``in_source`` 为假, ``sources`` 为空."""
    limited: bool
    """非正片 (种类不是 ``original``, 或其它发行形态: FANZA 限定版 / 蓝光 / DOD / 限定套装): 不计数、不进「刮削缺的全部」, 前端默认折叠."""
    kind: SeriesWorkKind
    """作品种类; 非 ``original`` 一定 ``limited``."""
    kind_source: SeriesKindSource | None
    """种类的判定来源; 没判过为空."""
    kind_of: str | None
    """原片番号 (分割版 / 重发 / 版本; 找得到时)."""
    kind_reason: str | None
    edition_of: str | None
    """本作品是这个基础番号的其它发行形态 (基础番号不一定在清单里: 标题带形态标记也算, 此时该番号没有对应作品)."""
    edition_form: str | None
    """形态: ``bluray`` / ``dod`` / ``ec`` / ``limited`` / ``bonus`` / ``rental``; 不是其它形态时为 None."""
    other_editions: list[SeriesWorkEdition]
    """本作品的其它发行形态."""
    format: WorkFormat
    """(fork) 画面形态; 不在清单 ``formats.shown`` 里的页面不显示."""
    sources: list[WorkSource]
    """(fork) 出现过这部作品的网站系列一览; 与清单 ``sources.shown`` 没有交集的页面不显示 (``unlisted`` 的除外)."""
    discarded: bool = False
    """(fork) 片库里这部片已弃置 (``Metadata.discarded_at``): 状态仍是「只有资料」, 角标另标「弃置」, 按钮是「重新下载」."""
    archived: bool = False
    """(fork) 弃置了且 115 上有存档: 算已拥有, 不能加入下载 (用撤销弃置取回)."""
    cloud_only: bool = False
    """(fork) 没弃置, 库里没有视频而 115 上有视频或压缩包: 算已拥有, 不能加入下载."""
    download: DownloadBrief | None = None
    """(fork) 加入下载的请求摘要 (没有请求为空; 已取消 / 已完成的也给, ``status`` 区分)."""


class SeriesActorHint(BaseModel):
    """(fork) 按演员库作品表推测的一位演员."""

    name: str
    sites: list[str]
    """作品表列了这部的站点名."""


class SeriesWorkActorHints(BaseModel):
    """(fork) 一部作品的推测演员; 只供显示, 不入库."""

    number: str
    actors: list[SeriesActorHint]
    agreed: bool
    """两个以上站一致; False 为只有一个站有线索 (页面写明是哪个站)."""


class SeriesActorHintsResponse(BaseModel):
    items: list[SeriesWorkActorHints]
    """只含有推测的作品; 一览给了演员的、演员库没线索的、几个站各说各的都不在里面."""


class SeriesWorkKindRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")  # (fork) 写错键名回 422, 不按「没给」执行

    kind: SeriesWorkKind | None
    """人工指定的种类; 空表示撤销人工分类, 下次分类时重判."""
    original: str | None = Field(default=None, description="原片番号 (分割版 / 重发 / 版本时可填)")


class SeriesWorkKindResponse(BaseModel):
    id: int
    kind: SeriesWorkKind
    kind_source: SeriesKindSource | None
    kind_of: str | None
    kind_reason: str | None


class SeriesCatalogDetailResponse(SeriesCatalogItem):
    works: list[SeriesWorkItem]
    """发行日倒序."""


class SeriesGapsResponse(BaseModel):
    """一个本地系列的作品清单. 没有清单时 ``catalog`` 为空, 并在解析失败过时给出原因."""

    catalog: SeriesCatalogDetailResponse | None
    unresolved_reason: str | None


class SeriesFormatsRequest(BaseModel):
    """(fork) 记住这个清单显示哪些画面形态."""

    formats: list[WorkFormat] | None = Field(
        min_length=1, description="要显示的形态; null 撤销选择, 回到显示部数多的一种"
    )


class SeriesSourcesRequest(BaseModel):
    """(fork) 记住这个清单显示哪些来源网站."""

    sources: list[WorkSource] | None = Field(
        min_length=1, description="要显示的网站; null 撤销选择, 回到显示部数多的一个"
    )


class SeriesSeenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")  # (fork) 写错键名回 422, 不按「没给」执行

    catalog_ids: list[int] | None = Field(
        default=None, min_length=1, description="要标为已看的清单; 与 work_ids 都不给表示全部"
    )
    work_ids: list[int] | None = Field(default=None, min_length=1, description="要标为已看的作品 id (见新片提醒的 id)")


class SeriesSeenResponse(BaseModel):
    cleared: int


class SeriesSubscriptionRequest(BaseModel):
    catalog_ids: list[int] = Field(min_length=1)
    subscribed: bool


class SeriesSeriesSubscriptionRequest(BaseModel):
    subscribed: bool


class SeriesSubscriptionResponse(BaseModel):
    changed: int
    """订阅状态真正变了的清单数."""
    task_id: int | None = None
    """该系列还没有清单时提交的「查找并订阅」任务."""


class SeriesAlertItem(BaseModel):
    """订阅的系列里新出现、本地还没有的作品."""

    id: int
    """作品 id, 用于标为已读."""
    catalog_id: int
    catalog_name: str
    series: list[SeriesCatalogSeries]
    number: str
    title: str | None
    release: str | None
    """DMM 一览给的日期 (配信开始日)."""
    official_release: str | None = None
    """(fork) 官方资料库的实体发售日."""
    cover_url: str | None
    image_status: SeriesImageStatus
    cover_local: str | None
    still_urls: list[str]
    first_seen_at: datetime
    download: DownloadBrief | None = None
    """(fork) 加入下载的请求摘要 (没有请求为空)."""


class SeriesAlertsResponse(BaseModel):
    items: list[SeriesAlertItem]
    """首次发现时间新→旧."""
    total: int


class SeriesAlertCountResponse(BaseModel):
    unread: int
