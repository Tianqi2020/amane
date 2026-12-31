"""/api/forum/*: 登录窗口 (假 launcher)、状态、手动触发、追踪、链接清单与二维码图片. 不启动真实浏览器."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest

from amane.db.models import TaskType
from amane.db.repos import LinkRow, ResourceRow, TrackingRow
from amane.forum.plan import ORIGIN_MANUAL, ORIGIN_WANTED

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from fastapi import FastAPI
    from httpx2 import AsyncClient

    from amane.db.repository import Repository
    from amane.forum.profile import ForumLaunchOptions

USER = "FAKE-FORUM-USER"
PASSWORD = "FAKE-FORUM-PASSWORD"

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _configure(client: AsyncClient, **forum: Any) -> None:
    resp = await client.patch("config", json={"forum": forum})
    assert resp.status_code == 200, resp.text


class _Page:
    def __init__(self) -> None:
        self.url = "https://www.x999x.me/login"
        self.logged_in = False

    def is_closed(self) -> bool:
        return False

    async def goto(self, url: str, **_: Any) -> None:
        return None

    async def wait_for_selector(self, selector: str, **_: Any) -> None:
        return None

    async def fill(self, selector: str, value: str) -> None:
        self.logged_in = True
        self.url = "https://www.x999x.me/"  # 假站点: 填完即登录并跳回首页

    async def content(self) -> str:
        return "<a>登出</a>" if self.logged_in else "<a>登入</a>"

    async def evaluate(self, script: str) -> Any:
        return {"status": 200, "challenge": False, "body": {"id": "u1"} if self.logged_in else None}

    async def click(self, selector: str) -> None:
        return None


class _Context:
    def __init__(self, page: _Page) -> None:
        self.pages = [page]

    async def new_page(self) -> _Page:
        return self.pages[0]

    async def cookies(self) -> list[dict[str, Any]]:
        return []


def _fake_browser(app: FastAPI) -> list[Any]:
    """把论坛的真启动器换成假的 (记录每次启动选项)."""
    launched: list[Any] = []
    page = _Page()

    def launcher(profile_dir: Path, options: ForumLaunchOptions) -> Any:
        @asynccontextmanager
        async def session() -> AsyncIterator[_Context]:
            launched.append(options)
            yield _Context(page)

        return session()

    app.state.runtime.forum.launcher = launcher
    from amane.net.login_window import LoginWindowManager

    app.state.runtime.login_windows = LoginWindowManager(
        timeout=5, poll_interval=0.01, form_wait=1, close_delay=0, display_check=lambda: True
    )
    return launched


async def _wait_login(client: AsyncClient) -> dict[str, Any]:
    for _ in range(300):
        body = (await client.get("forum/login")).json()
        if body["state"] != "running":
            return body  # type: ignore[no-any-return]
        await asyncio.sleep(0.01)
    raise AssertionError("login window did not finish")


async def test_login_requires_credentials_and_runs_with_visible_window(client: AsyncClient, app: FastAPI) -> None:
    launched = _fake_browser(app)
    missing = await client.post("forum/login")
    assert missing.status_code == 422 and missing.json()["detail"] == "missing_credentials"
    await _configure(client, login_username=USER, login_password=PASSWORD)
    sent: list[dict[str, Any]] = []
    bus = app.state.runtime.event_bus
    original_broadcast = bus.broadcast

    async def record(event: Any) -> None:
        sent.append(event.data)
        await original_broadcast(event)

    bus.broadcast = record
    started = await client.post("forum/login")
    assert started.status_code == 200 and started.json()["site"] == "forum:x999x"
    body = await _wait_login(client)
    assert body["state"] == "succeeded", body
    assert [o.window_mode.value for o in launched] == ["visible"]
    status = (await client.get("forum/status")).json()
    assert status["login"]["state"] == "logged_in" and status["login"]["last_login_at"] is not None
    # 登录成功后通知界面立即重新取登录与连接状态页 (不带 message, 前端不当成日志)
    assert {"type": "connections.changed"} in sent
    for text in (started.text, str(body), str(status)):
        assert USER not in text and PASSWORD not in text
    assert not app.state.runtime.forum.lock.held


async def test_login_cancel_and_busy(client: AsyncClient, app: FastAPI) -> None:
    _fake_browser(app)
    await _configure(client, login_username=USER, login_password=PASSWORD)
    assert app.state.runtime.forum.lock.try_acquire()  # 后台任务占着浏览器
    busy = await client.post("forum/login")
    assert busy.status_code == 409 and busy.json()["detail"] == "browser_busy"
    app.state.runtime.forum.lock.release()
    cancelled = await client.delete("forum/login")
    assert cancelled.status_code == 200


async def test_status_defaults_and_secret_fields_never_echoed(client: AsyncClient, app: FastAPI) -> None:
    status = (await client.get("forum/status")).json()
    assert status["enabled"] is False and status["running"] is False and status["boards"] == []
    assert status["login"]["state"] == "unknown" and status["next_auto_run"] is None and status["last_run"] is None
    assert status["tracking"] == {"total": 0, "active": 0, "found": 0}
    await _configure(client, login_username=USER, login_password=PASSWORD, enabled=True)
    config_text = (await client.get("config")).text
    assert USER not in config_text and PASSWORD not in config_text
    assert (await client.get("forum/status")).json()["next_auto_run"] is not None


async def test_run_refused_while_disabled_and_no_duplicate(
    client: AsyncClient, app: FastAPI, stop_worker: None
) -> None:
    assert (await client.post("forum/run")).status_code == 409
    await _configure(client, enabled=True)
    worker = app.state.runtime.worker  # 改设置会启动新的 worker, 不停下的话任务可能在查询之前就做完
    worker.retire()
    await worker.wait_stopped()
    first = await client.post("forum/run")
    assert first.status_code == 202 and first.json()["task_id"] > 0
    assert (await client.post("forum/run")).status_code == 409
    assert (await client.get("forum/status")).json()["running"] is True


async def test_tracking_add_list_delete_and_search_now(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    await _configure(client, enabled=True)
    added = await client.post("forum/tracking", json={"numbers": ["ssis-961", "SSIS-961", " ", "abp-001"]})
    assert added.status_code == 202 and added.json()["added"] == 2 and added.json()["task_id"] is not None
    task = await repo.get_task(added.json()["task_id"])
    assert task is not None and task.type is TaskType.FORUM_SEARCH
    assert task.payload["numbers"] == ["SSIS-961", "ABP-001"]
    listed = (await client.get("forum/tracking")).json()
    assert listed["total"] == 2 and {i["number"] for i in listed["items"]} == {"SSIS-961", "ABP-001"}
    assert all(i["origin"] == "manual" and not i["found"] and i["next_search_at"] for i in listed["items"])
    assert (await client.delete("forum/tracking/SSIS-961")).json() == {"removed": 1}
    assert (await client.delete("forum/tracking/SSIS-961")).status_code == 404
    assert (await client.post("forum/tracking", json={"numbers": []})).status_code == 422
    assert (await client.post("forum/tracking", json={"numbers": ["x"], "extra": 1})).status_code == 422


async def test_tracking_add_without_search_when_disabled(client: AsyncClient) -> None:
    added = await client.post("forum/tracking", json={"numbers": ["ABP-001"]})
    assert added.status_code == 202 and added.json() == {"added": 1, "task_id": None}


async def _seed_links(repo: Repository, tmp_path: Path) -> None:
    now = datetime.now(UTC)
    for number, rid in (("SSIS-961", "r1"), ("ABP-001", "r2")):
        await repo.forum_resource_save(
            ResourceRow(rid, number, "b1", "高清有碼", f"[{number}] 標題", downloaded_at=now)
        )
    await repo.forum_links_add(
        [
            LinkRow("SSIS-961", "r1", "ed2k_115_video", "ed2k://|file|a.mp4|1|" + "A" * 32 + "|/", None, "pw1"),
            LinkRow("SSIS-961", "r1", "magnet", "magnet:?xt=urn:btih:" + "c" * 40, None, "pw1"),
            LinkRow("SSIS-961", "r1", "baidu_qr", "forum-downloads/SSIS-961/r1/qr-1.png", "82af", "pw1"),
            LinkRow("ABP-001", "r2", "fichier", "https://1fichier.com/?abc", None, None),
        ]
    )
    folder = tmp_path / "data" / "forum-downloads" / "SSIS-961" / "r1"
    folder.mkdir(parents=True)
    (folder / "qr-1.png").write_bytes(b"\x89PNG\r\n\x1a\nxx")


async def test_links_grouping_filters_and_first_only(client: AsyncClient, repo: Repository, tmp_path: Path) -> None:
    await _seed_links(repo, tmp_path)
    everything = (await client.get("forum/links")).json()
    assert everything["total"] == 2
    groups = {g["number"]: g for g in everything["items"]}
    assert [link["source"] for link in groups["SSIS-961"]["links"]] == ["magnet", "ed2k_115_video", "baidu_qr"]
    assert (
        groups["SSIS-961"]["links"][0]["title"] == "[SSIS-961] 標題"
        and groups["SSIS-961"]["links"][0]["unzip_password"] == "pw1"
    )
    assert everything["priority"][:2] == ["subtitle", "magnet"]
    only_qr = (await client.get("forum/links", params={"source": ["baidu_qr", "fichier"]})).json()
    assert {g["number"]: [link["source"] for link in g["links"]] for g in only_qr["items"]} == {
        "SSIS-961": ["baidu_qr"],
        "ABP-001": ["fichier"],
    }
    first = (await client.get("forum/links", params={"first_only": True})).json()
    assert {g["number"]: [link["source"] for link in g["links"]] for g in first["items"]} == {
        "SSIS-961": ["magnet"],
        "ABP-001": ["fichier"],
    }
    by_number = (await client.get("forum/links", params={"number": "ssis-961"})).json()
    assert [g["number"] for g in by_number["items"]] == ["SSIS-961"]
    assert (await client.get("forum/links", params={"source": "nonsense"})).status_code == 422


async def test_first_only_follows_the_priority_setting(client: AsyncClient, repo: Repository, tmp_path: Path) -> None:
    await _seed_links(repo, tmp_path)
    await _configure(client, source_priority=["baidu_qr", "magnet"])
    body = (await client.get("forum/links", params={"first_only": True})).json()
    assert {g["number"]: [link["source"] for link in g["links"]] for g in body["items"]}["SSIS-961"] == ["baidu_qr"]
    assert (await client.patch("config", json={"forum": {"source_priority": ["magnet", "magnet"]}})).status_code == 422


async def test_qr_image_served_and_path_traversal_refused(
    client: AsyncClient, repo: Repository, tmp_path: Path
) -> None:
    await _seed_links(repo, tmp_path)
    links = (await client.get("forum/links", params={"source": "baidu_qr"})).json()["items"][0]["links"]
    ok = await client.get(f"forum/links/{links[0]['id']}/image")
    assert ok.status_code == 200 and ok.headers["content-type"] == "image/png" and ok.content.startswith(b"\x89PNG")
    secret = tmp_path / "data" / "secret.png"
    secret.write_bytes(b"\x89PNG\r\n\x1a\nsecret")
    await repo.forum_links_add(
        [
            LinkRow("EVIL-001", "r1", "baidu_qr", "forum-downloads/../secret.png", None, None),
            LinkRow("EVIL-002", "r1", "baidu_qr", str(secret), None, None),
            LinkRow("EVIL-003", "r1", "baidu_qr", "forum-downloads/SSIS-961/r1/qr-1.txt", None, None),
            LinkRow("EVIL-004", "r1", "magnet", "forum-downloads/SSIS-961/r1/qr-1.png", None, None),
        ]
    )
    page = (await client.get("forum/links", params={"number": "EVIL", "limit": 10})).json()
    ids = [
        link["id"]
        for g in (await client.get("forum/links", params={"limit": 50})).json()["items"]
        for link in g["links"]
        if g["number"].startswith("EVIL")
    ]
    assert len(ids) == 4 and page is not None
    for link_id in ids:
        assert (await client.get(f"forum/links/{link_id}/image")).status_code == 404
    assert (await client.get("forum/links/99999/image")).status_code == 404


async def test_status_reports_boards_from_latest_run_and_last_run(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    task = await repo.create_task(TaskType.FORUM_SEARCH, {"numbers": []})
    assert task.id is not None
    now = datetime.now(UTC)
    result = {
        "type": "forum_search",
        "searched": 2,
        "boards": [{"board_id": "b1", "name": "高清有碼", "daily_limit": 55, "used": 3, "remaining": 52}],
        "reset_at": (now + timedelta(hours=3)).isoformat(),
    }
    claimed = await repo.claim_next_task()
    assert claimed is not None and claimed.id == task.id
    assert await repo.complete_task(task.id, result)
    status = (await client.get("forum/status")).json()
    assert status["last_run"]["task_id"] == task.id and status["last_run"]["status"] == "done"
    assert status["last_run"]["result"]["searched"] == 2
    assert status["boards"] == [{"board_id": "b1", "name": "高清有碼", "daily_limit": 55, "used": 3, "remaining": 52}]
    assert status["reset_at"] is not None and status["boards_read_at"] is not None
    assert status["running"] is False
    await repo.forum_tracking_save(
        [TrackingRow("AAA-001", ORIGIN_MANUAL, None, now, now, stop_after=now + timedelta(days=1))]
    )
    assert (await client.get("forum/status")).json()["tracking"] == {"total": 1, "active": 1, "found": 0}


async def test_wanted_tracking_cannot_be_deleted_but_manual_can(client: AsyncClient, repo: Repository) -> None:
    now = datetime.now(UTC)
    await repo.forum_tracking_save(
        [
            TrackingRow("WNT-001", "wanted", None, now, now, stop_after=now + timedelta(days=9)),
            TrackingRow("MAN-001", ORIGIN_MANUAL, None, now, now, stop_after=now + timedelta(days=9)),
        ]
    )
    refused = await client.delete("forum/tracking/WNT-001")
    assert refused.status_code == 409 and "JavLibrary" in refused.json()["detail"]
    assert await repo.forum_tracking_get("WNT-001") is not None
    assert (await client.delete("forum/tracking/man-001")).json() == {"removed": 1}


async def test_status_does_not_expose_the_forum_address(client: AsyncClient) -> None:
    await _configure(client, base_url="https://forum.example.test")
    body = (await client.get("forum/status")).text
    assert "base_url" not in body and "forum.example.test" not in body


async def test_same_link_in_two_posts_is_listed_once_with_the_other_posts(
    client: AsyncClient, repo: Repository
) -> None:
    now = datetime.now(UTC)
    magnet = "magnet:?xt=urn:btih:" + "d" * 40
    for rid in ("r1", "r2"):
        await repo.forum_resource_save(ResourceRow(rid, "SSIS-961", "b1", "板", f"帖 {rid}", downloaded_at=now))
    await repo.forum_links_add(
        [
            LinkRow("SSIS-961", "r1", "magnet", magnet, None, None),
            LinkRow("SSIS-961", "r2", "magnet", magnet, None, None),
            LinkRow("SSIS-961", "r2", "fichier", "https://1fichier.com/?zzz", None, None),
        ]
    )
    group = (await client.get("forum/links")).json()["items"][0]
    magnets = [link for link in group["links"] if link["source"] == "magnet"]
    assert len(magnets) == 1 and len(group["links"]) == 2
    others = {post["resource_id"] for link in magnets for post in link["also_in"]}
    assert others | {magnets[0]["resource_id"]} == {"r1", "r2"}


async def test_qr_image_response_forbids_content_sniffing(
    client: AsyncClient, repo: Repository, tmp_path: Path
) -> None:
    await _seed_links(repo, tmp_path)
    links = (await client.get("forum/links", params={"source": "baidu_qr"})).json()["items"][0]["links"]
    resp = await client.get(f"forum/links/{links[0]['id']}/image")
    assert resp.headers["x-content-type-options"] == "nosniff"


SRT = b"1\n00:00:01,000 --> 00:00:02,000\nhello\n"


async def _seed_subtitle_post(repo: Repository, tmp_path: Path) -> None:
    """SSIS-961: r1 是普通帖 (磁力), r3 是外挂字幕帖 (字幕文件 + ed2k 视频地址 + 另一个磁力)."""
    now = datetime.now(UTC)
    await repo.forum_resource_save(ResourceRow("r1", "SSIS-961", "b1", "高清有碼", "t1", downloaded_at=now))
    await repo.forum_resource_save(ResourceRow("r3", "SSIS-961", "b2", "外挂字幕", "t3", downloaded_at=now))
    await repo.forum_links_add(
        [
            LinkRow("SSIS-961", "r1", "magnet", "magnet:?xt=urn:btih:" + "c" * 40, None, None),
            LinkRow("SSIS-961", "r3", "ed2k_115_video", "ed2k://|file|a.mp4|1|" + "A" * 32 + "|/", None, None),
            LinkRow("SSIS-961", "r3", "magnet", "magnet:?xt=urn:btih:" + "d" * 40, None, None),
            LinkRow("SSIS-961", "r3", "subtitle", "forum-downloads/SSIS-961/r3/hhd800.com@ssis00961.srt", None, None),
        ]
    )
    folder = tmp_path / "data" / "forum-downloads" / "SSIS-961" / "r3"
    folder.mkdir(parents=True)
    (folder / "hhd800.com@ssis00961.srt").write_bytes(SRT)


async def test_links_put_subtitle_post_first_with_its_video_addresses(
    client: AsyncClient, repo: Repository, tmp_path: Path
) -> None:
    await _seed_subtitle_post(repo, tmp_path)
    group = (await client.get("forum/links")).json()["items"][0]
    assert group["has_subtitle"] is True
    assert [(link["resource_id"], link["source"]) for link in group["links"]] == [
        ("r3", "subtitle"),
        ("r3", "magnet"),
        ("r3", "ed2k_115_video"),
        ("r1", "magnet"),
    ]
    assert [link["has_subtitle"] for link in group["links"]] == [True, True, True, False]
    assert group["links"][0]["suggested_filename"] == "SSIS-961.srt"
    assert group["links"][1]["suggested_filename"] is None


async def test_subtitle_first_never_reorders_the_numbers(client: AsyncClient, repo: Repository, tmp_path: Path) -> None:
    now = datetime.now(UTC)
    for number, rid, board in (
        ("AAA-001", "a1", "高清有碼"),
        ("BBB-002", "b1", "外挂字幕"),
        ("CCC-003", "c1", "高清有碼"),
    ):
        await repo.forum_resource_save(ResourceRow(rid, number, "bx", board, "t", downloaded_at=now))
    await repo.forum_links_add(
        [
            LinkRow("AAA-001", "a1", "magnet", "magnet:?xt=urn:btih:" + "1" * 40, None, None),
            LinkRow("BBB-002", "b1", "magnet", "magnet:?xt=urn:btih:" + "2" * 40, None, None),
            LinkRow("BBB-002", "b1", "subtitle", "forum-downloads/BBB-002/b1/x.srt", None, None),
            LinkRow("CCC-003", "c1", "magnet", "magnet:?xt=urn:btih:" + "3" * 40, None, None),
        ]
    )
    rows, _ = await repo.forum_links_page(number=None, sources=None, limit=50, offset=0)
    expected = list(dict.fromkeys(row.number for row in rows))
    got = [group["number"] for group in (await client.get("forum/links")).json()["items"]]
    assert got == expected and len(got) == 3


async def test_first_only_prefers_the_subtitle_post(client: AsyncClient, repo: Repository, tmp_path: Path) -> None:
    await _seed_subtitle_post(repo, tmp_path)
    group = (await client.get("forum/links", params={"first_only": True})).json()["items"][0]
    assert [(link["resource_id"], link["source"]) for link in group["links"]] == [("r3", "subtitle"), ("r3", "magnet")]
    # 没有字幕帖时退回全部
    await repo.forum_resource_save(
        ResourceRow("r9", "ABP-001", "b1", "高清有碼", "t9", downloaded_at=datetime.now(UTC))
    )
    await repo.forum_links_add([LinkRow("ABP-001", "r9", "fichier", "https://1fichier.com/?abc", None, None)])
    other = (await client.get("forum/links", params={"first_only": True, "number": "ABP-001"})).json()["items"][0]
    assert [link["source"] for link in other["links"]] == ["fichier"] and other["has_subtitle"] is False


async def test_first_only_subtitle_post_without_other_sources_falls_back_to_all(
    client: AsyncClient, repo: Repository, tmp_path: Path
) -> None:
    now = datetime.now(UTC)
    await repo.forum_resource_save(ResourceRow("r1", "SSIS-961", "b1", "高清有碼", "t1", downloaded_at=now))
    await repo.forum_resource_save(ResourceRow("r3", "SSIS-961", "b2", "外挂字幕", "t3", downloaded_at=now))
    await repo.forum_links_add(
        [
            LinkRow("SSIS-961", "r1", "magnet", "magnet:?xt=urn:btih:" + "c" * 40, None, None),
            LinkRow("SSIS-961", "r3", "subtitle", "forum-downloads/SSIS-961/r3/a.srt", None, None),
        ]
    )
    group = (await client.get("forum/links", params={"first_only": True})).json()["items"][0]
    assert [(link["resource_id"], link["source"]) for link in group["links"]] == [("r3", "subtitle"), ("r1", "magnet")]


async def test_subtitle_file_download_names_and_headers(
    client: AsyncClient, repo: Repository, seed_library: Repository, tmp_path: Path
) -> None:
    await _seed_subtitle_post(repo, tmp_path)
    group = (await client.get("forum/links", params={"source": "subtitle"})).json()["items"][0]
    link_id = group["links"][0]["id"]
    plain = await client.get(f"forum/links/{link_id}/file")
    assert plain.status_code == 200 and plain.content == SRT
    assert plain.headers["content-disposition"] == 'attachment; filename="SSIS-961.srt"'
    assert plain.headers["x-content-type-options"] == "nosniff"
    # 片库里有这个番号的影片: 用视频文件名 (含非 ASCII 字符走 RFC 5987)
    await seed_library.create_media_file(1, path="/lib/SSIS-961 中文 名.mp4", number="SSIS-961")
    named = await client.get(f"forum/links/{link_id}/file")
    disposition = named.headers["content-disposition"]
    assert disposition.startswith('attachment; filename="SSIS-961 __ _.srt"') or "filename*=UTF-8''" in disposition
    assert "filename*=UTF-8''SSIS-961%20%E4%B8%AD%E6%96%87%20%E5%90%8D.srt" in disposition
    listed = (await client.get("forum/links", params={"source": "subtitle"})).json()["items"][0]["links"][0]
    assert listed["suggested_filename"] == "SSIS-961 中文 名.srt"


async def test_subtitle_file_refuses_traversal_and_wrong_source(
    client: AsyncClient, repo: Repository, tmp_path: Path
) -> None:
    await _seed_subtitle_post(repo, tmp_path)
    secret = tmp_path / "data" / "secret.srt"
    secret.write_bytes(SRT)
    (tmp_path / "data" / "forum-downloads" / "SSIS-961" / "r3" / "hhd800.com@ssis00961.exe").write_bytes(b"MZ")
    await repo.forum_links_add(
        [
            LinkRow("EVIL-001", "r1", "subtitle", "forum-downloads/../secret.srt", None, None),
            LinkRow("EVIL-002", "r1", "subtitle", str(secret), None, None),
            LinkRow("EVIL-003", "r1", "subtitle", "forum-downloads/SSIS-961/r3/missing.srt", None, None),
            LinkRow("EVIL-004", "r1", "subtitle", "forum-downloads/SSIS-961/r3/hhd800.com@ssis00961.exe", None, None),
            LinkRow("EVIL-005", "r1", "magnet", "forum-downloads/SSIS-961/r3/hhd800.com@ssis00961.srt", None, None),
        ]
    )
    ids = [
        link["id"]
        for g in (await client.get("forum/links", params={"limit": 50})).json()["items"]
        for link in g["links"]
        if g["number"].startswith("EVIL")
    ]
    assert len(ids) == 5
    for link_id in ids:
        assert (await client.get(f"forum/links/{link_id}/file")).status_code == 404
    assert (await client.get("forum/links/99999/file")).status_code == 404


async def test_duplicate_link_prefers_the_subtitle_post_as_primary(
    client: AsyncClient, repo: Repository, tmp_path: Path
) -> None:
    now = datetime.now(UTC)
    ed2k = "ed2k://|file|a.mp4|1|" + "A" * 32 + "|/"
    await repo.forum_resource_save(ResourceRow("r1", "SSIS-961", "b1", "高清有碼", "plain", downloaded_at=now))
    await repo.forum_resource_save(ResourceRow("r3", "SSIS-961", "b2", "外挂字幕", "with-sub", downloaded_at=now))
    await repo.forum_links_add(  # 普通帖先入库 (id 更小)
        [
            LinkRow("SSIS-961", "r1", "ed2k_115_video", ed2k, None, None),
            LinkRow("SSIS-961", "r3", "ed2k_115_video", ed2k, None, None),
            LinkRow("SSIS-961", "r3", "subtitle", "forum-downloads/SSIS-961/r3/a.srt", None, None),
        ]
    )
    group = (await client.get("forum/links")).json()["items"][0]
    video = next(link for link in group["links"] if link["source"] == "ed2k_115_video")
    assert video["resource_id"] == "r3" and video["has_subtitle"] is True
    assert [post["resource_id"] for post in video["also_in"]] == ["r1"]


async def test_priority_always_lists_subtitle_first_when_settings_lack_it(client: AsyncClient) -> None:
    await _configure(client, source_priority=["fichier", "magnet"])
    body = (await client.get("forum/links")).json()
    assert body["priority"][:3] == ["subtitle", "fichier", "magnet"]
    await _configure(client, source_priority=["magnet", "subtitle"])
    assert (await client.get("forum/links")).json()["priority"][:2] == ["magnet", "subtitle"]  # 用户排过就照用户的


async def test_suggested_name_ignores_failed_files_and_strips_part_suffix(
    client: AsyncClient, repo: Repository, seed_library: Repository, tmp_path: Path
) -> None:
    from amane.db.models import MediaFileStatus

    await _seed_subtitle_post(repo, tmp_path)
    await seed_library.create_media_file(
        1, path="/lib/SSIS-961-broken.mp4", number="SSIS-961", status=MediaFileStatus.FAILED
    )
    await seed_library.create_media_file(
        1, path="/lib/SSIS-961-skipped.mp4", number="SSIS-961", status=MediaFileStatus.SKIP
    )
    await seed_library.create_media_file(1, path="/lib/SSIS-961-C-cd1.mp4", number="SSIS-961")
    await seed_library.create_media_file(1, path="/lib/SSIS-961-C-cd2.mp4", number="SSIS-961")
    link = (await client.get("forum/links", params={"source": "subtitle"})).json()["items"][0]["links"][0]
    assert link["suggested_filename"] == "SSIS-961-C.srt"


@pytest.mark.parametrize(
    ("stem", "expected"),
    [
        ("SSIS-961-cd1", "SSIS-961"),
        ("SSIS-961_part2", "SSIS-961"),
        ("SSIS-961 disc 1", "SSIS-961"),
        ("SSIS-cd1", "SSIS"),
        ("MKCD-12", "MKCD-12"),
        ("XPT-05", "XPT-05"),
        ("ABCDISK-3", "ABCDISK-3"),
    ],
)
def test_part_suffix_needs_a_left_boundary(stem: str, expected: str) -> None:
    from amane.db.repos.forum import _strip_part_suffix

    assert _strip_part_suffix(stem) == expected


async def _seed_quality_example(repo: Repository) -> None:
    """用户 12-17 的例子: r1 有外挂字幕但只有 1080P_60FPS; r2 是 4K_60FPS 但没有外挂字幕."""
    now = datetime.now(UTC)
    await repo.forum_resource_save(
        ResourceRow("r1", "SSIS-961", "b2", "外挂字幕", "[SSIS-961] 中文字幕 1080P_60FPS", downloaded_at=now)
    )
    await repo.forum_resource_save(
        ResourceRow("r2", "SSIS-961", "b1", "高清有碼", "[SSIS-961] 4K_60FPS", downloaded_at=now)
    )
    await repo.forum_links_add(
        [
            LinkRow("SSIS-961", "r1", "subtitle", "forum-downloads/SSIS-961/r1/a.srt", None, None),
            LinkRow("SSIS-961", "r1", "magnet", "magnet:?xt=urn:btih:" + "a" * 40, None, None),
            LinkRow("SSIS-961", "r2", "magnet", "magnet:?xt=urn:btih:" + "b" * 40, None, None),
            LinkRow("SSIS-961", "r2", "fichier", "https://1fichier.com/?b", None, None),
        ]
    )


def _shape(body: dict[str, Any]) -> list[tuple[str, str]]:
    return [(link["resource_id"], link["source"]) for link in body["items"][0]["links"]]


async def test_quality_example_default_is_quality_first(client: AsyncClient, repo: Repository) -> None:
    await _seed_quality_example(repo)
    body = (await client.get("forum/links")).json()
    assert body["post_order"] == "quality_first"
    assert _shape(body) == [("r2", "magnet"), ("r2", "fichier"), ("r1", "subtitle"), ("r1", "magnet")]  # 4K 在 1080P 前
    first = (await client.get("forum/links", params={"first_only": True})).json()
    assert _shape(first) == [("r1", "subtitle"), ("r2", "magnet")]  # 字幕文件照留, 其余来源取 4K 帖


async def test_quality_example_subtitle_first(client: AsyncClient, repo: Repository) -> None:
    await _seed_quality_example(repo)
    await _configure(client, post_order="subtitle_first")
    body = (await client.get("forum/links")).json()
    assert body["post_order"] == "subtitle_first"
    assert _shape(body) == [("r1", "subtitle"), ("r1", "magnet"), ("r2", "magnet"), ("r2", "fichier")]
    assert [link["quality"] for link in body["items"][0]["links"]] == [
        "1080p_60fps",
        "1080p_60fps",
        "4k_60fps",
        "4k_60fps",
    ]
    first = (await client.get("forum/links", params={"first_only": True})).json()
    assert _shape(first) == [("r1", "subtitle"), ("r1", "magnet")]  # 默认: 字幕帖里取源


async def test_quality_example_quality_first(client: AsyncClient, repo: Repository) -> None:
    await _seed_quality_example(repo)
    await _configure(client, post_order="quality_first")
    body = (await client.get("forum/links")).json()
    assert body["post_order"] == "quality_first"
    assert _shape(body) == [("r2", "magnet"), ("r2", "fichier"), ("r1", "subtitle"), ("r1", "magnet")]
    first = (await client.get("forum/links", params={"first_only": True})).json()
    # 字幕文件一律保留 (在前), 其余来源取排第一的 4K 帖里的第一个有结果的源
    assert _shape(first) == [("r1", "subtitle"), ("r2", "magnet")]


async def test_quality_priority_setting_reorders_and_is_validated(client: AsyncClient, repo: Repository) -> None:
    await _seed_quality_example(repo)
    await _configure(client, post_order="quality_first", quality_priority=["1080p_60fps", "4k_60fps"])
    body = (await client.get("forum/links")).json()
    assert [link["resource_id"] for link in body["items"][0]["links"]][:2] == [
        "r1",
        "r1",
    ]  # 1080P_60FPS 排在 4K_60FPS 前
    resp = await client.patch("config", json={"forum": {"quality_priority": ["4k", "4k"]}})
    assert resp.status_code == 422


async def test_first_only_falls_through_to_next_post_when_first_has_no_other_source(
    client: AsyncClient, repo: Repository
) -> None:
    now = datetime.now(UTC)
    await repo.forum_resource_save(ResourceRow("r1", "SSIS-961", "b2", "外挂字幕", "4K 只有字幕", downloaded_at=now))
    await repo.forum_resource_save(ResourceRow("r2", "SSIS-961", "b1", "高清有碼", "1080P", downloaded_at=now))
    await repo.forum_links_add(
        [
            LinkRow("SSIS-961", "r1", "subtitle", "forum-downloads/SSIS-961/r1/a.srt", None, None),
            LinkRow("SSIS-961", "r2", "magnet", "magnet:?xt=urn:btih:" + "b" * 40, None, None),
        ]
    )
    await _configure(client, post_order="quality_first")
    first = (await client.get("forum/links", params={"first_only": True})).json()
    assert _shape(first) == [("r1", "subtitle"), ("r2", "magnet")]


@pytest.mark.parametrize("base", ["https://forum.example", "https://forum.example/"])
async def test_open_post_redirects_to_the_original_post(client: AsyncClient, repo: Repository, base: str) -> None:
    """``/forum/resources/{id}/open`` 302 到原帖; ``base_url`` 末尾带不带 ``/`` 结果一样; 列表与状态里不出现论坛地址."""
    await _configure(client, base_url=base)
    await repo.forum_resource_save(
        ResourceRow("r1", "SSIS-961", "b1", "高清有碼", "A", downloaded_at=datetime.now(UTC))
    )
    await repo.forum_links_add([LinkRow("SSIS-961", "r1", "magnet", "magnet:?xt=urn:btih:" + "a" * 40, None, None)])
    resp = await client.get("forum/resources/r1/open", follow_redirects=False)
    assert resp.status_code == 302 and resp.headers["location"] == "https://forum.example/resources/r1"
    assert "forum.example" not in (await client.get("forum/links")).text
    assert "forum.example" not in (await client.get("forum/status")).text


async def test_open_post_404_for_unknown_post_and_409_without_base_url(client: AsyncClient, repo: Repository) -> None:
    await _configure(client, base_url="https://forum.example")
    assert (await client.get("forum/resources/nope/open", follow_redirects=False)).status_code == 404
    await repo.forum_resource_save(
        ResourceRow("r1", "SSIS-961", "b1", "高清有碼", "A", downloaded_at=datetime.now(UTC))
    )
    await _configure(client, base_url="")
    assert (await client.get("forum/resources/r1/open", follow_redirects=False)).status_code == 409


async def test_posts_with_equal_quality_are_ordered_by_their_best_non_subtitle_source(
    client: AsyncClient, repo: Repository
) -> None:
    """有外挂字幕、清晰度都相同的两个帖子: 来源优先级更高的帖子排前面 (哪怕入库更晚)."""
    now = datetime.now(UTC)
    for rid in ("r1", "r2"):
        await repo.forum_resource_save(
            ResourceRow(rid, "SSIS-961", "b1", "高清有碼", "[SSIS-961] 1080P", downloaded_at=now)
        )
    await repo.forum_links_add(
        [
            LinkRow("SSIS-961", "r1", "fichier", "https://1fichier.com/?a", None, None),  # 先入库, 但来源排后
            LinkRow("SSIS-961", "r2", "magnet", "magnet:?xt=urn:btih:" + "c" * 40, None, None),
        ]
    )
    await _configure(client, source_priority=["magnet", "fichier"])
    body = (await client.get("forum/links")).json()
    assert _shape(body) == [("r2", "magnet"), ("r1", "fichier")]
    await _configure(client, source_priority=["fichier", "magnet"])
    body = (await client.get("forum/links")).json()
    assert _shape(body) == [("r1", "fichier"), ("r2", "magnet")]


async def test_request_gap_max_below_min_is_rejected(client: AsyncClient) -> None:
    resp = await client.patch("config", json={"forum": {"request_gap_min_s": 30, "request_gap_max_s": 10}})
    assert resp.status_code == 422


async def _qr_seed(repo: Repository, tmp_path: Path, *, with_magnet: bool = True) -> None:
    import io

    import segno

    now = datetime.now(UTC)
    await repo.forum_resource_save(
        ResourceRow("r1", "SSIS-961", "b1", "高清有碼", "[SSIS-961] 標題", downloaded_at=now)
    )
    folder = tmp_path / "data" / "forum-downloads" / "SSIS-961" / "r1"
    folder.mkdir(parents=True)
    buffer = io.BytesIO()
    segno.make("https://pan.baidu.com/s/1abcDEF?pwd=ab12").save(buffer, kind="png", scale=6, border=4)
    (folder / "qr-1.png").write_bytes(buffer.getvalue())
    (folder / "qr-2.png").write_bytes(b"\x89PNG\r\n\x1a\nxx")
    rows = [
        LinkRow("SSIS-961", "r1", "baidu_qr", "forum-downloads/SSIS-961/r1/qr-1.png", "zz11"),
        LinkRow("SSIS-961", "r1", "baidu_qr", "forum-downloads/SSIS-961/r1/qr-2.png"),
    ]
    if with_magnet:
        rows.append(LinkRow("SSIS-961", "r1", "magnet", "magnet:?xt=urn:btih:" + "c" * 40))
    await repo.forum_links_add(rows)


async def test_links_expose_the_decoded_qr_and_decode_existing_rows_once(
    client: AsyncClient, repo: Repository, tmp_path: Path
) -> None:
    await _qr_seed(repo, tmp_path)
    first = (await client.get("forum/links")).json()["items"][0]["links"]
    qr = [link for link in first if link["source"] == "baidu_qr"]
    assert [(q["decoded_url"], q["decoded_code"], q["extract_code"]) for q in qr] == [
        ("https://pan.baidu.com/s/1abcDEF?pwd=ab12", "ab12", "zz11"),
        (None, None, None),  # 解不出: 照旧只有图片
    ]
    assert next(link for link in first if link["source"] == "magnet")["decoded_url"] is None
    # 补解码结果已写回库: 删掉图片后再读, 结果不变 (解过的不再解)
    for image in (tmp_path / "data" / "forum-downloads" / "SSIS-961" / "r1").iterdir():
        image.unlink()
    again = (await client.get("forum/links")).json()["items"][0]["links"]
    assert [(link["id"], link["decoded_url"]) for link in again] == [
        (link["id"], link["decoded_url"]) for link in first
    ]


async def test_a_decoded_qr_keeps_its_place_in_the_source_order(
    client: AsyncClient, repo: Repository, tmp_path: Path
) -> None:
    """解出链接后仍按 baidu_qr 的位置排, first_only 的来源优先级不变."""
    await _qr_seed(repo, tmp_path)
    await _configure(client, source_priority=["baidu_qr", "magnet"])
    first_only = (await client.get("forum/links", params={"first_only": True})).json()["items"][0]["links"]
    assert [link["source"] for link in first_only] == ["baidu_qr", "baidu_qr"]
    await _configure(client, source_priority=["magnet", "baidu_qr"])
    first_only = (await client.get("forum/links", params={"first_only": True})).json()["items"][0]["links"]
    assert [link["source"] for link in first_only] == ["magnet"]


async def test_a_corrupt_qr_png_never_breaks_the_link_list(
    client: AsyncClient, repo: Repository, tmp_path: Path
) -> None:
    import io

    import segno

    await _qr_seed(repo, tmp_path)
    buffer = io.BytesIO()
    segno.make("https://pan.baidu.com/s/1abc?pwd=ab12").save(buffer, kind="png", scale=6, border=4)
    broken = bytearray(buffer.getvalue())
    broken[36] ^= 0x55
    (tmp_path / "data" / "forum-downloads" / "SSIS-961" / "r1" / "qr-2.png").write_bytes(bytes(broken))
    resp = await client.get("forum/links")
    assert resp.status_code == 200
    links = resp.json()["items"][0]["links"]
    assert {link["source"] for link in links} == {"baidu_qr", "magnet"}  # 同一帖子的磁力还在
    assert sorted(link["decoded_url"] is not None for link in links if link["source"] == "baidu_qr") == [False, True]


async def test_links_merge_across_posts_and_mark_volumes(client: AsyncClient, repo: Repository) -> None:
    now = datetime.now(UTC)
    for rid, board in (("r1", "高清有碼"), ("r2", "板二"), ("r4", "4K")):
        await repo.forum_resource_save(ResourceRow(rid, "SSIS-961", "b", board, f"帖 {rid}", downloaded_at=now))

    def ed2k(name: str, file_hash: str, tail: str = "|/") -> str:
        return f"ed2k://|file|{name}|5|{file_hash * 32}{tail}"

    await repo.forum_links_add(
        [
            LinkRow("SSIS-961", "r1", "ed2k_115_archive", ed2k("A.rar", "A"), None, "pw"),
            LinkRow("SSIS-961", "r2", "ed2k_115_archive", ed2k("a.rar", "a", "|h=XYZ|/"), None, "pw"),
            LinkRow("SSIS-961", "r4", "ed2k_115_archive", ed2k("x.part2.rar", "B"), None, "pw"),
            LinkRow("SSIS-961", "r4", "ed2k_115_archive", ed2k("x.part1.rar", "C"), None, "pw"),
            LinkRow("ABP-001", "r9", "fichier", "https://1fichier.com/?abc", None, None),
        ]
    )
    body = (await client.get("forum/links", params={"limit": 1, "number": "SSIS"})).json()
    links = body["items"][0]["links"]
    assert body["total"] == 1 and body["link_total"] == 3 == len(links)
    merged = next(link for link in links if link["resource_id"] == "r1")
    assert merged["also_in"] == [{"resource_id": "r2", "board_name": "板二", "title": "帖 r2"}]
    assert merged["volume"] is None
    parts = [link["volume"] for link in links if link["resource_id"] == "r4"]
    assert parts == [{"index": i, "total": 2, "missing": [], "guessed": False} for i in (1, 2)]
    # 总条数不受分页影响
    assert (await client.get("forum/links", params={"limit": 1})).json()["link_total"] == 4
    # 库里的记录原样保留
    assert len(await repo.forum_links_of("SSIS-961")) == 4


async def test_link_total_matches_what_the_pages_list(client: AsyncClient, repo: Repository) -> None:
    now = datetime.now(UTC)
    for rid in ("r1", "r2"):
        await repo.forum_resource_save(ResourceRow(rid, "AAA-001", "b", "板", rid, downloaded_at=now))
    part = "ed2k://|file|x.part2.rar|5|" + "A" * 32 + "|/"
    links = [LinkRow("ONE-001", "r1", "fichier", "https://1fichier.com/?one", None, None)]
    for number in ("AAA-001", "BBB-002"):
        for rid in ("r1", "r2"):
            links.append(LinkRow(number, rid, "ed2k_115_archive", part, None, None))
            links.append(LinkRow(number, rid, "magnet", "magnet:?xt=urn:btih:" + number[0] * 40, None, None))
    await repo.forum_links_add(links)
    for first_only in (False, True):
        listed = 0
        for offset in range(3):
            body = (
                await client.get("forum/links", params={"limit": 1, "offset": offset, "first_only": first_only})
            ).json()
            listed += len(body["items"][0]["links"])
        assert body["link_total"] == listed
        assert (await client.get("forum/links", params={"first_only": first_only})).json()["link_total"] == listed
    only = (await client.get("forum/links", params={"source": "magnet", "limit": 1})).json()
    assert only["link_total"] == 2
    one = (await client.get("forum/links", params={"number": "AAA"})).json()["items"][0]["links"]
    volume = next(link["volume"] for link in one if link["volume"])
    assert volume == {"index": 2, "total": 2, "missing": [1], "guessed": False}


async def test_tracking_add_keeps_existing_origin_and_search_record(client: AsyncClient, repo: Repository) -> None:
    """再加一次已在追踪的番号: 来源 / 加入时间 / 上次搜索保留, 只让它立即到期."""
    past = datetime(2026, 1, 1, tzinfo=UTC)
    await repo.forum_tracking_save(
        [
            TrackingRow("SSIS-961", ORIGIN_WANTED, added_at=past, last_searched_at=past, last_result="no_candidates"),
            TrackingRow(
                "ABP-001", ORIGIN_MANUAL, added_at=past, found=True, last_searched_at=past, last_result="found"
            ),
        ]
    )
    added = await client.post("forum/tracking", json={"numbers": ["SSIS-961", "ABP-001"]})
    assert added.status_code == 202, added.text
    rows = await repo.forum_tracking_get_many(["SSIS-961", "ABP-001"])
    wanted, manual = rows["SSIS-961"], rows["ABP-001"]
    assert (wanted.origin, wanted.last_result) == (ORIGIN_WANTED, "no_candidates")
    assert manual.last_result == "found" and not manual.found
    for row in rows.values():
        assert row.added_at is not None and row.added_at.year == 2026 and row.added_at.month == 1
        assert row.last_searched_at is not None and row.next_search_at is not None
