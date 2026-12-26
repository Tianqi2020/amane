"""(fork) 「片长对不上任何版本」的旧版次待定行算要结案的, 别的规则待审行不算."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from amane.db.models import NfoReviewStatus
from amane.handlers.recompute import _legacy_review_fields_of


@pytest.mark.asyncio
async def test_only_unmatched_edition_rows_are_stale() -> None:
    def row(field: str, reason: str) -> SimpleNamespace:
        review = SimpleNamespace(field=field, status=NfoReviewStatus.PENDING, reason=reason)
        return SimpleNamespace(review=review)

    class Repo:
        async def list_nfo_reviews(self, **_: object) -> tuple[list[SimpleNamespace], int]:
            rows = [
                row("title", "规则: 版次待定: 文件片长 (1 分) 与其它版本的片长都对不上"),
                row("release", "规则: 发售日单一来源: x"),
                row("actors", "规则: 男演员待审: x"),
            ]
            return rows, len(rows)

    assert await _legacy_review_fields_of(Repo(), 1) == ["title"]
