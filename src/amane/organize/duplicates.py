"""重复影片的判定规则: 同一条目下, 版本相同、或版本不同但内容明显不同 (实测文件时长比对) 的两个文件互为重复. 规则只在这一处.

版本四类 (用户 2026-12-27 定): 普通 (有码片的正常发行, 片子本身带 AI 的也是)、无码 (番号本来就无码)、破解 (有码片去码, 含 AI 破解;
只写「无码」没写流出的也算)、流出. 同时写着破解和流出的算破解. 中字与分辨率是别的维度, 不区分版本.
还没有 Amane 写的 NFO 的文件以带版本标记的文件夹 (设置 ``nfo.version_folders``, 没设的看文件夹名) 为主, 文件夹没标记的按文件名;
文件名与文件夹不符的列出待确认 (判定见 ``parsing.file_info.judge_mosaic``).

数据来源 (用户 2026-12-19 定, 旧 NFO 不是可信来源):

* 版本标记与「特典版」标签只读 **Amane 自己写的 NFO** (成果清单里这份内容是 Amane 写入的, 或带 ``movie.nfo`` 副本标记, 判断同
  ``crawlers/sites/local_nfo.py::is_own_output``); 刮削之前就有的旧 NFO、``.nfo.bak`` 备份一律不读.
* 内容比对只用实测片长和库里从网上刮到的资料 (条目里各站的标称片长, 即同号各商品的片长): 一个文件与某个商品的片长吻合、另一个都不吻合,
  就是内容不同; 两份 Amane 自己写的 NFO 的商品编号或来源地址不同也算 (它们记的是各自刮到的商品). 演员 / 年份 / 片商不再取文件旁 NFO 的.
"""

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import BaseModel

from ..aggregate.special_edition import SPECIAL_EDITION_TAG
from ..crawlers.sites.local_nfo import _parse_xml, _read_limited, parse_nfo
from ..db.models import MediaFile
from ..library import outputs
from ..media.nfo_backup import NfoLookup
from ..media.nfo_marks import _locate_nfo
from ..parsing import ContentType, Mosaic, parse_file_info
from ..parsing.file_info import combine_marks, name_mosaic, says_uncensored_leak
from ..parsing.nfo_files import is_nfo_backup, mirror_source_name
from ..parsing.version_folders import folder_version
from ..sources.safeopen import DatabaseUnavailable
from ..utils.path import existing_disk_path


class DuplicateVersion(StrEnum):
    """影片版本: 同一版本的文件才可能互为重复. 有码与类型未知是普通版; 中文字幕与分辨率不区分版本."""

    NORMAL = "normal"
    UNCENSORED = "uncensored"
    CRACKED = "cracked"
    LEAKED = "leaked"


class VersionSource(StrEnum):
    """版本是从哪里判出来的, 按优先级: Amane 写的 NFO、带版本标记的文件夹、文件自己的标记、条目类型; 都没有就是普通版."""

    NFO = "nfo"
    FOLDER = "folder"
    FILENAME = "filename"
    CONTENT_TYPE = "content_type"
    NONE = "none"


@dataclass(frozen=True)
class FileVersion:
    version: DuplicateVersion
    source: VersionSource
    special_edition: bool = False
    """Amane 写的 NFO 带「特典版」标签: 内容与同号普通版不同 (多出的特典影像). 只看 Amane 写的 NFO, 不影响 ``version``."""
    conflict: DuplicateVersion | None = None
    """文件名写的版本与文件夹定的不一致时, 这里是文件名写的那个; 要人工确认."""
    folder: DuplicateVersion | None = None
    """文件夹定的版本; 与文件名并存破解和流出时 ``version`` 是破解, 可能与它不同."""


def _same_physical_file(left: Path, right: Path) -> bool:
    """硬链接与符号链接指向同一个文件; 任一侧读不到时按不同文件处理."""
    try:
        return (existing_disk_path(left) or left).samefile(existing_disk_path(right) or right)
    except OSError:
        return False


_PREFIX_RE = re.compile(r"^\s*(?:片商|发行商)\s*[:：]")
_AI_CRACK_TAG = re.compile(r"ai[ _.\-]?破解", re.IGNORECASE)
_NFO_KEYWORDS: tuple[tuple[Mosaic, tuple[str, ...]], ...] = (
    (Mosaic.CRACKED, ("破解", "cracked")),
    (Mosaic.LEAKED, ("流出", "leaked")),
    (Mosaic.UNCENSORED, ("无码", "無碼", "uncensored")),
)
_PRIORITY = {Mosaic.CRACKED: 3, Mosaic.LEAKED: 2, Mosaic.UNCENSORED: 1}


def _text_mark(text: str) -> Mosaic | None:
    # 「AI破解」标签是整部片的 (片里任一份是就写进每一份的 NFO), 不当作这一份的标记; 这种文件本身记为破解.
    if _PREFIX_RE.match(text) or _AI_CRACK_TAG.search(text):
        return None
    if says_uncensored_leak(text) and not any(word in text for word in _NFO_KEYWORDS[0][1]):
        return Mosaic.UNCENSORED  # (fork) D1265
    lowered = text.casefold()
    for mark, words in _NFO_KEYWORDS:
        if any(word in lowered for word in words):
            return mark
    return None


def _version_of_mark(mark: Mosaic, content_type: ContentType | None) -> DuplicateVersion:
    """文件名、文件夹名或 NFO 里写的标记归到版本 (库里记的标记写入时已分好, 不走这里的换算).

    只写「无码」(没写流出) 的: 有码番号上按破解, 无码番号上是普通版; 其余类型 (FC2、欧美、国产、素人、动画) 与类型未知的是无码.
    「无码流出」由调用方另行归无码.
    """
    if mark is Mosaic.LEAKED:
        return DuplicateVersion.LEAKED
    if mark is Mosaic.UNCENSORED and content_type is not ContentType.CENSORED:
        return DuplicateVersion.NORMAL if content_type is ContentType.UNCENSORED else DuplicateVersion.UNCENSORED
    return DuplicateVersion.CRACKED


def _nfo_says_uncensored_leak(video: Path, trailer_pattern: str | None) -> bool:
    """(fork) Amane 写的 NFO 里有没有「无码流出」的标签."""
    for nfo in _amane_nfo_candidates(video, trailer_pattern):
        try:
            root = _parse_xml(nfo.read_bytes())
        except OSError:
            continue
        if root is not None and any(
            says_uncensored_leak(e.text or "") for e in (*root.iter("tag"), *root.iter("genre"))
        ):
            return True
    return False


def _nfo_marks_of(path: Path) -> tuple[Mosaic | None, bool]:
    """一份 NFO (或备份) 里 ``<tag>`` / ``<genre>`` 命中的 (马赛克标记, 是否特典版); 多项命中取优先级最高的 (破解 > 流出 > 无码); 读不到或解析失败为 (None, False)."""
    try:
        root = _parse_xml(path.read_bytes())
    except OSError:
        return None, False
    if root is None:
        return None, False
    elements = [element for element in (*root.iter("tag"), *root.iter("genre")) if element.text]
    found = [m for element in elements if (m := _text_mark((element.text or "").strip())) is not None]
    special = any((element.text or "").strip() == SPECIAL_EDITION_TAG for element in elements)
    return max(found, key=_PRIORITY.__getitem__, default=None), special


def is_amane_nfo(path: Path) -> bool:
    """``path`` 这份 NFO 是不是 Amane 自己写出来的: 带 ``movie.nfo`` 副本标记, 或成果清单里该路径当前就是同哈希的 Amane 写入.

    ``.nfo.bak`` 备份一定是整理前的用户原件, 不算; 读不到、成果清单打不开都按「不是」算 (宁可不用, 也不拿旧 NFO 当依据).
    读文件是磁盘 I/O, 调用方应在线程里跑.
    """
    if is_nfo_backup(path):
        return False
    try:
        content = path.read_bytes()
    except OSError:
        return False
    if mirror_source_name(content) is not None:
        return True
    try:
        return outputs.is_recorded_file(path, hashlib.sha256(content).hexdigest())
    except DatabaseUnavailable:
        return False


def _amane_nfo_candidates(video: Path, trailer_pattern: str | None) -> list[Path]:
    """视频旁 Amane 自己写的 NFO (定位口径同 ``nfo_marks._locate_nfo``); 旧 NFO 与 ``.nfo.bak`` 不在其中."""
    nfo = _locate_nfo(video, None, trailer_pattern)
    if isinstance(nfo, NfoLookup) or not is_amane_nfo(nfo):
        return []
    return [nfo]


def nfo_marks(video: Path, trailer_pattern: str | None = None) -> tuple[Mosaic | None, bool]:
    """视频旁 **Amane 写的** NFO 里标出的 (马赛克标记, 是否特典版): 标记取 破解 > 流出 > 无码, 没有命中为 None; 任何读取 / 解析失败都不抛.

    旧 NFO 和 ``.nfo.bak`` 不读 (刮削之前生成的 NFO 不是可信来源).
    """
    try:
        marks = [_nfo_marks_of(path) for path in _amane_nfo_candidates(video, trailer_pattern)]
    except OSError:
        return None, False
    found = [v for v, _ in marks if v is not None]
    return max(found, key=_PRIORITY.__getitem__, default=None), any(special for _, special in marks)


def nfo_mosaic(video: Path, trailer_pattern: str | None = None) -> Mosaic | None:
    """视频旁 Amane 写的 NFO 里标出的马赛克标记 (破解 > 流出 > 无码, 「AI破解」标签不算); 没有命中为 None, 任何读取 / 解析失败都不抛."""
    return nfo_marks(video, trailer_pattern)[0]


class NfoSummary(BaseModel, frozen=True):
    """一个文件旁 Amane 自己写的 NFO 的摘要, 缺项为空 (只读展示用, 不参与重复判定)."""

    title: str | None = None
    year: int | None = None
    actors: list[str] = []
    studio: str | None = None
    publisher: str | None = None
    runtime: int | None = None
    """NFO 里写的时长, 分钟."""
    product_ids: dict[str, str] = {}
    """NFO 里的站点商品编号 (``<dmmid>`` 之类 ``<{来源}id>`` 元素: 元素名 -> 值)."""
    source_url: str | None = None
    """NFO 里写的来源地址 (``<website>``)."""


_YEAR_RE = re.compile(r"(?<!\d)(\d{4})(?!\d)")
_PRODUCT_ID_TAG_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*id$")
_NOT_PRODUCT_ID = frozenset({"uniqueid", "tmdbid", "imdbid", "tvdbid"})


def _product_ids(content: bytes) -> dict[str, str]:
    """Amane 写的 NFO 里的 ``<{来源}id>`` 元素 (站点自己的商品编号); 通用的 ``uniqueid`` / 媒体库 ID 不算."""
    root = _parse_xml(content)
    if root is None:
        return {}
    found: dict[str, str] = {}
    for child in root:
        tag = child.tag.lower() if isinstance(child.tag, str) else ""
        text = (child.text or "").strip()
        if text and tag not in _NOT_PRODUCT_ID and _PRODUCT_ID_TAG_RE.match(tag) and tag not in found:
            found[tag] = text
    return found


def own_nfo_summary(media: MediaFile, trailer_pattern: str | None = None) -> NfoSummary | None:
    """视频旁 Amane 自己写的 NFO 的摘要 (重复审核页展示、分别录入取年份); 没有、读不到或解析失败为 None, 任何失败都不抛.

    旧 NFO 与 ``.nfo.bak`` 不读. 读 NFO 是磁盘 I/O, 调用方应在线程里跑.
    """
    try:
        return _summary_of(media, _amane_nfo_candidates(Path(media.path), trailer_pattern))
    except OSError:
        return None


def _summary_of(media: MediaFile, candidates: list[Path]) -> NfoSummary | None:
    try:
        for path in candidates:
            read = _read_limited(path)
            parsed = parse_nfo(read[0], media.number or "") if read is not None else None
            if read is None or parsed is None:
                continue
            year = _YEAR_RE.search(parsed.release or "")
            return NfoSummary(
                product_ids=_product_ids(read[0]),
                source_url=parsed.source_url,
                title=parsed.title,
                year=int(year.group(1)) if year else None,
                actors=[actor.name for actor in parsed.actors],
                studio=parsed.studio,
                publisher=parsed.publisher,
                runtime=parsed.runtime,
            )
    except OSError, ValueError:
        return None
    return None


class ContentDifference(StrEnum):
    """两个文件内容上不符的项: 实测时长差得很多、只有一份与网上片长吻合、Amane 写的 NFO 记的商品编号 / 来源地址不同 (演员 / 年份 / 片商不再比)."""

    DURATION = "duration"
    WEB_RUNTIME = "web_runtime"
    """库里网上刮到的各商品片长里, 只有一个文件与之吻合."""
    PRODUCT = "product"
    """两份 Amane 写的 NFO 的商品编号或来源地址不同."""


DURATION_GAP_MINUTES = 10
DURATION_GAP_RATIO = 0.15
"""文件时长相差超过 ``DURATION_GAP_MINUTES`` 分钟且超过较长一方的这个比例才算不符."""
WEB_RUNTIME_TOLERANCE_MINUTES = 5.0
WEB_RUNTIME_TOLERANCE_RATIO = 0.05
"""文件时长与网上标称片长相差不超过 ``max(5 分钟, 标称 5%)`` 算吻合."""


@dataclass(frozen=True)
class ContentComparison:
    differences: tuple[ContentDifference, ...] = ()

    @property
    def looks_different(self) -> bool:
        """内容明显不同, 多半是同番号的两部片: 实测时长差得太多 / 只有一份与网上片长吻合 / 商品编号或来源地址不同 (本地旧 NFO 不能否定它)."""
        return bool(self.differences)


def _product_snapshots(
    raw: Mapping[str, Mapping[str, object]] | None, *, include_excluded: bool = False
) -> list[tuple[int, int | None]]:
    """条目 raw 里各站快照的 (标称片长 分钟, 发行年或 None): 同号各商品 (配信 / DVD 等) 的网上资料.

    旧 NFO 与过时的快照不算; 身份核对降级 (``demoted``, 同作品不同商品) 与已放行 (``released``) 的站算, 存疑 (``disputed``) 的站不算.
    被站级身份核对排除 / 身份未定而不供值的站 (``excluded`` / ``held``: 判为另一部片的快照) 默认不算: 它们的片长不是本片的参照;
    只有找「另一部片的年份」(``web_year_of``) 才把它们算进来 (``include_excluded``). 同一站多个语言节点各算一条.
    """
    from ..aggregate.stale import IDENTITY_DISPUTED, current_sources, vote_sources
    from ..enums import SiteName

    found: list[tuple[int, int | None]] = []
    snapshots = vote_sources(dict(raw or {})) if include_excluded else current_sources(dict(raw or {}))
    for key, snap in snapshots.items():
        if key.split(":", 1)[0] == str(SiteName.LOCAL_NFO) or not isinstance(snap, Mapping):
            continue
        mark = snap.get("_identity")
        if isinstance(mark, Mapping) and mark.get("state") == IDENTITY_DISPUTED:
            continue
        runtime = snap.get("runtime")
        if not isinstance(runtime, int) or isinstance(runtime, bool) or runtime <= 0:
            continue
        release = snap.get("release")
        year = _YEAR_RE.search(release) if isinstance(release, str) else None
        found.append((runtime, int(year.group(1)) if year else None))
    return found


def web_runtimes_of(raw: Mapping[str, Mapping[str, object]] | None) -> list[int]:
    """条目 raw 里各站快照的标称片长 (分钟, 去重升序): 同号各商品 (配信 / DVD 等) 的网上片长, 同作品不同商品也算在可接受集合里."""
    return sorted({runtime for runtime, _year in _product_snapshots(raw)})


def web_year_of(
    raw: Mapping[str, Mapping[str, object]] | None, duration: float | None, other_duration: float | None = None
) -> int | None:
    """被拦文件的实测时长对上的商品的发行年: 只取「被拦文件吻合、已在库那份 (``other_duration``) 不吻合」的商品.

    条目 raw 记的是已在库那份所属的片, 被拦文件与它吻合时若直接取它的年份, 新建的条目又会选回原片; 所以两份都吻合 (分不出是哪个商品)、
    吻合的商品年份不一致、没有吻合的商品、任一份文件时长未知, 都返回 None (不猜, 让用户补年份).
    """
    if not duration or not other_duration:
        return None  # 已在库那份的时长未知: 分不出被拦文件对上的是不是同一个商品, 不猜
    years: set[int] = set()
    for runtime, year in _product_snapshots(raw, include_excluded=True):
        if year is None or not _matches_web_runtime(duration, [runtime]):
            continue
        if _matches_web_runtime(other_duration, [runtime]):
            continue
        years.add(year)
    return next(iter(years)) if len(years) == 1 else None


def _matches_web_runtime(duration: float, runtimes: Sequence[int]) -> bool:
    return any(
        abs(duration - rt * 60.0) <= max(WEB_RUNTIME_TOLERANCE_MINUTES * 60.0, rt * 60.0 * WEB_RUNTIME_TOLERANCE_RATIO)
        for rt in runtimes
    )


def _normalized_url(url: str) -> tuple[str, str]:
    """来源地址规范化为 (主机, 路径): 小写、去 ``www.``、去查询与片段、去路径尾部斜杠."""
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower().removeprefix("www.")
    return host, parts.path.rstrip("/")


def product_differences(left: NfoSummary, right: NfoSummary) -> list[str]:
    """两份 Amane 写的 NFO 里判「商品不同」的依据 (只看网上资料写进去的项): 同名 ``<{站}id>`` 商品编号值不同, 列出元素名.

    两边没有同名商品编号时, 才看来源地址: 规范化后主机相同、路径不同才算 (原样字符串、不同主机只是挑了不同的来源, 不算), 记为 ``website``.
    """
    ids = sorted(
        tag
        for tag in left.product_ids.keys() & right.product_ids.keys()
        if left.product_ids[tag] != right.product_ids[tag]
    )
    if ids:
        return ids
    if left.product_ids.keys() & right.product_ids.keys() or not (left.source_url and right.source_url):
        return []
    (lhost, lpath), (rhost, rpath) = _normalized_url(left.source_url), _normalized_url(right.source_url)
    return ["website"] if lhost and lhost == rhost and lpath != rpath else []


def compare_content(
    left_duration: float | None = None,
    right_duration: float | None = None,
    *,
    web_runtimes: Sequence[int] = (),
    left_nfo: NfoSummary | None = None,
    right_nfo: NfoSummary | None = None,
) -> ContentComparison:
    """两个文件的内容是否相符. 只用实测文件时长 (秒) 和库里从网上刮到的资料, 两边的数据都在才比, 缺一边不判.

    - 两边实测时长差得很多 (``DURATION_GAP_*``).
    - ``web_runtimes`` (条目里各站的标称片长, 同号各商品的网上片长) 非空: 一个文件与其中某个吻合、另一个一个都不吻合.
    - 两份 Amane 自己写的 NFO (``left_nfo`` / ``right_nfo``) 里同名的商品编号元素值不同, 或来源地址不同.
    文件旁旧 NFO 的演员 / 年份 / 片商不是可信来源, 不比.
    """
    found: list[ContentDifference] = []
    if left_duration is not None and right_duration is not None:
        gap = abs(left_duration - right_duration) / 60
        if gap > DURATION_GAP_MINUTES and gap > max(left_duration, right_duration) / 60 * DURATION_GAP_RATIO:
            found.append(ContentDifference.DURATION)
        if web_runtimes and _matches_web_runtime(left_duration, web_runtimes) != _matches_web_runtime(
            right_duration, web_runtimes
        ):
            found.append(ContentDifference.WEB_RUNTIME)
    if left_nfo is not None and right_nfo is not None and product_differences(left_nfo, right_nfo):
        found.append(ContentDifference.PRODUCT)
    return ContentComparison(tuple(found))


def ruled_version(path: str | Path, content_type: ContentType | None) -> DuplicateVersion | None:
    """文件夹 (设置或名字) 给这个文件定的版本; 文件夹没有版本标记为 None. 只标「无码」的: 有码番号按破解, 无码番号是普通版."""
    if (ruled := folder_version(path)) is None:
        return None
    version = DuplicateVersion(ruled)
    if version is DuplicateVersion.UNCENSORED and not says_uncensored_leak(Path(path).parent):
        return _version_of_mark(Mosaic.UNCENSORED, content_type)
    return version


def recorded_mosaic(
    path: Path, content_type: ContentType | None, trailer_pattern: str | None, mosaic: Mosaic | None
) -> Mosaic | None:
    """(fork) 记进库的标记: 有码番号上单写「无码」的记成破解; 「无码流出」与其它情形照原值. 读 NFO 是磁盘 I/O."""
    if mosaic is not Mosaic.UNCENSORED or content_type is not ContentType.CENSORED:
        return mosaic
    if says_uncensored_leak(path) or _nfo_says_uncensored_leak(path, trailer_pattern):
        return mosaic
    return Mosaic.CRACKED


def file_version(
    media: MediaFile, content_type: ContentType | None, trailer_pattern: str | None = None, *, disk: bool = True
) -> FileVersion:
    """文件的版本, 取第一个命中的: Amane 写的 NFO、带版本标记的文件夹 (设置或名字)、文件自己的标记 (文件名, 或以前记进库的)、
    条目类型 (无码); 都没有为普通版. 文件夹与文件名 (或文件名与库里记的) 合起来既有破解又有流出的算破解.

    文件名写的版本与文件夹定的不一致时 ``conflict`` 记下文件名的那个, 整理时暂缓、等人工确认.
    ``content_type`` 决定没有标记时是普通还是无码, 以及「无码」两字怎么解读. 读 NFO 是磁盘 I/O, 调用方应在线程里跑.
    (fork) 无码番号没有版本标记或单写「无码」都是普通版.
    (fork) ``disk=False`` 时不读盘, 只看路径与库里记的标记.
    """
    mark, special = nfo_marks(Path(media.path), trailer_pattern) if disk else (None, False)
    if mark is not None:
        version = _version_of_mark(mark, content_type)
        if mark is Mosaic.UNCENSORED and _nfo_says_uncensored_leak(Path(media.path), trailer_pattern):
            version = DuplicateVersion.UNCENSORED
        return FileVersion(version, VersionSource.NFO, special)
    named = name_mosaic(Path(media.path).name)
    name_leak = says_uncensored_leak(Path(media.path).name)  # (fork) D1265: 有码番号上也归无码
    if (ruled := ruled_version(media.path, content_type)) is not None:
        # 无码番号: 「无码」文件夹里写着无码流出的是无码流出
        if name_leak and ruled is DuplicateVersion.NORMAL and folder_version(media.path) == Mosaic.UNCENSORED:
            ruled = DuplicateVersion.UNCENSORED
        # 文件名只写「无码」、文件夹写着破解或流出的不算不符 (无码破解、无码流出)
        marked = (DuplicateVersion.CRACKED, DuplicateVersion.LEAKED)
        absorbs = (*marked, DuplicateVersion.UNCENSORED)
        qualifier = named is Mosaic.UNCENSORED and not name_leak and ruled in absorbs
        said = None if named is None or qualifier else _version_of_mark(named, content_type)
        if name_leak and named is Mosaic.UNCENSORED:
            said = DuplicateVersion.UNCENSORED
        # 不读库里记的标记: 落盘前推演给的行只有几列
        both = set(marked) <= {ruled, said}
        # 无码 (含无码流出) 文件夹里写着破解的是无码破解, 算破解
        broken = ruled is DuplicateVersion.UNCENSORED and said is DuplicateVersion.CRACKED
        version = DuplicateVersion.CRACKED if both or broken else ruled
        conflict = None if said is ruled else said
        return FileVersion(version, VersionSource.FOLDER, special, conflict, ruled)
    if media.mosaic is not None:
        # 以前记的是流出、文件名现在看得出还写着破解的, 按破解
        stored_mark = combine_marks(media.mosaic, named) or media.mosaic
        # 有码番号上记着「无码」的是无码流出 (写入时单写无码的已记成破解)
        if stored_mark is Mosaic.UNCENSORED and (name_leak or content_type is ContentType.CENSORED):
            return FileVersion(DuplicateVersion.UNCENSORED, VersionSource.FILENAME, special)
        return FileVersion(_version_of_mark(stored_mark, content_type), VersionSource.FILENAME, special)
    if content_type is ContentType.UNCENSORED:
        return FileVersion(DuplicateVersion.NORMAL, VersionSource.CONTENT_TYPE, special)
    return FileVersion(DuplicateVersion.NORMAL, VersionSource.NONE, special)


_EDITION_GAP_MINUTES = 3.0
_EDITION_GAP_RATIO = 0.03


def _different_editions(
    left: MediaFile,
    right: MediaFile,
    left_version: FileVersion,
    right_version: FileVersion,
    *,
    both_whole_or_same_part: bool,
) -> bool:
    """两份文件是不同的内容版次: 一边 (Amane 写的) NFO 带「特典版」标签, 且带标签的那份比另一份长出 ``max(3 分, 3%)`` (较短的一份算 3%).

    NFO 没有标签不说明什么 (别的工具写的 NFO 可能本来就是特典版的内容), 所以用文件自己的事实: 特典版比同号普通版多出特典影像.
    只在两份都不分段 (或分段号相同) 时比时长: 整片对 CD1 的时长差来自分段, 不是版次, 照原规则算重复.
    任一份时长缺失、差在窗口内、或带标签的那份反而更短时判断不了, 返回 ``False``, 交回原规则 (两份都是特典版的仍算重复).
    查重发生在写 NFO 之前, 所以实际只在「库里已有的文件带标签」这个方向生效.
    """
    if left_version.special_edition == right_version.special_edition or not both_whole_or_same_part:
        return False
    if not left.duration or not right.duration:
        return False
    special, plain = (left, right) if left_version.special_edition else (right, left)
    assert special.duration is not None and plain.duration is not None
    gap = special.duration - plain.duration
    return gap > max(_EDITION_GAP_MINUTES * 60.0, plain.duration * _EDITION_GAP_RATIO)


def are_duplicates(
    left: MediaFile,
    right: MediaFile,
    content_type: ContentType | None,
    trailer_patterns: Mapping[int, str] | None = None,
    left_version: FileVersion | None = None,
    *,
    unbound_by_number: bool = False,
    web_runtimes: Sequence[int] = (),
    disk: bool = True,
) -> bool:
    """两个文件是否互为重复. ``content_type`` 取自它们共同绑定的条目.

    - 绑定同一个条目. ``unbound_by_number`` 为真时 (扫描阶段的提醒, 文件多半还没刮削): 两边都已绑定仍须同一条目,
      任一边还没绑定则按 ``number`` 相同 (忽略大小写) 算.
    - 一边 Amane 写的 NFO 带「特典版」标签、另一边没有, 两份都不分段 (或分段号相同), 且带标签的那份比另一份长出 ``max(3 分, 3%)``:
      是不同的内容版次, 不算重复. 时长缺失、差在窗口内、带标签的更短、整片对分段时判断不了, 照下面的规则走.
    - 版本相同 (``file_version``: 普通 / 无码 / 破解 / 流出, NFO 只读 Amane 写的); 版本不同时, 实测时长差得很多
      (``compare_content(...).looks_different``: 实测时长差得多、只有一份与库里网上片长 ``web_runtimes`` 吻合、两份 Amane 写的 NFO 商品编号 / 来源地址不同) 也算, 交给人工二次确认. 旧 NFO 与 ``.nfo.bak`` 不参与.
    - 分段相容: 分集相等, 或任一侧不分段 (整片与分段算重复, CD1 与 CD2 不算).
    - 同一物理文件 (硬链接 / 符号链接) 不算重复.

    中文字幕与分辨率不区分版本. ``trailer_patterns`` 是各库的预告片规则 (找 NFO 时用); ``left_version`` 是已算好的
    ``left`` 的版本, 反复拿一个文件对比多个候选时传入, 省得重复读 NFO.
    """
    if left.id == right.id:
        return False
    if left.metadata_id is not None and right.metadata_id is not None:
        if left.metadata_id != right.metadata_id:
            return False
    elif not (unbound_by_number and left.number and right.number and left.number.upper() == right.number.upper()):
        return False
    left_cd = parse_file_info(path=Path(left.path)).cd
    right_cd = parse_file_info(path=Path(right.path)).cd
    if left_cd is not None and right_cd is not None and left_cd != right_cd:
        return False
    if disk and _same_physical_file(Path(left.path), Path(right.path)):
        return False
    patterns = trailer_patterns or {}
    if left_version is None:
        left_version = file_version(left, content_type, patterns.get(left.library_id), disk=disk)
    right_version = file_version(right, content_type, patterns.get(right.library_id), disk=disk)
    if _different_editions(left, right, left_version, right_version, both_whole_or_same_part=left_cd == right_cd):
        return False
    if left_version.version is right_version.version:
        return True
    left_nfo = own_nfo_summary(left, patterns.get(left.library_id)) if disk else None
    right_nfo = own_nfo_summary(right, patterns.get(right.library_id)) if disk else None
    return compare_content(
        left.duration, right.duration, web_runtimes=web_runtimes, left_nfo=left_nfo, right_nfo=right_nfo
    ).looks_different
