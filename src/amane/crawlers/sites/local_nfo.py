"""旧 NFO 来源: 读视频同目录里既有的 Kodi ``<movie>`` NFO (旧版 MDCx 等工具生成, 可能经手动修改).

不经 HTTP, override ``fetch()``. 只在查询带视频路径时可用; 找不到、读不出或解析失败都返回 None,
不中断多源聚合. 已备份的 ``.nfo.bak`` 优先于 ``.nfo``: 备份只做一次, 它才是最早的原件,
而 ``.nfo`` 可能已是本程序写出的结果.
图片字段不输出: 本地图片由整理时「只补缺」保留在原处, 不经 Resource 下载链路.
"""

import re
import time
import xml.etree.ElementTree as ET  # 本地用户文件; expat 不取外部实体, 且自带实体膨胀防护
from pathlib import Path
from typing import TYPE_CHECKING, override

from ...enums import SiteName
from ...net.connectivity import ConnectivityOutcome, SkipReason
from ...parsing.nfo_files import NFO_BACKUP_SUFFIX, NFO_SUFFIX, is_nfo_backup, nfo_backup_path
from ...utils.threads import in_thread
from ..base import Crawler, CrawlerProfile
from ..models import FetchOptions, FilmActor, MediaMetadata, SearchQuery

if TYPE_CHECKING:
    from ...config import SiteConfig
    from ..http import HttpClient

# 单个 NFO 的读取上限; 正常文件只有几 KB, 超出视为异常文件不读.
_MAX_NFO_BYTES = 4 * 1024 * 1024


def _normalize_number(number: str) -> str:
    return re.sub(r"[\s_-]", "", number).upper()


def _strip_number_prefix(number: str, title: str) -> str:
    """NFO 标题常是「番号 + 标题」; 去掉开头的番号, 不吞掉 ``ABF-062`` 这类更长番号的后缀."""
    text = title.strip()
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


def parse_nfo(content: bytes, number: str) -> MediaMetadata | None:
    """解析 ``<movie>`` NFO. 根元素不是 ``movie`` 或 XML 非法时返回 None.

    ``number`` 是本次查询的番号, 用于剥离标题前缀; NFO 自带的 ``<num>`` 由调用方校验.
    """
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        return None
    if root.tag != "movie":
        return None

    title = _text(root, "title", "originaltitle")
    actors = [FilmActor(name=name) for name in _dedupe(_texts(root, "actor/name"))]
    # 媒体服务器把 <tag> 与 <genre> 当成两套, 旧工具常两边各写一份: 合并去重.
    tags = _dedupe([*_texts(root, "tag"), *_texts(root, "genre")])
    series = _text(root, "series", "set/name")

    return MediaMetadata(
        number=number,
        title=(_strip_number_prefix(number, title) or None) if title else None,
        actors=actors,
        studio=_text(root, "studio", "maker"),
        publisher=_text(root, "publisher", "label"),
        release=_text(root, "premiered", "releasedate", "release"),
        runtime=_parse_int(_text(root, "runtime")),
        tags=tags,
        series=series,
        plot=_text(root, "plot", "outline"),
        score=_parse_float(_text(root, "rating")),
        score_max=10,
        source_url=_text(root, "website"),
        directors=_dedupe(_texts(root, "director")),
    )


def nfo_number(content: bytes) -> str | None:
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        return None
    return _text(root, "num")


def _read_limited(path: Path) -> bytes | None:
    try:
        if path.stat().st_size > _MAX_NFO_BYTES:
            return None
        return path.read_bytes()
    except OSError:
        return None


@in_thread
def find_legacy_nfo(video_path: Path, number: str) -> tuple[Path, bytes] | None:
    """定位视频对应的旧 NFO 并读出字节.

    先找与视频同名的 ``.nfo.bak`` / ``.nfo``; 找不到时 (多分集共用一份 NFO 等) 在同目录里找 ``<num>``
    与番号一致的那一份, 备份优先. 同名文件不校验 ``<num>``: 旧 NFO 的番号本身可能写错.
    """
    directory = video_path.parent
    same_name = directory / f"{video_path.stem}{NFO_SUFFIX}"
    for candidate in (nfo_backup_path(same_name), same_name):
        if candidate.is_file():
            content = _read_limited(candidate)
            if content is not None:
                return candidate, content

    try:
        entries = sorted(directory.iterdir(), key=lambda p: (not is_nfo_backup(p), p.name))
    except OSError:
        return None
    wanted = _normalize_number(number)
    for entry in entries:
        name = entry.name.lower()
        if not name.endswith((NFO_SUFFIX, NFO_SUFFIX + NFO_BACKUP_SUFFIX)):
            continue
        if not entry.is_file():
            continue
        content = _read_limited(entry)
        if content is None:
            continue
        found = nfo_number(content)
        if found is not None and _normalize_number(found) == wanted:
            return entry, content
    return None


class LocalNfoCrawler(Crawler):
    @classmethod
    def profile(cls) -> CrawlerProfile:
        # base_url 仅占位 (本源不发 HTTP); 保留以满足注册表 / 限速器构建约定.
        return CrawlerProfile(name=SiteName.LOCAL_NFO, base_url="http://localhost")

    def __init__(self, client: HttpClient, config: SiteConfig | None = None):
        super().__init__(client, config=config)

    @override
    async def check_connectivity(self) -> ConnectivityOutcome:
        """数据来自视频旁的本地文件, 没有可探测的站点入口."""
        return ConnectivityOutcome.skipped(SkipReason.NO_HTTP_UPSTREAM)

    @override
    async def fetch(self, query: SearchQuery, options: FetchOptions | None = None) -> MediaMetadata | None:
        if not query.file_path:
            self.logger.debug("no video path, skip")
            return None
        t0 = time.monotonic()
        found = await find_legacy_nfo(Path(query.file_path), query.number)
        elapsed = round(time.monotonic() - t0, 3)
        if found is None:
            self.logger.info("miss", duration_s=elapsed)
            return None
        path, content = found
        result = parse_nfo(content, query.number)
        if result is None:
            self.logger.warning("nfo unparsable", path=str(path))
            return None
        self.logger.info("hit", path=str(path), title=result.title, duration_s=elapsed)
        return result

    async def _search(self, query: SearchQuery, options: FetchOptions | None = None) -> str | None:
        return None

    async def _scrape(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        return None
