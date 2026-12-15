"""列表接口的 ``plot_translation`` 筛选参数 (台账 Q211)."""

from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def test_list_endpoint_takes_plot_translation(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    for number, plot in {
        "PT-JA": "これは翻訳されなかった日本語のあらすじです。",
        "PT-ZH": "这是已经翻译好的中文简介, 只夹一个ア字.",
        "PT-NONE": None,
    }.items():
        await repo.upsert_metadata(number=number, plot=plot)
    for state, expected in (("untranslated", {"PT-JA"}), ("ok", {"PT-ZH"}), ("empty", {"PT-NONE"})):
        res = await client.get("metadata", params={"plot_translation": state, "limit": 100})
        assert res.status_code == 200
        assert {item["number"] for item in res.json()["items"]} == expected, state
    assert (await client.get("metadata", params={"plot_translation": "bogus"})).status_code == 422
