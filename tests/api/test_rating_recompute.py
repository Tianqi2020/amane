"""综合评分的全库重算时机: 启动时一次, 热配置 rating 段变化时一次 (经 FastAPI lifespan)."""

from __future__ import annotations

import json
import sqlite3
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from httpx2 import ASGITransport, AsyncClient

from amane.api.routes import API_PREFIX
from amane.config import RatingConfig, RatingMode
from tests.api.conftest import ui_headers

if TYPE_CHECKING:
    from pathlib import Path

    from fastapi import FastAPI

_INSERT = (
    "INSERT INTO metadata (number, content_type, tags, actors, directors, poster_urls, thumb_urls, trailer_urls, "
    "extrafanart_urls, scores, external_ids, source_urls, field_sources, raw, locked_fields, created_at, updated_at) "
    "VALUES ('AAA-001', 'CENSORED', '[]', '[]', '[]', '[]', '[]', '[]', '{}', :scores, '{}', '{}', '{}', :raw, '[]', "
    "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
)


@pytest.mark.asyncio(loop_scope="function")
async def test_startup_recomputes_ratings_of_existing_rows(app: FastAPI, tmp_path: Path) -> None:
    with sqlite3.connect(tmp_path / "data" / "amane.db") as conn:
        conn.execute(
            _INSERT,
            {
                "scores": json.dumps({"dmm": 6.0, "javdb": 9.0}),
                "raw": json.dumps({"dmm": {"score_count": 30}, "javdb": {"score_count": 70}}),
            },
        )
    conn.close()

    async with app.router.lifespan_context(app):
        meta = await app.state.runtime.repo.get_metadata_by_number("AAA-001")
    assert meta is not None
    assert meta.rating == 7.82  # (100 × 8.1 + 10 × 5) / 110, 先验均分取默认 5


@pytest.mark.asyncio(loop_scope="function")
async def test_rating_section_change_triggers_one_recompute(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    async with app.router.lifespan_context(app):
        runtime = app.state.runtime
        repo = runtime.repo
        await repo.upsert_metadata(
            number="AAA-001",
            scores={"dmm": 6.0, "javdb": 9.0},
            raw={"dmm": {"score_count": 30}, "javdb": {"score_count": 70}},
        )
        original = repo.recompute_ratings
        spy = AsyncMock(side_effect=original)
        monkeypatch.setattr(repo, "recompute_ratings", spy)

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url=f"http://test{API_PREFIX}/", headers=await ui_headers(app)
        ) as client:
            # 与评分无关的配置变更不重算.
            assert (await client.patch("config", json={"watermark": {"enabled": True}})).status_code == 200
            await runtime.wait_rating_recompute()
            spy.assert_not_called()

            resp = await client.patch("config", json={"rating": {"mode": "priority"}})
            assert resp.status_code == 200
            await runtime.wait_rating_recompute()
            spy.assert_awaited_once_with(RatingConfig(mode=RatingMode.PRIORITY))
            assert (await repo.get_metadata_by_number("AAA-001")).rating == 6.0  # type: ignore[union-attr]

            # 非法取值被拒绝, 不触发重算.
            assert (await client.patch("config", json={"rating": {"min_votes": -1}})).status_code == 422
            await runtime.wait_rating_recompute()
            assert spy.await_count == 1

            # 改回综合: 再算一次, 评分回到加权值.
            assert (await client.patch("config", json={"rating": {"mode": "weighted"}})).status_code == 200
            await runtime.wait_rating_recompute()
            assert spy.await_count == 2
            # (100 × 8.1 + 10 × 5) / 110, 先验均分取默认 5.
            assert (await repo.get_metadata_by_number("AAA-001")).rating == 7.82  # type: ignore[union-attr]
