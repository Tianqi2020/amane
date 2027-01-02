from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

from pydantic import AfterValidator, BaseModel

from ..enums import ActorGender, LibrarySeriesKind, LinkMode
from ..parsing.file_info import FileInfo
from ..utils.path import is_descendant, path_key
from .template import PLACEHOLDER_MAP_KEYS as PLACEHOLDER_MAP_KEYS
from .template import PLACEHOLDERS as PLACEHOLDERS
from .template import Parser, PathEngine, StrmEngine, TemplateContext, metadata_missing

if TYPE_CHECKING:
    from ..db.models import Library, Metadata


@dataclass
class ResolvedPaths:
    video: Path
    thumb: Path
    poster: Path
    fanart: Path
    extrafanart_dir: Path
    nfo: Path
    trailer: Path
    link: Path | None = None
    context: TemplateContext | None = None
    """渲染剧照文件名需要的同一份取值 (含 ``{video_*}`` / ``{link_*}``); 手工构造时可为 None."""


# (fork) 默认不带 {sub?}: 有中文字幕不改视频文件名 (要求清单 A-29). 只管以后新建的库, 已存的模板不动
VIDEO_TEMPLATE_DEFAULT = "{studio}/{number}/{number}[-CD{cd?}].{ext}"
THUMB_TEMPLATE_DEFAULT = "{link_dir}/thumb.jpg"
POSTER_TEMPLATE_DEFAULT = "{link_dir}/poster.jpg"
FANART_TEMPLATE_DEFAULT = "{link_dir}/fanart.jpg"
EXTRAFANART_TEMPLATE_DEFAULT = "{link_dir}/extrafanart"
EXTRAFANART_NAME_TEMPLATE_DEFAULT = "{index}.jpg"
"""剧照文件名, 写盘时逐张渲染. 补零宽度取数量位数, 见 `render_extrafanart_names`."""
# 媒体服务器按视频文件名匹配 NFO, 所以默认跟随 {video_name} (含 CD / 中字段).
NFO_TEMPLATE_DEFAULT = "{link_dir}/{video_name}.nfo"
TRAILER_TEMPLATE_DEFAULT = "{link_dir}/trailer.mp4"
# (fork) 字幕名跟随整理后的视频名 (Emby 要求字幕名以视频文件名开头), 语言标记由 {srt_suffix} 带过去.
SUBTITLE_TEMPLATE_DEFAULT = "{link_dir}/{video_name}{srt_suffix}.{ext}"
LEGACY_SUBTITLE_TEMPLATE_DEFAULT = "{link_dir}/{raw_srt_name}.{ext}"
"""旧默认值, 只供迁移识别; 新建与回退都用 `SUBTITLE_TEMPLATE_DEFAULT`."""


def normalize_link_template(value: str | None) -> str | None:
    """空白 link_template 视为未设置 (不创建链接)."""
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def validate_path_template(value: str) -> str:
    """空串合法."""
    Parser(value).parse()
    return value


# 常规取值含目录分隔符的占位符. `{raw_relpath}` / `{video_relpath}` 在源文件与链接都不在本库时是空串,
# 但按取值逐个判断不值得: 静态拒绝一条规则就够, 运行时检查兜住剩下的.
_PATH_VALUED_PLACEHOLDERS = ("video_dir", "link_dir", "video_relpath", "raw_relpath")

_INDEX_PLACEHOLDERS = ("index", "index_padded")
_PLACEHOLDER_RE = re.compile(r"\{([^{}]*)\}")


def _extrafanart_index_placeholder(template: str) -> str | None:
    engine = PathEngine(template)
    return next((name for name in _INDEX_PLACEHOLDERS if engine.uses(name)), None)


def _unsupported_index_placeholder(template: str) -> str | None:
    """带宽度写法的序号占位符 (`{index:02}`), 名字本身不是可用占位符."""
    for body in _PLACEHOLDER_RE.findall(template):
        name = body.partition("|")[0].strip()
        if name.startswith("index") and name not in _INDEX_PLACEHOLDERS:
            return name
    return None


def validate_extrafanart_name_template(value: str) -> str:
    """剧照文件名必须落在目录内, 且带序号占位符, 否则多张剧照写成一个文件. 空串表示用默认值."""
    if not value.strip():
        return value
    Parser(value).parse()
    if "/" in value or "\\" in value:
        raise ValueError("剧照文件名模板只能是文件名, 不能含目录分隔符")
    unsupported = _unsupported_index_placeholder(value)
    if unsupported is not None:
        raise ValueError(f"剧照文件名模板不支持 {{{unsupported}}}: 补零用 {{index_padded}}, 宽度按张数自动推导")
    if _extrafanart_index_placeholder(value) is None:
        raise ValueError("剧照文件名模板必须含 {index} 或 {index_padded}")
    engine = PathEngine(value)
    busy = next((name for name in _PATH_VALUED_PLACEHOLDERS if engine.uses(name)), None)
    if busy is not None:
        raise ValueError(f"剧照文件名模板不能使用 {{{busy}}}: 它的取值是路径, 写不出文件名")
    return value


SINGLE_LIBRARY_SERIES_TEMPLATE_ERROR = (
    "单集库只收没有系列的片, 模板里的 {series} 会写成 Unknown, 请从模板中去掉 {series} (或把系列判定改成别的)"
)


def library_templates(library: Library) -> tuple[str | None, ...]:
    """(fork) 一个库的全部路径 / 内容模板."""
    return (
        library.video_template,
        library.link_template,
        library.strm_content_template,
        library.thumb_template,
        library.poster_template,
        library.fanart_template,
        library.extrafanart_template,
        library.extrafanart_name_template,
        library.nfo_template,
        library.trailer_template,
        library.subtitle_template,
    )


def single_library_series_template_error(library: Library) -> str | None:
    """单集库的任一模板引用 `{series}` 时返回说明, 否则 None. 按模板解析结果判断, 带映射或在可选组里的写法也算."""
    if library.series_kind is not LibrarySeriesKind.SINGLE:
        return None
    for template in library_templates(library):
        if template and PathEngine(template).uses("series"):
            return SINGLE_LIBRARY_SERIES_TEMPLATE_ERROR
    return None


# (fork) 占位符 → 说明里的中文名.
_FIELD_LABELS: dict[str, str] = {
    "actor": "演员",
    "actors": "演员",
    "actress": "女演员",
    "actresses": "女演员",
    "studio": "片商",
    "publisher": "厂牌",
    "series": "系列",
    "year": "年份",
    "release": "发行日期",
}


def missing_template_fields(
    library: Library, metadata: Metadata, actor_genders: Mapping[str, ActorGender] | None = None
) -> tuple[str, ...]:
    """(fork) 按 ``library`` 的各路径模板整理 ``metadata`` 时, 会写成 Unknown 的占位符名 (去重, 按模板顺序).

    只看元数据确实为空的占位符; 附属文件模板为空时按内置默认判断 (内置默认不含元数据占位符).
    """
    ctx = TemplateContext.from_metadata(metadata, actor_genders=actor_genders)
    if not ctx.missing:
        return ()
    found: list[str] = []
    path_templates = (
        library.video_template,
        normalize_link_template(library.link_template),
        library.thumb_template,
        library.poster_template,
        library.fanart_template,
        library.extrafanart_template,
        library.extrafanart_name_template,
        library.nfo_template,
        library.trailer_template,
        library.subtitle_template,
    )
    for template in path_templates:
        if template:
            found.extend(PathEngine(template).unknown_fields(ctx))
    if library.link_template and library.strm_content_template:
        found.extend(StrmEngine(library.strm_content_template).unknown_fields(ctx))
    return tuple(dict.fromkeys(found))


def empty_placeholders(
    metadata: Metadata, actor_genders: Mapping[str, ActorGender] | None = None, *, only: Collection[str] | None = None
) -> frozenset[str]:
    """(fork) 这部片取值为空的元数据占位符: 整库推演时先用它筛掉不可能缺资料的片, 再走 ``missing_template_fields``.
    ``only``: 只看这几个."""
    return metadata_missing(metadata, actor_genders, only=only)


def missing_template_fields_error(library: Library, fields: Sequence[str]) -> str:
    """整理记录里的说明: 缺哪些资料、为什么不落盘、怎么办."""
    names = "、".join(f"{{{f}}}" for f in fields)
    labels = "、".join(dict.fromkeys(_FIELD_LABELS.get(f, f) for f in fields))
    return (
        f"{library.name}: 路径模板里的 {names} 没有值 (影片缺{labels}), 照写会落成 Unknown 文件夹, 未整理. "
        "补全资料, 或改去向库的模板后再整理"
    )


PathTemplate = Annotated[str, AfterValidator(validate_path_template)]
ExtrafanartNameTemplate = Annotated[str, AfterValidator(validate_extrafanart_name_template)]


def render_extrafanart_names(template: str, context: TemplateContext | None, count: int) -> list[str]:
    """按 1..count 渲染文件名; 宽度取数量位数, 同目录内字典序与序号一致.

    宽度按本轮数量算, 数量跨位数时全部名字变宽, 旧名字成为孤儿.
    结果不含目录: 由调用方拼到 ``ResolvedPaths.extrafanart_dir`` 上.
    """
    if count <= 0:
        return []
    if context is None:
        raise ValueError("剧照文件名需要路径渲染上下文")
    engine = PathEngine(template)
    width = len(str(count))
    names: list[str] = []
    for index in range(1, count + 1):
        variables = {**context.variables, "index": str(index), "index_padded": f"{index:0{width}d}"}
        name = engine.render(TemplateContext.from_mapping(variables))
        # 隐藏文件与无主干的名字媒体服务器不认, 分隔符会写到目录之外.
        if not name or name.startswith(".") or "/" in name or "\\" in name:
            raise ValueError(f"剧照文件名模板 {template!r} 渲染结果不是合法的文件名: {name!r}")
        if name in names:
            # 映射语法可以把不同序号映到同一个名字, 静默覆盖会让剧照少几张.
            raise ValueError(f"剧照文件名模板 {template!r} 渲染出重复名字: {name!r} (第 {index} 张)")
        names.append(name)
    return names


def render_path_template(template: str, variables: dict[str, str]) -> str:
    return PathEngine(template).render(TemplateContext.from_mapping(variables))


def resolve_paths(
    library: Library,
    metadata: Metadata,
    ext: str = "",
    cd: int | None = None,
    source_path: Path | None = None,
    file_info: FileInfo | None = None,
    safe_dirs: Sequence[Path] | None = (),
    actor_genders: Mapping[str, ActorGender] | None = None,
    number_dir: str | None = None,  # (fork)
) -> ResolvedPaths:
    """(fork) ``safe_dirs is None`` 时不限制绝对模板写出的路径; 相对模板仍须在 base_path 下.

    ``number_dir`` 给出时 (同号两部片整理撞名后重算), 视频与链接路径里由 ``{number}`` 渲染出的**目录**那一段按它渲染
    (如 ``ABC-123 (2009)``), 文件名与 ``{number}`` 的其它用法不变.
    """
    base_path = Path(library.path)
    ctx = TemplateContext.from_metadata(
        metadata,
        ext=ext,
        source_path=source_path,
        file_info=file_info,
        cd=cd,
        actor_genders=actor_genders,
        library_root=base_path,
    )

    # 先渲染视频, 注入 `{video_*}` 后再渲染链接与刮削产物.
    video = PathEngine(library.video_template).resolve(ctx, base_path, safe_dirs)
    if path_key(video) == path_key(base_path):
        # 空模板或唯一占位符取值落空时, 视频路径退化为库根目录; 后续会以与原因无关的错误失败, 或按库根名在库外落盘.
        raise ValueError(f"视频模板解析为库根目录: {library.video_template!r}")
    if number_dir is not None:  # (fork)
        alt = TemplateContext(variables={**ctx.variables, "number": number_dir}, library_root=base_path)
        video = PathEngine(library.video_template).resolve(alt, base_path, safe_dirs).parent / video.name
    ctx.apply_video(video, base_path)
    link = _resolve_link_path(library, ctx, base_path, safe_dirs)
    if number_dir is not None and link is not None:  # (fork)
        alt = TemplateContext(variables={**ctx.variables, "number": number_dir}, library_root=base_path)
        shifted = _resolve_link_path(library, alt, base_path, safe_dirs)
        assert shifted is not None
        link = shifted.parent / link.name
    ctx.apply_link(link)

    companions = _render_companions(library, ctx, base_path, safe_dirs)  # (fork)

    return ResolvedPaths(video=video, link=link, context=ctx, **companions.model_dump())


def resolve_companion_paths(
    library: Library,
    metadata: Metadata,
    video_path: Path,
    *,
    file_info: FileInfo | None = None,
    safe_dirs: Sequence[Path] | None = (),
    actor_genders: Mapping[str, ActorGender] | None = None,
) -> ResolvedPaths:
    """按视频**当前位置与文件名**渲染 thumb / poster / fanart / extrafanart / nfo / trailer 模板.

    不按视频模板重算视频路径: 视频已落在库里, 它的名字可能与视频模板现在的渲染结果不同
    (例如模板含 ``[-{sub?}]`` 而文件后来才有字幕), 附属文件必须跟着现有文件名走.
    不渲染链接: ``{link_*}`` 与 ``{video_*}`` 同取视频当前位置; 设置了链接模板的库由调用方跳过.
    """
    base_path = Path(library.path)
    ctx = TemplateContext.from_metadata(
        metadata,
        ext=video_path.suffix.lstrip("."),
        source_path=video_path,
        file_info=file_info,
        actor_genders=actor_genders,
        library_root=base_path,
    )
    ctx.apply_video(video_path, base_path)  # (fork)
    ctx.apply_link(None)
    companions = _render_companions(library, ctx, base_path, safe_dirs)
    return ResolvedPaths(video=video_path, context=ctx, **companions.model_dump())


class _CompanionPaths(BaseModel):
    """六个附属文件模板的渲染结果."""

    thumb: Path
    poster: Path
    fanart: Path
    extrafanart_dir: Path
    nfo: Path
    trailer: Path


def _render_companions(
    library: Library, ctx: TemplateContext, base_path: Path, safe_dirs: Sequence[Path] | None
) -> _CompanionPaths:
    """ctx 已注入 ``{video_*}`` 与 ``{link_*}`` 后渲染 thumb / poster / fanart / extrafanart / nfo / trailer."""

    def render(template: str | None, default: str) -> Path:
        return PathEngine(template or default).resolve(ctx, base_path, safe_dirs)

    return _CompanionPaths(
        thumb=render(library.thumb_template, THUMB_TEMPLATE_DEFAULT),
        poster=render(library.poster_template, POSTER_TEMPLATE_DEFAULT),
        fanart=render(library.fanart_template, FANART_TEMPLATE_DEFAULT),
        extrafanart_dir=render(library.extrafanart_template, EXTRAFANART_TEMPLATE_DEFAULT),
        nfo=render(library.nfo_template, NFO_TEMPLATE_DEFAULT),
        trailer=render(library.trailer_template, TRAILER_TEMPLATE_DEFAULT),
    )


def _resolve_link_path(
    library: Library,
    ctx: TemplateContext,
    base_path: Path,
    safe_dirs: Sequence[Path] | None,
) -> Path | None:
    """结果必须在库外: 库外指链接文件自身所在的位置, 判定只解析父目录链.

    链接文件已指向库内视频时, 判定的是文件落在哪里, 不是它指向的视频, 因此仍然通过校验.
    此时 `{video_dir}` / `{video_name}` / `{video_relpath}` 已注入, `{link_dir}` / `{link_name}` 尚未注入.
    """
    template = normalize_link_template(library.link_template)
    if template is None:
        return None
    link = PathEngine(template).resolve(ctx, base_path, safe_dirs)
    if library.link_mode == LinkMode.STRM:
        link = link.with_suffix(".strm")
    if is_descendant(link.parent, base_path):
        raise ValueError(f"链接模板必须解析到库根之外: {link} 位于 {base_path} 之下")
    return link


def resolve_subtitle_path(
    library: Library,
    metadata: Metadata,
    subtitle_source: Path,
    *,
    video_dir: Path,
    link_dir: Path | None = None,
    video_name: str = "",
    video_dest: Path | None = None,
    link_name: str | None = None,
    source_path: Path | None = None,
    file_info: FileInfo | None = None,
    safe_dirs: Sequence[Path] | None = (),
    actor_genders: Mapping[str, ActorGender] | None = None,
    template: str | None = None,  # (fork)
) -> Path:
    """(fork) `{ext}` / `{raw_srt_name}` / `{srt_suffix}` 取自该字幕源文件; `{raw_name}` / `{raw_dir}` / `{raw_relpath}` 仍是视频源.
    `{video_dir}` / `{video_name}` 为整理后视频父目录与文件名 (不含扩展名);
    `{video_relpath}` 为整理后视频相对库根目录的路径 (`video_dest` 未传时为空);
    `{link_dir}` / `{link_name}` 为链接父目录与文件名 (未设置链接时分别与视频侧相同).
    (fork) `template` 非空时取代库的字幕模板 (撞名退回旧规则用).
    默认模板让字幕名跟随整理后的视频名, 保留字幕源文件名里视频名之后的部分.
    """
    base_path = Path(library.path)
    ctx = TemplateContext.from_metadata(
        metadata,
        source_path=source_path,
        file_info=file_info,
        actor_genders=actor_genders,
        library_root=base_path,
    )
    if video_dest is not None:
        ctx.apply_video(video_dest, base_path)
    else:
        ctx.variables["video_dir"] = str(video_dir)
        ctx.variables["video_name"] = video_name
        ctx.variables["video_relpath"] = ""
    ctx.apply_link(None)
    if link_dir is not None:
        ctx.variables["link_dir"] = str(link_dir)
    if link_name is not None:
        ctx.variables["link_name"] = link_name
    ctx.apply_subtitle(subtitle_source)
    template = template or library.subtitle_template or SUBTITLE_TEMPLATE_DEFAULT  # (fork)
    return PathEngine(template).resolve(ctx, base_path, safe_dirs)
