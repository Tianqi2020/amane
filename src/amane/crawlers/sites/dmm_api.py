"""DMM / Fanza TV GraphQL 响应模型. 只声明实际用到的字段."""

from pydantic import Field

from ..models import ResponseModel

# --- Fanza TV (tv.dmm.co.jp) ---

FANZA_TV_QUERY = """query FetchFanzaTvPlusContent($id: ID!, $device: Device!, $isForeign: Boolean) {
  fanzaTvPlus(device: $device) {
    content(id: $id, isForeign: $isForeign) {
      title
      description(format: HTML)
      packageImage
      packageLargeImage
      startDeliveryAt
      sampleMovie { url }
      samplePictures { imageLarge }
      actresses { name }
      directors { name }
      series { name }
      maker { name }
      label { name }
      genres { name }
      reviewSummary { averagePoint reviewerCount }
      playInfo { duration }
    }
  }
}"""


def fanza_tv_payload(cid: str) -> dict:
    return {
        "operationName": "FetchFanzaTvPlusContent",
        "variables": {
            "id": cid,
            "device": "BROWSER",
            "isForeign": False,
        },
        "query": FANZA_TV_QUERY,
    }


class _NameItem(ResponseModel):
    name: str = ""


class _PersonItem(ResponseModel):  # (fork)
    """带站点人物编号的名字 (DMM 女优编号, 同名分人与认改名的硬依据)."""

    id: str | None = None
    name: str = ""


class _SeriesRef(ResponseModel):
    id: str | None = None
    name: str = ""


class _SamplePicture(ResponseModel):
    imageLarge: str = ""


class _SampleMovie(ResponseModel):
    url: str = ""


class _ReviewSummary(ResponseModel):
    # 缺评分以 None 表示; 0.0 会被聚合当作真实评分.
    averagePoint: float | None = None
    # 评分人数; FANZA TV 与 DMM TV 的字段名, 数字版另见 ``_DigitalReviewSummary.total``.
    reviewerCount: int | None = None  # (fork)


class _PlayInfo(ResponseModel):
    duration: int = 0


class FanzaTvContent(ResponseModel):
    title: str = ""
    description: str = ""
    packageImage: str = ""
    packageLargeImage: str = ""
    startDeliveryAt: str = ""
    # GraphQL 在无预览片时返回 null
    sampleMovie: _SampleMovie | None = None
    samplePictures: list[_SamplePicture] = Field(default_factory=list)
    actresses: list[_NameItem] = Field(default_factory=list)
    directors: list[_NameItem] = Field(default_factory=list)
    series: _NameItem | None = None
    maker: _NameItem | None = None
    label: _NameItem | None = None
    genres: list[_NameItem] = Field(default_factory=list)
    reviewSummary: _ReviewSummary | None = None
    # GraphQL 在无播放信息时返回 null
    playInfo: _PlayInfo | None = None


class _FanzaTvPlus(ResponseModel):
    # GraphQL 在内容不存在时返回 null
    content: FanzaTvContent | None = None


class _FanzaData(ResponseModel):
    # GraphQL 在内容不存在时返回 null
    fanzaTvPlus: _FanzaTvPlus | None = None


class FanzaTvResponse(ResponseModel):
    data: _FanzaData = Field(default_factory=_FanzaData)


# --- DMM TV (tv.dmm.com) ---

DMM_TV_QUERY = """query FetchVideo($seasonId: ID!, $device: Device!) {
  video(id: $seasonId) {
    titleName
    description(format: HTML)
    packageImage
    keyVisualImage
    productionYear
    startPublicAt
    casts { actorName }
    staffs { roleName staffName }
    genres { name }
    ... on VideoSeason {
      reviewSummary { averagePoint reviewerCount }
    }
    ... on VideoLegacySeason {
      reviewSummary { averagePoint reviewerCount }
    }
  }
}"""


def dmm_tv_payload(season_id: str) -> dict:
    return {
        "operationName": "FetchVideo",
        "variables": {
            "seasonId": season_id,
            "device": "BROWSER",
        },
        "query": DMM_TV_QUERY,
    }


class _Cast(ResponseModel):
    actorName: str = ""


class _Staff(ResponseModel):
    roleName: str = ""
    staffName: str = ""


class DmmTvVideo(ResponseModel):
    titleName: str = ""
    description: str = ""
    packageImage: str = ""
    keyVisualImage: str = ""
    productionYear: int = 0
    startPublicAt: str = ""
    casts: list[_Cast] = Field(default_factory=list)
    staffs: list[_Staff] = Field(default_factory=list)
    genres: list[_NameItem] = Field(default_factory=list)
    # GraphQL 在无评分时返回 null
    reviewSummary: _ReviewSummary | None = None


class _DmmTvData(ResponseModel):
    # GraphQL 在内容不存在时返回 null
    video: DmmTvVideo | None = None


class DmmTvResponse(ResponseModel):
    data: _DmmTvData = Field(default_factory=_DmmTvData)


# --- Digital (video.dmm.co.jp) ---

DIGITAL_QUERY = """query FetchDigitalContent($id: ID!) {
  ppvContent(id: $id) {
    title
    description
    deliveryStartDate
    duration
    actresses { id name }
    directors { name }
    series { id name }
    maker { name }
    label { name }
    genres { name }
    packageImage { largeUrl mediumUrl }
    sampleImages { imageUrl largeImageUrl }
    sample2DMovie { highestMovieUrl }
  }
  reviewSummary(contentId: $id) {
    average
    total
  }
}"""


def digital_payload(cid: str) -> dict:
    return {
        "operationName": "FetchDigitalContent",
        "variables": {"id": cid},
        "query": DIGITAL_QUERY,
    }


class _DigitalPackageImage(ResponseModel):
    # 素人条目只给 mediumUrl (jp.jpg), largeUrl 为 null; 两个字段都可能单独缺省.
    largeUrl: str | None = None
    mediumUrl: str | None = None


class _DigitalSampleImage(ResponseModel):
    imageUrl: str = ""
    largeImageUrl: str = ""


class _DigitalSampleMovie(ResponseModel):
    highestMovieUrl: str = ""


class _DigitalReviewSummary(ResponseModel):
    # 缺评分以 None 表示; 0.0 会被聚合当作真实评分.
    average: float | None = None
    total: int | None = None  # (fork)


class DigitalContent(ResponseModel):
    title: str = ""
    description: str = ""
    deliveryStartDate: str = ""
    duration: int = 0
    actresses: list[_PersonItem] = Field(default_factory=list)  # (fork)
    directors: list[_NameItem] = Field(default_factory=list)
    series: _SeriesRef | None = None  # (fork)
    maker: _NameItem | None = None
    label: _NameItem | None = None
    genres: list[_NameItem] = Field(default_factory=list)
    # GraphQL 在无封面图时返回 null
    packageImage: _DigitalPackageImage | None = None
    sampleImages: list[_DigitalSampleImage] = Field(default_factory=list)
    # GraphQL 在无预览片时返回 null
    sample2DMovie: _DigitalSampleMovie | None = None


class _DigitalData(ResponseModel):
    # GraphQL 在内容不存在时返回 null
    ppvContent: DigitalContent | None = None
    # GraphQL 在无评分时返回 null
    reviewSummary: _DigitalReviewSummary | None = None


class DigitalResponse(ResponseModel):
    data: _DigitalData = Field(default_factory=_DigitalData)


# --- 系列清单 (video.dmm.co.jp) ---

# (fork)
SERIES_OF_CONTENT_QUERY = """query FetchContentSeries($id: ID!) {
  ppvContent(id: $id) {
    series { id name }
  }
}"""

SERIES_PAGE_SIZE = 100
"""``legacySearchPPV`` 单页上限; 超过按 offset 翻页."""

# 实测可用的形态: limit / offset 写成字面量, 只有筛选走变量. 换成 ``$limit: Int!`` 一类的变量声明未经实测.
_SERIES_WORKS_QUERY = """query S($f: ContentSearchPPVFilterInput) {{
  legacySearchPPV(limit: {limit}, offset: {offset}, floor: AV, sort: DELIVERY_START_DATE, filter: $f,
                  includeExplicit: true, excludeUndelivered: false) {{
    result {{
      contents {{
        id
        title
        deliveryStartAt
        contentType
        packageImage {{ mediumUrl largeUrl }}
        actresses {{ id name }}
        maker {{ id name }}
      }}
      pageInfo {{ totalCount }}
    }}
  }}
}}"""


def series_of_content_payload(cid: str) -> dict:
    return {"operationName": "FetchContentSeries", "variables": {"id": cid}, "query": SERIES_OF_CONTENT_QUERY}


def series_works_payload(series_id: str, offset: int) -> dict:
    return {
        "operationName": "S",
        "variables": {"f": {"seriesIds": {"ids": [{"id": series_id}], "op": "OR"}}},
        "query": _SERIES_WORKS_QUERY.format(limit=SERIES_PAGE_SIZE, offset=offset),
    }


class _SeriesOfContent(ResponseModel):
    # GraphQL 在内容无系列时返回 null
    series: _SeriesRef | None = None


class _SeriesOfContentData(ResponseModel):
    # GraphQL 在内容不存在时返回 null
    ppvContent: _SeriesOfContent | None = None


class SeriesOfContentResponse(ResponseModel):
    data: _SeriesOfContentData = Field(default_factory=_SeriesOfContentData)


class _SeriesActress(ResponseModel):
    name: str = ""


class SeriesContent(ResponseModel):
    id: str
    title: str = ""
    deliveryStartAt: str | None = None
    # GraphQL 在无封面图时返回 null
    packageImage: _DigitalPackageImage | None = None
    actresses: list[_SeriesActress] = Field(default_factory=list)


class _SeriesPageInfo(ResponseModel):
    totalCount: int = 0


class _SeriesPageResult(ResponseModel):
    contents: list[SeriesContent] = Field(default_factory=list)
    pageInfo: _SeriesPageInfo = Field(default_factory=_SeriesPageInfo)


class _SeriesPage(ResponseModel):
    result: _SeriesPageResult = Field(default_factory=_SeriesPageResult)


class _SeriesWorksData(ResponseModel):
    # GraphQL 在筛选无结果或参数被拒时返回 null
    legacySearchPPV: _SeriesPage | None = None


class SeriesWorksResponse(ResponseModel):
    data: _SeriesWorksData = Field(default_factory=_SeriesWorksData)
