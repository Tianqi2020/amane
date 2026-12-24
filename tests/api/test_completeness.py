"""信息完整度的 HTTP 接线: 设置驱动筛选与卡片标记, 详情逐项状态, 统计."""

from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

from amane.db.online_check_models import OnlineCheck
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
    async def test_online_backfill_status_and_retry(self, client: AsyncClient, repo: Repository):
        await _seed(repo)
        status = (await client.get("online-backfill")).json()
        assert status["enabled"] is False and status["running"] is False and status["daily_share"] is None
        assert (await client.post("online-backfill/retry")).json() == {"reset": 0}

        started = (await client.post("online-backfill/start", json={"daily_share": 1200})).json()
        assert started == {"running": True, "daily_share": 1200}
        assert (await client.get("online-backfill")).json()["remaining"] > 0
        assert (await client.post("online-backfill/start", json={"daily_share": 0})).status_code == 422
        stopped = (await client.post("online-backfill/stop")).json()
        assert stopped == {"running": False, "daily_share": None}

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
        # 「缺必需项」不含来源没有的; 来源没有的单独筛
        resp = await client.get("metadata", params={"missing_required": "true"})
        assert {item["id"] for item in resp.json()["items"]} == {ids["bare"]}
        resp = await client.get("metadata", params={"required_source_none": "true"})
        assert {item["id"] for item in resp.json()["items"]} == {ids["no_director"], ids["not_scraped"]}
        await repo.save_online_checks([OnlineCheck(metadata_id=ids["no_director"], items=["directors"])])
        resp = await client.get("metadata", params={"missing_required": "true"})
        by_id = {item["id"]: item for item in resp.json()["items"]}
        assert set(by_id) == {ids["bare"], ids["no_director"]}
        assert by_id[ids["no_director"]]["missing_source_none"] == ["series"]
        await repo.delete_online_checks([ids["no_director"]])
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

    @pytest.mark.asyncio(loop_scope="function")
    async def test_actors_unknown_reason_is_in_list_and_detail(self, client: AsyncClient, repo: Repository):
        """「演员不详」: 名单为空时「演员」项缺, 列表与详情带原因 (网上没有名单 / 只有男演员), 用「缺指定项: 演员」筛得出来."""
        none = await repo.upsert_metadata("UNK-001", actors=[], raw={"dmm": {"actors": []}})
        male = await repo.upsert_metadata(
            "UNK-002", actors=[], raw={"dmm": {"actors": [{"name": "男优", "gender": "male"}]}}
        )
        listed = (await client.get("metadata", params={"missing": ["actors"]})).json()["items"]
        reasons = {item["number"]: item["actors_unknown"] for item in listed}
        assert reasons["UNK-001"] == "no_site_list" and reasons["UNK-002"] == "only_male"
        assert male.id is not None and none.id is not None
        detail = (await client.get(f"metadata/{male.id}")).json()
        entry = next(e for e in detail["completeness"] if e["item"] == "actors")
        assert entry["state"] != "present" and entry["reason"] == "only_male"
        assert detail["metadata"]["actors_unknown"] == "only_male"
        other = next(e for e in detail["completeness"] if e["item"] == "title")
        assert other["reason"] is None
