"""站级身份核对经 ScrapeHandler: 排除结果进任务载荷, 要人看的情形记身份待审并与旧 NFO 的结论合并."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING

import pytest

from amane.aggregate.reconcile import DifferenceReason
from amane.aggregate.stale import current_sources
from amane.config import HotSettings, NfoImportConfig
from amane.crawlers.models import MediaMetadata
from amane.db.models import IdentityResolution, IdentityReviewStatus, IdentityVerdict
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.handlers.scrape import _unverified_sites
from amane.parsing import ContentType

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.media import ResourceStore

NUMBER = "ABC-123"
TITLE = "媚薬漬け監禁拘束潮吹きアクメ 愛する妹のために絶倫オヤジの激ピストンをいつでも受け入れる"
OTHER_TITLE = "Angel Kiss ビアンたちの愛情物語"


def _hot() -> HotSettings:
    """旧 NFO 走大模型 / 人工 (order_fields 为空); 来源顺序固定 dmm > javdb > javbus (与站级核对的权威与平票判定对应)."""
    hot = HotSettings(nfo_import=NfoImportConfig(auto_on_scrape=False))
    hot.scraping.content_routes[ContentType.CENSORED] = [
        *("dmm", "javdb", "javbus", "official", "faleno", "dahlia", "deeps"),
        *("gloryquest", "nagae", "waap", "mousouzoku", "aurora"),
    ]
    return hot


def right(**kw: object) -> MediaMetadata:
    base = {"number": NUMBER, "title": TITLE, "release": "2022-01-04", "runtime": 123, "actors": ["高橋しょう子"]}
    return MediaMetadata.model_validate({**base, **kw})


def other(**kw: object) -> MediaMetadata:
    base = {
        "number": NUMBER,
        "title": OTHER_TITLE,
        "release": "2010-02-18",
        "runtime": 89,
        "actors": ["星空ありす", "優美あい"],
        "series": "AngelKiss",
    }
    return MediaMetadata.model_validate({**base, **kw})


class Crawler:
    def __init__(self, result: MediaMetadata) -> None:
        self._result = result

    async def fetch(self, query, options=None) -> MediaMetadata | None:
        return self._result


class PrefixCrawler(Crawler):
    """按番号前缀路由的片商站 (faleno 等): 站级核对不把它当受保护的路由第一站."""

    def accepts(self, query) -> bool:
        return True

    def routes_by_prefix(self) -> bool:
        return True


class Factory:
    def __init__(self, crawlers: Mapping[str, MediaMetadata | Crawler]) -> None:
        self._crawlers = {site: meta if isinstance(meta, Crawler) else Crawler(meta) for site, meta in crawlers.items()}

    async def get_crawlers(self, names: Iterable[str]) -> dict:
        return dict(self._crawlers)


def _default_routes_hot() -> HotSettings:
    """新默认路由 (不钉顺序): 站级核对按它的顺序找受保护的第一站."""
    return HotSettings(nfo_import=NfoImportConfig(auto_on_scrape=False))


def _handler(
    repo: Repository,
    resource_store: ResourceStore,
    crawlers: Mapping[str, MediaMetadata | Crawler],
    hot: HotSettings | None = None,
) -> ScrapeHandler:
    return ScrapeHandler(
        repo=repo,
        factory=Factory(crawlers),
        resource_store=resource_store,
        pipeline_config=hot or _hot(),
        adjudicator=None,
    )


async def _media(repo: Repository, tmp_path: Path, nfo: str | None = None, duration: float | None = 123 * 60) -> int:
    """``duration=None`` 读不到文件时长: 测站与站之间的核对 (有文件时长时时长先行, 另见 test_scrape_duration.py)."""
    video = tmp_path / NUMBER / f"{NUMBER}.mp4"
    video.parent.mkdir()
    video.write_bytes(b"")
    if nfo is not None:
        (video.parent / f"{NUMBER}.nfo").write_text(nfo, encoding="utf-8")
    media = await repo.create_media_file(library_id=1, path=str(video), duration=duration)
    assert media.id is not None
    return media.id


def _payload(media_id: int | None, *, legacy: bool = False) -> ScrapePayload:
    # 不复用库里的快照: 每次重刮都按本次各站的返回核对.
    return ScrapePayload(
        number=NUMBER, content_type=ContentType.CENSORED, media_file_id=media_id, legacy_nfo=legacy, use_cache=set()
    )


# 与网上正确的片 (dmm) 几乎一致的 NFO: 旧 NFO 自己不触发身份待审.
SMALL_NFO = f"""<?xml version="1.0" encoding="UTF-8"?>
<movie><num>{NUMBER}</num><title>{TITLE}</title><runtime>123</runtime>
<actor><name>高橋しょう子</name></actor></movie>
"""
# 与网上差别很大 (演员 / 时长对不上) 的 NFO.
BIG_NFO = f"""<?xml version="1.0" encoding="UTF-8"?>
<movie><num>{NUMBER}</num><title>中文标题</title><runtime>60</runtime>
<actor><name>别人</name></actor></movie>
"""

# dmm 是权威来源: javbus 与它冲突时确定排除, 不进审核.
TWO_SITES = {"dmm": right(), "javbus": other()}
# 没有权威来源的平票: 谁都不排除, 只记身份待审.
# 系列名只有第三方给时, 要库里别的片上官方给过同名系列、且相似点够才取 (12-21 系列门槛): 用例里放一部同片商同前缀的官方片
TIE_SITES = {"javdb": right(series="AngelKiss", studio="Studio X"), "javbus": other()}
THREE_SITES = {"dmm": right(), "javdb": right(), "javbus": other()}


@pytest.fixture
def no_file_witness(monkeypatch: pytest.MonkeyPatch) -> None:
    """只测旧 NFO 导入自己的身份流程: 关掉用户文件证据 (它的判定另见 test_scrape_witness.py)."""

    async def none(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr("amane.handlers.scrape.build_file_witness", none)


@pytest.mark.asyncio
async def test_tie_holds_identity_and_keeps_values(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    media_id = await _media(repo, tmp_path, duration=None)
    await repo.upsert_metadata(
        number="ABC-001", studio="Studio X", raw={"dmm": {"title": "前作", "series": "AngelKiss"}}
    )

    result = await _handler(repo, resource_store, TIE_SITES).handle(_payload(media_id))

    assert result.success is True and result.result is not None
    assert result.result.excluded_sources == []
    assert [e.site for e in result.result.disputed_sources] == ["javbus"]
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None
    # 存疑不排除: 取值照旧按链, raw 保留全部快照.
    assert meta.series == "AngelKiss"
    assert "javbus" in meta.raw
    review = await repo.get_identity_review_by_media(media_id)
    assert review is not None
    assert (review.status, review.verdict) == (IdentityReviewStatus.PENDING, IdentityVerdict.UNDECIDED)
    assert review.difference_reasons == [str(DifferenceReason.SOURCE_CONFLICT)]
    assert {d["field"] for d in review.differences} >= {"release", "runtime", "actors"}
    assert all(d["site"] == "javbus" for d in review.differences)
    row = next(d for d in review.differences if d["field"] == "runtime")
    assert (row["nfo"], row["online"]) == (123, 89)


@pytest.mark.asyncio
async def test_authoritative_site_excludes_aggregator_without_review(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    media_id = await _media(repo, tmp_path)

    result = await _handler(repo, resource_store, TWO_SITES).handle(_payload(media_id))

    assert result.result is not None
    assert [e.site for e in result.result.excluded_sources] == ["javbus"]
    assert result.result.disputed_sources == []
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and meta.series is None
    assert "javbus" not in current_sources(meta.raw) and "dmm" in meta.raw
    assert meta.raw["javbus"]["_identity"]["state"] == "excluded"
    assert await repo.get_identity_review_by_media(media_id) is None


@pytest.mark.asyncio
async def test_clear_majority_excludes_without_holding(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    media_id = await _media(repo, tmp_path)

    result = await _handler(repo, resource_store, THREE_SITES).handle(_payload(media_id))

    assert result.result is not None
    # javbus 是路由第三位, 主群 2 站 vs 1 站: 排除但不要人看.
    assert [e.site for e in result.result.excluded_sources] == ["javbus"]
    assert result.result.excluded_sources[0].needs_review is False
    assert await repo.get_identity_review_by_media(media_id) is None


@pytest.mark.asyncio
async def test_legacy_nfo_without_finding_does_not_clear_source_conflict(
    no_file_witness: None, repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    media_id = await _media(repo, tmp_path, SMALL_NFO)

    await _handler(repo, resource_store, TIE_SITES).handle(_payload(media_id, legacy=True))

    review = await repo.get_identity_review_by_media(media_id)
    assert review is not None and review.status is IdentityReviewStatus.PENDING
    assert review.difference_reasons == [str(DifferenceReason.SOURCE_CONFLICT)]


@pytest.mark.asyncio
async def test_legacy_nfo_disagreement_adds_no_identity_review_part(
    no_file_witness: None, repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """(A1) 旧 NFO 的演员与网上不交集 (以前会并进一条「演员不交集」待审): 现在旧 NFO 不判身份, 待审只有站级存疑这一部分."""
    media_id = await _media(repo, tmp_path, BIG_NFO)

    await _handler(repo, resource_store, TIE_SITES).handle(_payload(media_id, legacy=True))

    review = await repo.get_identity_review_by_media(media_id)
    assert review is not None and review.status is IdentityReviewStatus.PENDING
    assert review.difference_reasons == [str(DifferenceReason.SOURCE_CONFLICT)]
    assert {d.get("site") for d in review.differences} == {"javbus"}


@pytest.mark.asyncio
async def test_no_conclusion_clears_source_conflict_review(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    media_id = await _media(repo, tmp_path, duration=None)
    await _handler(repo, resource_store, TIE_SITES).handle(_payload(media_id))
    assert await repo.get_identity_review_by_media(media_id) is not None

    # 没有旧 NFO 的重刮, 这次各站一致: 站级待审清掉.
    await _handler(repo, resource_store, {"javdb": right(), "javbus": right()}).handle(_payload(media_id))

    review = await repo.get_identity_review_by_media(media_id)
    assert review is not None
    assert (review.status, review.resolution) == (IdentityReviewStatus.RESOLVED, IdentityResolution.RECHECKED)


@pytest.mark.asyncio
async def test_no_conclusion_with_legacy_nfo_clears_review(
    no_file_witness: None, repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    media_id = await _media(repo, tmp_path, SMALL_NFO)
    await _handler(repo, resource_store, TIE_SITES).handle(_payload(media_id, legacy=True))

    await _handler(repo, resource_store, {"javdb": right(), "javbus": right()}).handle(_payload(media_id, legacy=True))

    review = await repo.get_identity_review_by_media(media_id)
    assert review is not None and review.status is IdentityReviewStatus.RESOLVED


@pytest.mark.asyncio
async def test_scrape_by_number_without_file_still_reports_excluded(
    repo: Repository, resource_store: ResourceStore
) -> None:
    result = await _handler(repo, resource_store, TWO_SITES).handle(_payload(None))

    assert result.success is True and result.result is not None
    assert [e.site for e in result.result.excluded_sources] == ["javbus"]


@pytest.mark.asyncio
async def test_stale_excluded_snapshot_is_dropped_on_rescrape(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """旧库里已存的错片快照: 重刮时判掉, 快照保留并打 ``_identity`` 标记 (不再删除), 含复用缓存的路径."""
    media_id = await _media(repo, tmp_path)
    await repo.upsert_metadata(
        NUMBER, content_type=ContentType.CENSORED, raw={"dmm": right().model_dump(), "javbus": other().model_dump()}
    )

    for use_cache in (set(), None):
        payload = _payload(media_id)
        if use_cache is None:
            payload = ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, media_file_id=media_id)
        # 先把错站快照放回库里, 再按该路径重刮.
        await repo.upsert_metadata(NUMBER, raw={"dmm": right().model_dump(), "javbus": other().model_dump()})
        meta = await repo.get_metadata_by_number(NUMBER)
        assert meta is not None and "javbus" in meta.raw
        await _handler(repo, resource_store, TWO_SITES).handle(payload)
        meta = await repo.get_metadata_by_number(NUMBER)
        assert meta is not None
        assert "dmm" in meta.raw and "_identity" not in meta.raw["dmm"]
        assert meta.raw["javbus"]["_identity"]["state"] == "excluded"
        assert meta.raw["javbus"]["_identity"]["conflicts_with"] == ["dmm"]
        assert "javbus" not in current_sources(meta.raw)
        assert meta.series is None


@pytest.mark.asyncio
async def test_legacy_nfo_leaves_no_field_reviews_even_with_an_excluded_site(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    media_id = await _media(repo, tmp_path, BIG_NFO)

    await _handler(repo, resource_store, TWO_SITES).handle(_payload(media_id, legacy=True))

    # (fork, 2026-12-19) 旧 NFO 不再产生字段待审行, 排除的站更不会进证据.
    rows, _ = await repo.list_nfo_reviews()
    assert rows == []


class FailingCrawler:
    async def fetch(self, query, options=None) -> MediaMetadata | None:
        raise RuntimeError("network down")


class MixedFactory:
    def __init__(self, crawlers: dict[str, object]) -> None:
        self._crawlers = crawlers

    async def get_crawlers(self, names: Iterable[str]) -> dict:
        return dict(self._crawlers)


def _mixed_handler(repo: Repository, resource_store: ResourceStore, crawlers: dict[str, object]) -> ScrapeHandler:
    return ScrapeHandler(
        repo=repo,
        factory=MixedFactory(crawlers),
        resource_store=resource_store,
        pipeline_config=_hot(),
        adjudicator=None,
    )


@pytest.mark.asyncio
async def test_site_review_kept_when_flagged_site_failed_to_fetch_this_time(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    media_id = await _media(repo, tmp_path, duration=None)
    await _handler(repo, resource_store, TIE_SITES).handle(_payload(media_id))

    # javbus 这次因网络错误没抓到: 无从判断是否已解决, 待审保持不动.
    await _mixed_handler(repo, resource_store, {"javdb": Crawler(right()), "javbus": FailingCrawler()}).handle(
        _payload(media_id)
    )

    review = await repo.get_identity_review_by_media(media_id)
    assert review is not None and review.status is IdentityReviewStatus.PENDING
    assert {d["site"] for d in review.differences} == {"javbus"}


@pytest.mark.asyncio
async def test_site_review_cleared_when_flagged_site_is_no_longer_queried(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    media_id = await _media(repo, tmp_path, duration=None)
    await _handler(repo, resource_store, TIE_SITES).handle(_payload(media_id))

    # javbus 这次不在可用来源里 (不在路由 / 已禁用): 没有什么可核对的, 站级待审清掉.
    await _handler(repo, resource_store, {"javdb": right()}).handle(_payload(media_id))

    review = await repo.get_identity_review_by_media(media_id)
    assert review is not None and review.status is IdentityReviewStatus.RESOLVED


def test_unverified_sites_distinguishes_not_found_from_network_errors() -> None:
    from amane.net.errors import FailureReason
    from amane.observability.models import SiteOutcomeKind, SiteOutcomeRecord

    def failed(site: str, reason: FailureReason | None) -> SiteOutcomeRecord:
        return SiteOutcomeRecord(site=site, outcome=SiteOutcomeKind.FAILED, reason=reason)

    outcomes = [
        failed("javbus", FailureReason.NOT_FOUND),
        failed("javdb", FailureReason.CLOUDFLARE_CHALLENGE),
        failed("airav", FailureReason.NO_USABLE_METADATA),
        failed("r18dev:zh_cn", FailureReason.NETWORK),
    ]
    unverified = _unverified_sites(
        ["dmm", "javbus", "javdb", "airav", "r18dev:zh_cn", "r18dev:jp", "jav321"],
        ["javbus", "javdb", "airav", "r18dev:zh_cn", "jav321"],
        outcomes,
    )
    # 只有 not_found 算核对过 (no_usable_metadata 可能是解析问题); 一个节点成功的站 (r18dev:jp) 算核对过; 查不出原因的失败 (jav321) 按没核对成算.
    assert unverified == {"javdb", "jav321", "airav"}


class _DeepsLike:
    """按前缀路由的专属站假身: ``routed`` 为真时 accepts 返回假 (前缀不在表内), 只有兜底才会被查."""

    def __init__(self, result: MediaMetadata, *, routed: bool) -> None:
        self._result = result
        self._routed = routed

    def accepts(self, query) -> bool:
        return not self._routed

    def routes_by_prefix(self) -> bool:
        return True

    async def fetch(self, query, options=None) -> MediaMetadata | None:
        return self._result


class _MissCrawler:
    async def fetch(self, query, options=None) -> MediaMetadata | None:
        return None


class _RawFactory:
    def __init__(self, crawlers: dict) -> None:
        self._crawlers = crawlers

    async def get_crawlers(self, names: Iterable[str]) -> dict:
        return dict(self._crawlers)


def _raw_handler(repo: Repository, resource_store: ResourceStore, crawlers: dict) -> ScrapeHandler:
    return ScrapeHandler(
        repo=repo,
        factory=_RawFactory(crawlers),
        resource_store=resource_store,
        pipeline_config=_hot(),
        adjudicator=None,
    )


@pytest.mark.asyncio
async def test_fallback_review_is_pending_then_cleared_by_clean_rescrape(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """兜底放行取得的结果记待审 (专用理由); 之后通用站取到结果的重刮不再有存疑, 待审自动清掉."""
    media_id = await _media(repo, tmp_path)

    first = _raw_handler(repo, resource_store, {"dmm": _MissCrawler(), "deeps": _DeepsLike(right(), routed=True)})
    result = await first.handle(_payload(media_id))
    assert result.success is True and result.result is not None
    assert result.result.fallback_hits == ["deeps"]
    review = await repo.get_identity_review_by_media(media_id)
    assert review is not None and review.status is IdentityReviewStatus.PENDING
    assert review.reason.startswith("只有兜底放行的 deeps 给出结果, 没有别的来源印证")
    assert "网上来源之间认成了不同的片" not in review.reason
    assert [(d["site"], d["field"], d["online"]) for d in review.differences] == [("deeps", "fallback_route", NUMBER)]

    second = _raw_handler(repo, resource_store, {"dmm": Crawler(right()), "deeps": _DeepsLike(right(), routed=True)})
    await second.handle(_payload(media_id))
    review = await repo.get_identity_review_by_media(media_id)
    assert review is not None
    assert (review.status, review.resolution) == (IdentityReviewStatus.RESOLVED, IdentityResolution.RECHECKED)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content_type", "crawlers", "excluded"),
    [
        # 无码新路由 1pondo 排第一, 与 pacopacomama 同格式撞号: 1pondo 认成了别的片, 其余四站一致 -> 1pondo 被排除.
        (
            ContentType.UNCENSORED,
            {
                "1pondo": other(),
                "pacopacomama": right(),
                "javdb": right(),
                "javbus": right(),
                "freejavbt": right(),
            },
            ["1pondo"],
        ),
        # FC2: 官方电子市场是权威来源, javdb 认成别的片被排除.
        (
            ContentType.FC2,
            {"fc2": right(), "fc2ppvdb": right(), "javdb": other()},
            ["javdb"],
        ),
        # 有码 DMM 没有结果, 按前缀路由的 faleno 排在综合站前且撞号: faleno 不受保护, 被多数排除.
        (
            ContentType.CENSORED,
            {"faleno": PrefixCrawler(other()), "javlibrary": right(), "javbus": right(), "javdb": right()},
            ["faleno"],
        ),
        # 有权威来源 (DMM) 时, 路由里更靠前的片商站与它冲突同样不受保护.
        (
            ContentType.CENSORED,
            {"faleno": PrefixCrawler(other()), "dmm": right(), "javbus": right()},
            ["faleno"],
        ),
    ],
)
async def test_new_default_routes_do_not_protect_collision_prone_first_site(
    repo: Repository,
    resource_store: ResourceStore,
    tmp_path: Path,
    content_type: ContentType,
    crawlers: Mapping[str, MediaMetadata | Crawler],
    excluded: list[str],
) -> None:
    media_id = await _media(repo, tmp_path)
    payload = _payload(media_id).model_copy(update={"content_type": content_type})

    result = await _handler(repo, resource_store, crawlers, _default_routes_hot()).handle(payload)

    assert result.success is True and result.result is not None
    assert [e.site for e in result.result.excluded_sources] == excluded
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and meta.title == TITLE


@pytest.mark.asyncio
async def test_without_any_unprotected_site_a_tie_excludes_nothing(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """有结果的站都是前缀路由站或同格式撞号站: 没有可保护的站, 平票不排除任何一个, 只记存疑."""
    media_id = await _media(repo, tmp_path, duration=None)
    payload = _payload(media_id).model_copy(update={"content_type": ContentType.UNCENSORED})
    crawlers = {"1pondo": other(), "pacopacomama": right()}

    result = await _handler(repo, resource_store, crawlers, _default_routes_hot()).handle(payload)

    assert result.success is True and result.result is not None
    assert result.result.excluded_sources == []
    assert {e.site for e in result.result.disputed_sources} <= {"1pondo", "pacopacomama"}
    assert result.result.disputed_sources


@pytest.mark.asyncio
async def test_marked_snapshot_in_cache_is_refetched_not_reused(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """库里带 _identity 标记的快照 (另一部片) 缓存模式下不当缓存: 重新请求, 站点这次给对了就换成新快照."""
    media_id = await _media(repo, tmp_path)
    await repo.upsert_metadata(
        NUMBER,
        content_type=ContentType.CENSORED,
        raw={
            "dmm": right().model_dump(),
            "javbus": {**other().model_dump(), "_identity": {"state": "excluded", "at": "t"}},
        },
    )
    payload = ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, media_file_id=media_id)

    await _handler(repo, resource_store, {"dmm": right(), "javbus": right()}).handle(payload)

    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None
    assert "_identity" not in meta.raw["javbus"]
    assert meta.raw["javbus"]["title"] == TITLE
