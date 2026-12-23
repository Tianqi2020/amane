"""/api/cloud115/jobs/*: 排队、开关、可取回的几份、换文件夹时要搬的, 与撤销弃置的衔接.

传输本身在 ``tests/cloud115/jobs`` 测; 这里只测接线与状态码. 不连真实的 115.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

from amane.cloud115.classify import Classifier
from amane.cloud115.jobs.records import JobFile, JobPlan
from amane.cloud115.scan import Scanner
from amane.cloud115.scope import Scope
from amane.db.cloud115_models import Cloud115Job, Cloud115JobKind, Cloud115JobProblem, Cloud115JobStatus
from amane.db.discard import DiscardedArchive, DiscardedMember, DiscardRecord, PackFile
from amane.db.repos.processing_holds import HoldEntry

from ..cloud115.conftest import holds_ready  # noqa: F401
from ..cloud115.fake import FakeCloud115
from ..cloud115.repack.bench import CONFIG

if TYPE_CHECKING:
    from pathlib import Path

    from fastapi import FastAPI
    from httpx2 import AsyncClient

    from amane.db.models import Metadata
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")

URL = "cloud115/jobs"


class Desk:
    """盘点过的程序; 后台传输停着, 只看接口排了什么."""

    def __init__(self, app: FastAPI, client: AsyncClient, repo: Repository, home: Path) -> None:
        self.client = client
        self.repo = repo
        self.home = home
        self.config = app.state.runtime.config
        self.config.hot.cloud115 = CONFIG.model_copy(update={"fetch_folder": str(home / "取回")})
        self.config.hot.discard = self.config.hot.discard.model_copy(update={"archive_root": str(home / "upload")})
        for name in ("取回", "upload"):
            (home / name).mkdir()

    async def scan(self, *files: str) -> list[str]:
        cloud = FakeCloud115()
        ids = [cloud.add(path, size=10, sha1=f"A{index}") for index, path in enumerate(files)]
        scanner = Scanner(
            cloud, self.repo, Classifier.from_config(CONFIG), scope=Scope.from_config(CONFIG), page_size=100
        )
        assert (await scanner.run()).finished
        return ids

    async def discarded(self, number: str, *, here: bool, uploaded: bool) -> int:
        """弃置过的一部片; ``here``: 视频包在本机, ``uploaded``: 传到过 115. 返回影片 id."""
        film: Metadata = await self.repo.upsert_metadata(number=number, title=number)
        assert film.id is not None
        pack = self.home / "upload" / f"{number}.rar"
        if here:
            pack.write_bytes(b"rar")
        video = DiscardedMember(path=str(self.home / f"{number}.mp4"), size=10)
        record = DiscardRecord(
            reasons=[],
            comment="",
            archives=[DiscardedArchive(library_id=1, archive_path=str(pack), video=video, subtitles=[])],
        )
        await self.repo.apply_metadata_discard(film.id, record, [], packs={str(pack): PackFile(3, "AA")})
        if uploaded:
            [row] = await self.repo.discard_packs_of(number, "")
            assert row.id is not None and await self.repo.record_discard_pack_upload(
                row.id,
                written_at=row.written_at,
                sha1="AA",
                size=3,
                remote_id="r1",
                remote_path=f"/原档/{number}.rar",
                uploaded_at=datetime.now(UTC),
            )
        return film.id

    async def status(self) -> dict[str, object]:
        response = await self.client.get(f"{URL}/status")
        assert response.status_code == 200, response.text
        return response.json()

    async def jobs(self, **params: str) -> list[dict[str, object]]:
        page = (await self.client.get(URL, params=params)).json()
        assert page["total"] == len(page["items"])
        return page["items"]


@pytest_asyncio.fixture
async def desk(
    app: FastAPI,
    client: AsyncClient,
    repo: Repository,
    tmp_path: Path,
    stop_worker: None,
    holds_ready: None,  # noqa: F811
) -> Desk:
    await app.state.runtime.cloud115_jobs.aclose()
    home = tmp_path / "home"
    home.mkdir()
    return Desk(app, client, repo, home)


async def test_pause_and_phase(desk: Desk) -> None:
    assert (await desk.status())["phase"] == "needs_scan"
    await desk.scan()
    assert (await desk.status())["phase"] == "idle"

    assert (await desk.client.post(f"{URL}/pause")).status_code == 204
    status = await desk.status()
    assert (status["phase"], status["stopped"]) == ("paused", None)

    await desk.repo.cloud115_set_job_state(paused=True, stopped="login_lost", error="要重新登录")
    status = await desk.status()
    assert (status["stopped"], status["error"]) == ("login_lost", "要重新登录")
    assert (await desk.client.post(f"{URL}/resume")).status_code == 204
    assert (await desk.status())["phase"] == "idle"


async def test_missing_service_is_reported(app: FastAPI, client: AsyncClient) -> None:
    service, app.state.runtime.cloud115_jobs = app.state.runtime.cloud115_jobs, None
    try:
        assert (await client.get(f"{URL}/status")).status_code == 503
    finally:
        app.state.runtime.cloud115_jobs = service


async def test_uploads_only_what_is_discarded_and_unsent(desk: Desk) -> None:
    waiting = await desk.discarded("ABC-001", here=True, uploaded=False)
    other = await desk.discarded("ABC-002", here=True, uploaded=False)
    sent = await desk.discarded("ABC-003", here=True, uploaded=True)
    status = await desk.status()
    assert (status["unsent_films"], status["unsent_size"]) == (2, 6)

    chosen = await desk.client.post(f"{URL}/upload", json={"metadata_ids": [waiting, sent, 9999]})
    assert (chosen.status_code, chosen.json()) == (202, {"changed": 1})
    assert [(job["number"], job["metadata_id"]) for job in await desk.jobs()] == [("ABC-001", waiting)]

    assert (await desk.client.post(f"{URL}/upload", json={})).json() == {"changed": 2}
    assert {job["metadata_id"] for job in await desk.jobs()} == {waiting, other}  # 排着的不重复排
    assert [job["number"] for job in await desk.jobs(metadata_id=str(other))] == ["ABC-002"]


async def test_cancel_and_retry(desk: Desk) -> None:
    film = await desk.discarded("ABC-001", here=True, uploaded=False)
    await desk.client.post(f"{URL}/upload", json={"metadata_ids": [film]})
    [job] = await desk.jobs()
    ids = {"ids": [job["id"], 9999]}
    assert (job["status"], job["can_cancel"], job["can_retry"]) == ("pending", True, False)
    assert (await desk.client.post(f"{URL}/retry", json=ids)).json() == {"changed": 0}

    assert (await desk.client.post(f"{URL}/cancel", json=ids)).json() == {"changed": 1}
    [job] = await desk.jobs(status="canceled")
    assert (job["can_cancel"], job["can_retry"]) == (False, True)
    assert (await desk.client.post(f"{URL}/retry", json=ids)).json() == {"changed": 1}
    assert await desk.jobs(status="canceled") == [] and len(await desk.jobs(status="pending")) == 1
    for bad in ({"ids": []}, {"ids": list(range(501))}, {}):
        assert (await desk.client.post(f"{URL}/cancel", json=bad)).status_code == 422
    assert (await desk.client.get(URL, params={"status": "x"})).status_code == 422


async def test_copies_and_fetch(desk: Desk) -> None:
    first, second, loose = await desk.scan("/片/DMM/ABC-123-CD1.rar", "/片/DMM/ABC-123-CD2.rar", "/片/B/ABC-123.mp4")

    found = (await desk.client.get(f"{URL}/copies", params={"number": "abc-123"})).json()
    options = {tuple(option["ids"]): option for option in found["options"]}
    assert set(options) == {(first, second), (loose,)} and (found["held"], found["fetching"]) == (False, None)
    pair = options[first, second]
    assert (pair["version"], pair["cds"], pair["size"], pair["packing"]) == ("DMM-原版", [1, 2], 20, "rar")
    assert (pair["folder"], pair["verified"], pair["checked"], pair["missing"]) == ("/片/DMM", True, False, False)

    film = await desk.repo.upsert_metadata(number="ABC-123", title="t")
    asked = await desk.client.post(f"{URL}/fetch", json={"number": "ABC-123", "ids": [first, second]})
    assert asked.status_code == 202 and (asked.json()["kind"], asked.json()["metadata_id"]) == ("fetch", film.id)
    found = (await desk.client.get(f"{URL}/copies", params={"number": "ABC-123"})).json()
    assert found["fetching"]["id"] == asked.json()["id"]
    again = await desk.client.post(f"{URL}/fetch", json={"number": "ABC-123", "ids": [loose]})
    assert again.json()["id"] == asked.json()["id"]

    assert (await desk.client.post(f"{URL}/fetch", json={"number": "ABC-123", "ids": ["x"]})).status_code == 404
    assert (await desk.client.post(f"{URL}/fetch", json={"number": "ABC-124", "ids": [first]})).status_code == 404
    desk.config.hot.cloud115 = CONFIG
    unset = await desk.client.post(f"{URL}/fetch", json={"number": "ABC-123", "ids": [first]})
    assert unset.status_code == 409 and "放在哪" in unset.json()["detail"]
    for bad in ({"number": "", "ids": [first]}, {"number": "ABC-123", "ids": []}):
        assert (await desk.client.post(f"{URL}/fetch", json=bad)).status_code == 422


async def test_held_films_say_so(desk: Desk) -> None:
    [file_id] = await desk.scan("/片/DMM/ABC-123.mp4")
    await desk.repo.add_processing_holds([HoldEntry("ABC-123")])

    assert (await desk.client.get(f"{URL}/copies", params={"number": "ABC-123"})).json()["held"]
    refused = await desk.client.post(f"{URL}/fetch", json={"number": "ABC-123", "ids": [file_id]})
    assert refused.status_code == 409 and await desk.jobs() == []


async def test_packs_on_115_are_fetched_before_undoing(desk: Desk) -> None:
    """包只在 115 上: 撤销被拒并说明, 批量「自动」也不会只清状态; 从 115 取回这条路收下."""
    away = await desk.discarded("ABC-001", here=False, uploaded=True)
    lost = await desk.discarded("ABC-002", here=False, uploaded=False)
    kept = await desk.discarded("ABC-003", here=True, uploaded=True)
    plain = await desk.repo.upsert_metadata(number="ABC-004", title="t")

    [archive] = (await desk.client.get(f"metadata/{away}/discard/archives")).json()["archives"]
    assert (archive["state"], archive["video_pack"]["remote_path"]) == ("missing", "/原档/ABC-001.rar")
    refused = await desk.client.post(f"metadata/{away}/discard/restore", json={})
    assert refused.status_code == 409 and "115" in refused.json()["detail"]
    for mode in ("auto", "restore"):
        body = {"ids": [away, lost, kept], "mode": mode, "dry_run": True}
        plan = (await desk.client.post("metadata/discard/restore/batch", json=body)).json()
        reasons = {item["metadata_id"]: item["reason"] for item in plan["skipped"]}
        assert reasons[away] == "archive_on_cloud" and plan["restore_ids"] == [kept]
        assert plan["clear_only_ids"] == ([lost] if mode == "auto" else [])

    asked = await desk.client.post(f"{URL}/undiscard", json={"metadata_ids": [away, plain.id, 9999]})
    assert (asked.status_code, asked.json()) == (202, {"changed": 1})
    assert [(job["kind"], job["metadata_id"]) for job in await desk.jobs()] == [("undiscard", away)]


async def test_left_behind_and_relocate(desk: Desk) -> None:
    old = desk.home / "旧"
    for number in ("ABC-001", "ABC-002"):
        video = old / number / f"{number}.mp4"
        video.parent.mkdir(parents=True)
        video.write_bytes(b"12345")
        plan = JobPlan(
            files=[JobFile(name=video.name, size=5, sha1="A", local_path=str(video))], version="DMM", transcoded=False
        )
        job = Cloud115Job(
            kind=Cloud115JobKind.FETCH,
            status=Cloud115JobStatus.DONE,
            number=number,
            match_key=number.lower(),
            plan=plan.model_dump(mode="json"),
        )
        await desk.repo.cloud115_add_job(job)

    left = (await desk.client.get(f"{URL}/left-behind")).json()
    assert left == {"folder": str(desk.home / "取回"), "films": 2, "size": 10, "places": [str(old)]}
    stay = (await desk.client.get(f"{URL}/left-behind", params={"folder": str(old)})).json()
    assert (stay["folder"], stay["films"], stay["places"]) == (str(old), 0, [])
    assert (await desk.client.post(f"{URL}/relocate")).json() == {"changed": 2}
    assert {(job["kind"], job["number"]) for job in await desk.jobs(status="pending")} == {
        ("relocate", "ABC-001"),
        ("relocate", "ABC-002"),
    }
    done = await desk.jobs(status="done")
    assert all(job["places"] and job["version"] == "DMM-原版" for job in done) and len(done) == 2


async def test_problems_are_listed_with_their_reason(desk: Desk) -> None:
    job = Cloud115Job(kind=Cloud115JobKind.UPLOAD, number="ABC-001", match_key="abc-001")
    row = await desk.repo.cloud115_add_job(job)
    assert row.id is not None
    await desk.repo.cloud115_change_job(
        row.id, status=Cloud115JobStatus.PROBLEM, problem=Cloud115JobProblem.NO_SPACE, detail="满了"
    )
    [item] = await desk.jobs(status="problem")
    assert (item["problem"], item["detail"], item["moved"]) == ("no_space", "满了", None)
    assert (await desk.status())["counts"] == {"problem": 1}
