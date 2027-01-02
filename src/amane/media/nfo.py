"""Kodi ``<movie>`` NFO, 供 Emby / Jellyfin / Kodi 读取."""

import asyncio
import contextlib
import hashlib
import json
import os
import re
from collections.abc import Callable, Iterable, Mapping
from io import StringIO
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, unquote, urlsplit

import structlog

from ..config import NfoConfig
from ..enums import ActorGender, NfoTagCategory, NfoTagElement
from ..library import fsops, outputs
from ..library.journal import get_journal
from ..organize.template import actress_names
from ..utils.text import strip_illegal_xml_chars
from .movie_nfo import sync_after_write

if TYPE_CHECKING:
    from pathlib import Path

    from ..db.models import Metadata


logger = structlog.get_logger()

NFO_RENDER_VERSION = 1
"""NFO 渲染逻辑的版本: 改了 ``write_nfo`` 的写法 (元素、顺序、取值口径) 就加一; 它进 NFO 的依据设置指纹, 过期检查据此把「渲染方式变了」报成 ``stale_settings``."""

NFO_BASIS_FIELDS: tuple[str, ...] = (
    "number",
    "title",
    "plot",
    "release",
    "runtime",
    "actors",
    "score",
    "series",
    "studio",
    "publisher",
    "tags",
    "directors",
    "poster_urls",
    "thumb_urls",
    "trailer_urls",
    "external_ids",
    "discarded",
)
"""``write_nfo`` 读到的 Metadata 字段 (``score`` 是生效分 ``Metadata.score``, ``discarded`` 是 ``discarded_at`` 有没有值). NFO 的依据只算这些;
合同测试 (``tests/media/test_nfo_basis_contract.py``) 保证: 改这些以外的字段渲染不变, 改其中任一个渲染必变."""

NFO_SCORE_INPUTS: tuple[str, ...] = ("rating", "user_rating", "scores")
"""决定 ``score`` 的 Metadata 列 (它们的变化经 ``score`` 反映到 NFO)."""

NFO_RENDER_SETTINGS: tuple[str, ...] = ("tags", "write_set", "male_actors", "lockdata", "mpaa")
"""``NfoConfig`` 里会改变渲染结果的设置 (其余如 ``backup_existing`` 只管整理流程, 不进依据的设置指纹)."""


def _hash(value: object) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def external_id_items(metadata: Metadata) -> dict[str, str]:
    """NFO 里会写出的外部 ID 元素 (元素名 -> 值); 同名元素只写第一个, 认不出的来源不写."""
    out: dict[str, str] = {}
    for source_key, ext_id in (metadata.external_ids or {}).items():
        tag = _external_id_tag(source_key)
        value = nfo_external_id(source_key, ext_id)
        if value and tag is not None and tag not in out:
            out[tag] = value
    return out


def hash_value(value: object) -> str:
    """依据里一个字段取值的哈希 (与 ``basis_field_hashes`` 同口径; 补丁算「改前 / 改后」哈希用)."""
    return _hash(value)


def basis_field_values(
    metadata: Metadata,
    *,
    actor_genders: Mapping[str, ActorGender] | None = None,
    options: NfoConfig | None = None,
) -> dict[str, object]:
    """NFO 实际读到的各字段取值 (与 ``write_nfo`` 同口径: 图片 / 预告只取第一个外部网址, 外部 ID 取写出的元素;
    演员按 ``options.male_actors`` 与 ``actor_genders`` 去掉男演员, 与写出的 ``<actor>`` 名单一致)."""
    actors = list(metadata.actors or [])
    if not (options if options is not None else NfoConfig()).male_actors:
        actors = list(actress_names(actors, actor_genders))
    return {
        "number": metadata.number,
        "title": metadata.title,
        "plot": metadata.plot,
        "release": metadata.release,
        "runtime": metadata.runtime,
        "actors": actors,
        "score": metadata.score,
        "series": metadata.series,
        "studio": metadata.studio,
        "publisher": metadata.publisher,
        "tags": list(metadata.tags or []),
        "directors": list(metadata.directors or []),
        "poster_urls": first_external_url(metadata.poster_urls or []),
        "thumb_urls": first_external_url(metadata.thumb_urls or []),
        "trailer_urls": first_external_url(metadata.trailer_urls or []),
        "external_ids": external_id_items(metadata),
        "discarded": metadata.discarded_at is not None,
    }


def basis_field_hashes(
    metadata: Metadata,
    *,
    actor_genders: Mapping[str, ActorGender] | None = None,
    options: NfoConfig | None = None,
) -> dict[str, str]:
    """``NFO_BASIS_FIELDS`` 各字段当前取值的哈希 (写出时记进成果清单, 过期检查时重算比对)."""
    return {
        name: _hash(value)
        for name, value in basis_field_values(metadata, actor_genders=actor_genders, options=options).items()
    }


def render_settings_fingerprint(options: NfoConfig | None) -> str:
    """会改变渲染结果的 NFO 设置与渲染版本的指纹."""
    opts = options if options is not None else NfoConfig()
    dumped = opts.model_dump(mode="json")
    return _hash({"v": NFO_RENDER_VERSION, **{name: dumped.get(name) for name in NFO_RENDER_SETTINGS}})


_XML_ESCAPE_MAP: dict[str, str] = {
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    "'": "&apos;",
    '"': "&quot;",
}


def _escape_xml(text: str) -> str:
    """写进 XML 文本节点: 先剥非法字符 (存量脏数据兜底), 再转义; 换行原样保留."""
    escaped = strip_illegal_xml_chars(text)
    for char, entity in _XML_ESCAPE_MAP.items():
        escaped = escaped.replace(char, entity)
    return escaped


_XML_NAME_INVALID_RE = re.compile(r"[^A-Za-z0-9_.\-]")


def _external_id_tag(source_key: str) -> str | None:
    """外部 ID 的元素名 ``<{来源}id>``; 来源名为空时返回 None.

    ``external_ids`` 的键是抓取缓存键, 多语言来源带 ``:语言`` 后缀. 冒号在 XML 中是命名空间前缀,
    未声明就会让 Emby 等按命名空间解析的读取器整份拒收, 因此只取来源名; 插件来源名里
    XML 名称不允许的字符替换为下划线.
    """
    site = _XML_NAME_INVALID_RE.sub("_", source_key.partition(":")[0].strip())
    if not site:
        return None
    if not (site[0].isalpha() or site[0] == "_"):
        site = f"_{site}"
    return f"{site}id"


_HTTP_PREFIXES = ("http://", "https://")


def is_external_url(value: str) -> bool:
    return value.strip().lower().startswith(_HTTP_PREFIXES)


def first_external_url(urls: Iterable[str]) -> str | None:
    """第一个 http(s) 外部网址. 内部接口 (``/api/resources/<hash>``) 与派生定位串不是 Emby / Kodi 能打开的地址, 一律跳过."""
    for url in urls:
        if isinstance(url, str) and is_external_url(url):
            return url.strip()
    return None


_DMM_CID_PATH_RE = re.compile(r"/cid=([^/?#&]+)")
_PRODUCT_DETAIL_RE = re.compile(r"/product/product_detail/([^/?#]+)")
_JAVDB_ID_RE = re.compile(r"/v/([^/?#]+)")
_FC2_ARTICLE_RE = re.compile(r"/article/(\d+)")


_JAVBUS_LANG_SEGMENTS = frozenset({"ja", "en", "ko", "zh", "cn", "tw", "zh-cn", "zh-tw", "zh-hans", "zh-hant"})


def _last_path_segment(path: str) -> str | None:
    """最后一段路径; 语言前缀段 (``/ja/``、``/en/`` 等) 不是 ID."""
    segments = [seg for seg in path.split("/") if seg and seg.lower() not in _JAVBUS_LANG_SEGMENTS]
    return unquote(segments[-1]) if segments else None


def _id_from_url(site: str, url: str) -> str | None:
    parts = urlsplit(url)
    query = parse_qs(parts.query)
    match site:
        case "dmm":
            for key in ("id", "cid", "content"):
                if query.get(key) and query[key][0].strip():
                    return query[key][0].strip()
            found = _DMM_CID_PATH_RE.search(parts.path)
            return unquote(found.group(1)) if found else None
        case "javbus":
            return _last_path_segment(parts.path)
        case "javdb":
            found = _JAVDB_ID_RE.search(parts.path)
        case "mgstage":
            found = _PRODUCT_DETAIL_RE.search(parts.path)
        case "fc2":
            found = _FC2_ARTICLE_RE.search(parts.path)
        case _:
            return None
    return unquote(found.group(1)) if found else None


def nfo_external_id(source_key: str, value: object) -> str | None:
    """写进 ``<{来源}id>`` 的值: 站点自己的 ID, 绝不是网址.

    多数爬虫把页面网址存进 ``external_ids`` (别的功能会用到), 写 NFO 时在这里转成 ID:
    dmm 取 cid (``id=`` / ``cid=`` / ``content=`` 参数, 或路径里的 ``/cid=xxx/``), javbus 取番号段,
    javdb 取 ``/v/`` 后的段, mgstage 取 ``product_detail`` 后的段, fc2 取 ``/article/`` 后的数字.
    取不出 (网址形状不认识, 或来源不在上面几个里) 返回 None, 调用方就不写该元素. 本来就是 ID 的值原样返回.
    """
    text = str(value).strip() if value is not None else ""
    if not text:
        return None
    if not is_external_url(text) and "/" not in text:
        return text
    site = source_key.partition(":")[0].strip().lower()
    return _id_from_url(site, text) if is_external_url(text) else None


def _title_with_number(number: str, title: str) -> str:
    """NFO 显示标题: 「番号 + 空格 + 标题」; 标题已以番号开头时不再重复拼接.

    番号后须为非字母数字, 否则 ``ABF-06`` 会把 ``ABF-062`` 当作自己的前缀.
    """
    text = title.strip()
    if number:
        match = re.match(re.escape(number), text, re.IGNORECASE)
        if match is not None:
            rest = text[match.end() :]
            if not rest or not rest[0].isalnum():
                text = rest.strip()
    return f"{number} {text}".strip()


def _tag_items(
    metadata: Metadata, *, has_subtitle: bool, definition_label: str | None, frame_rate_label: str | None
) -> list[tuple[NfoTagCategory, str | None]]:
    """各类标签的值, 按类别顺序; 没有值 (None) 的类别在 ``_write_tags`` 里跳过, 中文字幕以 ``""`` 表示有."""
    studio = (metadata.studio or "").strip() or None
    publisher = (metadata.publisher or "").strip() or None
    items: list[tuple[NfoTagCategory, str | None]] = [(NfoTagCategory.GENRES, tag) for tag in metadata.tags or []]
    items += [
        (NfoTagCategory.STUDIO, studio),
        (NfoTagCategory.PUBLISHER, publisher),
        (NfoTagCategory.DEFINITION, definition_label),
        (NfoTagCategory.FRAME_RATE, frame_rate_label),
        (NfoTagCategory.SUBTITLE, "" if has_subtitle else None),
        (NfoTagCategory.DISCARDED, "" if metadata.discarded_at is not None else None),
    ]
    return items


def _write_tags(code: StringIO, opts: NfoConfig, items: list[tuple[NfoTagCategory, str | None]]) -> None:
    written: set[tuple[str, str]] = set()
    for category, value in items:
        rule = opts.tags[category]
        if value is None or not rule.active:
            continue
        text = rule.template if category in (NfoTagCategory.SUBTITLE, NfoTagCategory.DISCARDED) else rule.text(value)
        if not text.strip():
            continue
        for element in (NfoTagElement.TAG, NfoTagElement.GENRE):
            if rule.element in (NfoTagElement.BOTH, element) and (element.value, text) not in written:
                written.add((element.value, text))
                code.write(f"  <{element.value}>{_escape_xml(text)}</{element.value}>\n")


def render_nfo_text(
    metadata: Metadata,
    options: NfoConfig | None = None,
    *,
    has_subtitle: bool = False,
    definition_label: str | None = None,
    frame_rate_label: str | None = None,
    format3d: str | None = None,
    actor_genders: Mapping[str, ActorGender] | None = None,
    original_title: str | None = None,
) -> str:
    """``write_nfo`` 写出的那份 NFO 文本 (不落盘). 参数含义见 ``write_nfo``; 弃置片的 ``.data`` 包也用它生成项目的 NFO."""
    opts = options if options is not None else NfoConfig()
    code = StringIO()
    code.write('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n')
    code.write("<movie>\n")

    if metadata.plot:
        # 长文本按纯文本写出: 转义后 "]]>" 不可能出现, CDATA 只带来非法 XML 的风险.
        plot_escaped = _escape_xml(metadata.plot)
        code.write(f"  <plot>{plot_escaped}</plot>\n")
        code.write(f"  <outline>{plot_escaped}</outline>\n")

    if metadata.release:
        code.write(f"  <premiered>{metadata.release}</premiered>\n")
        code.write(f"  <releasedate>{metadata.release}</releasedate>\n")
        year_match = re.match(r"(\d{4})", metadata.release)
        if year_match:
            code.write(f"  <year>{year_match.group(1)}</year>\n")

    code.write(f"  <num>{_escape_xml(metadata.number)}</num>\n")

    if metadata.title:
        title = _escape_xml(_title_with_number(metadata.number, metadata.title))
        code.write(f"  <title>{title}</title>\n")
        original = (
            _escape_xml(_title_with_number(metadata.number, original_title)) if original_title else title
        )  # (fork)
        code.write(f"  <originaltitle>{original}</originaltitle>\n")
        code.write(f"  <sorttitle>{title}</sorttitle>\n")

    if opts.mpaa:
        code.write(f"  <mpaa>{_escape_xml(opts.mpaa)}</mpaa>\n")

    actors = metadata.actors or []
    if not opts.male_actors:
        actors = actress_names(actors, actor_genders)
    if actors:
        for actor in actors:
            code.write("  <actor>\n")
            code.write(f"    <name>{_escape_xml(actor)}</name>\n")
            code.write("    <type>Actor</type>\n")
            code.write("  </actor>\n")

    if metadata.score is not None:
        # scores 已归一到十分制, 保留两位小数. 项目没有影评人评分来源, 不写 <criticrating>.
        code.write(f"  <rating>{metadata.score:.2f}</rating>\n")

    if metadata.runtime is not None:
        code.write(f"  <runtime>{metadata.runtime}</runtime>\n")

    if metadata.series:
        code.write(f"  <series>{_escape_xml(metadata.series)}</series>\n")
        if opts.write_set:
            code.write("  <set>\n")
            code.write(f"    <name>{_escape_xml(metadata.series)}</name>\n")
            code.write("  </set>\n")

    if metadata.studio:
        code.write(f"  <studio>{_escape_xml(metadata.studio)}</studio>\n")
        code.write(f"  <maker>{_escape_xml(metadata.studio)}</maker>\n")

    if metadata.publisher:
        code.write(f"  <publisher>{_escape_xml(metadata.publisher)}</publisher>\n")
        code.write(f"  <label>{_escape_xml(metadata.publisher)}</label>\n")

    _write_tags(
        code,
        opts,
        _tag_items(
            metadata,
            has_subtitle=has_subtitle,
            definition_label=definition_label,
            frame_rate_label=frame_rate_label,
        ),
    )

    # 图片与预告片元素只写外部网址: 内部接口地址 (裁剪海报等) 在媒体库之外没有意义. 没有外部网址就不写 --
    # 本地的 poster / thumb / trailer 文件由 Emby / Kodi 按文件名约定自己找到.
    if poster := first_external_url(metadata.poster_urls or []):
        code.write(f"  <poster>{_escape_xml(poster)}</poster>\n")

    if cover := first_external_url(metadata.thumb_urls or []):
        code.write(f"  <cover>{_escape_xml(cover)}</cover>\n")

    if trailer := first_external_url(metadata.trailer_urls or []):
        code.write(f"  <trailer>{_escape_xml(trailer)}</trailer>\n")

    if metadata.directors:
        for director in metadata.directors:
            code.write(f"  <director>{_escape_xml(director)}</director>\n")

    for tag, value in external_id_items(metadata).items():
        code.write(f"  <{tag}>{_escape_xml(value)}</{tag}>\n")

    if format3d and format3d != "NONE":
        code.write("  <fileinfo>\n    <streamdetails>\n      <video>\n")
        code.write(f"        <format3d>{_escape_xml(format3d)}</format3d>\n")
        code.write("      </video>\n    </streamdetails>\n  </fileinfo>\n")

    if opts.lockdata:
        code.write("  <lockdata>true</lockdata>\n")

    code.write("</movie>\n")
    return code.getvalue()


async def write_nfo(
    metadata: Metadata,
    nfo_path: Path,
    options: NfoConfig | None = None,
    *,
    has_subtitle: bool = False,
    definition_label: str | None = None,
    frame_rate_label: str | None = None,
    format3d: str | None = None,
    library_root: Path | None = None,
    actor_genders: Mapping[str, ActorGender] | None = None,
    original_title: str | None = None,  # (fork) 片名写中文版时的日文原名, 写进 <originaltitle>
    on_error: Callable[[Exception], None] | None = None,  # (fork) 返回 False 时的原因
) -> bool:
    """``options`` 为 None 时按 ``NfoConfig`` 默认值写出.

    标签按 ``options.tags`` 的各类写法写入 ``<genre>`` / ``<tag>``: 影片类型 (``metadata.tags``)、片商、发行商,
    以及调用方算好的显示值 ``definition_label`` (分辨率档位)、``frame_rate_label`` (如 "60fps") 与 ``has_subtitle``.
    同一元素内文本相同的只写一次. ``format3d`` 有值且不是 "NONE" 时写 Emby 认的 ``<fileinfo>`` 3D 标记.

    ``options.male_actors`` 为假 (默认) 时按 ``actor_genders`` 去掉明确为男的演员; 调用方传入的是演员库性别, 加上演员库未定、
    但有正面男性证据且没有女性证据的人 (``Repository.get_film_actor_genders``); 未入表或性别未知且没被判为男的保留.

    测试模式开启时, 已有的 NFO 先挪进存放处再新建 (见 ``library/fsops.py``); 关闭时原地覆盖.
    """
    opts = options if options is not None else NfoConfig()
    try:
        fsops.mkdir(nfo_path.parent, library_root=library_root)

        text = render_nfo_text(
            metadata,
            opts,
            has_subtitle=has_subtitle,
            definition_label=definition_label,
            frame_rate_label=frame_rate_label,
            format3d=format3d,
            actor_genders=actor_genders,
            original_title=original_title,
        )

        if get_journal().active:
            # 与下面的文本模式写入同一换行与编码规则.
            await asyncio.to_thread(
                fsops.create,
                nfo_path,
                lambda: fsops.write_text_atomic(nfo_path, text),  # (fork)
                library_root=library_root,
            )
        else:

            def write_and_record() -> None:
                # 判断「原来有没有」、写入、补记成果清单放在同一个线程里: 写完与记录之间被取消也不会漏记.
                existed = os.path.lexists(nfo_path)
                fsops.write_text_atomic(nfo_path, text)  # (fork)
                digest = None  # (fork, Q554) 记不进清单时备忘行带上内容哈希, 重启后还认得出是自己写的
                with contextlib.suppress(OSError):
                    digest = hashlib.sha256(nfo_path.read_bytes()).hexdigest()
                outputs.record_write(
                    nfo_path,
                    kind=outputs.OutputKind.NFO,
                    library_root=library_root,
                    existed=existed,
                    content_sha256=digest,
                )

            await asyncio.to_thread(write_and_record)

        logger.debug("nfo written", path=str(nfo_path))
        await asyncio.to_thread(sync_after_write, nfo_path, library_root=library_root)
        return True

    except Exception as exc:
        logger.exception("nfo write failed", path=str(nfo_path))
        if on_error is not None:  # (fork) 原因交给调用方写进任务结果
            on_error(exc)
        return False
