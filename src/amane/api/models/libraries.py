from typing import TYPE_CHECKING, Annotated, Self

from pydantic import BaseModel, Field, model_validator

from ...db import Library
from ...db.models import default_copy_resources
from ...enums import DownloadableResource, LibraryAutomation, LibraryIngest, LibrarySeriesKind, LinkMode, MoveMode
from ...library import (
    DEFAULT_SUBTITLE_EXTENSIONS,
    DEFAULT_TRAILER_PATTERN,
    BlacklistPattern,
    MinFileSize,
    SubtitleExtensions,
    TrailerPattern,
    resolve_ingest_cloud_path,
)
from ...organize.path_templates import (
    EXTRAFANART_NAME_TEMPLATE_DEFAULT,
    EXTRAFANART_TEMPLATE_DEFAULT,
    FANART_TEMPLATE_DEFAULT,
    NFO_TEMPLATE_DEFAULT,
    PLACEHOLDER_MAP_KEYS,
    PLACEHOLDERS,
    POSTER_TEMPLATE_DEFAULT,
    SUBTITLE_TEMPLATE_DEFAULT,
    THUMB_TEMPLATE_DEFAULT,
    TRAILER_TEMPLATE_DEFAULT,
    VIDEO_TEMPLATE_DEFAULT,
    ExtrafanartNameTemplate,
    PathTemplate,
)
from ...organize.strm_content import StrmContentTemplate
from ...utils.model import create_partial_model, subset_of


class LibraryCreateRequest(BaseModel):
    name: str | None = None
    """显示名; 留空则取路径 basename."""
    path: str
    extra_paths: list[str] = []
    """(fork) 额外的来源文件夹; 与主文件夹一样扫描监控, 整理时落到去向库或主文件夹."""
    automation: LibraryAutomation = LibraryAutomation.SCRAPE
    auto_organize: bool = False
    ingest: LibraryIngest = LibraryIngest.NATIVE
    cloud_path: str | None = None
    """CloudDrive 虚拟路径 (POSIX, 如 /115open/云下载). ingest=clouddrive 时必填."""
    recursive: bool = True
    patterns: list[str] = []
    move_mode: MoveMode = MoveMode.MOVE
    video_template: PathTemplate = VIDEO_TEMPLATE_DEFAULT
    link_template: PathTemplate | None = None
    link_mode: LinkMode = LinkMode.STRM
    strm_content_template: StrmContentTemplate | None = None
    thumb_template: PathTemplate | None = None
    poster_template: PathTemplate | None = None
    fanart_template: PathTemplate | None = None
    extrafanart_template: PathTemplate | None = None
    extrafanart_name_template: ExtrafanartNameTemplate | None = None
    nfo_template: PathTemplate | None = None
    trailer_template: PathTemplate | None = None
    subtitle_template: PathTemplate | None = None
    subtitle_extensions: SubtitleExtensions = Field(default_factory=lambda: list(DEFAULT_SUBTITLE_EXTENSIONS))
    write_nfo: bool = True
    copy_resources: list[DownloadableResource] = Field(default_factory=default_copy_resources)
    trailer_pattern: TrailerPattern = DEFAULT_TRAILER_PATTERN
    blacklist_patterns: list[BlacklistPattern] = []
    """文件名正则列表; 命中任一则扫描/监控跳过, 并作为无效文件进入清理清单."""
    min_file_size: MinFileSize = 0
    """最小视频大小 (字节). 小于此值的扫描视频跳过入库, 并作为无效文件进入清理清单. 0 关闭."""
    series_kind: LibrarySeriesKind = LibrarySeriesKind.NONE
    """库类型: 单集库 / 系列库下, 放错库的影片整理到 ``misfit_target_id``."""
    organize_target_id: int | None = None
    """不需纠错的影片整理到该库; 空则整理在本库."""
    misfit_target_id: int | None = None
    """放错库的影片整理到该库; series_kind 不是 none 时必填, none 时必须为空."""
    organize_target_path: str | None = None
    """只写: 整理到的文件夹. 正好是某媒体库的根目录就用那个库, 否则自动新建去向库; 与 ``organize_target_id`` 互斥."""
    misfit_target_path: str | None = None
    """只写: 纠错到的文件夹, 规则同 ``organize_target_path``; 与 ``misfit_target_id`` 互斥."""
    scan: bool = True

    @model_validator(mode="after")
    def _cloud_path_for_ingest(self) -> Self:
        self.cloud_path = resolve_ingest_cloud_path(self.ingest, self.cloud_path)
        return self

    @model_validator(mode="after")
    def _target_id_xor_path(self) -> Self:
        if self.organize_target_id is not None and self.organize_target_path is not None:
            raise ValueError("「整理到」不能同时指定媒体库 id 与文件夹路径")
        if self.misfit_target_id is not None and self.misfit_target_path is not None:
            raise ValueError("「纠错到」不能同时指定媒体库 id 与文件夹路径")
        return self


if TYPE_CHECKING:
    type LibraryUpdateRequest = Library

# 外部可写字段: 除主键 id 外的全部库配置列.
LibraryUpdateRequest = create_partial_model(
    Library,
    ignore_fields=("id",),
    partial_cls_name="LibraryUpdateRequest",
    extra_fields={
        "organize_target_path": Annotated[
            str | None, Field(description="只写: 整理到的文件夹, 规则同创建请求; 空串或 null 清空.")
        ],
        "misfit_target_path": Annotated[
            str | None, Field(description="只写: 纠错到的文件夹, 规则同创建请求; 空串或 null 清空.")
        ],
    },
)


class LibraryResponse(BaseModel):
    id: int
    name: str
    path: str
    extra_paths: list[str] = []
    automation: LibraryAutomation
    auto_organize: bool
    ingest: LibraryIngest
    cloud_path: str | None = None
    recursive: bool
    patterns: list[str] = []
    move_mode: MoveMode
    video_template: str
    link_template: str | None = None
    link_mode: LinkMode
    strm_content_template: str | None = None
    thumb_template: str | None = None
    poster_template: str | None = None
    fanart_template: str | None = None
    extrafanart_template: str | None = None
    extrafanart_name_template: str | None = None
    nfo_template: str | None = None
    trailer_template: str | None = None
    subtitle_template: str | None = None
    subtitle_extensions: list[str]
    write_nfo: bool
    copy_resources: list[DownloadableResource]
    trailer_pattern: str
    blacklist_patterns: list[str]
    min_file_size: int
    series_kind: LibrarySeriesKind
    organize_target_id: int | None = None
    misfit_target_id: int | None = None
    organize_target_path: str | None = None
    """整理到的库的根目录 (未设为 null), 供表单回显."""
    misfit_target_path: str | None = None
    """纠错到的库的根目录 (未设为 null)."""


class LibraryDeleteResponse(BaseModel):
    deleted_media: int
    """随库一并删除的文件索引数 (磁盘文件不动)."""
    auto_organize_disabled: list[str]
    """整理去向是被删库、因此关掉了自动整理的库名."""
    series_check_disabled: list[str]
    """纠错去向是被删库、因此回到「不检查」的库名."""


class LibraryListResponse(BaseModel):
    items: list[LibraryResponse]


@subset_of(Library, covariant=True)
class OptionalPathTemplateDefaults(BaseModel):
    """附属模板缺省 (Library 对应列为 None 时 ORGANIZE 使用; 剧照文件名在写盘时按张数渲染)."""

    thumb_template: PathTemplate
    poster_template: PathTemplate
    fanart_template: PathTemplate
    extrafanart_template: PathTemplate
    extrafanart_name_template: ExtrafanartNameTemplate
    nfo_template: PathTemplate
    trailer_template: PathTemplate
    subtitle_template: PathTemplate


OPTIONAL_TEMPLATE_DEFAULTS = OptionalPathTemplateDefaults(
    thumb_template=THUMB_TEMPLATE_DEFAULT,
    poster_template=POSTER_TEMPLATE_DEFAULT,
    fanart_template=FANART_TEMPLATE_DEFAULT,
    extrafanart_template=EXTRAFANART_TEMPLATE_DEFAULT,
    extrafanart_name_template=EXTRAFANART_NAME_TEMPLATE_DEFAULT,
    nfo_template=NFO_TEMPLATE_DEFAULT,
    trailer_template=TRAILER_TEMPLATE_DEFAULT,
    subtitle_template=SUBTITLE_TEMPLATE_DEFAULT,
)


class PathTemplatePlaceholder(BaseModel):
    name: str
    map_keys: list[str] = Field(
        default_factory=list,
        description="有闭合取值时列出规范 key, 供 `{name|k=v}` 映射校验与 UI 提示. 空则不校验映射 key.",
    )


class PathTemplateSchemaResponse(BaseModel):
    """与 ORGANIZE 实际使用的默认值同源; 路径模板由 resolve_paths 解析, 剧照文件名模板由写盘阶段渲染."""

    video_default: str
    optional_defaults: OptionalPathTemplateDefaults
    placeholders: list[PathTemplatePlaceholder]
    subtitle_extensions_default: list[str]


def path_template_schema() -> PathTemplateSchemaResponse:
    return PathTemplateSchemaResponse(
        video_default=VIDEO_TEMPLATE_DEFAULT,
        optional_defaults=OPTIONAL_TEMPLATE_DEFAULTS,
        placeholders=[
            PathTemplatePlaceholder(name=name, map_keys=list(PLACEHOLDER_MAP_KEYS.get(name, ())))
            for name in PLACEHOLDERS
        ],
        subtitle_extensions_default=list(DEFAULT_SUBTITLE_EXTENSIONS),
    )
