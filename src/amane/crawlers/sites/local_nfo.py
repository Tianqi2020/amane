"""旧 NFO 来源: 读视频同目录里既有的 Kodi ``<movie>`` NFO (旧版 MDCx 等工具生成, 可能经手动修改).

不经 HTTP, override ``fetch()``. 只在查询带视频路径时可用; 找不到、读不出或解析失败都返回 None,
不中断多源聚合. 已备份的 ``.nfo.bak`` 优先于 ``.nfo``: 备份只做一次, 它才是最早的原件,
而 ``.nfo`` 可能已是本程序写出的结果.
图片字段不输出: 本地图片由整理时「只补缺」保留在原处, 不经 Resource 下载链路.
"""

import hashlib
import os
import re
import time
import xml.etree.ElementTree as ET  # 本地用户文件; expat 不取外部实体, 且自带实体膨胀防护
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, override

from ... import task_issues  # (fork)
from ...enums import SiteName
from ...library import outputs
from ...net.connectivity import ConnectivityOutcome, SkipReason
from ...parsing.actor_name import drop_ui_labels
from ...parsing.generated_tags import LABEL_FIELDS, NfoTagRules, clean_imported_tags
from ...parsing.nfo_files import NFO_BACKUP_SUFFIX, NFO_SUFFIX, is_nfo_backup, mirror_source_name, nfo_backup_path
from ...sources.safeopen import DatabaseUnavailable
from ...utils.name_key import strip_custom_marker
from ...utils.text import strip_promo_boilerplate
from ...utils.threads import in_thread
from ..base import Crawler, CrawlerProfile
from ..http import CapturedPage, capture_detail, record_source_page
from ..models import FetchOptions, FilmActor, MediaMetadata, SearchQuery

if TYPE_CHECKING:
    from ...config import SiteConfig
    from ..http import HttpClient

# 单个 NFO 的读取上限; 正常文件只有几 KB, 超出视为异常文件不读.
_MAX_NFO_BYTES = 4 * 1024 * 1024


def _normalize_number(number: str) -> str:
    return re.sub(r"[\s_-]", "", number).upper()


_TRAILING_MARKS = " \t\u3000\u32a5"
"""标题末尾的字幕标记 ``\u32a5`` (CIRCLED IDEOGRAPH CENTRE) 与其前后的空白."""


def _strip_number_prefix(number: str, title: str) -> str:
    """NFO 标题常是「番号 + 标题」, 旧工具还会在末尾加 ``㊥``: 去掉开头的番号与结尾的标记.

    番号后须为非字母数字, 不吞掉 ``ABF-062`` 这类更长番号的后缀.
    """
    text = title.strip().rstrip(_TRAILING_MARKS)
    match = re.match(re.escape(number), text, re.IGNORECASE)
    if match is None:
        return text
    rest = text[match.end() :]
    if rest and rest[0].isalnum():
        return text
    return rest.strip(" \t-_:：")


def _text(root: ET.Element, *tags: str) -> str | None:
    """按顺序取第一个非空的直接子元素文本."""
    for tag in tags:
        for node in root.findall(tag):
            if node.text and node.text.strip():
                return node.text.strip()
    return None


def _texts(root: ET.Element, path: str) -> list[str]:
    return [node.text.strip() for node in root.findall(path) if node.text and node.text.strip()]


def _dedupe(values: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            out.append(value)
    return out


# 旧版 MDCx 把条目字段以「标签名: 值」混写进 <genre>/<tag>; 这些不是标签, 拆回字段或丢弃 (表在 parsing/generated_tags.py).
_LABEL_RE = re.compile(r"^\s*([^\s:：]{1,4})\s*[:：]\s*(.*?)\s*$")
_HIRAGANA_RE = re.compile(r"[぀-ゟ]")
_JAPANESE_HIRAGANA_RATIO = 0.04
_BR_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
# 机翻工具追加的署名行.
_CREDIT_RE = re.compile(r"^(由\s*\S+\s*提供翻译|Translated by .+)$", re.IGNORECASE)
_JSON_ESCAPE_RE = re.compile(r"\\u([0-9a-fA-F]{4})")


def _split_labelled(tags: list[str]) -> tuple[list[str], dict[str, list[str]]]:
    """拆出「标签名: 值」形式的伪标签: 值是条目字段的拆回字段, 其余已知的丢弃."""
    plain: list[str] = []
    labelled: dict[str, list[str]] = {}
    for tag in tags:
        match = _LABEL_RE.match(tag)
        field = LABEL_FIELDS.get(match.group(1)) if match else None
        if match and field:
            if field != "drop" and match.group(2):
                labelled.setdefault(field, []).append(match.group(2))
            continue
        plain.append(tag)
    return plain, labelled


# 只有「特集 / 特辑 / 特色 / 特典」之类栏目词 (带点缀符号) 的段落.
_PROMO_HEADWORD_RE = re.compile(r"[\s▼▽■□◆◇●○★☆【】\[\]（）()「」『』:：]*(?:特集|特辑|特輯|特色|特典)[\s…]*")


def _is_japanese(paragraph: str) -> bool:
    """平假名占非空白字符的比例 >= 4% 算日文; 片假名不算 (中文里的外来词与人名常用片假名)."""
    chars = [ch for ch in paragraph if not ch.isspace()]
    if not chars:
        return False
    return sum(1 for ch in chars if _HIRAGANA_RE.match(ch)) / len(chars) >= _JAPANESE_HIRAGANA_RATIO


def _clean_plot(plot: str | None) -> str | None:
    """旧工具写「中文译文 + 日文原文 + 翻译署名」(顺序不定): 去署名, 只留非日文段落, 日文段不要求在结尾.

    段间可以是 ``<br>  <br>`` (中间有空白)、``<br>`` 换行 ``<br>`` 或空行. 全是日文 (没有译文) 时无从取舍:
    只有一段日文就取那一段原文交给本程序按设置翻译, 否则原样保留各段.
    """
    if plot is None:
        return None
    lines = [line.strip() for line in _BR_RE.sub("\n", plot).splitlines()]
    paragraphs: list[str] = []
    current: list[str] = []
    for line in [*lines, ""]:
        if line and not _CREDIT_RE.match(line):
            current.append(line)
        elif current:
            paragraphs.append("\n".join(current))
            current = []
    if not paragraphs:
        return None
    # 机翻把「特集 / 特典」入口拆成单独的短段落时, 这类段落不是正文.
    paragraphs = [paragraph for paragraph in paragraphs if not _PROMO_HEADWORD_RE.fullmatch(paragraph)] or paragraphs
    kept = [paragraph for paragraph in paragraphs if not _is_japanese(paragraph)]
    if kept:
        return "\n\n".join(kept)
    return paragraphs[0] if len(paragraphs) == 1 else "\n\n".join(paragraphs)


def _parse_int(value: str | None) -> int | None:
    if value is None:
        return None
    match = re.match(r"\d+", value)
    return int(match.group()) if match else None


def _parse_float(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        parsed = float(value)
    except ValueError:
        return None
    return parsed if parsed > 0 else None


# 手写或旧工具写出的 NFO 常带未转义的 &; 不是实体开头的 & 一律视为字面字符.
_BARE_AMP_RE = re.compile(rb"&(?!(?:[A-Za-z][A-Za-z0-9]*|#[0-9]+|#x[0-9A-Fa-f]+);)")


def _parse_xml(content: bytes) -> ET.Element | None:
    """严格解析失败时转义裸 & 后重试一次; 其它语法错误仍判为无法解析."""
    try:
        return ET.fromstring(content)
    except ET.ParseError:
        pass
    try:
        return ET.fromstring(_BARE_AMP_RE.sub(b"&amp;", content))
    except ET.ParseError:
        return None


def parse_nfo(content: bytes, number: str, *, tag_rules: Sequence[NfoTagRules] = ()) -> MediaMetadata | None:
    """解析 ``<movie>`` NFO. 根元素不是 ``movie`` 或 XML 非法时返回 None.

    ``number`` 是本次查询的番号, 用于剥离标题前缀与番号前缀标签; NFO 自带的 ``<num>`` 由调用方校验.
    标签里的生成型标记 (文件属性、片商等伪标签、番号前缀、促销) 丢弃, 拼坏的 ``X·4P`` 拆开 (``clean_imported_tags``);
    ``tag_rules`` 是当前与默认的 NFO 标签写法, 不给时只按旧工具固定的写法判断.
    """
    root = _parse_xml(content)
    if root is None or root.tag != "movie":
        return None

    title = _text(root, "title", "originaltitle")
    actors = [FilmActor(name=name) for name in drop_ui_labels(_dedupe(_texts(root, "actor/name")))]
    # 媒体服务器把 <tag> 与 <genre> 当成两套, 旧工具常两边各写一份: 合并去重.
    tags, labelled = _split_labelled(_dedupe([*_texts(root, "tag"), *_texts(root, "genre")]))
    tags = clean_imported_tags(tags, tag_rules, number)
    studio = _text(root, "studio", "maker") or next(iter(labelled.get("studio", [])), None)
    publisher = _text(root, "publisher", "label") or next(iter(labelled.get("publisher", [])), None)
    series = _text(root, "series") or next(iter(labelled.get("series", [])), None)
    if series is None:
        # <set> 只是媒体服务器的合集; 旧工具有时把发行商写进去, 与发行商相同时不当系列.
        collection = _text(root, "set/name", "set")
        series = collection if collection != publisher else None
    if series:
        series = strip_custom_marker(series)  # (fork) 「(自定义)」是旧库手加的前缀标记, 不是系列名的一部分
    source_url = _text(root, "website")

    return MediaMetadata(
        number=number,
        title=(_strip_number_prefix(number, title) or None) if title else None,
        actors=actors,
        studio=studio,
        publisher=publisher,
        release=_text(root, "premiered", "releasedate", "release"),
        runtime=_parse_int(_text(root, "runtime")),
        tags=tags,
        series=series,
        plot=strip_promo_boilerplate(_clean_plot(_text(root, "plot", "outline"))),
        score=_parse_float(_text(root, "rating")),
        score_max=10,
        # 旧工具把 URL 里的 & 写成了 JSON 转义的字面量 \u0026.
        source_url=_JSON_ESCAPE_RE.sub(lambda m: chr(int(m.group(1), 16)), source_url) if source_url else None,
        directors=_dedupe([*_texts(root, "director"), *labelled.get("directors", [])]),
    )


def nfo_number(content: bytes) -> str | None:
    root = _parse_xml(content)
    return _text(root, "num") if root is not None else None


@dataclass(frozen=True)
class LegacyNfoFile:
    """读到的旧 NFO: 路径、原文与读取时的文件信息 (大小、修改时间、哈希), 第一层的页面记录用."""

    path: Path
    content: bytes
    size: int
    mtime_ns: int
    sha256: str
    is_backup: bool

    @property
    def mtime(self) -> datetime:
        return datetime(1970, 1, 1, tzinfo=UTC) + timedelta(microseconds=self.mtime_ns // 1000)


def _read_strict(path: Path) -> tuple[bytes, os.stat_result] | None:
    """文件不在或超过上限返回 ``None``; (fork) 读不出抛 ``OSError``: 读不到不等于没有旧 NFO."""
    try:
        stat = path.stat()
        if stat.st_size > _MAX_NFO_BYTES:
            return None
        return path.read_bytes(), stat
    except FileNotFoundError:
        return None


def _read_limited(path: Path) -> tuple[bytes, os.stat_result] | None:
    try:
        return _read_strict(path)
    except OSError:
        return None


def _legacy_file(path: Path, read: tuple[bytes, os.stat_result]) -> LegacyNfoFile:
    content, stat = read
    return LegacyNfoFile(
        path=path,
        content=content,
        size=len(content),
        mtime_ns=stat.st_mtime_ns,
        sha256=hashlib.sha256(content).hexdigest(),
        is_backup=is_nfo_backup(path),
    )


@in_thread
def is_own_output(found: LegacyNfoFile) -> bool:
    """这份 NFO 是不是 Amane 自己写出来的 (成果清单里该路径当前就是同哈希的 Amane 写入): 是的话它不是外部来源, 不能记成第一层的旧 NFO 快照.
    ``.bak`` 备份一定是用户原件; 清单打不开时按「不是」算 (宁可多记一份, 也不丢用户原件)."""
    if found.is_backup:
        return False
    try:
        return outputs.is_own_file(found.path, found.sha256)  # (fork, Q554)
    except DatabaseUnavailable:
        return False


def nfo_source_page(found: LegacyNfoFile, *, fetched_at: datetime | None = None) -> CapturedPage:
    """旧 NFO 文件作为第一层的一份「页面」: 原文进原文库 (按哈希去重、只留本机), 文件信息记在页面的来源列里."""
    return CapturedPage(
        method="FILE",
        url=str(found.path),
        final_url=None,
        http_status=None,
        content_type="application/xml",
        fetched_at=fetched_at or datetime.now(UTC),
        rendered=False,
        truncated=False,
        body=found.content,
        origin_kind="file",
        origin_time=found.mtime,
        origin_detail={"size": found.size, "mtime_ns": found.mtime_ns, "is_backup": found.is_backup},
    )


@in_thread
def find_legacy_nfo(video_path: Path, number: str) -> LegacyNfoFile | None:
    """定位视频对应的旧 NFO 并读出字节 (连同大小、修改时间、哈希).

    先找与视频同名的 ``.nfo.bak`` / ``.nfo``; 找不到时 (多分集共用一份 NFO 等) 在同目录里找 ``<num>``
    与番号一致的那一份, 备份优先. 同名文件不校验 ``<num>``: 旧 NFO 的番号本身可能写错.
    带 Amane 标记的 ``movie.nfo`` 副本 (``media/movie_nfo.py``) 是本程序自己的输出, 不当旧 NFO. 普通 NFO 没有作者标记,
    认不出是不是本程序写的 (未解决: 整理后新目录里只剩本程序写的 NFO 时, 之后的带文件导入会把它当旧 NFO).

    (fork) 目录列不出、候选文件读不出且别处也没找到时抛 ``OSError``, 调用方记成出错, 不能记成「没有旧 NFO」.
    """
    directory = video_path.parent
    same_name = directory / f"{video_path.stem}{NFO_SUFFIX}"
    unreadable: OSError | None = None
    for candidate in (nfo_backup_path(same_name), same_name):
        try:
            read = _read_strict(candidate)
        except IsADirectoryError:
            continue
        except OSError as exc:
            unreadable = exc
            continue
        if read is not None and mirror_source_name(read[0]) is None:
            return _legacy_file(candidate, read)

    try:
        entries = sorted(directory.iterdir(), key=lambda p: (not is_nfo_backup(p), p.name))
    except FileNotFoundError, NotADirectoryError:
        return None
    wanted = _normalize_number(number)
    for entry in entries:
        name = entry.name.lower()
        if not name.endswith((NFO_SUFFIX, NFO_SUFFIX + NFO_BACKUP_SUFFIX)):
            continue
        if entry.is_dir():
            continue
        try:
            read = _read_strict(entry)
        except OSError as exc:
            unreadable = exc
            continue
        if read is None or mirror_source_name(read[0]) is not None:
            continue
        found = nfo_number(read[0])
        if found is not None and _normalize_number(found) == wanted:
            return _legacy_file(entry, read)
    if unreadable is not None:
        raise unreadable
    return None


class LocalNfoCrawler(Crawler):
    @classmethod
    def profile(cls) -> CrawlerProfile:
        # base_url 仅占位 (本源不发 HTTP); 保留以满足注册表 / 限速器构建约定.
        return CrawlerProfile(name=SiteName.LOCAL_NFO, base_url="http://localhost")

    def __init__(self, client: HttpClient, config: SiteConfig | None = None, tag_rules: Sequence[NfoTagRules] = ()):
        super().__init__(client, config=config)
        self._tag_rules = tag_rules

    @override
    async def check_connectivity(self) -> ConnectivityOutcome:
        """数据来自视频旁的本地文件, 没有可探测的站点入口."""
        return ConnectivityOutcome.skipped(SkipReason.NO_HTTP_UPSTREAM)

    @override
    async def fetch(self, query: SearchQuery, options: FetchOptions | None = None) -> MediaMetadata | None:
        # 详情阶段截取 (见 ``crawlers.http.capture_detail``).
        with capture_detail():
            return await self._fetch_detail(query, options)

    async def _fetch_detail(self, query: SearchQuery, options: FetchOptions | None = None) -> MediaMetadata | None:
        if not query.file_path:
            self.logger.debug("no video path, skip")
            return None
        t0 = time.monotonic()
        found = await find_legacy_nfo(Path(query.file_path), query.number)
        elapsed = round(time.monotonic() - t0, 3)
        if found is None:
            self.logger.info("miss", duration_s=elapsed)
            return None
        path = found.path
        if await is_own_output(found):
            # (fork, 2026-12-19) 视频旁的 NFO 是 Amane 自己写出来的 (成果清单里同哈希): 拿自己写的结果当来源会回灌, 整份不读.
            self.logger.info("skip own output", path=str(path), duration_s=elapsed)
            return None
        self._record_file(found)
        result = parse_nfo(found.content, query.number, tag_rules=self._tag_rules)
        if result is None:
            self.logger.warning("nfo unparsable", path=str(path))
            task_issues.warn("读旧 NFO", path.name, "文件内容不是合法的 NFO, 这次没用上")  # (fork)
            return None
        self.logger.info("hit", path=str(path), title=result.title, duration_s=elapsed)
        return result

    @staticmethod
    def _record_file(found: LegacyNfoFile) -> None:
        """读到的文件放进当前详情阶段的截取器 (第一层按页面记下路径、大小、修改时间与原文哈希)."""
        page = nfo_source_page(found)
        record_source_page(
            method=page.method,
            url=page.url,
            body=page.body,
            content_type=page.content_type,
            origin_kind="file",
            origin_time=page.origin_time,
            origin_detail=page.origin_detail,
            fetched_at=page.fetched_at,
        )

    async def _search(self, query: SearchQuery, options: FetchOptions | None = None) -> str | None:
        return None

    async def _scrape(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        return None
