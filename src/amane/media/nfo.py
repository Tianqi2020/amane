"""Kodi ``<movie>`` NFO, 供 Emby / Jellyfin / Kodi 读取."""

import re
from io import StringIO
from typing import TYPE_CHECKING

import aiofiles
import structlog

from ..config import NfoConfig
from ..enums import NfoTagElement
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


def definition_tag_text(options: NfoConfig, label: str | None) -> str | None:
    """``definition_tag`` 模板套上显示档位 (``nfo_definition_label`` 的结果) 后的标签文本; 模板为空或没有档位时为 None."""
    if not options.definition_tag or label is None:
        return None
    return options.definition_tag.replace("{definition}", label)


async def write_nfo(
    metadata: Metadata,
    nfo_path: Path,
    options: NfoConfig | None = None,
    *,
    has_subtitle: bool = False,
    definition_label: str | None = None,
    format3d: str | None = None,
) -> bool:
    """``options`` 为 None 时按 ``NfoConfig`` 默认值写出.

    ``has_subtitle`` 为真且 ``subtitle_tag`` 非空时写字幕标签; ``definition_label`` (显示档位) 按 ``definition_tag``
    写分辨率标签. 都作为标签追加在 ``metadata.tags`` 之后, 已有同文本则不重复.
    ``format3d`` 有值且不是 "NONE" 时写 Emby 认的 ``<fileinfo>`` 3D 标记.
    """
    opts = options if options is not None else NfoConfig()
    try:
        nfo_path.parent.mkdir(parents=True, exist_ok=True)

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

        if metadata.actors:
            for actor in metadata.actors:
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

        tags = list(metadata.tags or [])
        extra_tags = [opts.subtitle_tag if has_subtitle else "", definition_tag_text(opts, definition_label) or ""]
        for extra in extra_tags:
            if extra and extra not in (t.strip() for t in tags):
                tags.append(extra)
        if tags:
            write_tag = opts.tag_elements in (NfoTagElement.BOTH, NfoTagElement.TAG)
            write_genre = opts.tag_elements in (NfoTagElement.BOTH, NfoTagElement.GENRE)
            for tag in tags:
                if tag:
                    if write_tag:
                        code.write(f"  <tag>{_escape_xml(tag)}</tag>\n")
                    if write_genre:
                        code.write(f"  <genre>{_escape_xml(tag)}</genre>\n")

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

        async with aiofiles.open(nfo_path, "w", encoding="UTF-8") as f:
            await f.write(code.getvalue())

        logger.debug("nfo written", path=str(nfo_path))
        return True

    except Exception:
        logger.exception("nfo write failed", path=str(nfo_path))
        return False
