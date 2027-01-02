"""/api/cloud115/repack/*: 开关与不能开始的原因、清单筛选与导出、问题的处理、撤销、试传.

逐份流程与后台运行在 ``tests/cloud115/repack`` 测; 这里只测接线与状态码. 不连真实的 115.
"""

from __future__ import annotations

import csv
import io
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio
from structlog.testing import capture_logs

from amane.cloud115.api import Cloud115LoginApp, Session, Throttled
from amane.cloud115.classify import Classifier
from amane.cloud115.repack.service import RepackService
from amane.cloud115.repack.table import refresh_originals
from amane.cloud115.scan import Scanner
from amane.cloud115.scope import Scope
from amane.cloud115.session_store import save_session
from amane.cloud115.transfer.check import CheckStep
from amane.db.cloud115_models import (
    Cloud115KeyHold,
    Cloud115Op,
    Cloud115OriginalProblem,
    Cloud115OriginalStatus,
    Cloud115OriginalStep,
)
from amane.db.models import TaskType
from tests.api.conftest import as_script

from ..cloud115.fake import FakeCloud115
from ..cloud115.repack.bench import CONFIG, KEY

if TYPE_CHECKING:
    from pathlib import Path

    from fastapi import FastAPI
    from httpx2 import AsyncClient

    from amane.db.cloud115_models import Cloud115Original
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")

URL = "cloud115/repack"


class Desk:
    """盘点过四份原档的程序; 后台服务不自己跑, 只看接口对它做了什么."""

    def __init__(self, app: FastAPI, client: AsyncClient, repo: Repository, rar: str) -> None:
        self.client = client
        self.repo = repo
        self.config = app.state.runtime.config
        self.data_dir: Path = self.config.cold.data_dir
        self.config.hot.cloud115 = CONFIG
        self.config.hot.discard = self.config.hot.discard.model_copy(
            update={"rar_path": rar, "password": KEY.password, "keys": [KEY]}
        )
        self.checks: list[Path] = []
        self.check_error: Exception | None = None

        async def check(
            _s: object, _c: object, _d: object, workdir: Path, _line: object, on_step: Any, _repo: object
        ) -> None:
            self.checks.append(workdir)
            on_step(CheckStep("速度", True, "上传 9 MB/s"))
            if self.check_error is not None:
                raise self.check_error

        self.service = RepackService(repo, lambda: self.config.hot, self.data_dir, check=check)
        app.state.runtime.cloud115_repack = self.service

    async def scan(self) -> None:
        cloud = FakeCloud115()
        cloud.add("/片/甲/ABC-001.rar", size=10, sha1="A1")
        cloud.add("/片/甲/ABC-002.rar", size=20, sha1="A2")
        cloud.add("/片/乙/ABC-003.mp4", size=300 * 1024**2, sha1="A3")
        cloud.add("/片/乙/=看不出.rar", size=40, sha1="A4")
        scanner = Scanner(
            cloud, self.repo, Classifier.from_config(CONFIG), scope=Scope.from_config(CONFIG), page_size=100
        )
        assert (await scanner.run()).finished
        await refresh_originals(self.repo, CONFIG)

    def log_in(self) -> None:
        save_session(self.data_dir, Session({"UID": "1"}, "1", None, Cloud115LoginApp.TV, datetime.now(UTC)))

    async def row(self, number: str | None) -> Cloud115Original:
        rows = await self.repo.cloud115_next_originals(100)
        found = next((row for row in rows if row.number == number), None)
        if found is not None:
            return found
        page = (await self.client.get(f"{URL}/originals")).json()
        [item] = [item for item in page["items"] if item["number"] == number]
        row = await self.repo.cloud115_original(item["id"])
        assert row is not None
        return row

    async def spoil(self, number: str, problem: Cloud115OriginalProblem) -> int:
        row = await self.row(number)
        assert row.id is not None
        await self.repo.cloud115_change_original(row.id, status=Cloud115OriginalStatus.PROBLEM, problem=problem)
        return row.id


@pytest_asyncio.fixture
async def desk(app: FastAPI, client: AsyncClient, repo: Repository, fake_rar: str) -> Desk:
    desk = Desk(app, client, repo, fake_rar)
    await desk.scan()
    return desk


async def test_blocked_until_ready(desk: Desk) -> None:
    """缺什么说什么, 补上一样换下一样; 都有了才能开始."""

    async def blocked() -> str:
        status = (await desk.client.get(f"{URL}/status")).json()
        refused = await desk.client.post(f"{URL}/start", json={})
        assert refused.status_code == 409 and refused.json()["detail"] == status["blocker"]["text"]
        return status["blocker"]["reason"]

    discard = desk.config.hot.discard
    desk.config.hot.discard = discard.model_copy(update={"password": ""})
    assert await blocked() == "not_logged_in"
    desk.log_in()
    assert await blocked() == "no_password"
    desk.config.hot.discard = discard

    assert (await desk.client.get(f"{URL}/status")).json()["blocker"] is None
    assert (await desk.client.post(f"{URL}/start", json={"trial": 3})).status_code == 204
    status = (await desk.client.get(f"{URL}/status")).json()
    assert (status["running"], status["trial_left"], status["blocker"]) == (True, 3, None)
    assert (await desk.client.post(f"{URL}/pause")).status_code == 204
    assert not (await desk.client.get(f"{URL}/status")).json()["running"]


@pytest.mark.parametrize("trial", [0, -1, 101, "x"])
async def test_bad_trial(desk: Desk, trial: object) -> None:
    assert (await desk.client.post(f"{URL}/start", json={"trial": trial})).status_code == 422


async def test_start_needs_a_scan(client: AsyncClient) -> None:
    refused = await client.post(f"{URL}/start", json={})
    assert refused.status_code == 409 and "盘点" in refused.json()["detail"]


async def test_abort_starts_over(desk: Desk) -> None:
    row = await desk.row("ABC-001")
    assert row.id is not None
    await desk.repo.cloud115_change_original(
        row.id, status=Cloud115OriginalStatus.WORKING, step=Cloud115OriginalStep.UNPACKED
    )
    work = desk.data_dir / "amane-repack"
    await desk.repo.cloud115_set_repack_folder(str(work))  # 跑过一轮就会记下
    leftover = work / str(row.id) / "x.rar"
    leftover.parent.mkdir(parents=True)
    leftover.write_bytes(b"x")
    assert (await desk.client.post(f"{URL}/abort")).status_code == 204
    again = await desk.row("ABC-001")
    assert (again.status, again.step) == (
        Cloud115OriginalStatus.PENDING,
        Cloud115OriginalStep.NEW,
    ) and not leftover.exists()


async def test_list_filters_and_status(desk: Desk) -> None:
    async def names(**params: str) -> list[str | None]:
        page = (await desk.client.get(f"{URL}/originals", params=params)).json()
        assert page["total"] == len(page["items"])
        return [item["number"] for item in page["items"]]

    assert await names() == [None, "ABC-001", "ABC-002", "ABC-003"]
    assert await names(text="abc-00") == ["ABC-001", "ABC-002", "ABC-003"]
    assert await names(text="/乙/", status="pending") == ["ABC-003"]
    assert await names(problem="no_number") == [None]
    assert (await desk.client.get(f"{URL}/originals", params={"status": "x"})).status_code == 422

    status = (await desk.client.get(f"{URL}/status")).json()
    assert status["counts"] == {"pending": 3, "problem": 1} and status["problems"] == {"no_number": 1}
    assert status["sizes"]["problem"] == 40 and status["daily_limit"] == 0


async def test_detail(desk: Desk) -> None:
    row = await desk.row("ABC-001")
    content = {"name": "a.mp4", "size": 1, "sha1": "S", "md5": "m"}
    await desk.repo.cloud115_change_original(row.id or 0, contents=[content])
    detail = (await desk.client.get(f"{URL}/originals/{row.id}")).json()
    assert (detail["folder"], detail["version"], detail["old_sha1"]) == ("/片/甲", "DMM-原版", "A1")
    assert detail["contents"][0]["md5"] == "m" and not detail["can_undo"]
    assert (await desk.client.get(f"{URL}/originals/9999")).status_code == 404


async def test_csv(desk: Desk) -> None:
    response = await desk.client.get(f"{URL}/originals.csv", params={"text": "/片"})
    assert response.headers["content-type"].startswith("text/csv") and response.text.startswith("\ufeff")
    rows = list(csv.DictReader(io.StringIO(response.text.removeprefix("\ufeff"))))
    assert [row["number"] for row in rows] == ["", "ABC-001", "ABC-002", "ABC-003"]
    row = await desk.row("ABC-001")
    await desk.repo.cloud115_change_original(row.id or 0, detail="=1+1")
    text = (await desk.client.get(f"{URL}/originals.csv", params={"text": "abc-001"})).text
    assert "'=1+1" in text  # 表格软件不会当公式算


async def test_retry_and_accept(desk: Desk) -> None:
    """「照样做」只对看过就能做的问题有效, 别的不会被放过去."""
    short = await desk.spoil("ABC-001", Cloud115OriginalProblem.DURATION_MISMATCH)
    broken = await desk.spoil("ABC-002", Cloud115OriginalProblem.BAD_ARCHIVE)
    items = (await desk.client.get(f"{URL}/originals", params={"status": "problem"})).json()["items"]
    assert {item["number"]: item["can_accept"] for item in items} == {None: False, "ABC-001": True, "ABC-002": False}

    with capture_logs() as logs:
        changed = await desk.client.post(f"{URL}/originals/retry", json={"ids": [short, broken], "accept": True})
    assert changed.json() == {"changed": 1}
    [line] = [r for r in logs if r["event"] == "cloud115 originals reset"]
    assert line["previous"] == [f"{short}:problem:duration_mismatch"] and line["count"] == 1
    row, other = await desk.repo.cloud115_original(short), await desk.repo.cloud115_original(broken)
    assert row is not None and (row.status, row.accepted) == (Cloud115OriginalStatus.PENDING, ["duration_mismatch"])
    assert other is not None and (other.status, other.accepted) == (Cloud115OriginalStatus.PROBLEM, [])

    status = (await desk.client.get(f"{URL}/status")).json()
    stale = await desk.client.post(f"{URL}/originals/retry", json={"problem": "bad_archive", "seen": "old"})
    assert stale.status_code == 409
    seen = status["problems_seen"]["bad_archive"]
    changed = await desk.client.post(f"{URL}/originals/retry", json={"problem": "bad_archive", "seen": seen})
    assert changed.json() == {"changed": 1}
    assert (await desk.client.post(f"{URL}/originals/retry", json={"ids": [9999]})).json() == {"changed": 0}


@pytest.mark.parametrize("body", [{}, {"ids": []}, {"ids": [1], "problem": "no_video"}, {"problem": "x"}])
async def test_bad_retry(desk: Desk, body: dict[str, object]) -> None:
    assert (await desk.client.post(f"{URL}/originals/retry", json=body)).status_code == 422


async def test_ignore_then_retry(desk: Desk) -> None:
    broken = await desk.spoil("ABC-002", Cloud115OriginalProblem.BAD_ARCHIVE)
    assert (await desk.client.post(f"{URL}/originals/ignore", json={"ids": [broken]})).json() == {"changed": 1}
    await desk.service.refresh()
    row = await desk.repo.cloud115_original(broken)
    assert row is not None and row.status == Cloud115OriginalStatus.IGNORED
    assert (await desk.client.post(f"{URL}/originals/retry", json={"ids": [broken]})).json() == {"changed": 1}


async def test_fill_in_number(desk: Desk) -> None:
    unknown = await desk.row(None)
    url = f"{URL}/originals/{unknown.id}/number"
    fixed = await desk.client.put(url, json={"number": "abc-004"})
    assert fixed.status_code == 200
    assert (fixed.json()["number"], fixed.json()["status"]) == ("ABC-004", "pending") and fixed.json()["number_picked"]

    mismatch = await desk.spoil("ABC-001", Cloud115OriginalProblem.NUMBER_MISMATCH)
    same = await desk.client.put(f"{URL}/originals/{mismatch}/number", json={"number": "ABC-001"})
    assert (same.json()["status"], same.json()["number_picked"]) == ("pending", True)

    assert (await desk.client.put(url, json={"number": "---"})).status_code == 422
    assert (await desk.client.put(url, json={"number": ""})).status_code == 422
    assert (await desk.client.put(f"{URL}/originals/9999/number", json={"number": "A-1"})).status_code == 404
    await desk.repo.cloud115_change_original(unknown.id or 0, status=Cloud115OriginalStatus.WORKING)
    assert (await desk.client.put(url, json={"number": "ABC-005"})).status_code == 409


async def test_undo_is_submitted_as_a_task(desk: Desk) -> None:
    desk.log_in()
    row = await desk.row("ABC-001")
    assert row.id is not None
    assert (await desk.client.post(f"{URL}/originals/{row.id}/undo")).status_code == 409
    await desk.repo.cloud115_change_original(row.id, status=Cloud115OriginalStatus.VERIFIED)
    async with desk.repo._session() as session:
        session.add(Cloud115Op(batch=-row.id, kind="delete", reason="repack", file_id="x"))
        await session.commit()
    desk.config.hot.worker.held_types = [TaskType.CLOUD115_APPLY]
    submitted = await desk.client.post(f"{URL}/originals/{row.id}/undo")
    assert submitted.status_code == 202
    task = await desk.repo.get_task(submitted.json()["task_id"])
    assert task is not None and task.payload["undo_batch"] == -row.id
    assert (await desk.client.get("cloud115/batches")).json() == {"items": [], "total": 0}  # 换包不混进整理批次


async def test_transfer_check(desk: Desk) -> None:
    assert (await desk.client.post(f"{URL}/check")).status_code == 409  # 没登录
    desk.log_in()
    for error, text in ((None, None), (Throttled("太频繁"), "太频繁"), (ValueError("坏了"), "ValueError: 坏了")):
        desk.check_error = error
        assert (await desk.client.post(f"{URL}/check")).status_code == 202
        assert desk.service._check_task is not None
        await desk.service._check_task
        check = (await desk.client.get(f"{URL}/status")).json()["check"]
        assert (check["running"], check["error"]) == (False, text)
        assert check["steps"] == [{"name": "速度", "ok": True, "detail": "上传 9 MB/s"}]
    assert len(desk.checks) == 3 and not desk.checks[0].exists()


async def test_checked_pack_is_shown_as_checked(desk: Desk) -> None:
    row = await desk.row("ABC-001")
    before = (await desk.client.get("cloud115/files", params={"number": "ABC-001"})).json()["items"]
    assert [item["checked"] for item in before] == [False]
    await desk.repo.cloud115_change_original(
        row.id or 0, status=Cloud115OriginalStatus.VERIFIED, remote_id=row.source_id
    )
    after = (await desk.client.get("cloud115/files", params={"number": "ABC-001"})).json()["items"]
    assert [item["checked"] for item in after] == [True]


async def test_held_old_files_need_the_user(desk: Desk) -> None:
    """钥匙没导出的旧文件: 清单里看得到; 脚本不带同意原话确认不了, 确认后记下谁和怎么确认的."""
    row = await desk.row("ABC-001")
    await desk.repo.cloud115_change_original(
        row.id or 0,
        status=Cloud115OriginalStatus.VERIFIED,
        step=Cloud115OriginalStep.PLACED,
        remote_id="new-pack",
        key_id=KEY.id,
    )
    old = await desk.repo.cloud115_file(row.source_id)
    assert old is not None and not await desk.repo.cloud115_key_cleared(old, "new-pack")

    [item] = (await desk.client.get(f"{URL}/holds")).json()["items"]
    assert (item["file_id"], item["path"], item["key_id"], item["background"]) == (old.id, old.path, KEY.id, True)

    body = {"holds": [{"file_id": old.id, "key_id": KEY.id}]}
    ui = dict(desk.client.headers)
    as_script(desk.client)
    refused = await desk.client.post(f"{URL}/holds/confirm", json=body, headers={"X-Amane-Operator": "script"})
    assert refused.status_code == 403
    desk.client.headers.update(ui)

    assert (await desk.client.post(f"{URL}/holds/confirm", json=body)).json() == {"changed": 1}
    assert (await desk.client.get(f"{URL}/holds")).json()["items"] == []
    async with desk.repo._session() as session:
        record = await session.get(Cloud115KeyHold, (old.id, KEY.id))
    assert record is not None and record.confirmed_at is not None
    assert (record.confirmed_by, record.statement) == ("ui", "界面按钮「确认删除旧文件」")
