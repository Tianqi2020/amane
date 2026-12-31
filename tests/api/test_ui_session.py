"""(fork, Q501 / Q505) 界面专属凭据与无人模式: 伪造请求头过不了; 配对只有两条路; 无人模式只能界面打开, 到期自动关."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from urllib.parse import quote, urlsplit

import pytest
import pytest_asyncio
from httpx2 import ASGITransport, AsyncClient
from starlette.requests import HTTPConnection

from amane.api.access_generation import MARKER_FILE, AccessGeneration, load_access
from amane.api.human_only import ATTENDED_ONLY, HUMAN_ONLY, SCRIPT_ALLOWED, UI_ONLY, UI_STATE_HEADER
from amane.api.ui_session import HEADER_TOKEN, PairingError, Status, header_token, verdict
from amane.enums import TaskType
from tests.api.conftest import as_script

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from fastapi import FastAPI

    from amane.db.repository import Repository

_FORGED = {"Origin": "http://test", "Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "cors"}
_NAMED = {"X-Amane-Operator": "sync-script"}
_APPROVED = {**_NAMED, "X-Amane-Approval": quote("好的, 就这么做")}
# 任选的两个写接口: 一个人工审批类 (记录不存在, 过了审批回 404), 一个永久删除类
_GUARDED = "series-catalogs/works/999999/kind"
_GUARDED_BODY = {"kind": "single"}
_PERMANENT = "test-mode/clear-residues"


@asynccontextmanager
async def _raw(app: FastAPI, host: str = "127.0.0.1") -> AsyncIterator[AsyncClient]:
    """不带任何凭据的客户端."""
    transport = ASGITransport(app=app, client=(host, 50000))
    async with AsyncClient(transport=transport, base_url="http://test/api/") as c:
        yield c


async def _guarded(c: AsyncClient, headers: dict[str, str] | None = None) -> int:
    return (await c.put(_GUARDED, json=_GUARDED_BODY, headers=headers or {})).status_code


@pytest_asyncio.fixture
async def script(app: FastAPI, client: AsyncClient) -> AsyncIterator[AsyncClient]:
    async with _raw(app) as c:
        yield c


def test_ui_only_and_attended_only_are_guarded() -> None:
    assert UI_ONLY <= HUMAN_ONLY
    assert ATTENDED_ONLY <= HUMAN_ONLY - UI_ONLY
    allowed = {entry for _, group in SCRIPT_ALLOWED for entry in group}
    assert not allowed & HUMAN_ONLY


@pytest.mark.asyncio(loop_scope="function")
async def test_browser_headers_alone_are_not_the_ui(client: AsyncClient, script: AsyncClient) -> None:
    refused = await script.put(_GUARDED, json=_GUARDED_BODY, headers=_FORGED)
    assert refused.status_code == 403
    assert refused.headers[UI_STATE_HEADER] == "missing"
    assert await _guarded(client) != 403


@pytest.mark.asyncio(loop_scope="function")
async def test_cookie_and_token_are_both_required(client: AsyncClient, script: AsyncClient) -> None:
    cookie = {"Cookie": client.headers["Cookie"]}
    token = {HEADER_TOKEN: client.headers[HEADER_TOKEN]}
    assert await _guarded(script, cookie) == 403
    assert await _guarded(script, token) == 403
    assert await _guarded(script, {**cookie, HEADER_TOKEN: "wrong"}) == 403
    assert await _guarded(script, {**cookie, **token}) != 403


@pytest.mark.asyncio(loop_scope="function")
async def test_credentials_only_count_from_the_own_page(app: FastAPI, client: AsyncClient) -> None:
    for headers in (
        {"Origin": "http://test:9999"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-site"},
    ):
        assert await _guarded(client, headers) == 403, headers
        scope = {
            "type": "http",
            "headers": [
                (k.lower().encode(), v.encode()) for k, v in {**client.headers, "host": "test", **headers}.items()
            ],
        }
        service = app.state.runtime.ui_sessions
        assert verdict(service, HTTPConnection(scope), []).status is Status.BAD_SOURCE, headers
    assert await _guarded(client, _FORGED) != 403


@pytest.mark.asyncio(loop_scope="function")
async def test_expired_revoked_and_restart(app: FastAPI, client: AsyncClient) -> None:
    service = app.state.runtime.ui_sessions
    await service.load()  # 相当于重启: 库里的会话照认
    assert await _guarded(client) != 403
    real = service.now
    service.now = lambda: datetime.now(UTC) + timedelta(days=31)
    assert await _guarded(client) == 403
    service.now = real
    mine = (await client.get("ui-session/sessions")).json()["items"][0]
    assert mine["current"] is True
    assert (await client.delete(f"ui-session/sessions/{mine['id']}")).status_code == 204
    refused = await client.put(_GUARDED, json=_GUARDED_BODY)
    assert refused.headers[UI_STATE_HEADER] == "revoked"
    await service.load()
    assert await _guarded(client) == 403


@pytest.mark.asyncio(loop_scope="function")
async def test_status_gives_the_token_only_to_the_cookie_owner(client: AsyncClient, script: AsyncClient) -> None:
    assert (await script.get("ui-session")).json()["paired"] is False
    cookie = {"Cookie": client.headers["Cookie"]}
    mine = (await script.get("ui-session", headers=cookie)).json()
    assert mine["header_token"] == client.headers[HEADER_TOKEN]
    foreign = (await script.get("ui-session", headers={**cookie, "Sec-Fetch-Site": "same-site"})).json()
    assert foreign["paired"] is False
    assert foreign["header_token"] is None


@pytest.mark.asyncio(loop_scope="function")
async def test_pairing_opened_on_this_computer(app: FastAPI, script: AsyncClient) -> None:
    service = app.state.runtime.ui_sessions
    opened: list[str] = []

    def opener(url: str) -> bool:
        opened.append(url)
        return True

    service.opener = opener
    body, headers = {"host_hint": "localhost"}, {"X-Amane-Launch": "1"}
    async with _raw(app, "192.168.1.20") as far:
        assert (await far.post("ui-session/launch", json=body, headers=headers)).status_code == 403
    assert (await script.post("ui-session/launch", json={"host_hint": "localhost"})).status_code == 403
    response = await script.post("ui-session/launch", json=body, headers=headers)
    assert response.status_code == 202
    nonce = urlsplit(opened[0]).fragment.removeprefix("n=")
    assert nonce
    assert nonce not in response.text
    assert (await script.post("ui-session/launch", json=body, headers=headers)).status_code == 429

    assert (await script.post("ui-session/pair", json={"nonce": nonce})).status_code == 200
    secret = script.cookies[service.cookie_name]
    proof = {HEADER_TOKEN: header_token(secret)}
    assert await _guarded(script, proof) != 403
    # 同一个链接第二次用: 那次配对作废
    async with _raw(app) as other:
        assert (await other.post("ui-session/pair", json={"nonce": nonce})).status_code == 409
    assert await _guarded(script, proof) == 403


@pytest.mark.asyncio(loop_scope="function")
async def test_browser_that_does_not_open(app: FastAPI, script: AsyncClient) -> None:
    refused = await script.post("ui-session/launch", json={"host_hint": "localhost"}, headers={"X-Amane-Launch": "1"})
    assert refused.status_code == 409


@pytest.mark.asyncio(loop_scope="function")
async def test_another_device_is_approved_from_a_paired_browser(app: FastAPI, client: AsyncClient) -> None:
    async with _raw(app, "192.168.1.20") as device:
        code = (await device.post("ui-session/requests")).json()["code"]
        assert (await device.post("ui-session/requests/claim")).status_code == 202
        async with _raw(app) as script:
            refused = await script.post("ui-session/approve", json={"code": code}, headers=_APPROVED)
            assert refused.status_code == 403
        assert (await client.post("ui-session/approve", json={"code": code})).status_code == 200
        assert (await device.post("ui-session/requests/claim")).status_code == 200
        secret = device.cookies[app.state.runtime.ui_sessions.cookie_name]
        assert await _guarded(device, {HEADER_TOKEN: header_token(secret)}) != 403


@pytest.mark.asyncio(loop_scope="function")
async def test_pairing_requests_are_limited(app: FastAPI, client: AsyncClient) -> None:
    async with _raw(app, "192.168.1.20") as device:
        codes = [(await device.post("ui-session/requests")).json()["code"] for _ in range(3)]
        assert (await device.post("ui-session/requests")).status_code == 429
    wrong = next(c for c in ("000000", "111111", "222222", "333333") if c not in codes)
    for _ in range(10):
        assert (await client.post("ui-session/approve", json={"code": wrong})).status_code == 404
    assert (await client.post("ui-session/approve", json={"code": codes[0]})).status_code == 429


@pytest.mark.asyncio(loop_scope="function")
async def test_unattended_is_opened_only_from_the_ui(client: AsyncClient, script: AsyncClient) -> None:
    assert await _guarded(script, _NAMED) == 403
    refused = await script.post("unattended/enable", json={}, headers=_APPROVED)
    assert refused.status_code == 403
    assert (await script.get("unattended")).json()["active"] is False
    await client.patch("config", json={"unattended": {"active": True}})  # 状态不在设置里
    assert (await client.get("unattended")).json()["active"] is False


@pytest.mark.asyncio(loop_scope="function")
async def test_unattended_allows_named_local_scripts(app: FastAPI, client: AsyncClient, script: AsyncClient) -> None:
    opened = (await client.post("unattended/enable", json={})).json()
    assert opened["active"] is True
    left = datetime.fromisoformat(opened["expires_at"]) - datetime.fromisoformat(opened["enabled_at"])
    assert left == timedelta(hours=12)

    assert await _guarded(script, _NAMED) != 403
    assert await _guarded(script) == 403  # 没报名字
    async with _raw(app, "192.168.1.20") as far:
        assert await _guarded(far, _NAMED) == 403
    # 整理与不可恢复的永久删除、只认界面的一档: 照旧
    organize = await script.post("tasks", json={"type": "organize", "library_id": 1}, headers=_NAMED)
    assert organize.status_code == 403
    assert (await script.post(_PERMANENT, headers=_NAMED)).status_code == 403
    assert (await script.post("unattended/enable", json={}, headers=_NAMED)).status_code == 403

    logged = (await client.get("operation-log")).json()["items"]
    allowed = [i for i in logged if i["consent"] == "unattended"]
    assert allowed
    assert all(i["approval"].startswith("无人模式放行 #") for i in allowed)

    assert (await script.post("unattended/disable", headers=_NAMED)).json()["active"] is False
    assert await _guarded(script, _NAMED) == 403


@pytest.mark.asyncio(loop_scope="function")
async def test_unattended_ends_on_time_and_survives_restart(
    app: FastAPI, client: AsyncClient, script: AsyncClient
) -> None:
    service = app.state.runtime.unattended
    await client.post("unattended/enable", json={"duration_hours": 1})
    await service.load()
    assert await _guarded(script, _NAMED) != 403
    service.now = lambda: datetime.now(UTC) + timedelta(hours=2)
    assert await _guarded(script, _NAMED) == 403
    service.now = lambda: datetime.now(UTC)
    await service.load()
    assert await _guarded(script, _NAMED) == 403

    forever = (await client.post("unattended/enable", json={"duration_hours": "forever"})).json()
    assert forever["expires_at"] is None
    service.now = lambda: datetime.now(UTC) + timedelta(days=400)
    assert await _guarded(script, _NAMED) != 403
    assert (await client.post("unattended/enable", json={"duration_hours": 0})).status_code == 422


@pytest.mark.asyncio(loop_scope="function")
async def test_token_off_still_refuses_cross_site_writes(client: AsyncClient) -> None:
    as_script(client)
    refused = await client.post(_PERMANENT, headers={"Origin": "http://evil.example", "Sec-Fetch-Site": "cross-site"})
    assert refused.status_code == 403


async def _restart(app: FastAPI) -> None:
    """重新做一遍启动时的载入."""
    runtime = app.state.runtime
    generation = AccessGeneration(runtime.repo, runtime.config.cold.data_dir)
    await load_access(generation, runtime.ui_sessions, runtime.unattended)


@pytest.mark.asyncio(loop_scope="function")
async def test_an_old_database_put_back_closes_everything(
    app: FastAPI, client: AsyncClient, script: AsyncClient, repo: Repository
) -> None:
    await client.post("unattended/enable", json={"duration_hours": "forever"})
    then = await repo.access_generation()
    await _restart(app)  # 没换过库: 照认
    assert await _guarded(client) != 403
    assert await _guarded(script, _NAMED) != 403
    await client.post("unattended/disable")

    # 换回打开时的库: 授权还开着、代次是旧的, 标记文件是关掉之后的
    grant = await repo.latest_unattended_grant()
    assert grant is not None and then is not None
    grant.ended_at = grant.end_reason = None
    await repo.save_unattended_grant(grant, generation=then)
    await _restart(app)
    assert await _guarded(script, _NAMED) == 403
    assert await _guarded(client) == 403
    ended = await repo.latest_unattended_grant()
    assert ended is not None and ended.end_reason == "restored_backup"
    assert app.state.runtime.ui_sessions.list_sessions() == []


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("content", [None, "not json"])
async def test_a_missing_or_unreadable_marker_revokes_sessions(
    app: FastAPI, client: AsyncClient, content: str | None
) -> None:
    await client.post("unattended/enable", json={})
    marker = app.state.runtime.config.cold.data_dir / MARKER_FILE
    if content is None:
        marker.unlink()
    else:
        marker.write_text(content, encoding="utf-8")
    await _restart(app)
    assert await _guarded(client) == 403
    assert app.state.runtime.unattended.current() is None


@pytest.mark.asyncio(loop_scope="function")
async def test_revoking_a_browser_moves_the_generation(app: FastAPI, client: AsyncClient, repo: Repository) -> None:
    service = app.state.runtime.ui_sessions
    _, row = await service.issue(label="other", via="test")
    before = await repo.access_generation()
    assert await service.revoke(row.id)
    assert await repo.access_generation() != before
    await _restart(app)
    assert await _guarded(client) != 403


async def _launch(app: FastAPI) -> str:
    opened: list[str] = []

    def opener(url: str) -> bool:
        opened.append(url)
        return True

    app.state.runtime.ui_sessions.opener = opener
    async with _raw(app) as c:
        response = await c.post("ui-session/launch", json={"host_hint": "localhost"}, headers={"X-Amane-Launch": "1"})
        assert response.status_code == 202
    return urlsplit(opened[0]).fragment.removeprefix("n=")


def _held(app: FastAPI) -> list[TaskType]:
    return list(app.state.runtime.config.hot.worker.held_types)


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("release", ["worker", "config"])
@pytest.mark.parametrize("released_again_by_user", [False, True])
async def test_a_reused_link_takes_back_what_that_session_opened(
    app: FastAPI, client: AsyncClient, release: str, released_again_by_user: bool
) -> None:
    organize = {"types": ["organize"]}
    await client.post("tasks/worker/hold", json=organize)
    nonce = await _launch(app)
    service = app.state.runtime.ui_sessions
    async with _raw(app) as thief, _raw(app, "192.168.1.20") as second:
        assert (await thief.post("ui-session/pair", json={"nonce": nonce})).status_code == 200
        thief.headers[HEADER_TOKEN] = header_token(thief.cookies[service.cookie_name])
        # 抢到的会话再批准一台设备, 由那台打开无人模式并放行整理
        code = (await second.post("ui-session/requests")).json()["code"]
        assert (await thief.post("ui-session/approve", json={"code": code})).status_code == 200
        assert (await second.post("ui-session/requests/claim")).status_code == 200
        second.headers[HEADER_TOKEN] = header_token(second.cookies[service.cookie_name])
        assert (await second.post("unattended/enable", json={"duration_hours": "forever"})).status_code == 200
        if release == "worker":
            assert (await second.post("tasks/worker/release", json=organize)).status_code == 200
        else:
            assert (await second.patch("config", json={"worker": {"held_types": []}})).status_code == 200
        assert TaskType.ORGANIZE not in _held(app)
        if released_again_by_user:
            await client.post("tasks/worker/hold", json=organize)
            await client.post("tasks/worker/release", json=organize)

        async with _raw(app) as owner:
            assert (await owner.post("ui-session/pair", json={"nonce": nonce})).status_code == 409
        assert await _guarded(thief) == 403
        assert await _guarded(second) == 403
    assert (await client.get("unattended")).json()["active"] is False
    assert (TaskType.ORGANIZE in _held(app)) is not released_again_by_user
    assert await _guarded(client) != 403


@pytest.mark.asyncio(loop_scope="function")
async def test_a_link_reused_while_the_session_is_being_issued(app: FastAPI, client: AsyncClient) -> None:
    nonce = await _launch(app)
    service = app.state.runtime.ui_sessions
    before = {row.id for row in service.list_sessions()}
    results = await asyncio.gather(
        service.redeem(nonce, label="a", client=None),
        service.redeem(nonce, label="b", client=None),
        return_exceptions=True,
    )
    assert [r.status for r in results if isinstance(r, PairingError)] == [409, 409]
    assert {row.id for row in service.list_sessions()} == before


@pytest.mark.asyncio(loop_scope="function")
async def test_releasing_organize_is_refused_to_scripts(app: FastAPI, client: AsyncClient, script: AsyncClient) -> None:
    organize = {"types": ["organize"]}
    await client.post("tasks/worker/hold", json=organize)
    spoofed = {**_APPROVED, **_FORGED}
    for method, path, body in (
        ("POST", "tasks/worker/release", organize),
        ("PATCH", "config", {"worker": {"held_types": []}}),
        ("PATCH", "config", {"worker": None}),
        ("POST", "agent/sessions/1/agui", {}),
    ):
        refused = await script.request(method, path, json=body, headers=spoofed)
        assert refused.status_code == 403, (method, path, body)
    assert TaskType.ORGANIZE in _held(app)
    assert (await client.post("tasks/worker/release", json={"types": ["scrape"]})).status_code == 200
    assert TaskType.ORGANIZE in _held(app)


@pytest.mark.asyncio(loop_scope="function")
async def test_organize_entrances_are_not_part_of_unattended(client: AsyncClient, script: AsyncClient) -> None:
    await client.post("unattended/enable", json={})
    organize = {"type": "organize", "library_id": 1}
    library = {"path": "x", "auto_organize": True}
    for path, body in (
        ("tasks", organize),
        ("tools/submit_task", {"args": {"submission": organize}}),
        ("facets/tag/merge", {"target_id": 1, "source_ids": [2], "reorganize": True}),
        ("libraries", library),
        ("tools/create_library", {"args": library}),
    ):
        refused = await script.post(path, json=body, headers=_NAMED)
        assert refused.status_code == 403, (path, refused.text)
    assert (await client.get("libraries")).json()["items"] == []
