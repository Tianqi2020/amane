"""占位图表与「疑似占位」待审清单.

上游把已下架的图换成占位图 (而不是 404) 时, 下载不能把它当成功: 否则这张占位图会被存成资源、前置成候选,
前端最终显示它. 各站做法不同, 这里按主机列出, 方便以后加站. 所有条目都是实测所得, 实测日期见 ``_MEASURED``.

判定的依据按可靠程度排:

1. **内容哈希** (主判据): 同一张占位图可以出现在任意网址, 包括原网址直接回 200 的 ``printing.jpg``.
2. **重定向终址的路径标记** (辅助): ``/now_printing/`` 这类, 参数不同字节也不同 (哈希认不出), 只能靠网址认.
3. **已下架状态码**: 404 / 410 一律算; 403 只在 S3 风格 (正文是 xml 的 "没有这个键") 的主机上算;
   其他主机的 403 (javbus / minnano 回 html) 拦截还是不存在分不清, 算「无法核对」.
4. **大小兜底** (``SizePolicy``): 占位图一般比正常图小得多, 按图的类别给下限; 演员头像与小样图本来就小, 不按大小判.
   命中大小规则只算「疑似」, 不自动当占位图, 进待审清单, 由用户确认. 默认下限只在实测校准过的主机上拒绝小图
   (``HostRule.size_calibrated``: DMM 系 / up-timely / mgstage / prestige; 开发库 N 部有码, 封面几乎都来自 awsimgsrc);
   其他主机的小图照常采用, 只记进待审清单 (原因 ``uncalibrated_small``).

待审清单 (``PlaceholderLedger``) 存在数据目录下的 ``placeholder_review.json`` (项目数据, 不进代码): 一个小 JSON 文件,
整体原子改写 (写临时文件再替换), 按文件修改时间缓存读取. 内容::

    {"suspects": {url: {"url", "kind", "size", "sha256", "seen_at", "reason", "old_size"?}},
     "confirmed_placeholder": {sha256: {"at", "url"?, "size"?}},   # 用户确认是占位图: 之后按占位图处理 (同哈希表)
     "confirmed_normal": {sha256: {"at", "url"?, "size"?}}}         # 用户确认是正常图: 白名单, 之后不再算疑似

用户的裁决不能丢: 文件读不出来 (语法错、结构不对) 时, 先把坏文件改名为 ``placeholder_review.json.corrupt-<UTC 时间>`` 保留, 之后才按空清单继续;
改名也失败、或只是暂时读不了 (被占用) 时拒绝写 (``LedgerUnwritable``), 读按空 / 上次读到的处理, 取图不受影响.

选 JSON 而不是库表: 量很小 (只有疑似的几张), 不需要迁移, 随数据目录备份, 手工也看得懂、改得动.
"""

import json
import os
import re
import threading
import time
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit

import structlog

from .. import failures  # (fork)
from ..utils.dmm_images import host_matches, is_dmm_sample

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable

    from ..config import ScrapingConfig

logger = structlog.get_logger()

ImageKind = Literal["cover", "poster", "fanart", "actor", "other"]
"""图片类别: 封面 / 海报 / 剧照 / 演员头像 / 其他 (小样图等). 决定「按大小判疑似」的下限."""
ResourceKind = Literal["video", "cover", "poster", "fanart", "actor", "other"]
IMAGE_KINDS: tuple[ImageKind, ...] = ("cover", "poster", "fanart", "actor", "other")

_MEASURED = "2026-12-12"


@dataclass(frozen=True)
class HostRule:
    """一个站 (一组主机) 的占位图特征. 主机按「等于或是其子域」匹配."""

    hosts: tuple[str, ...]
    source: str
    """实测来源与日期; 加站时照写."""
    url_markers: tuple[str, ...] = ()
    """重定向终址路径 (小写) 含其中之一即为占位图."""
    sha256: dict[str, int] = field(default_factory=dict)
    """已知占位图的 sha256 -> 字节数. 字节数用于 HEAD 只拿到长度时的判断 (宁可不换)."""
    gone_403_xml: bool = False
    """403 + content-type 为 xml 的应答 (S3 风格「没有这个键」) 算已下架."""
    size_calibrated: bool = False
    """「按大小判疑似」的默认下限在这个站实测校准过 (开发库 12-12 的大小分布): 只有校准过的主机, 小图才被拒 (首次不采用 / 重下不替换);
    其他主机照常采用, 只记进待审清单 (原因 ``uncalibrated_small``), 由用户裁决."""


HOST_RULES: tuple[HostRule, ...] = (
    HostRule(
        hosts=("dmm.co.jp", "dmm.com"),
        source=(
            f"{_MEASURED} 用不存在的网址实测: awsimgsrc 404 但正文是 image/jpeg 占位图 (2732 B); "
            "pics.dmm.co.jp /mono/ 302 到 /mono/noimage/movie/adult_pl.jpg (2732 B) 与 adult_ps.jpg (3154 B); "
            "/digital/ 302 到 imgsrc.dmm.com/.../now_printing/now_printing.jpg?q=88&w=800&h=800 (19378 B, 参数不同字节不同); "
            "cc3001 (预告) 404 text/html; 另有原网址直接 200 的 printing.jpg (含 /mono/actjpgs/printing.jpg, 字节同 2732 B 那张); "
            "实测 2026-12-12: 开发库里 pics.dmm.co.jp/digital/video/rbk00012/rbk00012ps.jpg 与 mide00443ps.jpg 是 DMM 的 "
            "「NOW PRINTING」海报版 (3424 B, sha 373c167c…), 不同番号同一哈希"
        ),
        url_markers=("/now_printing/", "/noimage/", "/printing.jpg"),
        sha256={
            "efea457c7fc0fae1eb0ec93f4f719189e38b0679cac47c11b829740d9b5675d8": 2732,
            "bab44c4ce93636bf4b39e7cf93b2695587c912a8ef25c913d6da257cece2200b": 3154,
            "ecb1841dd147c6b7e0b092ea390a17ebee3ab0965f5e88a610965769214f5a75": 19378,
            "373c167c1e71cf0740cfad63dcec89641dd33ca69fe19a31e4ba6449759f35b8": 3424,
        },
        size_calibrated=True,
    ),
    HostRule(
        hosts=("up-timely.com",),
        source=f"{_MEASURED} 实测: cdn.up-timely.com 不存在的图 302 到 /noimage.png, 200, 4903 B",
        url_markers=("/noimage.",),
        sha256={"a700fd11beb1e27949f7e4ef67e0e06b232c672fae5c4bd2c65f45db17bfe0f9": 4903},
        size_calibrated=True,
    ),
    HostRule(
        hosts=("image.mgstage.com", "www.prestige-av.com"),
        source=f"{_MEASURED} 实测: 不存在的键回 403 application/xml (S3 风格)",
        gone_403_xml=True,
        size_calibrated=True,
    ),
    HostRule(  # (fork) 第六批: 全库扫描发现的两张真占位图 (哈希是主判据)
        hosts=("img.hmv.co.jp",),
        source="2026-12-16 开发库实测: image70/image_noimage_400.jpg (400x400, 「No Image HMV&BOOKS」, 15019 B), 47 部片的 poster_urls 里有它",
        sha256={"8cb727b920f16c7685d78eeb29406f3106ab0d595bc19caea94c4e99bfd4331e": 15019},
    ),
    HostRule(  # (fork)
        hosts=("jdbstatic.com",),
        source="2026-12-16 开发库实测: images/noimage_600x404.jpg (600x404, 10410 B), CLUB-144 的 thumb_urls 里有它",
        sha256={"9429510cf1eb289a0071f54be03f1312c70f29f807d002ae895bce2bd4673eb2": 10410},
    ),
    HostRule(  # (fork) minnano 的「没有照片」图
        hosts=("www.minnano-av.com",),
        source="开发库实测: 演员页没有照片时给 p_actress_125_125/000/np.gif",
        url_markers=("/np.gif",),
    ),
    HostRule(
        hosts=("www.javbus.com", "www.minnano-av.com"),
        source=f"{_MEASURED} 实测: 403 text/html, 拦截还是不存在分不清, 一律「无法核对」, 不登记已下架语义",
    ),
)

GENERIC_URL_MARKERS: tuple[str, ...] = ("/now_printing/", "/noimage/", "/noimage.")
"""任何主机都认的路径标记 (表里没有的新站先靠它兜底); 站特有的标记在各自的 ``HostRule`` 里."""

GONE_STATUSES = frozenset({404, 410})


def _host_of(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def rules_for_host(host: str) -> list[HostRule]:
    return [r for r in HOST_RULES if any(host_matches(host, h) for h in r.hosts)]


_known_cache: tuple[tuple[HostRule, ...], frozenset[str]] | None = None


def known_placeholder_sha256() -> frozenset[str]:
    """内置表里全部已知占位图的 sha256 (哈希与主机无关). 缓存成 frozenset, 表对象没换就不重建 (每次取图都要查)."""
    global _known_cache  # noqa: PLW0603 进程级缓存
    rules = HOST_RULES
    if _known_cache is None or _known_cache[0] is not rules:
        _known_cache = (rules, frozenset(sha for rule in rules for sha in rule.sha256))
    return _known_cache[1]


def size_calibrated(url: str, kind: str | None = None, auto: Collection[str] = ()) -> bool:
    """该网址所在主机的大小下限实测校准过 (见 ``HostRule.size_calibrated``); 表里没有的主机为假.
    (fork) ``auto`` 是待审清单里按数据自动校准的 ``主机|类别`` (``calibration_key``, 见 ``placeholder_auto``)."""
    return any(r.size_calibrated for r in rules_for_host(_host_of(url))) or (
        kind is not None and calibration_key(_host_of(url), kind) in auto
    )


def calibration_key(host: str, kind: str) -> str:
    return f"{host.lower()}|{kind}"


def placeholder_sizes(url: str) -> frozenset[int]:
    """该网址所在主机的已知占位图字节数; HEAD 只拿到长度时用."""
    return frozenset(size for rule in rules_for_host(_host_of(url)) for size in rule.sha256.values())


def extrafanart_kind(url: str) -> ImageKind:
    """剧照 URL 的类别. DMM 的 ``jp-N.jpg`` 是真剧照 (``fanart``); 同一批里 ``xxx-N.jpg`` (无 ``jp``) 是小样图 (``other``),
    正常就只有 3~6 KB (开发库 12-12: 106 张, 全部是这一类), 与占位图一样小, 不能按大小判.
    其他站没有这种小样图, 一律按剧照."""
    if is_dmm_sample(url):
        return "other"
    return "fanart"


_NO_IMAGE_NAME_RE = re.compile(
    r"^(?:image[_-]?)?(?:img[_-]?no|no[_-]?(?:image|img|photo|pic)|now[_-]?printing)"
    r"(?:[_-]?(?:\d+(?:x\d+)?|[sml]|pl|ps|big|small))?$",
    re.IGNORECASE,
)  # (fork)
"""文件名 (去扩展名) 明摆着是「无图」占位的: ``img_no`` (waap) / ``noimage`` / ``no_image`` / ``now_printing``, 可带 ``image_`` 前缀与尺寸 / ``s m l pl ps big small`` 后缀
(``image_noimage_400`` hmv, ``noimage_600x404`` javdb), 大小写不敏感. 2026-12-16 在开发库全部图片网址 (去重 48.9 万个) 上核对: 比旧规则多命中的只有这两个, 都是真占位."""
_DMM_PREVIEW_RE = re.compile(r"ps\.jpg$", re.IGNORECASE)
REASON_PREVIEW_THUMB = "preview_thumb"


def is_no_image_name(url: str) -> bool:
    """(fork) 网址文件名是「无图」占位的名字 (见 ``_NO_IMAGE_NAME_RE``)."""
    name = urlsplit(url).path.rsplit("/", 1)[-1]
    return bool(_NO_IMAGE_NAME_RE.match(name.rsplit(".", 1)[0] if "." in name else name))


def is_preview_thumb_url(url: str) -> bool:
    """(fork) 按网址就认得出是预览缩略图: DMM 的 ``…ps.jpg`` (搜索页 147x200 小预览, 老作的 aws ps 也是), javbus 的 ``/pics/thumb/``.
    这类图偏小是预料之中的, 照旧走裁切或换候选, 不该进「疑似占位图待审」."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if host_matches(host, "dmm.co.jp") or host_matches(host, "dmm.com") or host.endswith("awsimgsrc.dmm.co.jp"):
        return bool(_DMM_PREVIEW_RE.search(parts.path))
    return host_matches(host, "javbus.com") and "/pics/thumb/" in parts.path.lower()


def not_reviewable_reason(url: str) -> str | None:
    """(fork) 这个网址不该进待审清单的原因; 该进 (含无法判断) 返回 ``None``.

    只有预览缩略图: 偏小是预料之中的. 「无图」名字的网址不在此列: 取图时它们直接被当占位图拒掉, 不会走到记疑似这一步;
    已存的资源行里若有这样的网址, 由占位图扫描打占位标记 (``placeholder_scan``), 清单里已有的也留着让用户看见.
    """
    return REASON_PREVIEW_THUMB if is_preview_thumb_url(url) else None


def is_placeholder_url(url: str) -> bool:
    """重定向终址是否为占位图: 路径含该主机的标记或通用标记, 或文件名是「无图」占位的名字 (fork)."""
    path = urlsplit(url).path.lower()
    markers = set(GENERIC_URL_MARKERS)
    for rule in rules_for_host(_host_of(url)):
        markers.update(rule.url_markers)
    return any(marker in path for marker in markers) or is_no_image_name(url)


def is_placeholder_sha256(sha256: str | None, extra: frozenset[str] | set[str] = frozenset()) -> bool:
    """哈希是内置已知占位图, 或用户确认过的占位图 (``extra``)."""
    return bool(sha256) and (sha256 in known_placeholder_sha256() or sha256 in extra)


def is_source_gone(url: str, status: int | None, content_type: str | None) -> bool:
    """HEAD / GET 的应答是否表示上游已下架这张图: 404 / 410; 403 只在 xml 的 S3 风格主机上算."""
    if status is None:
        return False
    if status in GONE_STATUSES:
        return True
    if status == 403:
        return "xml" in (content_type or "").lower() and any(r.gone_403_xml for r in rules_for_host(_host_of(url)))
    return False


DEFAULT_MIN_BYTES: dict[str, int] = {"cover": 20000, "poster": 6000, "fanart": 8000, "actor": 0, "other": 0}
"""各类别的「疑似占位」大小下限 (字节), 0 不按大小判. 依据开发库 12-12 的分布: 封面 p1 130 KB、海报 p1 10.8 KB、
剧照 p1 44 KB, 小于下限的全是占位图; 演员头像 (DMM actjpgs 正常就 3~6 KB) 与小样图不能按大小判."""
DEFAULT_MIN_RATIO = 0.5
REDOWNLOAD_MIN_SIDE_RATIO = 0.9
"""(fork) 同一网址重下时, 长边缩到旧图的这个比例以下算明显变小 (分辨率降了, 字节数可能还过得去), 与 ``ratio`` 同样不替换."""
FANART_MIN_LONG_SIDE = 400  # (fork) 剧照小图过滤
"""剧照 (``fanart`` 类) 长边不足这么多像素的不算可用剧照 (下架片的 javdb 样图列表里偶有 147x200 的封面缩略图, 2026-12-15 审计);
DMM 的小样图 (``extrafanart_kind`` 为 ``other``) 本来就小, 不适用."""
REASON_UNCALIBRATED = "uncalibrated_small"
"""待审清单里的原因: 未校准主机 (``HostRule.size_calibrated`` 为假) 上低于类别下限的小图. 这张图照常采用了, 清单只是请用户裁决,
所以不算「拒绝依据」(``PlaceholderLedger.is_suspect`` 不认它)."""
REASON_SHARED_HASH = "shared_hash"
"""待审清单里的原因: 同一哈希出现在不同番号 / 演员名下 (扫描给的线索, 已存的行照常用), 同样不算拒绝依据."""
_LEAD_REASONS = frozenset({REASON_UNCALIBRATED, REASON_SHARED_HASH})


@dataclass(frozen=True)
class SizePolicy:
    """按大小判疑似占位: 各类别下限, 以及同一网址重下时新文件相对旧文件的最小比例."""

    min_bytes: dict[str, int] = field(default_factory=lambda: dict(DEFAULT_MIN_BYTES))
    min_ratio: float = DEFAULT_MIN_RATIO
    fanart_min_long_side: int = FANART_MIN_LONG_SIDE  # (fork) 剧照小图过滤; 0 为不按像素判
    """剧照长边下限 (像素), 在下载后校验 (``ResourceStore.acquire``) 里按图的实际尺寸判, 读不出尺寸的不拒."""

    def suspect_reason(
        self, kind: str | None, size: int, old_size: int | None, *, check_floor: bool = True
    ) -> str | None:
        """疑似原因 (``"min_bytes"`` / ``"ratio"``); 正常返回 ``None``. ``check_floor`` 假时不看类别下限, 只看重下的比例."""
        floor = self.min_bytes.get(kind or "", 0)
        if check_floor and floor > 0 and size < floor:
            return "min_bytes"
        if old_size and self.min_ratio > 0 and size < old_size * self.min_ratio:
            return "ratio"
        return None


def size_policy_from_config(scraping: ScrapingConfig) -> SizePolicy:
    """从设置 (``scraping.placeholder_min_bytes`` / ``placeholder_min_ratio``) 构造大小判据."""
    return SizePolicy(min_bytes=scraping.placeholder_min_bytes.model_dump(), min_ratio=scraping.placeholder_min_ratio)


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


_EMPTY: dict[str, Any] = {
    "suspects": {},
    "confirmed_placeholder": {},
    "confirmed_normal": {},
    "calibrated_hosts": {},  # (fork) ``主机|类别`` -> {n, p1, floor, at}: 按数据自动校准过的图源 (``placeholder_auto``)
}

_SAVE_ATTEMPTS = 3
"""改名到目标时被占用 (Windows 杀软 / 索引器) 的重试次数, 与 ``net.http._replace_with_retry`` 同一做法."""


class LedgerUnwritable(OSError):
    """待审清单文件读不出来 (又没能改名保留): 拒绝写, 免得覆盖掉用户的裁决."""


def _well_formed(data: object) -> bool:
    return isinstance(data, dict) and all(data.get(k) is None or isinstance(data[k], dict) for k in _EMPTY)


def _fresh() -> dict[str, Any]:
    return {k: {} for k in _EMPTY}


class PlaceholderLedger:
    """数据目录下的待审清单与用户裁决 (见模块 docstring). 线程安全; 文件被别的进程改过会按修改时间重读."""

    FILENAME = "placeholder_review.json"

    def __init__(self, data_dir: Path) -> None:
        self._path = data_dir / self.FILENAME
        self._lock = threading.Lock()
        self._cache: dict[str, Any] | None = None
        self._stamp: tuple[int, int] | None = None
        self._swept = False  # (fork) 存量清理只做一次, 见 ``_sweep``
        self._blocked: str | None = None
        """非空: 文件读不出而且没能改名保留, 不能写 (写会覆盖用户的裁决)."""

    @property
    def path(self) -> Path:
        return self._path

    def _unreadable(self, error: OSError) -> dict[str, Any]:
        """暂时读不出 (被占用等): 不当作坏文件、不改名; 读用上次读到的 (没有则空), 写被拒."""
        logger.warning("placeholder review file unreadable, writes refused", path=str(self._path), error=str(error))
        self._blocked = f"cannot read {self._path.name}: {error}"
        return self._cache if self._cache is not None else _fresh()

    def _quarantine(self, why: str) -> dict[str, Any]:
        """坏文件改名为 ``.corrupt-<UTC 时间>`` 保留, 之后按空清单继续. 改名失败则拒绝写, 绝不覆盖."""
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        target = self._path.with_name(f"{self._path.name}.corrupt-{stamp}")
        n = 1
        while target.exists():
            n += 1
            target = self._path.with_name(f"{self._path.name}.corrupt-{stamp}-{n}")
        try:
            self._path.replace(target)
        except OSError as e:
            logger.error(
                "placeholder review file corrupt and cannot be preserved, writes refused",
                path=str(self._path),
                why=why,
                error=str(e),
            )
            self._blocked = f"{self._path.name} is corrupt ({why}) and could not be renamed: {e}"
            self._cache, self._stamp = None, None
            return _fresh()
        logger.error(
            "placeholder review file corrupt, preserved aside", path=str(self._path), kept=str(target), why=why
        )
        self._blocked = None
        self._cache, self._stamp = None, None
        return _fresh()

    def _load(self) -> dict[str, Any]:
        try:
            st = self._path.stat()
        except FileNotFoundError:
            self._cache, self._stamp, self._blocked = None, None, None
            return _fresh()
        except OSError as e:
            return self._unreadable(e)
        stamp = (st.st_mtime_ns, st.st_size)
        if self._cache is not None and self._stamp == stamp:
            self._blocked = None  # 读得到了: 解除暂时读不了时的拒写
            return self._cache
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except OSError as e:
            return self._unreadable(e)
        except (ValueError, RecursionError) as e:  # JSON 语法错 / 不是 UTF-8
            return self._quarantine(f"{type(e).__name__}: {e}")
        if not _well_formed(data):
            return self._quarantine("unexpected structure")
        out = {k: dict(data.get(k) or {}) for k in _EMPTY}
        self._cache, self._stamp, self._blocked = out, stamp, None
        return self._sweep(out)

    def _sweep(self, data: dict[str, Any]) -> dict[str, Any]:
        """(fork) 每个实例读到清单后清一次存量: 按网址就认得出是预览缩略图的疑似项 (规则同 ``add_suspect``) 不该待审, 清掉并写日志.
        写不了 (被占用等) 只告警, 下次启动再清; 用户的裁决 (confirmed_*) 不动."""
        if self._swept:
            return data
        self._swept = True
        drop: dict[str, str] = {}
        for url, entry in data["suspects"].items():
            reason = not_reviewable_reason(entry.get("url") or url if isinstance(entry, dict) else url)
            if reason is not None:
                drop[url] = reason
        if not drop:
            return data
        kept = {**data, "suspects": {u: e for u, e in data["suspects"].items() if u not in drop}}
        try:
            with failures.watch("placeholder_purge", "占位图待审清单写不进"):
                self._save(kept)
        except OSError as e:
            logger.warning(
                "cannot purge expected-small suspects from placeholder review", error=str(e), count=len(drop)
            )
            return data
        by_reason: dict[str, int] = {}
        for reason in drop.values():
            by_reason[reason] = by_reason.get(reason, 0) + 1
        logger.info("purged non-reviewable suspects from placeholder review", removed=len(drop), by_reason=by_reason)
        return kept

    def _save(self, data: dict[str, Any]) -> None:
        if self._blocked is not None:
            raise LedgerUnwritable(self._blocked)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_name(f"{self._path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
            for attempt in range(_SAVE_ATTEMPTS):
                try:
                    tmp.replace(self._path)
                    break
                except PermissionError:
                    if attempt == _SAVE_ATTEMPTS - 1:
                        raise
                    time.sleep(0.1)
        except OSError:
            with suppress(OSError):
                tmp.unlink(missing_ok=True)
            raise
        try:
            st = self._path.stat()
            self._cache, self._stamp = data, (st.st_mtime_ns, st.st_size)
        except OSError:
            self._cache, self._stamp = None, None

    def sweep(self) -> None:
        """(fork) 启动时调用: 读一遍清单, 顺带清掉存量里不该待审的疑似项 (见 ``_sweep``)."""
        with self._lock:
            self._load()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return json.loads(json.dumps(self._load()))

    def confirmed_placeholder(self) -> frozenset[str]:
        with self._lock:
            return frozenset(self._load()["confirmed_placeholder"])

    def confirmed_placeholder_sizes(self) -> frozenset[int]:
        """用户确认过的占位图的字节数 (确认时从疑似项带下来); HEAD 只拿到长度时判断用."""
        with self._lock:
            entries = self._load()["confirmed_placeholder"].values()
            return frozenset(e["size"] for e in entries if isinstance(e, dict) and isinstance(e.get("size"), int))

    def confirmed_normal(self) -> frozenset[str]:
        with self._lock:
            return frozenset(self._load()["confirmed_normal"])

    def is_suspect(self, url: str, sha256: str) -> bool:
        """清单里有这个网址的、哈希相同的疑似项 (被拒的; 未校准主机照常采用的、同哈希线索不算), 且该哈希没被用户判为正常图.
        没带大小判据的入口据此同样不采用."""
        with self._lock:
            data = self._load()
            entry = data["suspects"].get(url)
            return (
                isinstance(entry, dict)
                and entry.get("sha256") == sha256
                and entry.get("reason") not in _LEAD_REASONS
                and sha256 not in data["confirmed_normal"]
            )

    def add_suspect(
        self, url: str, kind: str | None, size: int, sha256: str, reason: str, old_size: int | None = None
    ) -> None:
        """记一条疑似占位 (同网址只留最新一次); 已被用户裁决过的哈希不再记; 预览缩略图的网址不记 (fork)."""
        self.add_suspects([(url, kind, size, sha256, reason)], old_size=old_size)

    def add_suspects(
        self, items: Iterable[tuple[str, str | None, int, str, str]], *, old_size: int | None = None
    ) -> None:
        """(fork) 同 ``add_suspect``, 一批 ``(网址, 类别, 大小, 哈希, 原因)`` 只写一次文件."""
        wanted = [item for item in items if not_reviewable_reason(item[0]) is None]
        if not wanted:
            return
        with self._lock:
            data = self._load()
            suspects = dict(data["suspects"])
            seen_at = utc_now_iso()
            for url, kind, size, sha256, reason in wanted:
                if sha256 in data["confirmed_normal"] or sha256 in data["confirmed_placeholder"]:
                    continue
                entry: dict[str, Any] = {
                    "url": url,
                    "kind": kind,
                    "size": size,
                    "sha256": sha256,
                    "seen_at": seen_at,
                    "reason": reason,
                }
                if old_size is not None:
                    entry["old_size"] = old_size
                suspects[url] = entry
            if suspects != data["suspects"]:
                self._save({**data, "suspects": suspects})

    def discard_suspect(self, url: str) -> bool:
        """这个网址后来被正常采用了: 清单里它的旧疑似项作废. 没有则不写文件."""
        with self._lock:
            data = self._load()
            if url not in data["suspects"]:
                return False
            self._save({**data, "suspects": {u: e for u, e in data["suspects"].items() if u != url}})
            return True

    def confirm(
        self,
        sha256: str,
        verdict: Literal["placeholder", "normal"],
        *,
        url: str | None = None,
        size: int | None = None,
        by: str | None = None,
        basis: str | None = None,
    ) -> int:
        """用户裁决一个哈希; 清掉清单里同哈希的疑似项, 返回清掉的条数. 改判时从另一边移除.
        网址与大小没给时取自清单里同哈希的疑似项 (大小留着, 之后 HEAD 只拿到长度时也能判)."""
        with self._lock:
            data = self._load()
            key, other = (
                ("confirmed_placeholder", "confirmed_normal")
                if verdict == "placeholder"
                else ("confirmed_normal", "confirmed_placeholder")
            )
            same = [e for e in data["suspects"].values() if isinstance(e, dict) and e.get("sha256") == sha256]
            if url is None and same:
                url = same[0].get("url")
            if size is None and same and isinstance(same[0].get("size"), int):
                size = same[0]["size"]
            entry: dict[str, Any] = {"at": utc_now_iso()}
            if url:
                entry["url"] = url
            if size is not None:
                entry["size"] = size
            if by:  # (fork) 自动裁决: 记规则名与依据, 并留下原来的疑似项供撤销
                entry["by"] = by
                if basis:
                    entry["basis"] = basis
                if same:
                    entry["was_suspect"] = same[0]
            remaining = {
                u: e for u, e in data["suspects"].items() if not (isinstance(e, dict) and e.get("sha256") == sha256)
            }
            dropped = len(data["suspects"]) - len(remaining)
            self._save(
                {
                    **data,
                    "suspects": remaining,
                    key: {**data[key], sha256: entry},
                    other: {k: v for k, v in data[other].items() if k != sha256},
                }
            )
            return dropped

    # (fork) 按数据自动校准与自动裁决 (``placeholder_auto``)

    def calibrated_hosts(self) -> frozenset[str]:
        with self._lock:
            return frozenset(self._load()["calibrated_hosts"])

    def set_calibrated_hosts(self, entries: dict[str, dict[str, Any]]) -> None:
        """整段替换 (每次按数据重算); 与现有内容相同不写文件."""
        with self._lock:
            data = self._load()
            if data["calibrated_hosts"] == entries:
                return
            self._save({**data, "calibrated_hosts": entries})

    def auto_hashes(self, rule: str) -> list[str]:
        """(fork) 这条规则在两个裁决表里的哈希."""
        tag = f"auto:{rule}"
        with self._lock:
            data = self._load()
        return [
            sha
            for key in ("confirmed_placeholder", "confirmed_normal")
            for sha, entry in data[key].items()
            if isinstance(entry, dict) and entry.get("by") == tag
        ]

    def revert_auto(self, rule: str, only: set[str] | None = None) -> list[str]:
        """撤销某条规则的自动裁决: 从两个裁决表里移除 ``by == "auto:<rule>"`` 的哈希, 原来的疑似项放回待审. 返回被撤销的哈希."""
        tag = f"auto:{rule}"
        with self._lock:
            data = self._load()
            reverted: list[str] = []
            suspects = dict(data["suspects"])
            new: dict[str, dict[str, Any]] = {}
            for key in ("confirmed_placeholder", "confirmed_normal"):
                kept: dict[str, Any] = {}
                for sha, entry in data[key].items():
                    if isinstance(entry, dict) and entry.get("by") == tag and (only is None or sha in only):
                        reverted.append(sha)
                        was = entry.get("was_suspect")
                        if isinstance(was, dict) and was.get("url"):
                            suspects[was["url"]] = was
                    else:
                        kept[sha] = entry
                new[key] = kept
            if reverted:
                self._save({**data, **new, "suspects": suspects})
            return reverted
