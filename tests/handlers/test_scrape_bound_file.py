"""按条目重刮 (载荷不带文件) 借用条目已绑定文件: 时长进检索条件, 站级身份待审记在它身上."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.aggregate.reconcile import DifferenceReason
from amane.db.models import IdentityReviewStatus
from amane.handlers import ScrapePayload
from amane.parsing import ContentType
from tests.handlers.test_source_identity import (
    NUMBER,
    TIE_SITES,
    Crawler,
    _handler,
    _media,
    right,
)

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.media import ResourceStore


class _Recording(Crawler):
    def __init__(self, result) -> None:
        super().__init__(result)
        self.queries: list = []

    async def fetch(self, query, options=None):
        self.queries.append(query)
        return await super().fetch(query, options)


def _by_number() -> ScrapePayload:
    return ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, use_cache=set())


@pytest.mark.asyncio
async def test_rescrape_by_number_uses_bound_file_duration(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    media_id = await _media(repo, tmp_path)
    meta = await repo.upsert_metadata(number=NUMBER)
    assert meta.id is not None
    await repo.update_media_file(media_id, metadata_id=meta.id)
    site = _Recording(right())

    result = await _handler(repo, resource_store, {"dmm": site}).handle(_by_number())

    assert result.success
    query = site.queries[0]
    assert query.file_duration is not None and query.file_duration.seconds == 123 * 60
    # 只借时长: 路径与指纹不带.
    assert query.file_path is None and query.file_hash is None
    # 版次判定用的文件事实也借: 片长之外还有画面高度与文件路径 (看文件名里的特典标记), 不给来源当路径线索
    assert query.bound_file_path is not None and query.bound_file_path.endswith(".mp4")


@pytest.mark.asyncio
async def test_rescrape_by_number_without_bound_file_has_no_duration(
    repo: Repository, resource_store: ResourceStore
) -> None:
    await repo.upsert_metadata(number=NUMBER)
    site = _Recording(right())

    await _handler(repo, resource_store, {"dmm": site}).handle(_by_number())

    assert site.queries[0].file_duration is None


@pytest.mark.asyncio
async def test_rescrape_by_number_updates_identity_review_of_bound_file(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    media_id = await _media(repo, tmp_path)
    meta = await repo.upsert_metadata(number=NUMBER)
    assert meta.id is not None
    await repo.update_media_file(media_id, metadata_id=meta.id)

    # 平票, 且站点都没有片长 (文件时长分不出谁对): 只记站级存疑的待审.
    sites = {site: data.model_copy(update={"runtime": None}) for site, data in TIE_SITES.items()}
    await _handler(repo, resource_store, sites).handle(_by_number())

    review = await repo.get_identity_review_by_media(media_id)
    assert review is not None and review.status is IdentityReviewStatus.PENDING
    assert review.difference_reasons == [str(DifferenceReason.SOURCE_CONFLICT)]
    assert review.file_duration == 123 * 60
