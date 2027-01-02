"""(fork) 用第一层存着的网页重新解析: 解析代码改了以后让存量快照跟上, 不上网.

做法: 给正式的爬虫代码换一个只读存档网页的通道 (``ReplayWebClient``), 按「这份快照当初用的那几页」重新跑一遍解析;
结果与旧快照一样就什么都不动, 不一样就追加一条新快照取代旧行 (旧行按第一层的取代链留着, 抓取时间沿用原来那次, 来源记 ``reparse``).
以前记成「没找到 / 解析失败」而网页存着的 (``_MISS_SITES``), 现行解析认得出本片时补一条快照.

**任何情况下都不发网络请求**: ``ReplayWebClient`` 覆盖了 ``WebClient`` 所有会联网的入口, 连底层会话都换成一用就报错的占位;
没存的网址报 ``PageNotStored``, 这份快照保留旧值.

保留旧快照并记下原因的情况: 缺页、解析报错、没有产出结果、番号对不上、旧快照里有值的字段解析后变空.
每份快照查过的结果记在第二层 ``reparse_checks`` 里, 同一代码版本下不重复做 (中断后接着做).

旧快照上的内部标记 (``_identity`` / ``_stale`` / ``_consensus`` / ``_rescue``) 在主库 ``raw`` 里, 这里不碰.
本机镜像库 (r18dev) 存的不是网页, 是取到的那一行 (规范 JSON): 直接交给它的 mapper, 不连数据库.

目前只有影片快照; 接口按 (主体种类, 站点) 取入口 (``_ENTRIES``), 演员资料站以后在这里加.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, override
from urllib.parse import unquote_to_bytes, urlsplit

import structlog
from curl_cffi.requests import Headers, Response

from ..aggregate.engine import _normalize_source_text
from ..aggregate.models import AggregatedMetadata, SiteObservation
from ..build_info import code_version
from ..crawlers import factory as _factory  # noqa: F401  导入即注册全部爬虫
from ..crawlers.cast_names import cast_roster_scope, clean_cast_names
from ..crawlers.http import CapturedPage, HttpClient
from ..crawlers.models import MediaMetadata, SearchQuery
from ..crawlers.parsing import select_number_index
from ..crawlers.r18dev import to_metadata as r18dev_to_metadata
from ..crawlers.r18dev.models import R18VideoDetail
from ..crawlers.registry import registry
from ..crawlers.sites import hmv, sougouwiki_film, stashbox
from ..crawlers.stashbox.models import ScenesEnvelope
from ..db.raw_archive import comparable_payload
from ..enums import Language
from ..lineage import append_only as ao
from ..net.errors import FailureKind, RequestError, RequestFailure
from ..net.http import RateLimiters, WebClient
from ..net.urls import normalize_detail_url, redact_stored_url
from .store import FETCH_ATTEMPTS, PAGE_FETCHES, REPARSE_SOURCE, SNAPSHOTS, decode_payload, encode_payload

if TYPE_CHECKING:
    from curl_cffi.requests.session import HttpMethod

    from ..crawlers.base import Crawler
    from ..lineage.store import LineageStore
    from .store import SourcesStore

logger = structlog.get_logger()

CHECKS = "reparse_checks"
CHECK_COLUMNS = (
    "run_id TEXT NOT NULL DEFAULT '', snapshot_id INTEGER NOT NULL, subject_kind TEXT NOT NULL, metadata_id INTEGER, "
    "site_key TEXT NOT NULL, status TEXT NOT NULL, reason TEXT, changed_fields TEXT, task_id INTEGER"
)
CHECK_INDEXES = (f"CREATE INDEX IF NOT EXISTS ix_{CHECKS}_snapshot ON {CHECKS}(snapshot_id)",)

SOURCE = REPARSE_SOURCE
NOTE = "重新解析"

_GUARDED_FIELDS = (
    "title",
    "actors",
    "studio",
    "publisher",
    "release",
    "release_physical",
    "release_digital",
    "runtime",
    "series",
    "tags",
    "plot",
    "directors",
    "score",
    "score_count",
    "poster_urls",
    "thumb_urls",
    "trailer_urls",
    "extrafanart",
    "external_id",
    "source_url",
)
"""旧快照里有值、重新解析后变空就保留旧快照的字段."""

_ENGINE_FIELDS = ("edition", "edition_candidates", "cdn_probe", "same_number_check", "scene_images", "verified_stills")
"""解析代码本身不产出 (由引擎或探测补进快照) 的字段: 新结果里没有时沿用旧值."""


#: (fork) Q521 新加进重新解析的来源: 只许重读原来那一页. 同号两个商品的页面都存着时, 回放会挑到另一个 (ABP-696 换成 DOD 版).
_SAME_PAGE_SITES = frozenset(
    {"dmm", "wayback_dmm", "javdb", "javlibrary", "javbus", "avbase", "deeps", "javdatabase", "jptt"}
)


class PageNotStored(RequestError):
    """爬虫要的网址在这份快照的存档网页里没有."""

    def __init__(self, url: str) -> None:
        super().__init__(url, RequestFailure(kind=FailureKind.UNEXPECTED, message="没存这个网页", permanent=True))


@dataclass(frozen=True, slots=True)
class StoredPage:
    method: str
    url: str
    final_url: str | None
    status: int | None
    content_type: str | None
    body: bytes


def url_key(url: str) -> tuple[str, str, bytes, tuple[tuple[bytes, ...], ...]]:
    """同一网址的不同写法 (参数顺序、末尾斜杠、转义大小写) 归成一个键; 转义按字节还原, 非 UTF-8 网址不会串."""
    parts = urlsplit(redact_stored_url(url))
    query = sorted(
        tuple(unquote_to_bytes(piece.replace("+", " ")) for piece in pair.partition("=")[::2])
        for pair in parts.query.split("&")
        if pair
    )
    path = unquote_to_bytes(parts.path).rstrip(b"/")
    return parts.scheme.lower(), parts.netloc.lower(), path, tuple(query)


class _NoNetwork:
    """顶替 ``WebClient`` 的底层会话: 任何使用都是程序缺陷."""

    def __getattr__(self, name: str) -> Any:
        raise RuntimeError(f"重新解析不许联网 (用到了会话的 {name})")


class ReplayWebClient(WebClient):
    """只读存档网页的 ``WebClient``: 按方法 + 网址回放, 从不联网."""

    offline_replay = True
    """主机限速门 (``crawlers/host_gate`` / ``crawlers/archive``) 见到它就不排队."""

    def __init__(self, pages: Sequence[StoredPage] = ()) -> None:
        super().__init__(limiters=RateLimiters(default_rate=1000), max_clients=1, max_retries=0)
        self._real_sessions = (self._session, self._h1_session)
        self._session = self._h1_session = _NoNetwork()
        self.use(pages)

    def use(self, pages: Sequence[StoredPage]) -> None:
        """换成这份快照的网页 (一个实例逐份复用: 新建会话很慢)."""
        self._pages = {(page.method.upper(), url_key(page.url)): page for page in pages}
        self.missing: list[str] = []

    @override
    async def close(self) -> None:
        for session in self._real_sessions:
            await session.close()

    @override
    async def _send(self, method: HttpMethod, url: str, **kwargs: Any) -> Response:
        page = self._pages.get((method.upper(), url_key(url)))
        if page is None:
            self.missing.append(redact_stored_url(url))
            raise PageNotStored(url)
        status = page.status or 200
        if status >= 400 and status not in (kwargs.get("ok_statuses") or ()):
            raise RequestError(
                url, RequestFailure(kind=FailureKind.HTTP_STATUS, message=f"HTTP {status}", status=status)
            )
        response = Response()
        response.url = page.final_url or page.url
        response.status_code = status
        response.ok = status < 400
        response.content = page.body
        response.headers = Headers({"content-type": page.content_type or "text/html; charset=utf-8"})
        return response

    @override
    async def _send_attempts(self, method: HttpMethod, url: str, **kwargs: Any) -> Response:
        raise PageNotStored(url)

    @override
    async def download(self, *args: Any, **kwargs: Any) -> bool:
        raise RuntimeError("重新解析不许下载")

    @override
    async def head_info(self, url: str, *args: Any, **kwargs: Any) -> Any:
        self.missing.append(redact_stored_url(url))
        raise PageNotStored(url)


@dataclass(frozen=True)
class _Snapshot:
    row: Mapping[str, Any]
    old: MediaMetadata
    pages: tuple[StoredPage, ...]

    def page_urls(self) -> list[str]:
        """这份快照的网页网址, 与详情页一致的排最前 (网页存档的 ``id_`` 写法视作同一页)."""
        wanted = url_key(str(self.row["detail_url"] or self.old.source_url or ""))
        urls = list(dict.fromkeys(page.url for page in self.pages))
        return sorted(urls, key=lambda url: url_key(url.replace("id_/", "/", 1)) != wanted)


Entry = Callable[["Crawler", _Snapshot], Awaitable[MediaMetadata | None]]


def _same_number(a: str, b: str) -> bool:
    return select_number_index([a], b) is not None


async def _scrape_entry(crawler: Crawler, snapshot: _Snapshot) -> MediaMetadata | None:
    """缺省入口: 对存着的详情页跑 ``_scrape``; 几页时取第一个番号对得上的."""
    first_error: Exception | None = None
    other: MediaMetadata | None = None
    for url in snapshot.page_urls():
        try:
            result = await crawler._scrape(url)
        except Exception as exc:
            first_error = first_error or exc
            continue
        if result is None:
            continue
        if _same_number(result.number, snapshot.old.number):
            return result
        other = other or result
    if other is None and first_error is not None:
        raise first_error
    return other


async def _fetch_entry(crawler: Crawler, snapshot: _Snapshot) -> MediaMetadata | None:
    """检索页也存着的来源 (多个商品合成一条): 整个取回流程照跑, 参照值用旧快照自己的日期与片商."""
    old = snapshot.old
    reference = AggregatedMetadata(
        number=old.number, release=old.release, release_physical=old.release_physical, studio=old.studio
    )
    return await crawler.fetch(SearchQuery(number=old.number, partial_result=reference))


async def _sougouwiki_entry(crawler: Crawler, snapshot: _Snapshot) -> MediaMetadata | None:
    """解析存着的命中页 (号段表或演员页). 存了系列页与厂牌作品表两页的, 照抓取时的规则合并 (``_with_listed_row``), 与页面顺序无关."""
    old = snapshot.old
    hits: list[tuple[MediaMetadata, str]] = []  # (这一页给的值, 这一行的系列名)
    for url in snapshot.page_urls():
        text = await crawler.client.get_html(url, encoding=sougouwiki_film._ENCODING)
        table = sougouwiki_film.parse_table_page(text)
        if (row := sougouwiki_film._find_row(table.rows, old.number)) is not None:
            found = sougouwiki_film._metadata(old.number, url, title=row.title, release=row.release, cast=row.cast)
            hits.append((found, row.series))
            continue
        page = sougouwiki_film.parse_page(text)
        wanted = sougouwiki_film.canonical_number(old.number)
        work = next((w for w in page.works if sougouwiki_film.canonical_number(w.number) == wanted), None)
        if work is not None and page.names:
            hits.append((sougouwiki_film._actor_page_metadata(old.number, url, work), ""))
    for found, series in hits:
        for listed, _ in hits:
            if (merged := sougouwiki_film._with_listed_row(found, series, listed)) is not None:
                return merged
    return hits[0][0] if hits else None


async def _stashbox_entry(crawler: Crawler, snapshot: _Snapshot) -> MediaMetadata | None:
    """应答里按旧快照记的场景 ID (没有就按番号) 找那一条; 不走接口客户端 (它会记密钥状态)."""
    old = snapshot.old
    for page in snapshot.pages:
        envelope = ScenesEnvelope.model_validate(json.loads(page.body))
        if envelope.data is None or envelope.data.queryScenes is None:
            continue
        for scene in envelope.data.queryScenes.scenes:
            matched = scene.id == old.external_id if old.external_id else _same_number(scene.code or "", old.number)
            if matched:
                return stashbox.to_metadata(scene, old.number, urlsplit(crawler.base_url).netloc)
    return None


async def _r18dev_entry(crawler: Crawler, snapshot: _Snapshot) -> MediaMetadata | None:
    """镜像库的原始行 (``r18dev://<cid>?lang=<语言>``, 抓取时间最新的排最前): 语言取网址里的, 映射走正式的 ``to_metadata``."""
    for page in snapshot.pages:
        address, _, lang = page.url.partition("?lang=")
        if not address.startswith("r18dev://"):
            continue
        detail = R18VideoDetail.model_validate_json(page.body)
        language = Language(lang) if lang and lang != "default" else None
        return r18dev_to_metadata(detail, snapshot.old.number, language)
    return None


_ENTRIES: dict[tuple[str, str], Entry] = {
    ("movie", site): entry
    for site, entry in {
        "r18dev": _r18dev_entry,
        "official": _scrape_entry,
        "prestige": _scrape_entry,
        "mgstage": _scrape_entry,
        "javtrailers": _scrape_entry,
        "avwiki": _scrape_entry,
        "avwikidb": _scrape_entry,
        "faleno": _scrape_entry,
        "dahlia": _scrape_entry,
        "hmv": _scrape_entry,
        "mousouzoku": _scrape_entry,
        "wayback_official": _scrape_entry,
        "wayback_mgstage": _scrape_entry,
        "surugaya": _fetch_entry,
        "sougouwiki_film": _sougouwiki_entry,
        "javstash": _stashbox_entry,
        "dmm": _scrape_entry,
        "wayback_dmm": _scrape_entry,
        "javdb": _scrape_entry,
        "javlibrary": _scrape_entry,
        "javbus": _scrape_entry,
        "avbase": _scrape_entry,
        "deeps": _scrape_entry,
        "javdatabase": _scrape_entry,
        "jptt": _scrape_entry,
    }.items()
}

SUPPORTED_SITES: tuple[str, ...] = tuple(site for kind, site in _ENTRIES if kind == "movie")

_ARCHIVED_TAG = re.compile(r"^wayback_")


def _empty(value: object) -> bool:
    return value is None or value == "" or (isinstance(value, list | dict) and not value)


def lost_fields(old: MediaMetadata, new: MediaMetadata) -> list[str]:
    """旧快照里有值、新结果里变空的字段. 旧演员名单按现行清洗规则一个都不剩 (「ほか計N名」之类) 不算丢."""
    before, after = old.source_dump(), new.source_dump()
    lost = [name for name in _GUARDED_FIELDS if not _empty(before.get(name)) and _empty(after.get(name))]
    if "actors" in lost and not any(clean_cast_names(actor.name) for actor in old.actors):
        lost.remove("actors")
    return lost


@dataclass(frozen=True)
class Outcome:
    """一份快照重新解析的结论: ``same`` 一样 / ``updated`` 有变化 / ``kept`` 保留旧快照 / ``rejected`` 那一页不是影片, 撤掉内容
    (``reason`` 是原因)."""

    status: str
    reason: str = ""
    changed: tuple[str, ...] = ()
    payload: Mapping[str, Any] | None = None


#: 来源 -> 现行解析明确不再产出、因而允许变空的字段. prestige: 页面数据里没有可靠的配信开始日 (以前取错了字段, 占位年份也在其中).
_INTENDED_REMOVALS: dict[str, frozenset[str]] = {"prestige": frozenset({"release", "release_digital"})}

#: 来源 -> 从网页原文认出「这一页根本不是影片」(解析器因此什么都不给): 以前收下的快照要撤掉内容.
_REJECTS: dict[str, Callable[[str], str | None]] = {"hmv": hmv.not_a_film}


def _rejection(name: str, pages: Sequence[StoredPage], old: MediaMetadata) -> Outcome | None:
    check = _REJECTS.get(name)
    if check is None:
        return None
    wanted = url_key(str(old.source_url or ""))
    for page in pages:
        if url_key(page.url) == wanted and (reason := check(page.body.decode(hmv.ENCODING, "replace"))):
            payload = {"number": old.number, "source_url": old.source_url}  # 只剩番号: 重算时它什么值都不供
            return Outcome("rejected", reason, ("title",), payload)
    return None


def _changed_fields(old: MediaMetadata, result: MediaMetadata, stored: Mapping[str, Any]) -> tuple[str, ...]:
    """(fork) 重新解析的结果和存着的快照差在哪些字段."""
    before = comparable_payload(old.source_dump())
    after = comparable_payload(result.source_dump())
    assert isinstance(before, Mapping)
    assert isinstance(after, Mapping)
    # ``placeholder_values`` 只是「滤掉过什么」的记录, 单独变化不算; 旧快照里本身带占位值的 (落盘内容与读出来的不同) 要改写.
    return tuple(
        sorted(
            key
            for key in set(before) | set(after)
            if key != "placeholder_values"
            and (before.get(key) != after.get(key) or (key in stored and _empty(after.get(key)) != _empty(stored[key])))
        )
    )


def _carry_over(old: MediaMetadata, result: MediaMetadata) -> None:
    """(fork) 存档页里没有、要从旧快照带过来的字段."""
    if old.series_works and not result.series_works:  # (fork) 系列页的作品清单不在存档页里, 丢了系列就过不了闸
        result.series_works = old.series_works
    for key in _ENGINE_FIELDS:
        if key in old.model_fields_set and key not in result.model_fields_set:
            setattr(result, key, getattr(old, key))


async def reparse_payload(
    site: str, row: Mapping[str, Any], pages: Sequence[StoredPage], web: ReplayWebClient | None = None
) -> Outcome:
    """一份影片快照 (``snapshots`` 行, 含 ``payload`` 与 ``detail_url``) 用它的存档网页重新解析; 不写任何库."""
    name = site.split(":", 1)[0]
    entry = _ENTRIES.get(("movie", name))
    crawler_cls = registry.get(name)
    if entry is None or crawler_cls is None:
        return Outcome("kept", "这个来源不支持重新解析")
    if not pages:
        return Outcome("kept", "没有存下网页")
    stored = decode_payload(row["payload"])
    old = MediaMetadata.model_validate(stored)
    own = web is None
    web = web or ReplayWebClient()
    web.use(pages)
    try:
        crawler = crawler_cls(HttpClient(web=web, source=name))
        result = await entry(crawler, _Snapshot(row, old, tuple(pages)))
    except Exception as exc:
        if web.missing:
            return Outcome("kept", f"缺页: {web.missing[0]}")
        return Outcome("kept", f"解析出错: {type(exc).__name__}: {exc}"[:300])
    finally:
        if own:
            await web.close()
    if web.missing:
        return Outcome("kept", f"缺页: {web.missing[0]}")
    if result is None:
        return _rejection(name, pages, old) or Outcome("kept", "解析不出结果")
    if not _same_number(result.number, old.number):
        return Outcome("kept", f"番号对不上: {result.number}")
    result = _normalize_source_text(result, name)
    result.number = old.number
    if result.source_url:
        result.source_url = normalize_detail_url(result.source_url)
    before_url = old.source_url if name in _SAME_PAGE_SITES else None
    if before_url and result.source_url and url_key(normalize_detail_url(before_url)) != url_key(result.source_url):
        return Outcome("kept", "详情页变了: 读到的不是原来那一页")
    _carry_over(old, result)
    if lost := [f for f in lost_fields(old, result) if f not in _INTENDED_REMOVALS.get(name, ())]:
        return Outcome("kept", "字段变空: " + "、".join(lost))
    changed = _changed_fields(old, result, stored)
    if not changed:
        return Outcome("same")
    return Outcome("updated", changed=changed, payload=result.source_dump())


_PAGE_FIELDS = "method, url, final_url, http_status, content_type, page_sha256, origin_kind"


async def _stored_pages(sources: SourcesStore, owner_id: int, owner: str = "snapshot_id") -> list[StoredPage]:
    """这份快照的存档网页: 每个 (方法, 网址) 取正文还在的最新一份. 镜像库的行自己没存正文的, 借同一网址 (同片同语言) 别处存的."""
    conn = await sources.connection()
    # ``+superseded_by``: 不让 SQLite 选「当前行」的部分索引 (那要扫全表), 走 ``snapshot_id`` 索引.
    async with conn.execute(
        f"SELECT {_PAGE_FIELDS} FROM {PAGE_FETCHES} WHERE {owner} = ? AND +superseded_by IS NULL "
        "ORDER BY fetched_at DESC, id DESC",
        [owner_id],
    ) as cursor:
        rows = [tuple(row) for row in await cursor.fetchall()]
    out: dict[tuple[str, str], StoredPage] = {}
    missing: dict[str, tuple[Any, ...]] = {}
    for method, url, final_url, status, content_type, sha, origin in rows:
        key = ((method or "GET").upper(), url)
        if key in out or sources.pages is None:
            continue
        body = await sources.pages.get(sha) if sha else None
        if body is not None:
            out[key] = StoredPage(key[0], url, final_url, status, content_type, body)
        elif origin == "db":
            missing[url] = (key[0], url, final_url, status, content_type)
    if not out and sources.pages is not None:
        for url, (method, _, final_url, status, content_type) in missing.items():
            # 网址上没有索引: 只在这份快照一页正文都没有时才查 (很少).
            async with conn.execute(
                f"SELECT page_sha256 FROM {PAGE_FETCHES} WHERE url = ? AND body_stored = 1 ORDER BY fetched_at DESC",
                [url],
            ) as cursor:
                shas = [str(row[0]) for row in await cursor.fetchall()]
            for sha in shas:
                if (body := await sources.pages.get(sha)) is not None:
                    out[method, url] = StoredPage(method, url, final_url, status, content_type, body)
                    break
    return list(out.values())


async def _snapshot_pages(sources: SourcesStore, snapshot_id: int) -> list[StoredPage]:
    """这份快照的网页; 自己名下一页也没有时 (存量回填的快照, 网页挂在它取代的旧行上) 沿取代链往回找最近的一份."""
    conn = await sources.connection()
    current = snapshot_id
    while True:
        if pages := await _stored_pages(sources, current):
            return pages
        async with conn.execute(
            f"SELECT id FROM {SNAPSHOTS} WHERE superseded_by = ? AND id < ? ORDER BY id DESC LIMIT 1",
            [current, current],
        ) as cursor:
            older = await cursor.fetchone()
        if older is None:
            return []
        current = int(older[0])


async def _write(
    sources: SourcesStore, row: Mapping[str, Any], payload: Mapping[str, Any], *, task_id: int | None
) -> int | None:
    """追加新快照取代旧行, 页面记录照抄到新行上 (旧行被保留期清理后原文仍有人引用). 旧行已被别人取代时返回 ``None``."""
    sha, blob = encode_payload(payload)
    conn = await sources.connection()
    key = {name: row[name] for name in ("subject_kind", "subject_key", "site_key", "detail_url")}
    async with sources.write_lock:
        current = await ao.current_rows(conn, SNAPSHOTS, key)
        if [item["id"] for item in current] != [row["id"]]:
            return None
        async with conn.execute(
            f"SELECT * FROM {PAGE_FETCHES} WHERE snapshot_id = ? AND +superseded_by IS NULL ORDER BY id", [row["id"]]
        ) as cursor:
            columns = [column[0] for column in cursor.description]
            pages = [dict(zip(columns, values, strict=True)) for values in await cursor.fetchall()]
        common = {*ao.COMMON_COLUMNS, "id"}
        try:
            new_id = await ao.append_row(
                conn,
                SNAPSHOTS,
                {
                    **{k: v for k, v in current[0].items() if k not in common and k != "restored_at"},
                    "payload_sha256": sha,
                    "payload": blob,
                    "task_id": task_id,
                },
                key=key,
                source=SOURCE,
                decided_by="system",
                note=f"{NOTE} (原快照 {row['id']})",
                commit=False,
            )
            for page in pages:
                await ao.append_row(
                    conn,
                    PAGE_FETCHES,
                    {**{k: v for k, v in page.items() if k not in common}, "snapshot_id": new_id, "seen_id": None},
                    source=SOURCE,
                    decided_by="system",
                    commit=False,
                )
            await conn.commit()
        except BaseException:
            await conn.rollback()
            raise
    return new_id


@dataclass
class ReparseSummary:
    checked: int = 0
    same: int = 0
    updated: int = 0
    kept: int = 0
    rejected: int = 0
    skipped: int = 0
    """这个代码版本下已经查过的."""
    recovered: int = 0
    """以前没解析出来、这次从存着的网页里解析出来补上的快照数."""
    fields: Counter[str] = field(default_factory=Counter)
    """``站点:字段`` -> 变了几份."""
    reasons: Counter[str] = field(default_factory=Counter)
    """``站点:原因种类`` -> 保留旧快照几份."""


_VALUE_CHANGES = frozenset(
    {*_GUARDED_FIELDS, "score", "score_count", "score_max", "directors", "series", "plot", "tags", "trailer_urls"}
    | {"thumb_urls", "poster_urls", "extrafanart", "edition"}
)


async def films_reparse_would_change(sources: SourcesStore, sites: Sequence[str], metadata_ids: set[int]) -> set[int]:
    """现行解析在存页上跑一遍 (不写任何库), 取值字段会变的片: 给登记挑片用, 只动解析改动真的影响到的."""
    out: set[int] = set()
    conn = await sources.connection()
    web = ReplayWebClient()
    try:
        for row in await _current_snapshots(
            sources, [s for s in SUPPORTED_SITES if s in set(sites)], metadata_ids, set()
        ):
            if row["metadata_id"] is None or row["metadata_id"] in out:
                continue
            async with conn.execute(f"SELECT payload FROM {SNAPSHOTS} WHERE id = ?", [row["id"]]) as cursor:
                found = await cursor.fetchone()
            if found is None:
                continue
            row["payload"] = found[0]
            outcome = await reparse_payload(row["site_key"], row, await _snapshot_pages(sources, row["id"]), web)
            if outcome.status == "rejected" or _VALUE_CHANGES & set(outcome.changed):
                out.add(int(row["metadata_id"]))
            await asyncio.sleep(0)  # 解析是纯 CPU: 让出事件循环
    finally:
        await web.close()
    return out


async def _current_snapshots(
    sources: SourcesStore, sites: Sequence[str], metadata_ids: set[int], numbers: set[str]
) -> list[dict[str, Any]]:
    conn = await sources.connection()
    async with conn.execute(
        f"SELECT id, subject_kind, subject_key, metadata_id, site_key, detail_url FROM {SNAPSHOTS} "
        "WHERE subject_kind = 'movie' AND superseded_by IS NULL ORDER BY id"
    ) as cursor:
        names = [column[0] for column in cursor.description]
        rows = [dict(zip(names, values, strict=True)) for values in await cursor.fetchall()]
    order = {site: index for index, site in enumerate(sites)}
    chosen = [
        row
        for row in rows
        if str(row["site_key"]).split(":", 1)[0] in order
        and (
            row["metadata_id"] in metadata_ids
            or (row["metadata_id"] is None and str(row["subject_key"]).upper() in numbers)
        )
    ]
    return sorted(chosen, key=lambda row: (order[str(row["site_key"]).split(":", 1)[0]], row["id"]))


#: 解析代码能认出以前认不出的版式时, 连「没找到 / 解析失败」的尝试一起重做的来源 (网页是下载下来的详情页).
_MISS_SITES = frozenset({"wayback_official"})
_MISS_REASONS = ("not_found", "parse_error")


async def _missed_page(
    name: str, number: str, pages: Sequence[StoredPage], web: ReplayWebClient
) -> MediaMetadata | None:
    """没出快照那次存下的详情页按现行代码解析; 认不出本片返回 ``None``."""
    crawler_cls = registry.get(name)
    if crawler_cls is None:
        return None
    web.use(pages)
    crawler = crawler_cls(HttpClient(web=web, source=name))
    for page in pages:
        if "id_/" not in page.url:  # 只认存档的原始详情页, 不认存档的查询应答
            continue
        try:
            result = await crawler._scrape(page.url)
        except Exception:
            continue  # 软 404 / 别的页面 / 还是解析不出: 那次的记录照旧
        if result is not None and _same_number(result.number, number):
            return result
    return None


async def _recover_misses(
    sources: SourcesStore,
    web: ReplayWebClient,
    summary: ReparseSummary,
    *,
    sites: Sequence[str],
    metadata_ids: set[int],
    numbers: set[str],
    task_id: int | None,
) -> None:
    """``_MISS_SITES`` 里没有当前快照、而最近一次「没找到」存着网页的片, 按现行解析补快照. 重复执行结果不变 (补上的不再进来)."""
    wanted = _MISS_SITES & set(sites)
    if not wanted:
        return
    conn = await sources.connection()
    async with conn.execute(
        f"SELECT subject_key, site_key FROM {SNAPSHOTS} WHERE subject_kind = 'movie' AND superseded_by IS NULL"
    ) as cursor:
        done = {(str(key).upper(), str(site)) for key, site in await cursor.fetchall()}
    async with conn.execute(
        f"SELECT id, subject_key, metadata_id, site_key, fetched_at FROM {FETCH_ATTEMPTS} "
        f"WHERE subject_kind = 'movie' AND superseded_by IS NULL AND page_shas IS NOT NULL "
        f"AND reason IN ({', '.join('?' * len(_MISS_REASONS))}) ORDER BY fetched_at DESC, id DESC",
        list(_MISS_REASONS),
    ) as cursor:
        attempts = [tuple(row) for row in await cursor.fetchall()]
    for attempt_id, number, metadata_id, site, fetched_at in attempts:
        key = (str(number).upper(), str(site))
        name = str(site).split(":", 1)[0]
        mine = metadata_id in metadata_ids or (metadata_id is None and key[0] in numbers)
        if name not in wanted or not mine or key in done:
            continue
        done.add(key)  # 只看最近一次
        pages = await _stored_pages(sources, attempt_id, "attempt_id")
        result = await _missed_page(name, number, pages, web)
        await asyncio.sleep(0)  # 解析是纯 CPU: 让出事件循环
        if result is None:
            continue
        result = _normalize_source_text(result, name)
        result.number = number
        if result.source_url:
            result.source_url = normalize_detail_url(result.source_url)
        moment = datetime.fromisoformat(str(fetched_at))
        captured = [
            CapturedPage(
                method=page.method,
                url=page.url,
                final_url=page.final_url,
                http_status=page.status,
                content_type=page.content_type,
                fetched_at=moment,
                rendered=False,
                truncated=False,
                body=page.body,
            )
            for page in pages
        ]
        written = await sources.record_observations(
            subject_kind="movie",
            subject_key=number,
            observations=[
                SiteObservation(
                    key=site,
                    payload=result.source_dump(),
                    detail_url=result.source_url,
                    fetched_at=moment,
                    pages=captured,
                )
            ],
            metadata_id=metadata_id,
            task_id=task_id,
            source=SOURCE,
            note=f"{NOTE} (原尝试 {attempt_id})",
        )
        if written:
            summary.recovered += 1


async def reparse_movies(
    sources: SourcesStore,
    lineage: LineageStore,
    *,
    sites: Sequence[str],
    metadata_ids: set[int],
    numbers: set[str],
    roster: Mapping[str, frozenset[int]] | None = None,
    run_id: str = "",
    task_id: int | None = None,
    progress: Callable[[int, int], Awaitable[None]] | None = None,
) -> ReparseSummary:
    """把这些影片在这些来源上的当前快照重新解析一遍. ``numbers`` (大写) 认没记 ``metadata_id`` 的早期行.

    可中断: 每份快照做完就记一行; 同一代码版本下查过的不再做.
    """
    summary = ReparseSummary()
    # 按 ``_ENTRIES`` 的顺序做 (本机镜像库在最前: 它带来的女优编号是认人的依据).
    sites = [site for site in SUPPORTED_SITES if site in set(sites)]
    if not sites:
        return summary
    checks = await lineage.connection()
    await ao.ensure_table(checks, CHECKS, CHECK_COLUMNS, indexes=CHECK_INDEXES)
    async with checks.execute(
        f"SELECT snapshot_id FROM {CHECKS} WHERE superseded_by IS NULL AND code_version = ?", [code_version()]
    ) as cursor:
        done = {int(row[0]) for row in await cursor.fetchall()}
    rows = await _current_snapshots(sources, sites, metadata_ids, numbers)
    conn = await sources.connection()
    web = ReplayWebClient()
    with cast_roster_scope(roster or {}):
        for index, row in enumerate(rows):
            if progress is not None and index % 200 == 0:
                await progress(index, len(rows))
            if row["id"] in done:
                summary.skipped += 1
                continue
            async with conn.execute(f"SELECT payload FROM {SNAPSHOTS} WHERE id = ?", [row["id"]]) as cursor:
                found = await cursor.fetchone()
            if found is None:
                continue
            row["payload"] = found[0]
            outcome = await reparse_payload(row["site_key"], row, await _snapshot_pages(sources, row["id"]), web)
            snapshot_id = row["id"]
            if outcome.payload is not None:
                new_id = await _write(sources, row, outcome.payload, task_id=task_id)
                if new_id is None:
                    continue  # 这期间刚重刮过: 新快照本来就是现行解析
                snapshot_id = new_id
            site = row["site_key"]
            summary.checked += 1
            setattr(summary, outcome.status, getattr(summary, outcome.status) + 1)
            summary.fields.update(f"{site}:{name}" for name in outcome.changed)
            if outcome.status == "kept":
                summary.reasons[f"{site}:{outcome.reason.split(':', 1)[0]}"] += 1
            await ao.append_row(
                checks,
                CHECKS,
                {
                    "run_id": run_id,
                    "snapshot_id": snapshot_id,
                    "subject_kind": "movie",
                    "metadata_id": row["metadata_id"],
                    "site_key": site,
                    "status": outcome.status,
                    "reason": outcome.reason or None,
                    "changed_fields": list(outcome.changed),
                    "task_id": task_id,
                },
                key={"snapshot_id": snapshot_id},
                source=SOURCE,
            )
            await asyncio.sleep(0)  # 解析是纯 CPU: 让出事件循环
        await _recover_misses(
            sources, web, summary, sites=sites, metadata_ids=metadata_ids, numbers=numbers, task_id=task_id
        )
    await web.close()
    logger.info(
        "stored pages reparsed",
        sites=sites,
        checked=summary.checked,
        same=summary.same,
        updated=summary.updated,
        kept=summary.kept,
        rejected=summary.rejected,
        skipped=summary.skipped,
        recovered=summary.recovered,
        reasons=dict(summary.reasons),
    )
    return summary
