"""(fork, 12-21 系列门槛) 系列没激活 (本库只有 1 部) 时 NFO 不写系列: 写 NFO、算依据、过期检查共用的副本 (``nfo_view``) 把系列去掉."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings
from amane.localized_names.nfo import nfo_view
from amane.media.nfo import basis_field_values

if TYPE_CHECKING:
    from amane.db.repository import Repository


@pytest.mark.asyncio
async def test_inactive_series_is_not_written(repo: Repository) -> None:
    meta = await repo.upsert_metadata("AAA-001", title="タイトル", series="系列甲")
    view = await nfo_view(repo, HotSettings().name_zh, meta, None)
    assert view.metadata.series is None
    assert basis_field_values(view.metadata)["series"] is None
    assert meta.series == "系列甲"  # 库里那一行不变


@pytest.mark.asyncio
async def test_active_series_is_written(repo: Repository) -> None:
    await repo.upsert_metadata("AAA-001", title="タイトル", series="系列甲")
    meta = await repo.upsert_metadata("AAA-002", title="タイトル2", series="系列甲")
    view = await nfo_view(repo, HotSettings().name_zh, meta, None)
    assert view.metadata.series == "系列甲"


@pytest.mark.asyncio
async def test_no_series_is_untouched(repo: Repository) -> None:
    meta = await repo.upsert_metadata("AAA-003", title="タイトル")
    view = await nfo_view(repo, HotSettings().name_zh, meta, None)
    assert view.metadata is meta
