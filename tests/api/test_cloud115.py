"""/api/cloud115/*: 账号密码与扫码登录 (假 115 应答)、状态、文件索引与认领、清单预览、提交任务的前置条件、影片的「115 原档」.

盘点 / 整理本身在 ``tests/cloud115`` 测; 这里只测接线与状态码. 不连真实的 115.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest

from amane.api.routes import cloud115 as routes
from amane.cloud115.api import (
    Cloud115Error,
    Cloud115LoginApp,
    Cloud115QrStatus,
    LoginLost,
    QrToken,
    Rejected,
    Session,
    Throttled,
    TwoStepNeeded,
)
from amane.cloud115.classify import Classifier
from amane.cloud115.scan import Scanner
from amane.cloud115.scope import Scope
from amane.cloud115.session_store import session_path
from amane.config.manager import Cloud115Config
from amane.db.cloud115_models import Cloud115Op, Cloud115OpKind, Cloud115OpReason
from amane.db.models import TaskStatus, TaskType
from amane.handlers.cloud115_stale import STALE_APPLY_ALERT

from ..cloud115.fake import FakeCloud115

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


def _fake_qr(monkeypatch: pytest.MonkeyPatch, states: list[Cloud115QrStatus]) -> list[str]:
    logins: list[str] = []

    async def token(http: object) -> QrToken:
        return QrToken(uid="u1", time=1, sign="s", content="https://115.com/scan/dg-u1")

    async def status(http: object, tok: QrToken) -> Cloud115QrStatus:
        return states.pop(0)

    async def login(http: object, uid: str, app: Cloud115LoginApp, **_: Any) -> Session:
        logins.append(f"{uid}:{app.value}")
        return Session(
            cookies={"UID": "9_T1_x"}, user_id="9", user_name="tester", app=app, logged_in_at=datetime.now(UTC)
        )

    async def image(http: object, uid: str) -> bytes:
        return b"\x89PNG fake"

    monkeypatch.setattr(routes, "qr_token", token)
    monkeypatch.setattr(routes, "qr_status", status)
    monkeypatch.setattr(routes, "qr_login", login)
    monkeypatch.setattr(routes, "qr_image", image)
    return logins


async def test_qr_login_status_and_logout(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    logins = _fake_qr(monkeypatch, [Cloud115QrStatus.SCANNED, Cloud115QrStatus.CONFIRMED])
    status = (await client.get("cloud115/status")).json()
    assert status["login"] is None and status["login_app"] == "tv" and status["scan"] is None

    token = (await client.post("cloud115/login/qrcode")).json()
    assert token["image_url"] == "/api/cloud115/login/qrcode/u1.png"
    image = await client.get("cloud115/login/qrcode/u1.png")
    assert image.status_code == 200 and image.headers["content-type"] == "image/png"
    assert (await client.get("cloud115/login/qrcode/a%2Fb.png")).status_code in (404, 422)

    query = {"uid": "u1", "time": 1, "sign": "s"}
    first = (await client.get("cloud115/login/status", params=query)).json()
    assert first == {"status": "scanned", "login": None}
    second = (await client.get("cloud115/login/status", params=query)).json()
    assert second == {"status": "confirmed", "login": None}  # (Q606) 读请求不登录
    assert logins == [] and (await client.get("cloud115/status")).json()["login"] is None
    confirmed = (await client.post("cloud115/login/qrcode/confirm", json={"uid": "u1"})).json()
    assert confirmed["status"] == "confirmed" and confirmed["login"]["user_name"] == "tester"
    assert logins == ["u1:tv"]
    assert (await client.get("cloud115/status")).json()["login"]["app"] == "tv"

    assert (await client.delete("cloud115/login")).status_code == 204
    assert (await client.get("cloud115/status")).json()["login"] is None
    assert (await client.get("cloud115/account")).status_code == 409

    # 登录位跟着设置走: 改成微信小程序端后再扫码, 绑定到新登录位.
    resp = await client.patch("config", json={"cloud115": {"login_app": "wechatmini"}})
    assert resp.status_code == 200, resp.text
    logins_states = _fake_qr(monkeypatch, [])
    again = (await client.post("cloud115/login/qrcode/confirm", json={"uid": "u1"})).json()
    assert again["login"]["app"] == "wechatmini" and logins_states == ["u1:wechatmini"]


async def test_password_login_with_sms(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    done = Session(
        cookies={"UID": "9_I1_x"},
        user_id="9",
        user_name="tester",
        app=Cloud115LoginApp.TV,
        logged_in_at=datetime.now(UTC),
    )
    outcome: list[Session | Cloud115Error] = []
    sms: list[str] = []

    async def login(cfg: Cloud115Config, data_dir: object) -> Session:
        assert (cfg.login_username, cfg.login_password) == ("FAKE-USER", "FAKE-PASS")
        result = outcome.pop(0)
        if isinstance(result, Cloud115Error):
            raise result
        return result

    async def send(cfg: Cloud115Config, user_id: str) -> None:
        sms.append(user_id)
        if user_id == "0":
            raise Throttled("发送太频繁")

    async def by_sms(cfg: Cloud115Config, data_dir: object, code: str) -> Session:
        if code != "123456":
            raise Rejected("验证码错误", code=40103003)
        return done

    monkeypatch.setattr(routes, "password_login", login)
    monkeypatch.setattr(routes, "send_sms", send)
    monkeypatch.setattr(routes, "sms_login", by_sms)

    for path, body in (("password", None), ("sms", {"code": "123456"})):
        missing = await client.post(f"cloud115/login/{path}", json=body)
        assert missing.status_code == 422 and "还没填" in missing.json()["detail"]
    assert (await client.get("cloud115/status")).json()["password_saved"] is False
    saved = await client.patch(
        "config", json={"cloud115": {"login_username": "FAKE-USER", "login_password": "FAKE-PASS"}}
    )
    assert saved.status_code == 200 and "FAKE-" not in saved.text
    assert (await client.get("cloud115/status")).json()["password_saved"] is True

    failures: list[tuple[Cloud115Error, int, str]] = [
        (Rejected("用户名或密码错误", code=40101009), 422, "用户名或密码错误"),
        (Throttled("IP登录异常"), 502, "IP登录异常"),
        (TwoStepNeeded("两步验证", user_id=None), 502, "没给出发送对象"),
        (TwoStepNeeded("两步验证", user_id="0"), 502, "没发出来"),
    ]
    for error, status, text in failures:
        outcome.append(error)
        failed = await client.post("cloud115/login/password")
        assert failed.status_code == status and text in failed.json()["detail"]
    assert (await client.get("cloud115/status")).json()["login"] is None

    outcome.append(TwoStepNeeded("两步验证", user_id="9"))
    assert (await client.post("cloud115/login/password")).json() == {"state": "sms_sent", "login": None}
    assert sms == ["0", "9"]
    for code, status in (("12", 422), ("abcdef", 422), ("654321", 422), ("123456", 200)):
        assert (await client.post("cloud115/login/sms", json={"code": code})).status_code == status, code
    assert (await client.get("cloud115/status")).json()["login"]["user_name"] == "tester"

    assert (await client.delete("cloud115/login")).status_code == 204
    outcome.append(done)
    again = (await client.post("cloud115/login/password")).json()
    assert again["state"] == "done" and again["login"]["user_id"] == "9"


async def test_submit_requires_login_and_finished_scan(
    client: AsyncClient, repo: Repository, stop_worker: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    unset = await client.post("cloud115/scan", json={"restart": True})
    assert unset.status_code == 422 and "还没选要整理的文件夹" in unset.json()["detail"]
    assert (
        await client.patch("config", json={"cloud115": {"include_paths": ["/下载"], "archive_mode": "move"}})
    ).status_code == 200
    assert (await client.post("cloud115/scan", json={})).status_code == 409
    _fake_qr(monkeypatch, [Cloud115QrStatus.CONFIRMED])
    await client.post("cloud115/login/qrcode/confirm", json={"uid": "u1"})

    assert (await client.post("cloud115/apply", json={"kinds": ["junk"], "seen": {"junk": ""}})).status_code == 409
    assert (await client.post("cloud115/apply", json={"kinds": []})).status_code == 422
    assert (await client.post("cloud115/batches/3/undo")).status_code == 404

    submitted = await client.post("cloud115/scan", json={})
    assert submitted.status_code == 202
    task = await repo.get_task(submitted.json()["task_id"])
    assert task is not None and task.type == TaskType.CLOUD115_SCAN
    again = await client.post("cloud115/scan", json={})
    assert again.status_code == 409 and "排队或运行" in again.json()["detail"]
    assert (await client.get("cloud115/status")).json()["scanning"] is True


async def test_scan_can_be_paused_abandoned_and_restarted(
    client: AsyncClient, repo: Repository, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scan_info() -> dict[str, object]:
        status = (await client.get("cloud115/status")).json()
        return {"scanning": status["scanning"], **{k: status["scan"][k] for k in ("id", "stopped", "finished_at")}}

    assert (
        await client.patch("config", json={"cloud115": {"include_paths": ["/下载"], "archive_mode": "move"}})
    ).status_code == 200
    await app.state.runtime.stop_workers(closing=False)  # 改设置会重建并启动 worker: 改完再停, 免得它先认领了任务
    _fake_qr(monkeypatch, [Cloud115QrStatus.CONFIRMED])
    await client.post("cloud115/login/qrcode/confirm", json={"uid": "u1"})
    # 什么都没有时暂停、中止都不出错, 也不留下记录.
    for abandon in (False, True):
        assert (await client.post("cloud115/scan/stop", json={"abandon": abandon})).status_code == 204
    assert (await client.get("cloud115/status")).json()["scan"] is None

    # 列到一半: 任务在跑, 盘点没做完.
    first = (await client.post("cloud115/scan", json={})).json()["task_id"]
    assert (await repo.claim_next_task()) is not None
    scan = await repo.cloud115_open_scan()
    assert (await client.post("cloud115/scan/stop", json={})).status_code == 204
    assert await scan_info() == {"scanning": False, "id": scan.id, "stopped": "paused", "finished_at": None}
    task = await repo.get_task(first)
    assert task is not None and task.status == TaskStatus.FAILED
    assert (await client.post("cloud115/apply", json={"kinds": ["junk"], "seen": {"junk": ""}})).status_code == 409
    # 暂停后接着列的是同一次.
    assert (await client.post("cloud115/scan", json={})).status_code == 202
    assert (await repo.cloud115_open_scan()).id == scan.id

    # 在跑时直接「从头盘点」: 停掉在跑的, 丢下那次的进度; 新任务不带「从头」, 被程序重启打断再跑也接着列.
    restarted = await client.post("cloud115/scan", json={"restart": True})
    assert restarted.status_code == 202
    task = await repo.get_task(restarted.json()["task_id"])
    assert task is not None and task.status == TaskStatus.QUEUED and not task.payload
    fresh = await repo.cloud115_open_scan()
    assert fresh.id != scan.id and (await repo.cloud115_open_scan()).id == fresh.id

    # 中止不算做完: 不能整理, 下次新开一次.
    assert (await client.post("cloud115/scan/stop", json={"abandon": True})).status_code == 204
    info = await scan_info()
    assert (info["scanning"], info["id"], info["stopped"]) == (False, fresh.id, "abandoned")
    assert (await client.get("cloud115/status")).json()["last_finished_scan_at"] is None
    assert (await client.post("cloud115/apply", json={"kinds": ["junk"], "seen": {"junk": ""}})).status_code == 409
    # 已经中止的再点暂停, 不会变回「没做完」.
    assert (await client.post("cloud115/scan/stop", json={})).status_code == 204
    assert (await scan_info())["stopped"] == "abandoned"
    assert (await repo.cloud115_open_scan()).id != fresh.id


async def test_files_annotations_plan_and_movie_originals(client: AsyncClient, repo: Repository, app: FastAPI) -> None:
    fake = FakeCloud115()
    fake.add("/下载/SSIS-001/SSIS-001.mp4", size=10, sha1="A" * 40)
    fake.add("/下载/SSIS-001/最新地址.url", size=1)
    fake.add("/下载/杂/vid.mp4", size=10, sha1="B" * 40)
    fake.add("/下载/不要/SSIS-002.mp4", size=10, sha1="C" * 40)
    meta = await repo.upsert_metadata("SSIS-001")

    assert (await client.get("cloud115/plan")).json()["ready"] is False
    movie = (await client.get(f"cloud115/movie/{meta.id}")).json()
    assert movie == {"number": "SSIS-001", "logged_in": False, "scanned": False, "files": []}

    chosen = {
        "include_paths": ["/下载", "/没有"],
        "exclude_paths": ["/下载/不要"],
        "trusted_paths": ["/下载/SSIS-001"],
        "folder_rules": [{"path": "/下载", "version": "DMM"}],
        "junk_keyword_max_mb": 0,
        "archive_mode": "move",
    }
    assert (await client.patch("config", json={"cloud115": chosen})).status_code == 200
    before = (await client.get("cloud115/status")).json()
    assert (before["unlisted_paths"], before["exclude_paths"]) == (["/下载", "/没有"], ["/下载/不要"])
    cfg = Cloud115Config.model_validate(chosen)
    await Scanner(fake, repo, Classifier.from_config(cfg), scope=Scope.from_config(cfg), page_size=100).run()

    files = (await client.get("cloud115/files", params={"category": "video"})).json()
    assert files["total"] == 2
    by_name = {item["name"]: item for item in files["items"]}
    assert by_name["SSIS-001.mp4"]["metadata_ids"] == [meta.id]
    assert (by_name["SSIS-001.mp4"]["verified"], by_name["vid.mp4"]["verified"]) == (True, False)
    assert by_name["SSIS-001.mp4"]["folder_url"].startswith("https://115.com/?cid=")
    unknown = (await client.get("cloud115/files", params={"unrecognized": True})).json()
    assert [item["name"] for item in unknown["items"]] == ["vid.mp4"]
    assert (await client.get("cloud115/files", params={"category": "nope"})).status_code == 422

    vid = by_name["vid.mp4"]["id"]
    for body, status in (
        ({"manual_number": "abp-123"}, 200),
        ({"manual_number": "--"}, 422),
        ({"manual_number": "x", "clear_manual": True}, 422),
        ({"manual_number": "x" * 65}, 422),
    ):
        assert (await client.patch(f"cloud115/files/{vid}", json=body)).status_code == status, body
    assert (await client.patch("cloud115/files/missing", json={"hold": True})).status_code == 404
    claimed = (await client.get("cloud115/files", params={"number": "ABP-123"})).json()["items"]
    assert [(item["number"], item["recognized"], item["manual"]) for item in claimed] == [("ABP-123", None, True)]
    assert (vid_item := claimed[0])["verified"] and vid_item["id"] == vid

    plan = (await client.get("cloud115/plan", params={"view": "organize_other"})).json()
    assert plan["ready"] and plan["counts"]["junk"] == 1 and plan["counts"]["organize_library"] == 1
    assert [item["target_path"] for item in plan["items"]] == ["/Amane/未分类/ABP/ABP-123/DMM-原版/ABP-123 vid.mp4"]
    junk = (await client.get("cloud115/plan", params={"view": "junk"})).json()
    assert (junk["items"][0]["reason"], junk["items"][0]["rule_value"]) == ("junk_extension", ".url")

    movie = (await client.get(f"cloud115/movie/{meta.id}")).json()
    assert movie["scanned"] and [item["path"] for item in movie["files"]] == ["/下载/SSIS-001/SSIS-001.mp4"]
    assert (await client.get("cloud115/movie/999999")).status_code == 404

    # 加入下载前的提示: 写法不同也认得, 没有的不列, 带上是否核实过.
    found = (await client.post("cloud115/originals", json={"numbers": ["ssis001", "ABP-123", "ABP-999"]})).json()
    assert [(item["number"], [(f["path"], f["verified"]) for f in item["files"]]) for item in found] == [
        ("ssis001", [("/下载/SSIS-001/SSIS-001.mp4", True)]),
        ("ABP-123", [("/下载/杂/vid.mp4", True)]),
    ]
    for numbers in ([], ["X-1"] * 201):
        assert (await client.post("cloud115/originals", json={"numbers": numbers})).status_code == 422

    status = (await client.get("cloud115/status")).json()
    assert (status["include_paths"], status["unlisted_paths"]) == (["/下载", "/没有"], ["/没有"])
    assert (status["videos_recognized"], status["videos_in_library"], status["library_films_with_original"]) == (
        2,
        1,
        1,
    )
    assert status["categories"]["junk"]["count"] == 1
    assert (await client.get("cloud115/batches")).json() == {"items": [], "total": 0}


async def test_sources_are_reviewed_by_folder_and_picked_per_file(client: AsyncClient, repo: Repository) -> None:
    fake = FakeCloud115()
    fake.add("/片/原版 - DMM/SSIS-001.mp4", size=10, sha1="A" * 40)
    fake.add("/片/某系列/SSIS-002.mp4", size=10, sha1="B" * 40)
    fake.add("/片/某系列/SSIS-003.mp4", size=10, sha1="C" * 40)
    chosen = {"include_paths": ["/片"], "trusted_paths": ["/片"], "archive_mode": "move"}
    assert (await client.patch("config", json={"cloud115": chosen})).status_code == 200
    empty = (await client.get("cloud115/sources")).json()
    assert (empty["ready"], empty["folders"]) == (False, []) and {"name": "DMM", "folder": "DMM-原版"} in empty[
        "choices"
    ]
    cfg = Cloud115Config.model_validate(chosen)
    await Scanner(fake, repo, Classifier.from_config(cfg), scope=Scope.from_config(cfg), page_size=100).run()

    async def sources(**params: str | bool) -> dict[str, Any]:
        response = await client.get("cloud115/sources", params=params)
        assert response.status_code == 200, response.text
        return response.json()

    top = await sources()
    assert (top["undecided"], [(f["path"], f["files"], f["undecided"]) for f in top["folders"]]) == (2, [("/片", 3, 2)])
    below = await sources(parent="/片", undecided_only=True)
    assert [(f["name"], f["versions"], f["rule"]) for f in below["folders"]] == [("某系列", {}, None)]
    review = (await client.get("cloud115/plan", params={"view": "review"})).json()
    assert (review["counts"]["review"], review["counts"]["approved"]) == (2, 0)
    assert {item["target_path"] for item in review["items"]} == {
        f"/Amane/待审核/片/某系列/{number}.mp4" for number in ("SSIS-002", "SSIS-003")
    }
    assert (await client.get("cloud115/plan", params={"view": "undecided"})).status_code == 422

    # 单个文件选来源, 其余由文件夹定.
    file_id = next(item["file"]["id"] for item in review["items"] if item["file"]["name"] == "SSIS-002.mp4")
    for version, status in (("没登记的", 422), ("x" * 101, 422), ("MGSTAGE-月额", 200)):
        assert (await client.patch(f"cloud115/files/{file_id}", json={"version": version})).status_code == status
    rule = {"path": "/片/某系列", "version": "R18", "transcoded": True}
    assert (await client.patch("config", json={"cloud115": {"folder_rules": [rule]}})).status_code == 200
    series = (await sources(parent="/片"))["folders"][1]
    assert (series["versions"], series["rule"]) == ({"MGSTAGE-月额-NAS版": 1, "R18-NAS版": 1}, rule)
    cleared = (await client.patch(f"cloud115/files/{file_id}", json={"version": ""})).json()
    assert (cleared["version"], cleared["picked_version"], cleared["origin"]) == ("R18-NAS版", None, None)


async def test_partial_scan_needs_a_finished_one(
    client: AsyncClient, repo: Repository, stop_worker: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert (
        await client.patch("config", json={"cloud115": {"include_paths": ["/下载"], "archive_mode": "move"}})
    ).status_code == 200
    assert (await client.post("cloud115/scan", json={"only_new": True})).status_code == 409
    _fake_qr(monkeypatch, [Cloud115QrStatus.CONFIRMED])
    await client.post("cloud115/login/qrcode/confirm", json={"uid": "u1"})
    for body, status, text in (
        ({"only_new": True}, 409, "还没做完"),
        ({"path": "/下载/甲"}, 409, "还没做完"),
        ({"path": "/别处"}, 422, "不在整理范围"),
        ({"path": "/下载", "restart": True}, 422, "只能选一种"),
    ):
        response = await client.post("cloud115/scan", json=body)
        assert response.status_code == status and text in response.text, body
    done = await repo.cloud115_open_scan()
    assert done.id is not None
    await repo.cloud115_finish_scan(done.id, "x")
    assert (await client.post("cloud115/scan", json={"path": "/下载/甲"})).status_code == 202
    fresh = await repo.cloud115_open_scan()
    assert fresh.id == done.id + 1


async def test_folders_lists_subfolders_live(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeCloud115()
    fake.add("/云下载/电影/a.mp4", size=1)
    fake.add("/云下载/音乐/")
    fake.add("/说明.txt", size=1)
    assert (await client.get("cloud115/folders")).status_code == 409
    _fake_qr(monkeypatch, [Cloud115QrStatus.CONFIRMED])
    await client.post("cloud115/login/qrcode/confirm", json={"uid": "u1"})
    monkeypatch.setattr(routes, "build_web_api", lambda *_, **__: fake)

    top = (await client.get("cloud115/folders")).json()
    assert [(item["name"], item["path"]) for item in top] == [("云下载", "/云下载")]
    below = await client.get("cloud115/folders", params={"parent_id": top[0]["id"], "parent_path": top[0]["path"]})
    assert [item["path"] for item in below.json()] == ["/云下载/电影", "/云下载/音乐"]
    assert (await client.get("cloud115/folders", params={"parent_id": "a/b"})).status_code == 422
    fake.fail["list_page"] = Throttled("操作太频繁", code=990009)
    failed = await client.get("cloud115/folders")
    assert failed.status_code == 502 and "操作太频繁" in failed.json()["detail"]


async def test_status_requests_are_computed_one_at_a_time(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """整机变慢时页面定时重取的状态请求会同时来好几个: 不各算一遍."""
    original, active, runs = routes._status, 0, []

    async def counted(repo: Repository, config: Any, runtime: Any) -> Any:
        nonlocal active
        active += 1
        runs.append(active)
        await asyncio.sleep(0.05)
        try:
            return await original(repo, config, runtime)
        finally:
            active -= 1

    monkeypatch.setattr(routes, "_status", counted)
    answers = await asyncio.gather(*(client.get("cloud115/status") for _ in range(8)))
    assert [r.status_code for r in answers] == [200] * 8
    assert max(runs) == 1 and len(runs) <= 2


async def test_batches_are_paged(client: AsyncClient, repo: Repository) -> None:
    for batch in (1, 2, 3):
        for _ in range(batch):
            await repo.cloud115_add_op(
                Cloud115Op(
                    batch=batch,
                    kind=Cloud115OpKind.MOVE,
                    reason=Cloud115OpReason.JUNK,
                    file_id="f",
                    path_before="/a",
                )
            )

    async def page(**params: int) -> tuple[list[int], int]:
        response = await client.get("cloud115/batches", params=params)
        assert response.status_code == 200, response.text
        return [item["batch"] for item in response.json()["items"]], response.json()["total"]

    assert await page() == ([3, 2, 1], 3)
    assert await page(limit=2) == ([3, 2], 3)
    assert await page(limit=2, offset=2) == ([1], 3)
    detail = (await client.get("cloud115/batches/1")).json()
    assert (detail["batch"], len(detail["ops"])) == (1, 1)
    assert (await client.get("cloud115/batches/9")).status_code == 404


async def test_apply_takes_only_the_list_the_user_saw(
    client: AsyncClient, repo: Repository, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeCloud115()
    fake.add("/下载/SSIS-001/SSIS-001.mp4", size=10, sha1="A" * 40)
    fake.add("/下载/SSIS-001/最新地址.url", size=1)
    chosen = {
        "include_paths": ["/下载"],
        "trusted_paths": ["/下载"],
        "junk_keyword_max_mb": 0,
        "archive_mode": "move",
    }
    assert (await client.patch("config", json={"cloud115": chosen})).status_code == 200
    await app.state.runtime.stop_workers(closing=False)
    _fake_qr(monkeypatch, [Cloud115QrStatus.CONFIRMED])
    await client.post("cloud115/login/qrcode/confirm", json={"uid": "u1"})
    cfg = Cloud115Config.model_validate(chosen)

    async def scan() -> None:
        await Scanner(fake, repo, Classifier.from_config(cfg), scope=Scope.from_config(cfg), page_size=100).run()

    await scan()
    shown = (await client.get("cloud115/plan")).json()["digests"]
    missing = await client.post("cloud115/apply", json={"kinds": ["junk"], "seen": {}})
    assert (
        missing.status_code == 422
        and (await client.post("cloud115/apply", json={"kinds": ["junk"]})).status_code == 422
    )

    fake.add("/下载/SSIS-001/发布页.url", size=1)
    await scan()
    stale = await client.post("cloud115/apply", json={"kinds": ["junk"], "seen": shown})
    assert stale.status_code == 409 and "看过清单" in stale.json()["detail"]

    fresh = (await client.get("cloud115/plan")).json()["digests"]
    # 只有没选的类别变了: 照常提交.
    fake.add("/下载/SSIS-002/SSIS-002.mp4", size=11, sha1="B" * 40)
    await scan()
    assert (await client.get("cloud115/plan")).json()["digests"] != fresh
    app.state.runtime.alerts.raise_alert(STALE_APPLY_ALERT, STALE_APPLY_ALERT, "warning", count="1")
    submitted = await client.post("cloud115/apply", json={"kinds": ["junk"], "seen": fresh})
    assert submitted.status_code == 202
    assert STALE_APPLY_ALERT not in {alert.key for alert in app.state.runtime.alerts.items()}  # R-94: 提交后撤掉
    task = await repo.get_task(submitted.json()["task_id"])
    assert task is not None and len(task.payload["seen"]) == 2


async def test_confirmed_qr_code_does_not_log_in_by_reading(
    client: AsyncClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(Q606) GET 不写 session.json; 跨站的登录请求被来源检查拒绝; 本页发的进修改记录."""
    logins = _fake_qr(monkeypatch, [Cloud115QrStatus.CONFIRMED])
    saved = session_path(app.state.runtime.config.cold.data_dir)
    query = {"uid": "u1", "time": 1, "sign": "s"}
    assert (await client.get("cloud115/login/status", params=query)).json()["status"] == "confirmed"
    assert logins == [] and not saved.exists()

    for path in ("cloud115/login/qrcode/confirm", "cloud115/login/check"):
        cross = await client.post(path, json={"uid": "u1"}, headers={"sec-fetch-site": "cross-site"})
        assert cross.status_code == 403, (path, cross.text)
    assert logins == [] and not saved.exists()

    own = await client.post("cloud115/login/qrcode/confirm", json={"uid": "u1"})
    assert own.status_code == 200 and saved.exists()
    logged = [item["path"] for item in (await client.get("operation-log")).json()["items"]]
    assert "/api/cloud115/login/qrcode/confirm" in logged


async def test_reading_a_lost_login_keeps_the_session(
    client: AsyncClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(Q606) 读请求遇到登录失效: 只报 409, 不删会话、不自动重新登录; 检查登录 (写请求) 才处理."""
    _fake_qr(monkeypatch, [])
    await client.post("cloud115/login/qrcode/confirm", json={"uid": "u1"})
    saved = session_path(app.state.runtime.config.cold.data_dir)
    before = saved.read_bytes()
    relogins: list[bool] = []

    class Lost:
        async def account(self) -> object:
            raise LoginLost("登录超时")

        async def list_page(self, *_: Any, **__: Any) -> object:
            raise LoginLost("登录超时")

        async def close(self) -> None:
            pass

    def build(*_: object, auto_relogin: bool = True, **__: object) -> Lost:
        relogins.append(auto_relogin)
        return Lost()

    monkeypatch.setattr(routes, "build_web_api", build)
    for path in ("cloud115/account", "cloud115/folders"):
        answer = await client.get(path)
        assert answer.status_code == 409 and "登录已失效" in answer.json()["detail"], answer.text
        assert saved.read_bytes() == before
    assert relogins == [False, False]

    cross = await client.post("cloud115/login/check", headers={"sec-fetch-site": "cross-site"})
    assert cross.status_code == 403 and saved.read_bytes() == before
    checked = await client.post("cloud115/login/check")
    assert checked.status_code == 409 and not saved.exists()
    assert relogins == [False, False, True]
