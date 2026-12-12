"""占位图表与「疑似占位」待审清单.

上游把已下架的图换成占位图 (而不是 404) 时, 下载不能把它当成功: 否则这张占位图会被存成资源、前置成候选,
前端最终显示它. 各站做法不同, 这里按主机列出, 方便以后加站. 所有条目都是实测所得, 实测日期见 ``_MEASURED``.

判定的依据按可靠程度排:

1. **内容哈希** (主判据): 同一张占位图可以出现在任意网址, 包括原网址直接回 200 的 ``printing.jpg``.
2. **重定向终址的路径标记** (辅助): ``/now_printing/`` 这类, 参数不同字节也不同 (哈希认不出), 只能靠网址认.
3. **已下架状态码**: 404 / 410 一律算; 403 只在 S3 风格 (正文是 xml 的 "没有这个键") 的主机上算;
   其他主机的 403 (javbus / minnano 回 html) 拦截还是不存在分不清, 算「无法核对」.
4. **大小兜底** (``SizePolicy``): 占位图一般比正常图小得多, 按图的类别给下限; 演员头像与小样图本来就小, 不按大小判.
   命中大小规则只算「疑似」, 不自动当占位图, 进待审清单, 由用户确认.

待审清单 (``PlaceholderLedger``) 存在数据目录下的 ``placeholder_review.json`` (项目数据, 不进代码): 一个小 JSON 文件,
整体原子改写 (写临时文件再替换), 按文件修改时间缓存读取. 内容::

    {"suspects": {url: {"url", "kind", "size", "sha256", "seen_at", "reason", "old_size"?}},
     "confirmed_placeholder": {sha256: {"at", "url"?}},   # 用户确认是占位图: 之后按占位图处理 (同哈希表)
     "confirmed_normal": {sha256: {"at", "url"?}}}         # 用户确认是正常图: 白名单, 之后不再算疑似

选 JSON 而不是库表: 量很小 (只有疑似的几张), 不需要迁移, 随数据目录备份, 手工也看得懂、改得动.
"""

import json
import os
import re
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit

import structlog

if TYPE_CHECKING:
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


HOST_RULES: tuple[HostRule, ...] = (
    HostRule(
        hosts=("dmm.co.jp", "dmm.com"),
        source=(
            f"{_MEASURED} 用不存在的网址实测: awsimgsrc 404 但正文是 image/jpeg 占位图 (2732 B); "
            "pics.dmm.co.jp /mono/ 302 到 /mono/noimage/movie/adult_pl.jpg (2732 B) 与 adult_ps.jpg (3154 B); "
            "/digital/ 302 到 imgsrc.dmm.com/.../now_printing/now_printing.jpg?q=88&w=800&h=800 (19378 B, 参数不同字节不同); "
            "cc3001 (预告) 404 text/html; 另有原网址直接 200 的 printing.jpg (含 /mono/actjpgs/printing.jpg, 字节同 2732 B 那张)"
        ),
        url_markers=("/now_printing/", "/noimage/", "/printing.jpg"),
        sha256={
            "efea457c7fc0fae1eb0ec93f4f719189e38b0679cac47c11b829740d9b5675d8": 2732,
            "bab44c4ce93636bf4b39e7cf93b2695587c912a8ef25c913d6da257cece2200b": 3154,
            "ecb1841dd147c6b7e0b092ea390a17ebee3ab0965f5e88a610965769214f5a75": 19378,
        },
    ),
    HostRule(
        hosts=("up-timely.com",),
        source=f"{_MEASURED} 实测: cdn.up-timely.com 不存在的图 302 到 /noimage.png, 200, 4903 B",
        url_markers=("/noimage.",),
        sha256={"a700fd11beb1e27949f7e4ef67e0e06b232c672fae5c4bd2c65f45db17bfe0f9": 4903},
    ),
    HostRule(
        hosts=("image.mgstage.com", "www.prestige-av.com"),
        source=f"{_MEASURED} 实测: 不存在的键回 403 application/xml (S3 风格)",
        gone_403_xml=True,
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
    host = host.lower()
    return [r for r in HOST_RULES if any(host == h or host.endswith(f".{h}") for h in r.hosts)]


def known_placeholder_sha256() -> frozenset[str]:
    """内置表里全部已知占位图的 sha256 (哈希与主机无关)."""
    return frozenset(sha for rule in HOST_RULES for sha in rule.sha256)


def placeholder_sizes(url: str) -> frozenset[int]:
    """该网址所在主机的已知占位图字节数; HEAD 只拿到长度时用."""
    return frozenset(size for rule in rules_for_host(_host_of(url)) for size in rule.sha256.values())


_DMM_SAMPLE_RE = re.compile(r"(?<!jp)-\d+\.\w+$", re.IGNORECASE)


def extrafanart_kind(url: str) -> ImageKind:
    """剧照 URL 的类别. DMM 的 ``jp-N.jpg`` 是真剧照 (``fanart``); 同一批里 ``xxx-N.jpg`` (无 ``jp``) 是小样图 (``other``),
    正常就只有 3~6 KB (开发库 12-12: 106 张, 全部是这一类), 与占位图一样小, 不能按大小判.
    其他站没有这种小样图, 一律按剧照."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if host.endswith(("dmm.co.jp", "dmm.com")) and _DMM_SAMPLE_RE.search(parts.path.rsplit("/", 1)[-1]):
        return "other"
    return "fanart"


def is_placeholder_url(url: str) -> bool:
    """重定向终址是否为占位图: 路径含该主机的标记或通用标记."""
    path = urlsplit(url).path.lower()
    markers = set(GENERIC_URL_MARKERS)
    for rule in rules_for_host(_host_of(url)):
        markers.update(rule.url_markers)
    return any(marker in path for marker in markers)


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


@dataclass(frozen=True)
class SizePolicy:
    """按大小判疑似占位: 各类别下限, 以及同一网址重下时新文件相对旧文件的最小比例."""

    min_bytes: dict[str, int] = field(default_factory=lambda: dict(DEFAULT_MIN_BYTES))
    min_ratio: float = DEFAULT_MIN_RATIO

    def suspect_reason(self, kind: str | None, size: int, old_size: int | None) -> str | None:
        """疑似原因 (``"min_bytes"`` / ``"ratio"``); 正常返回 ``None``."""
        floor = self.min_bytes.get(kind or "", 0)
        if floor > 0 and size < floor:
            return "min_bytes"
        if old_size and self.min_ratio > 0 and size < old_size * self.min_ratio:
            return "ratio"
        return None


def size_policy_from_config(scraping: ScrapingConfig) -> SizePolicy:
    """从设置 (``scraping.placeholder_min_bytes`` / ``placeholder_min_ratio``) 构造大小判据."""
    return SizePolicy(min_bytes=scraping.placeholder_min_bytes.model_dump(), min_ratio=scraping.placeholder_min_ratio)


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


_EMPTY: dict[str, Any] = {"suspects": {}, "confirmed_placeholder": {}, "confirmed_normal": {}}


class PlaceholderLedger:
    """数据目录下的待审清单与用户裁决 (见模块 docstring). 线程安全; 文件被别的进程改过会按修改时间重读."""

    FILENAME = "placeholder_review.json"

    def __init__(self, data_dir: Path) -> None:
        self._path = data_dir / self.FILENAME
        self._lock = threading.Lock()
        self._cache: dict[str, Any] | None = None
        self._stamp: tuple[int, int] | None = None

    @property
    def path(self) -> Path:
        return self._path

    def _load(self) -> dict[str, Any]:
        try:
            st = self._path.stat()
        except OSError:
            self._cache, self._stamp = None, None
            return {k: dict(v) for k, v in _EMPTY.items()}
        stamp = (st.st_mtime_ns, st.st_size)
        if self._cache is not None and self._stamp == stamp:
            return self._cache
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except OSError, ValueError:
            logger.warning("placeholder review file unreadable, treated as empty", path=str(self._path))
            data = {}
        out = {k: dict(data.get(k) or {}) if isinstance(data, dict) else {} for k in _EMPTY}
        self._cache, self._stamp = out, stamp
        return out

    def _save(self, data: dict[str, Any]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_name(f"{self._path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
        tmp.replace(self._path)
        st = self._path.stat()
        self._cache, self._stamp = data, (st.st_mtime_ns, st.st_size)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return json.loads(json.dumps(self._load()))

    def confirmed_placeholder(self) -> frozenset[str]:
        with self._lock:
            return frozenset(self._load()["confirmed_placeholder"])

    def confirmed_normal(self) -> frozenset[str]:
        with self._lock:
            return frozenset(self._load()["confirmed_normal"])

    def add_suspect(
        self, url: str, kind: str | None, size: int, sha256: str, reason: str, old_size: int | None = None
    ) -> None:
        """记一条疑似占位 (同网址只留最新一次); 已被用户裁决过的哈希不再记."""
        with self._lock:
            data = self._load()
            if sha256 in data["confirmed_normal"] or sha256 in data["confirmed_placeholder"]:
                return
            entry: dict[str, Any] = {
                "url": url,
                "kind": kind,
                "size": size,
                "sha256": sha256,
                "seen_at": utc_now_iso(),
                "reason": reason,
            }
            if old_size is not None:
                entry["old_size"] = old_size
            data = {**data, "suspects": {**data["suspects"], url: entry}}
            self._save(data)

    def confirm(self, sha256: str, verdict: Literal["placeholder", "normal"], *, url: str | None = None) -> int:
        """用户裁决一个哈希; 清掉清单里同哈希的疑似项, 返回清掉的条数. 改判时从另一边移除."""
        with self._lock:
            data = self._load()
            key, other = (
                ("confirmed_placeholder", "confirmed_normal")
                if verdict == "placeholder"
                else ("confirmed_normal", "confirmed_placeholder")
            )
            entry: dict[str, Any] = {"at": utc_now_iso()}
            if url:
                entry["url"] = url
            remaining = {u: e for u, e in data["suspects"].items() if e.get("sha256") != sha256}
            dropped = len(data["suspects"]) - len(remaining)
            self._save(
                {
                    "suspects": remaining,
                    key: {**data[key], sha256: entry},
                    other: {k: v for k, v in data[other].items() if k != sha256},
                }
            )
            return dropped
