"""按需站没发请求 (冻结 / 被跳过) 时, 它在身份待审里的差异行要保留, 不能当成「核对过」清掉."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from amane.config import HotSettings, NfoImportConfig
from amane.db.models import IdentityReviewStatus
from amane.handlers import ScrapePayload
from amane.handlers.scrape import _unverified_sites
from amane.net.errors import FailureReason, SourceError
from amane.parsing import ContentType
from tests.handlers.test_source_identity import NUMBER, _handler, _media, other, right

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.media import ResourceStore


def _hot(**on_demand: bool) -> HotSettings:
    hot = HotSettings(nfo_import=NfoImportConfig(auto_on_scrape=False, order_fields=[]))
    hot.scraping.content_routes[ContentType.CENSORED] = ["dmm", "javdb", "javbus"]
    for site, flag in on_demand.items():
        hot.scraping.site_config[site].on_demand = flag
    return hot


class _Skipping:
    """按需站这次被预算 / 账号停用拦下: 没发请求."""

    def __init__(self, detail: str, reason: FailureReason) -> None:
        self.detail, self.reason = detail, reason

    async def fetch(self, query: Any, options: Any = None) -> Any:
        raise SourceError(self.reason, detail=self.detail)


def _payload(media_id: int) -> ScrapePayload:
    return ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, media_file_id=media_id, use_cache=set())


def test_not_requested_sites_stay_unverified() -> None:
    """没发请求的站 (冻结的、skip_reasons 里的, 含按需站没触发: 前两段不进 sites_queried) 并入「没核对成」: 不论它有没有出现在 sites_queried / failed 里."""
    assert _unverified_sites(["javdb"], [], [], {"javbus", "r18dev:zh_cn"}) == {"javbus", "r18dev"}
    assert _unverified_sites(["javdb"], [], [], ()) == set()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("detail", "reason"),
    [
        ("budget_exhausted", FailureReason.RATE_LIMITED),
        ("account_suspended", FailureReason.ACCOUNT_SUSPENDED),
        ("circuit_open", FailureReason.LOGIN_REQUIRED),
    ],
)
async def test_skipped_on_demand_site_keeps_its_identity_difference_rows(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, detail: str, reason: FailureReason
) -> None:
    media_id = await _media(repo, tmp_path, duration=None)
    # 第一次: 没有权威来源的平票 (javdb 与 javbus 对不上), 记身份待审, 差异行落在 javbus 上.
    await _handler(repo, resource_store, {"javdb": right(), "javbus": other()}, _hot(javdb=False, javbus=False)).handle(
        _payload(media_id)
    )
    first = await repo.get_identity_review_by_media(media_id)
    assert first is not None and first.status is IdentityReviewStatus.PENDING
    assert {d["site"] for d in first.differences} == {"javbus"}

    # 第二次: javbus 按需. 它的旧快照带存疑标记 -> 触发复查, 但被拦下没发请求: 差异行沿用, 状态不变成已复核.
    crawlers = {"dmm": right(), "javdb": right(), "javbus": _Skipping(detail, reason)}
    result = await _handler(repo, resource_store, crawlers, _hot(javbus=True)).handle(_payload(media_id))
    assert result.success
    review = await repo.get_identity_review_by_media(media_id)
    assert review is not None and review.status is IdentityReviewStatus.PENDING
    assert {d["site"] for d in review.differences} == {"javbus"}
