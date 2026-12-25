"""占位图 API: 待审清单、用户裁决、已存资源一次性扫描."""

import hashlib
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx2 import AsyncClient

from amane.db.models import Actor
from amane.db.repos.processing_holds import HoldEntry
from amane.db.repository import Repository
from amane.media import placeholders as ph
from amane.media.placeholders import HostRule
from amane.net.http import WebClient

pytestmark = pytest.mark.placeholder_size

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


@pytest.mark.asyncio(loop_scope="function")
async def test_scan_lists_same_hash_under_different_numbers_as_lead(
    app: FastAPI, client: AsyncClient, repo: Repository
) -> None:
    """同一张图 (同哈希) 出现在不同番号名下是占位图的典型特征: 单列出来作待审线索, 默认不写任何东西."""
    store = app.state.runtime.resource_store
    same = _bytes(9000, 5)

    async def download(url: str, dest: Path, **_kwargs: object) -> bool:
        dest.write_bytes(same if "-ps" in url else _bytes(40000, 9))
        return True

    stub = AsyncMock(spec=WebClient, download=download)
    urls = {"ABC-001": "https://s/a-ps.jpg", "ABC-002": "https://s/b-ps.jpg", "ABC-003": "https://s/c.jpg"}
    for url in urls.values():
        assert await store.acquire(url, stub) is not None
    for number, url in urls.items():
        await repo.upsert_metadata(number, poster_urls=[url])

    body = (await client.post("placeholders/scan")).json()
    assert {h["url"] for h in body["shared_hash"]} == {urls["ABC-001"], urls["ABC-002"]}
    assert {h["why"] for h in body["shared_hash"]} == {"shared_hash"}
    assert store.ledger.snapshot()["suspects"] == {}  # 默认只出清单

    marked = (await client.post("placeholders/scan", json={"mark": True})).json()
    assert all(h["marked"] for h in marked["shared_hash"])
    listed = store.ledger.snapshot()["suspects"]
    assert {e["reason"] for e in listed.values()} == {"shared_hash"}
    review = (await client.get("placeholders")).json()
    assert {s["reason"] for s in review["suspects"]} == {"shared_hash"}


@pytest.mark.asyncio(loop_scope="function")
async def test_review_list_skips_bad_entries_instead_of_500(app: FastAPI, client: AsyncClient) -> None:
    import json

    ledger = app.state.runtime.resource_store.ledger
    good = {
        "url": "https://s/ok.jpg",
        "kind": "cover",
        "size": 5,
        "sha256": SHA,
        "seen_at": "2026-12-12",
        "reason": "x",
    }
    ledger.path.write_text(
        json.dumps(
            {
                "suspects": {
                    "a": "not a dict",
                    "b": {"url": "https://s/bad.jpg"},
                    "c": good,
                },  # 坏条目: 非对象 / 缺字段
                "confirmed_placeholder": {"d" * 64: "oops", "e" * 64: {"at": "t", "size": "big"}},
                "confirmed_normal": {"f" * 64: {"at": "t"}},
            }
        ),
        encoding="utf-8",
    )
    resp = await client.get("placeholders")
    assert resp.status_code == 200
    body = resp.json()
    assert [s["url"] for s in body["suspects"]] == ["https://s/ok.jpg"]
    assert body["confirmed_placeholder"] == []
    assert [c["sha256"] for c in body["confirmed_normal"]] == ["f" * 64]


@pytest.mark.asyncio(loop_scope="function")
async def test_verdict_keeps_size_and_refuses_when_ledger_unwritable(
    app: FastAPI, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = app.state.runtime.resource_store.ledger
    ledger.add_suspect("https://s/x.jpg", "poster", 4321, SHA, "min_bytes")
    await client.post("placeholders/verdict", json={"sha256": SHA, "verdict": "placeholder"})
    body = (await client.get("placeholders")).json()
    assert body["confirmed_placeholder"][0]["size"] == 4321

    # 清单文件坏了而改名也失败: 裁决写不进去, 回 503, 文件原样
    ledger.path.write_text("{ broken", encoding="utf-8")
    real = Path.replace

    def no_rename(self: Path, target: str | Path) -> Path:
        if ".corrupt-" in str(target):
            raise PermissionError("locked")
        return real(self, target)

    monkeypatch.setattr(Path, "replace", no_rename)
    resp = await client.post("placeholders/verdict", json={"sha256": "b" * 64, "verdict": "normal"})
    assert resp.status_code == 503
    assert ledger.path.read_text(encoding="utf-8") == "{ broken"


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("auto", [True, False])
async def test_scan_auto_rule_shared_url_follows_setting(
    app: FastAPI, client: AsyncClient, repo: Repository, auto: bool
) -> None:
    """同一网址被两个番号当海报用: 自动规则开着时判占位并留 ``by``; 设置关掉后不自动判; 可按规则撤销."""
    app.state.runtime.config.hot.scraping.placeholder_auto = auto
    store = app.state.runtime.resource_store
    shared = "https://s/shared-ps.jpg"

    async def download(url: str, dest: Path, **_kwargs: object) -> bool:
        dest.write_bytes(_bytes(40000, 4))
        return True

    assert await store.acquire(shared, AsyncMock(spec=WebClient, download=download)) is not None
    await repo.upsert_metadata("ABC-011", poster_urls=[shared])
    await repo.upsert_metadata("ABC-012", poster_urls=[shared])

    body = (await client.post("placeholders/scan", json={"mark": True})).json()
    hits = [h for h in body["placeholders"] if h["why"] == "shared_url"]
    row = await store.get_by_url(shared)
    if not auto:
        assert hits == []
        assert row is not None and "placeholder" not in row.meta
        return
    assert [h["url"] for h in hits] == [shared]
    assert row is not None and row.meta["placeholder"]["by"] == "auto:shared_url"
    undo = await client.post("placeholders/auto-undo", json={"rule": "shared_url"})
    assert undo.status_code == 200
    row = await store.get_by_url(shared)
    assert row is not None and "placeholder" not in row.meta


@pytest.mark.asyncio(loop_scope="function")
async def test_scan_skips_films_on_hold(app: FastAPI, client: AsyncClient, repo: Repository) -> None:
    store = app.state.runtime.resource_store

    async def download(url: str, dest: Path, **_kwargs: object) -> bool:
        dest.write_bytes(_bytes(9000, 3 if "held" in url else 4))  # 封面 < 20000: 疑似
        return True

    stub = AsyncMock(spec=WebClient, download=download)
    urls = {"ZZT-901": "https://s/held.jpg", "ZZT-902": "https://s/free.jpg"}
    for number, url in urls.items():
        assert await store.acquire(url, stub) is not None
        await repo.upsert_metadata(number, thumb_urls=[url])
    await repo.add_processing_holds([HoldEntry("ZZT-901")], initialize=True)

    body = (await client.post("placeholders/scan", json={"mark": True})).json()
    assert body["scanned"] == 1
    assert [h["url"] for h in body["suspects"]] == [urls["ZZT-902"]]
    assert list(store.ledger.snapshot()["suspects"]) == [urls["ZZT-902"]]
