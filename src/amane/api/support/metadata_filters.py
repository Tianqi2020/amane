"""列表与语义检索共用的筛选参数.

两处端点暴露同一组 query 参数: 列表使用这些参数分页, 语义检索使用它们将候选集限制在筛选结果内.
"""

from dataclasses import dataclass
from typing import Annotated

from fastapi import HTTPException, Query

from ...compilation.filters import CompilationFilter, CompilationFilterKind, CompilationOverlapFilter  # (fork)
from ...compilation.kinds import FilmForm, LinkLevel, SourcePresence  # (fork)
from ...db.plot_translation import PlotTranslationFilter  # (fork)
from ...db.repo_types import MetadataMatchGroup
from ...enums import CompletenessItem
from ...parsing import ContentType, Mosaic, canonical_definition
from ...performer_flag.filters import FlagFilterLevel, PerformerFlagFilter  # (fork)
from ...performer_flag.kinds import PerformerCategory  # (fork)
from ...utils.collections import unique_ids


@dataclass(frozen=True)
class MetadataFilters:
    actor_id: list[int] | None = None
    director_id: list[int] | None = None
    tag_id: list[int] | None = None
    studio_id: list[int] | None = None
    publisher_id: list[int] | None = None
    series_id: list[int] | None = None
    user_tag_id: list[int] | None = None
    library_id: list[int] | None = None
    match_any: frozenset[MetadataMatchGroup] = frozenset()
    has_files: bool | None = None
    has_subtitle: bool | None = None
    discarded: bool | None = None  # (fork)
    include_discarded: bool = False  # (fork, Q589) 「都显示」
    vr: bool | None = None
    mosaic: Mosaic | None = None
    uncensored: bool | None = None
    definition: str | None = None
    content_type: ContentType | None = None
    saved_query_id: int | None = None
    #: 缺其中任一项即命中.
    missing: list[CompletenessItem] | None = None
    #: 缺任意必需项 (必需项取自设置, 由路由展开), 不含来源没有的.
    missing_required: bool = False
    #: (fork) 任意必需项是来源没有的.
    required_source_none: bool = False
    #: ``missing`` 只看「没刮到」: 排除来源本来就没有的缺项.
    missing_unscraped: bool = False
    performer_flag: PerformerFlagFilter | None = None  # (fork)
    compilation: CompilationFilter | None = None  # (fork)
    plot_translation: PlotTranslationFilter | None = None  # (fork)
    #: (fork) 只看收藏; 路由把它换成 id 子查询, 不进 repository 的筛选参数.
    favorite: bool = False
    #: (fork) 只看想要 (下载列表里进行中); 同上.
    wanted: bool = False

    def effective_discarded(self, *search_terms: str | None) -> bool | None:
        """(fork) 没指定 ``discarded`` 时: 有搜索词就连弃置片一起找 (可搜索), 否则默认不含."""
        if self.discarded is not None:
            return self.discarded
        if self.include_discarded:  # (fork, Q589)
            return None
        return None if any(term and term.strip() for term in search_terms) else False

    @property
    def active(self) -> bool:
        """任一项非空才需要查询候选 id; 全空时语义检索直接扫描整个索引."""
        return any(
            (
                self.actor_id,
                self.director_id,
                self.tag_id,
                self.studio_id,
                self.publisher_id,
                self.series_id,
                self.user_tag_id,
                self.library_id,
                self.has_files is not None,
                self.has_subtitle is not None,
                self.discarded is not None,  # (fork)
                self.vr is not None,
                self.mosaic is not None,
                self.uncensored is not None,
                self.definition is not None,
                self.content_type is not None,
                self.saved_query_id is not None,
                self.missing,
                self.missing_required,
                self.required_source_none,  # (fork)
                self.performer_flag is not None,
                self.compilation is not None,  # (fork)
                self.plot_translation is not None,  # (fork)
                self.favorite,  # (fork)
                self.wanted,  # (fork)
            )
        )


# 列表 GET 的 id 组上限: 单个 IN 列表的表达式深度随 id 数增长, 各组累计的 AND 条件同样占深度.
_MAX_IDS_PER_GROUP = 100
_MAX_IDS_TOTAL = 200


def _enforce_id_limits(filters: MetadataFilters) -> None:
    """超限返回 422; 按去重后的数量计, 重复参数不会放大查询."""
    groups = {
        "actor_id": filters.actor_id,
        "director_id": filters.director_id,
        "tag_id": filters.tag_id,
        "studio_id": filters.studio_id,
        "publisher_id": filters.publisher_id,
        "series_id": filters.series_id,
        "user_tag_id": filters.user_tag_id,
        "library_id": filters.library_id,
    }
    total = 0
    for name, ids in groups.items():
        count = len(unique_ids(ids))
        if count > _MAX_IDS_PER_GROUP:
            raise HTTPException(status_code=422, detail=f"{name} 最多 {_MAX_IDS_PER_GROUP} 个 id")
        total += count
    if total > _MAX_IDS_TOTAL:
        raise HTTPException(status_code=422, detail=f"筛选参数 id 合计最多 {_MAX_IDS_TOTAL} 个")


async def parse_metadata_filters(
    actor_id: Annotated[list[int] | None, Query(description="Filter by actor facet id(s)")] = None,
    director_id: Annotated[list[int] | None, Query(description="Filter by director facet id(s)")] = None,
    tag_id: Annotated[list[int] | None, Query(description="Filter by scraped tag facet id(s)")] = None,
    studio_id: Annotated[list[int] | None, Query(description="Filter by studio facet id(s); OR")] = None,
    publisher_id: Annotated[list[int] | None, Query(description="Filter by publisher facet id(s); OR")] = None,
    series_id: Annotated[list[int] | None, Query(description="Filter by series facet id(s); OR")] = None,
    user_tag_id: Annotated[list[int] | None, Query(description="Filter by user tag id(s)")] = None,
    library_id: Annotated[list[int] | None, Query(description="Filter by linked MediaFile library id(s); OR")] = None,
    match_any: Annotated[
        list[MetadataMatchGroup] | None, Query(description="Facet groups matching any selected ID; default is all IDs")
    ] = None,
    has_files: Annotated[bool | None, Query(description="Filter by presence of linked MediaFile(s)")] = None,
    has_subtitle: Annotated[bool | None, Query(description="Filter by linked file subtitle marker")] = None,
    discarded: Annotated[  # (fork)
        bool | None,
        Query(
            description="Filter by discard state (true: only discarded; false: exclude discarded; omitted: exclude discarded "
            "unless a search term is given, searches include discarded films)"
        ),
    ] = None,
    include_discarded: Annotated[  # (fork, Q589)
        bool, Query(description="Show discarded and other films together (ignored when discarded is given)")
    ] = False,
    vr: Annotated[bool | None, Query(description="Filter by VR marker (entry tag vocabulary)")] = None,
    mosaic: Annotated[Mosaic | None, Query(description="Filter by linked file mosaic marker")] = None,
    uncensored: Annotated[
        bool | None, Query(description="Filter by uncensored number (own content type or linked file marker)")
    ] = None,
    definition: Annotated[
        str | None, Query(description="Filter by linked file definition (8K/4K/1440p/1080p/720p/480p; SD/HD aliases)")
    ] = None,
    content_type: Annotated[ContentType | None, Query(description="Filter by number content type")] = None,
    saved_query_id: Annotated[
        int | None, Query(description="Saved query preset id; AND with other filters via SQL subquery")
    ] = None,
    missing: Annotated[
        list[CompletenessItem] | None, Query(description="Filter entries missing any of these information items")
    ] = None,
    missing_required: Annotated[
        bool,
        Query(
            description="Filter entries missing any required information item (see completeness.required); items no source provides do not count"
        ),
    ] = False,
    required_source_none: Annotated[
        bool, Query(description="(fork) Filter entries where no source provides some required information item")
    ] = False,
    missing_unscraped: Annotated[bool, Query(description="With missing: ignore items no source provides")] = False,
    performer_flag: Annotated[
        FlagFilterLevel | None,
        Query(description="Filter by performer flag level (confirmed / suspected / name_only / any prompted)"),
    ] = None,
    performer_category: Annotated[
        list[PerformerCategory] | None,
        Query(
            description="Filter by performer flag category (newhalf / otokonoko / crossdresser / crossdress_any / unknown); OR"
        ),
    ] = None,
    compilation_kind: Annotated[
        list[CompilationFilterKind] | None,
        Query(
            description="(fork) Filter by compilation kind (clips / selection / recut / none: not a compilation); OR"
        ),
    ] = None,
    compilation_presence: Annotated[
        SourcePresence | None,
        Query(description="(fork) Filter compilations by whether their source films are in the library"),
    ] = None,
    compilation_level: Annotated[
        LinkLevel | None, Query(description="(fork) Filter compilations by their most reliable source link")
    ] = None,
    compilation_overlap: Annotated[
        CompilationOverlapFilter | None,
        Query(
            description="(fork) Filter films whose content is already in another library film (candidate: also includes identical content; possible)"
        ),
    ] = None,
    compilation_form: Annotated[
        FilmForm | None, Query(description="(fork) Filter by film form (digital_short)")
    ] = None,
    plot_translation: Annotated[
        PlotTranslationFilter | None,
        Query(
            description="Filter by plot translation state: untranslated (plot still has many kana), ok (plot present, not kana-heavy), empty (no plot)"
        ),
    ] = None,
    favorite: Annotated[
        bool, Query(description="(fork) Only favorited entries (feature_tags.favorite user tag)")
    ] = False,
    wanted: Annotated[bool, Query(description="(fork) Only wanted entries (active download requests)")] = False,
) -> MetadataFilters:
    filters = MetadataFilters(
        actor_id=actor_id,
        director_id=director_id,
        tag_id=tag_id,
        studio_id=studio_id,
        publisher_id=publisher_id,
        series_id=series_id,
        user_tag_id=user_tag_id,
        library_id=library_id,
        match_any=frozenset(match_any or ()),
        has_files=has_files,
        has_subtitle=has_subtitle,
        discarded=discarded,  # (fork) 没指定时见 ``effective_discarded``
        include_discarded=include_discarded,  # (fork)
        vr=vr,
        mosaic=mosaic,
        uncensored=uncensored,
        definition=definition,
        content_type=content_type,
        saved_query_id=saved_query_id,
        missing=missing,
        missing_required=missing_required,
        required_source_none=required_source_none,  # (fork)
        missing_unscraped=missing_unscraped,
        performer_flag=PerformerFlagFilter(performer_flag, tuple(performer_category or ()))
        if performer_flag is not None or performer_category
        else None,
        compilation=CompilationFilter.of(  # (fork)
            compilation_kind, compilation_presence, compilation_level, compilation_overlap, compilation_form
        ),
        plot_translation=plot_translation,  # (fork)
        favorite=favorite,  # (fork)
        wanted=wanted,  # (fork)
    )
    _enforce_id_limits(filters)
    return filters


def require_known_definition(definition: str | None) -> str | None:
    """已合并的旧档位名 (SD / HD) 归一到现档位后照常筛选."""
    if definition is None:
        return None
    canonical = canonical_definition(definition)
    if canonical is None:
        raise HTTPException(status_code=422, detail=f"未知分辨率: {definition}")
    return canonical
