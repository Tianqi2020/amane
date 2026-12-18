"""(fork) /metadata/{id}/pinned-urls 接线: 指定、改、取消、校验失败与不存在的影片."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.parsing.file_info import ContentType

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

PIN = "https://www.javbus.com/PIN-001"


@pytest.mark.asyncio(loop_scope="function")
async def test_pin_lifecycle(client: AsyncClient, repo: Repository) -> None:
    meta = await repo.upsert_metadata(
        number="PIN-001", content_type=ContentType.CENSORED, raw={"javbus": {"number": "PIN-001", "source_url": PIN}}
    )
    base = f"metadata/{meta.id}/pinned-urls"

    body = (await client.get(base)).json()
    assert body["items"] == []
    assert "javbus" in body["pinnable_sites"] and "r18dev" not in body["pinnable_sites"]

    response = await client.put(f"{base}/javbus", json={"url": PIN})
    assert response.status_code == 200, response.json()
    item = response.json()
    assert item["site"] == "javbus" and item["url"] == PIN and item["in_use"] is True  # 库里快照就是这一页

    other = "https://www.javbus.com/PIN-001-B"
    item = (await client.put(f"{base}/javbus", json={"url": other})).json()
    assert item["url"] == other and item["in_use"] is False  # 改了网址, 还没重刮

    assert [i["site"] for i in (await client.get(base)).json()["items"]] == ["javbus"]
    assert (await client.delete(f"{base}/javbus")).status_code == 204
    assert (await client.delete(f"{base}/javbus")).status_code == 404
    assert (await client.get(base)).json()["items"] == []


@pytest.mark.parametrize(
    ("site", "url", "status", "detail_part"),
    [
        ("javbus", "https://javdb.com/v/abc", 400, "不是 javbus 的页面"),
        ("r18dev", "https://r18.dev/x", 400, "没有可直接打开的详情页"),
        ("javbus", "not a url", 400, "http"),
        ("javbus", "", 422, None),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_invalid_pins_are_refused(
    client: AsyncClient, repo: Repository, site: str, url: str, status: int, detail_part: str | None
) -> None:
    meta = await repo.upsert_metadata(number="PIN-002", content_type=ContentType.CENSORED)
    response = await client.put(f"metadata/{meta.id}/pinned-urls/{site}", json={"url": url})
    assert response.status_code == status
    if detail_part is not None:
        assert detail_part in response.json()["detail"]
    assert await repo.list_pinned_urls(meta.id or 0) == []


@pytest.mark.parametrize(("method", "path"), [("get", ""), ("put", "/javbus"), ("delete", "/javbus")])
@pytest.mark.asyncio(loop_scope="function")
async def test_missing_metadata_is_404(client: AsyncClient, method: str, path: str) -> None:
    response = await client.request(method, f"metadata/999999/pinned-urls{path}", json={"url": PIN})
    assert response.status_code == 404
