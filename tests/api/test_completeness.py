"""信息完整度的 HTTP 接线: 设置驱动筛选与卡片标记, 详情逐项状态, 统计."""

from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

from amane.enums import CompletenessItem
from tests.db.test_completeness import _seed

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository


@pytest_asyncio.fixture(autouse=True)
async def _seed_library(repo: Repository) -> None:
    if await repo.get_library(1) is None:
        await repo.create_library(name="default", path="/")


class TestHttp:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_required_setting_drives_filter_and_marks(self, client: AsyncClient, repo: Repository):
        ids = await _seed(repo)
        assert (await client.patch("config", json={"completeness": {"required": ["plot"]}})).status_code == 200
        resp = await client.get("metadata", params={"missing_required": "true"})
        assert {item["id"] for item in resp.json()["items"]} == {ids["not_scraped"], ids["bare"]}
        by_id = {item["id"]: item for item in resp.json()["items"]}
        assert by_id[ids["not_scraped"]]["missing"] == ["plot"]
        assert by_id[ids["not_scraped"]]["missing_source_none"] == []

        assert (
            await client.patch("config", json={"completeness": {"required": ["directors", "series"]}})
        ).status_code == 200
        resp = await client.get("metadata", params={"missing_required": "true", "missing_unscraped": "true"})
        assert {item["id"] for item in resp.json()["items"]} == {ids["bare"]}
        resp = await client.get("metadata", params={"missing": ["directors"], "search": "CMP-002"})
        item = resp.json()["items"][0]
        assert item["missing"] == ["directors", "series"]
        assert item["missing_source_none"] == ["directors", "series"]
        assert (await client.get("metadata", params={"missing": ["nope"]})).status_code == 422
        assert (await client.patch("config", json={"completeness": {"required": ["nope"]}})).status_code == 422

    @pytest.mark.asyncio(loop_scope="function")
    async def test_detail_lists_every_item_and_stats(self, client: AsyncClient, repo: Repository):
        ids = await _seed(repo)
        detail = (await client.get(f"metadata/{ids['no_director']}")).json()
        entries = {entry["item"]: entry for entry in detail["completeness"]}
        assert len(entries) == len(CompletenessItem)
        assert entries["directors"]["state"] == "source_none"
        assert entries["title"]["state"] == "present"
        assert entries["title"]["required"] is True
        assert entries["directors"]["required"] is False
        stats = (await client.get("metadata/completeness")).json()
        assert stats["total"] == 4
        by_item = {entry["item"]: entry for entry in stats["items"]}
        assert by_item["directors"]["missing"] == 3
        assert by_item["directors"]["source_none"] == 2
        assert by_item["title"]["missing"] == 1
