"""Kodi ``<movie>`` NFO, 供 Emby / Jellyfin / Kodi 读取."""

import asyncio
import re
from collections.abc import Mapping
from io import StringIO
from typing import TYPE_CHECKING

import aiofiles
import structlog

from ..config import NfoConfig
from ..enums import ActorGender, NfoTagCategory, NfoTagElement
from ..library import fsops
from ..library.journal import get_journal
from ..organize.template import actress_names
from ..utils.text import strip_illegal_xml_chars

if TYPE_CHECKING:
    from pathlib import Path

    from ..db.models import Metadata


logger = structlog.get_logger()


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
) -> bool:
    """``options`` 为 None 时按 ``NfoConfig`` 默认值写出.

    标签按 ``options.tags`` 的各类写法写入 ``<genre>`` / ``<tag>``: 影片类型 (``metadata.tags``)、片商、发行商,
    以及调用方算好的显示值 ``definition_label`` (分辨率档位)、``frame_rate_label`` (如 "60fps") 与 ``has_subtitle``.
    同一元素内文本相同的只写一次. ``format3d`` 有值且不是 "NONE" 时写 Emby 认的 ``<fileinfo>`` 3D 标记.

    ``options.male_actors`` 为假 (默认) 时按 ``actor_genders`` 去掉明确为男的演员; 未入表或性别未知的保留.

    测试模式开启时, 已有的 NFO 先挪进存放处再新建 (见 ``library/fsops.py``); 关闭时原地覆盖.
    """
    opts = options if options is not None else NfoConfig()
    try:
        fsops.mkdir(nfo_path.parent, library_root=library_root)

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
            code.write(f"  <originaltitle>{title}</originaltitle>\n")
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

        if metadata.poster_url:
            code.write(f"  <poster>{_escape_xml(metadata.poster_url)}</poster>\n")

        if metadata.thumb_url:
            code.write(f"  <cover>{_escape_xml(metadata.thumb_url)}</cover>\n")

        if metadata.trailer_url:
            code.write(f"  <trailer>{_escape_xml(metadata.trailer_url)}</trailer>\n")

        if metadata.directors:
            for director in metadata.directors:
                code.write(f"  <director>{_escape_xml(director)}</director>\n")

        if metadata.external_ids:
            written_tags: set[str] = set()
            for source_key, ext_id in metadata.external_ids.items():
                tag = _external_id_tag(source_key)
                if ext_id and tag is not None and tag not in written_tags:
                    written_tags.add(tag)
                    code.write(f"  <{tag}>{_escape_xml(str(ext_id))}</{tag}>\n")

        if format3d and format3d != "NONE":
            code.write("  <fileinfo>\n    <streamdetails>\n      <video>\n")
            code.write(f"        <format3d>{_escape_xml(format3d)}</format3d>\n")
            code.write("      </video>\n    </streamdetails>\n  </fileinfo>\n")

        if opts.lockdata:
            code.write("  <lockdata>true</lockdata>\n")

        code.write("</movie>\n")

        if get_journal().active:
            text = code.getvalue()
            # 与下面的文本模式写入同一换行与编码规则.
            await asyncio.to_thread(
                fsops.create,
                nfo_path,
                lambda: nfo_path.write_text(text, encoding="UTF-8"),
                library_root=library_root,
            )
        else:
            async with aiofiles.open(nfo_path, "w", encoding="UTF-8") as f:
                await f.write(code.getvalue())

        logger.debug("nfo written", path=str(nfo_path))
        return True

    except Exception:
        logger.exception("nfo write failed", path=str(nfo_path))
        return False
