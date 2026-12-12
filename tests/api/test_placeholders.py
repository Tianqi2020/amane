"""占位图 API: 待审清单、用户裁决、已存资源一次性扫描."""

import hashlib
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx2 import AsyncClient

from amane.db.models import Actor
from amane.db.repository import Repository
from amane.media import placeholders as ph
from amane.media.placeholders import HostRule
from amane.net.http import WebClient

SHA = "a" * 64
COVER_BIG = "https://s/cover-big.jpg"
COVER_SMALL = "https://s/cover-small.jpg"
AVATAR = "https://s/avatar.jpg"
PLACEHOLDER = "https://s/printing.jpg"


def _bytes(size: int, tag: int) -> bytes:
    from tests.media.test_resource_recheck import _png

    return _png() + bytes([tag]) * (size - len(_png()))


@pytest.mark.asyncio(loop_scope="function")
async def test_review_list_and_verdict(app: FastAPI, client: AsyncClient) -> None:
    ledger = app.state.runtime.resource_store.ledger
    ledger.add_suspect("https://s/x.jpg", "cover", 900, SHA, "min_bytes")
    body = (await client.get("placeholders")).json()
    assert [s["url"] for s in body["suspects"]] == ["https://s/x.jpg"]
    assert body["suspects"][0]["sha256"] == SHA
    assert body["confirmed_placeholder"] == body["confirmed_normal"] == []

    resp = await client.post("placeholders/verdict", json={"sha256": SHA, "verdict": "normal"})
    assert resp.status_code == 200
    assert resp.json() == {"removed_suspects": 1}
    after = (await client.get("placeholders")).json()
    assert after["suspects"] == []
    assert [c["sha256"] for c in after["confirmed_normal"]] == [SHA]
    assert after["confirmed_normal"][0]["url"] == "https://s/x.jpg"

    # 改判: 确认为占位图, 之后按占位图处理
    await client.post("placeholders/verdict", json={"sha256": SHA, "verdict": "placeholder"})
    final = (await client.get("placeholders")).json()
    assert [c["sha256"] for c in final["confirmed_placeholder"]] == [SHA]
    assert final["confirmed_normal"] == []
    assert SHA in ledger.confirmed_placeholder()


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("sha", ["xyz", "A" * 64, "a" * 63])
async def test_verdict_rejects_bad_sha(client: AsyncClient, sha: str) -> None:
    resp = await client.post("placeholders/verdict", json={"sha256": sha, "verdict": "normal"})
    assert resp.status_code == 422


@pytest.mark.asyncio(loop_scope="function")
async def test_scan_lists_usages_and_marks_only_when_asked(
    app: FastAPI, client: AsyncClient, repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = app.state.runtime.resource_store
    placeholder_bytes = _bytes(300, 7)
    payloads = {
        COVER_BIG: _bytes(30000, 1),
        COVER_SMALL: _bytes(9000, 2),  # 封面 < 20000: 疑似
        AVATAR: _bytes(4000, 3),  # 头像小是正常的
        PLACEHOLDER: placeholder_bytes,
    }

    async def download(url: str, dest: Path, **_kwargs: object) -> bool:
        dest.write_bytes(payloads[url])
        return True

    stub = AsyncMock(spec=WebClient, download=download)
    for url in payloads:
        assert await store.acquire(url, stub) is not None  # 先按普通图存下
    # 再把 PLACEHOLDER 的内容登记成占位图: 模拟库里早已存了占位图
    rule = HostRule(hosts=("s",), source="test", sha256={hashlib.sha256(placeholder_bytes).hexdigest(): 300})
    monkeypatch.setattr(ph, "HOST_RULES", (*ph.HOST_RULES, rule))

    await repo.upsert_metadata("ABC-001", thumb_urls=[COVER_BIG], poster_urls=[PLACEHOLDER])
    await repo.upsert_metadata("ABC-002", thumb_urls=[COVER_SMALL])
    async with repo._write_session() as session:
        session.add(Actor(name="某某", image_urls=[AVATAR, PLACEHOLDER]))
        await session.commit()

    dry = (await client.post("placeholders/scan")).json()
    assert dry["scanned"] == 4
    [hit] = dry["placeholders"]
    assert hit["url"] == PLACEHOLDER
    assert hit["why"] == "known_placeholder"
    assert {(u["field"], u["number"], u["actor"]) for u in hit["usages"]} == {
        ("poster_urls", "ABC-001", None),
        ("image_urls", None, "某某"),
    }
    assert hit["marked"] is False
    assert [h["url"] for h in dry["suspects"]] == [COVER_SMALL]  # 大封面与小头像都不误判
    assert dry["suspects"][0]["usages"][0]["number"] == "ABC-002"
    row = await store.get_by_url(PLACEHOLDER)
    assert row is not None and "placeholder" not in row.meta  # 默认不打标记
    assert store.ledger.snapshot()["suspects"] == {}

    marked = (await client.post("placeholders/scan", json={"mark": True})).json()
    assert marked["placeholders"][0]["marked"] is True
    row = await store.get_by_url(PLACEHOLDER)
    assert row is not None and row.meta["placeholder"]["sha256"] == hashlib.sha256(placeholder_bytes).hexdigest()
    assert store.full_path(row).exists()  # 不删文件
    assert list(store.ledger.snapshot()["suspects"]) == [COVER_SMALL]
    # 再扫一次: 不覆盖 detected_at
    detected = row.meta["placeholder"]["detected_at"]
    await client.post("placeholders/scan", json={"mark": True})
    again = await store.get_by_url(PLACEHOLDER)
    assert again is not None and again.meta["placeholder"]["detected_at"] == detected
