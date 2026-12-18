"""/api/community-cast: 影片详情的社区记载出演者 (读 / 刷新) 与演员页汇总. 站点请求一律用假爬虫."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from amane.community_cast.store import STORE_FILENAME, CommunityCastStore
from amane.crawlers.sites.fc2cmadb import (
    ActressWork,
    ActressWorksPage,
    CastState,
    CommunityActress,
    CommunityCast,
    FC2CMADBCrawler,
    WorksState,
)
from amane.db.models import Actor
from amane.enums import ActorGender
from amane.net.errors import FailureReason, SourceError

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx2 import AsyncClient as HttpxClient

    from amane.db.repository import Repository

URL = "https://fc2cmadb.com/articles/1401542"
ACTRESS = CommunityActress(3839, "卖家噱头名", ("有栖川あまね", "かぐらあまね"), "https://fc2cmadb.com/actresses/3839")


def _fake(
    app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    answer: CommunityCast | Exception | list[CommunityCast | Exception],
    *,
    cookie: bool,
    works: ActressWorksPage | Exception | None = None,
) -> AsyncMock:
    crawler = AsyncMock(spec=FC2CMADBCrawler)
    crawler.cookies = {"fc2cmadb-session": "x"} if cookie else {}
    if isinstance(answer, (list, Exception)):
        crawler.community_actresses.side_effect = answer
    else:
        crawler.community_actresses.return_value = answer
    if isinstance(works, Exception):
        crawler.actress_works.side_effect = works
    elif works is not None:
        crawler.actress_works.return_value = works

    async def get(name: str) -> object:
        assert name == "fc2ppvdb"
        return crawler

    monkeypatch.setattr(app.state.runtime.factory, "get", get)
    return crawler.community_actresses


async def _actor(repo: Repository, name: str, aliases: list[str], raw: dict[str, dict[str, Any]] | None = None) -> int:
    async with repo._write_session() as session:
        actor = Actor(name=name, gender=ActorGender.FEMALE, raw=raw or {})
        session.add(actor)
        await session.commit()
        await session.refresh(actor)
    await repo.save_actor(actor, aliases=aliases)
    assert actor.id is not None
    return actor.id


@pytest.mark.asyncio(loop_scope="function")
async def test_non_fc2_number_is_not_applicable(client: HttpxClient) -> None:
    body = (await client.get("community-cast/films/SSIS-001")).json()
    assert body["applicable"] is False and body["record"] is None


@pytest.mark.asyncio(loop_scope="function")
async def test_refresh_stores_and_links_stage_names(
    client: HttpxClient, app: FastAPI, repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    actor_id = await _actor(repo, "神楽あまね", ["有栖川あまね"])
    call = _fake(app, monkeypatch, CommunityCast(CastState.FOUND, URL, (ACTRESS,)), cookie=True)

    before = (await client.get("community-cast/films/FC2-PPV-1401542")).json()
    assert before["number"] == "FC2-1401542" and before["record"] is None
    assert before["due"] is True and before["cookie_configured"] is True
    call.assert_not_awaited()  # 读接口不请求站点

    body = (await client.post("community-cast/films/FC2-PPV-1401542/refresh")).json()
    call.assert_awaited_once_with("FC2-1401542")
    assert body["attempt"] == "found" and body["due"] is False and body["error"] is None
    (item,) = body["record"]["actresses"]
    assert item["name"] == "卖家噱头名" and item["aliases"] == ["有栖川あまね", "かぐらあまね"]
    assert item["matches"] == [{"written": "有栖川あまね", "actor_id": actor_id, "actor_name": "神楽あまね"}]
    assert body["record"]["source_url"] == URL

    again = (await client.get("community-cast/films/FC2-1401542")).json()
    assert again["record"] == body["record"] and again["attempt"] is None


@pytest.mark.asyncio(loop_scope="function")
async def test_login_expired_keeps_the_record(
    client: HttpxClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = CommunityCastStore(app.state.runtime.config.cold.data_dir / STORE_FILENAME)
    await store.save("FC2-1401542", "fc2ppvdb", CastState.FOUND, URL, (ACTRESS,))
    _fake(app, monkeypatch, CommunityCast(CastState.LOGIN_EXPIRED, URL), cookie=True)
    body = (await client.post("community-cast/films/FC2-1401542/refresh")).json()
    assert body["attempt"] == "login_expired"
    assert [a["actress_id"] for a in body["record"]["actresses"]] == [3839]


@pytest.mark.asyncio(loop_scope="function")
async def test_request_failure_reports_reason_without_touching_record(
    client: HttpxClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake(app, monkeypatch, SourceError(FailureReason.CLOUDFLARE_CHALLENGE, url=URL), cookie=True)
    resp = await client.post("community-cast/films/FC2-1401542/refresh")
    assert resp.status_code == 200
    body = resp.json()
    assert body["error"] == "cloudflare_challenge" and body["record"] is None and body["attempt"] is None


@pytest.mark.asyncio(loop_scope="function")
async def test_without_cookie_flags_it(client: HttpxClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake(app, monkeypatch, CommunityCast(CastState.NOT_LOGGED_IN, URL), cookie=False)
    body = (await client.post("community-cast/films/FC2-1401542/refresh")).json()
    assert body["cookie_configured"] is False and body["attempt"] == "not_logged_in" and body["record"] is None


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_page_lists_wiki_and_linked_works(client: HttpxClient, app: FastAPI, repo: Repository) -> None:
    wiki: dict[str, dict[str, Any]] = {
        "sougouwiki": {
            "film_numbers": ["SSIS-001", "FC2-PPV-1401542", "FC2-222"],
            "source_url": "https://seesaawiki.jp/w/sougouwiki/d/x",
            "fetched_at": "2026-12-13T00:00:00+00:00",
        }
    }
    actor_id = await _actor(repo, "神楽あまね", ["有栖川あまね"], raw=wiki)
    meta = await repo.upsert_metadata("FC2-1401542", title="t")
    store = CommunityCastStore(app.state.runtime.config.cold.data_dir / STORE_FILENAME)
    await store.save("FC2-1401542", "fc2ppvdb", CastState.FOUND, URL, (ACTRESS,))

    body = (await client.get(f"community-cast/actors/{actor_id}")).json()
    assert body["wiki"]["works"] == [
        {"number": "FC2-1401542", "metadata_id": meta.id},
        {"number": "FC2-222", "metadata_id": None},
    ]
    assert body["wiki"]["source_url"] == "https://seesaawiki.jp/w/sougouwiki/d/x"
    (linked,) = body["linked"]
    assert (linked["number"], linked["metadata_id"], linked["written"]) == ("FC2-1401542", meta.id, "有栖川あまね")
    assert linked["actress_url"] == "https://fc2cmadb.com/actresses/3839"


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_page_empty_and_missing(client: HttpxClient, repo: Repository) -> None:
    actor_id = await _actor(repo, "誰か", [])
    assert (await client.get(f"community-cast/actors/{actor_id}")).json() == {
        "wiki": None,
        "linked": [],
        "cookie_configured": False,
        "actresses": [],
        "discoverable": [],
    }
    assert (await client.get("community-cast/actors/999999")).status_code == 404


def _store(app: FastAPI) -> CommunityCastStore:
    return CommunityCastStore(app.state.runtime.config.cold.data_dir / STORE_FILENAME)


def _works_page(page: int, *video_ids: int, removed: bool = False) -> ActressWorksPage:
    works = tuple(ActressWork(v, f"作品 {v}", "2026-12-13", 77, "卖家甲", False, removed) for v in video_ids)
    return ActressWorksPage(WorksState.FOUND, ACTRESS.url, page, ACTRESS, 7, 202, works)


_WIKI: dict[str, dict[str, Any]] = {
    "sougouwiki": {"film_numbers": ["FC2-PPV-111", "FC2-222", "FC2-333", "FC2-444"], "source_url": None}
}


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_page_shows_site_actress_and_her_works(
    client: HttpxClient, app: FastAPI, repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    actor_id = await _actor(repo, "神楽あまね", ["有栖川あまね"], raw=_WIKI)
    await _store(app).save("FC2-1401542", "fc2ppvdb", CastState.FOUND, URL, (ACTRESS,))
    meta = await repo.upsert_metadata("FC2-5022865", title="t")
    call = _fake(app, monkeypatch, CommunityCast(CastState.FOUND, URL), cookie=True, works=_works_page(2, 5022865, 4))

    before = (await client.get(f"community-cast/actors/{actor_id}")).json()
    (actress,) = before["actresses"]
    assert actress["actress_id"] == 3839 and actress["linked_numbers"] == ["FC2-1401542"]
    assert (actress["total"], actress["pages"], actress["works"]) == (None, [], [])
    assert before["discoverable"] == []  # 已经对上站内演员, 不再提示反查
    assert before["cookie_configured"] is True
    call.assert_not_awaited()

    body = (await client.post("community-cast/actresses/3839/works/refresh", params={"page": 2})).json()
    assert body == {"actress_id": 3839, "page": 2, "attempt": "found", "error": None}
    after = (await client.get(f"community-cast/actors/{actor_id}")).json()
    (actress,) = after["actresses"]
    assert (actress["total"], actress["last_page"], actress["pages"]) == (202, 7, [2])
    assert [(w["number"], w["metadata_id"]) for w in actress["works"]] == [("FC2-5022865", meta.id), ("FC2-4", None)]
    assert actress["works"][0]["runtime"] == 77 and actress["works"][0]["removed"] is False


@pytest.mark.asyncio(loop_scope="function")
async def test_works_refresh_failure_and_bad_page(
    client: HttpxClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake(app, monkeypatch, CommunityCast(CastState.FOUND, URL), cookie=True, works=SourceError(FailureReason.TIMEOUT))
    body = (await client.post("community-cast/actresses/3839/works/refresh")).json()
    assert body == {"actress_id": 3839, "page": 1, "attempt": None, "error": "timeout"}
    assert await _store(app).works("fc2ppvdb", 3839) is None
    for page in (0, 1001):
        resp = await client.post("community-cast/actresses/3839/works/refresh", params={"page": page})
        assert resp.status_code == 422


@pytest.mark.asyncio(loop_scope="function")
async def test_discover_stops_once_the_actor_is_linked(
    client: HttpxClient, app: FastAPI, repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    actor_id = await _actor(repo, "神楽あまね", ["有栖川あまね"], raw=_WIKI)
    await _store(app).save("FC2-111", "fc2ppvdb", CastState.NOT_FOUND, URL, ())  # 查过的不再查
    other = CommunityActress(1, "别人", (), "https://fc2cmadb.com/actresses/1")
    call = _fake(
        app,
        monkeypatch,
        [CommunityCast(CastState.FOUND, URL, (other,)), CommunityCast(CastState.FOUND, URL, (ACTRESS,))],
        cookie=True,
    )
    assert (await client.get(f"community-cast/actors/{actor_id}")).json()["discoverable"] == [
        "FC2-222",
        "FC2-333",
        "FC2-444",
    ]
    body = (await client.post(f"community-cast/actors/{actor_id}/discover")).json()
    assert body == {"checked": ["FC2-222", "FC2-333"], "attempts": ["found", "found"], "error": None}
    assert [c.args[0] for c in call.await_args_list] == ["FC2-222", "FC2-333"]
    after = (await client.get(f"community-cast/actors/{actor_id}")).json()
    assert [a["actress_id"] for a in after["actresses"]] == [3839] and after["discoverable"] == []


@pytest.mark.parametrize(
    ("answers", "checked", "error"),
    [
        ([SourceError(FailureReason.CLOUDFLARE_CHALLENGE)], [], "cloudflare_challenge"),
        ([CommunityCast(CastState.LOGIN_EXPIRED, URL)], ["FC2-111"], None),
    ],
    ids=["请求失败", "登录过期"],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_discover_stops_on_failure_or_expired_login(
    client: HttpxClient,
    app: FastAPI,
    repo: Repository,
    monkeypatch: pytest.MonkeyPatch,
    answers: list[CommunityCast | Exception],
    checked: list[str],
    error: str | None,
) -> None:
    actor_id = await _actor(repo, "神楽あまね", [], raw=_WIKI)
    call = _fake(app, monkeypatch, answers, cookie=True)
    body = (await client.post(f"community-cast/actors/{actor_id}/discover")).json()
    assert (body["checked"], body["error"]) == (checked, error)
    assert call.await_count == 1
    assert (await client.post("community-cast/actors/999999/discover")).status_code == 404
