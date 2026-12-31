"""/api/transcode/*: 开关、挑原档、排队、替换与上传的接线和状态码. 转码本身在 ``tests/transcode`` 测."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio

from amane.config.manager import TranscodeProfile
from amane.db.cloud115_models import Cloud115Job, Cloud115JobKind, Cloud115JobStatus
from amane.db.models import TaskType
from amane.db.transcode_models import (
    TranscodeJob,
    TranscodeOrigin,
    TranscodeProblem,
    TranscodeStatus,
    TranscodeStep,
    TranscodeVerdict,
)
from amane.transcode.probe import MediaFacts, VideoFacts
from amane.transcode.records import Compared, Swap, TranscodePlan
from amane.transcode.runner import Progress, Stage

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")

URL = "transcode"


class Desk:
    """后台停着的程序, 只看接口排了什么、给出什么."""

    def __init__(self, app: FastAPI, client: AsyncClient, repo: Repository, home: Path) -> None:
        self.client = client
        self.repo = repo
        self.home = home
        self.runtime = app.state.runtime
        self.transcode(output_folder=str(home / "out"), replaced_folder=str(home / "old"))
        self.fetch_to(str(home / "取回"))
        for name in ("取回", "out", "old"):
            (home / name).mkdir(parents=True)

    def transcode(self, **values: object) -> None:
        hot = self.runtime.config.hot
        hot.transcode = hot.transcode.model_copy(update=values)

    def fetch_to(self, folder: str) -> None:
        hot = self.runtime.config.hot
        hot.cloud115 = hot.cloud115.model_copy(update={"fetch_folder": folder})

    def video(self, name: str, size: int = 5) -> Path:
        path = self.home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * size)
        return path

    async def post(self, path: str, body: object = None, code: int = 200) -> dict[str, object]:
        response = await self.client.post(f"{URL}{path}", json=body)
        assert response.status_code == code, response.text
        return response.json() if response.content else {}

    async def status(self) -> dict[str, object]:
        response = await self.client.get(f"{URL}/status")
        assert response.status_code == 200, response.text
        return response.json()

    async def items(self, **params: str) -> list[dict[str, object]]:
        response = await self.client.get(URL, params=params)
        assert response.status_code == 200, response.text
        return response.json()["items"]

    async def job(self, **values: object) -> int:
        base: dict[str, object] = {
            "origin": TranscodeOrigin.PICKED,
            "number": "ABC-123",
            "match_key": "abc-123",
            "source": str(self.home / "in" / "ABC-123.mkv"),
            "source_size": 100,
            "source_mtime_ns": 1,
        }
        [row] = await self.repo.add_transcode_jobs([TranscodeJob.model_validate(base | values)])
        assert row.id is not None
        return row.id


@pytest_asyncio.fixture
async def desk(app: FastAPI, client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None) -> Desk:
    runtime = app.state.runtime
    await runtime.transcode.aclose()
    await runtime.cloud115_jobs.aclose()
    return Desk(app, client, repo, tmp_path / "files")


async def test_pause_resume_and_status(desk: Desk) -> None:
    await desk.job(status=TranscodeStatus.DONE, output_size=40, verdict=TranscodeVerdict.BETTER)
    await desk.job()
    status = await desk.status()
    assert (status["counts"], status["replaceable"], status["unsent"]) == ({"done": 1, "pending": 1}, 1, 0)
    assert (status["source_size"], status["output_size"], status["progress"]) == (100, 40, None)

    await desk.post("/pause", code=204)
    status = await desk.status()
    assert (status["phase"], status["stopped"]) == ("paused", None)
    await desk.repo.set_transcode_state(paused=True, stopped="disk_full", error="满了")
    status = await desk.status()
    assert (status["stopped"], status["error"]) == ("disk_full", "满了")
    await desk.post("/resume", code=204)
    assert (await desk.status())["stopped"] is None


async def test_near_source_follows_the_setting(desk: Desk) -> None:
    """大于设定百分比的才提醒 (刚好等于不算); 改设置立即生效; 列表与件数一致; 换进片库的不再计."""

    async def seen() -> tuple[dict[object, object], object]:
        flags = {item["output_size"]: item["near_source"] for item in await desk.items()}
        return flags, (await desk.status())["near_source"]

    for size in (80, 81, 120):
        await desk.job(source=str(size), status=TranscodeStatus.DONE, output_size=size)
    await desk.job(source="replaced", status=TranscodeStatus.DONE, output_size=99, replaced_at=datetime.now(UTC))
    await desk.job(source="waiting")

    assert await seen() == ({80: False, 81: True, 120: True, 99: True, None: False}, 2)
    desk.transcode(remind_size_percent=100)
    assert await seen() == ({80: False, 81: False, 120: True, 99: False, None: False}, 1)
    assert (await desk.status())["remind_size_percent"] == 100


async def test_shows_progress(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    service = type(desk.runtime.transcode)
    named, unknown = await desk.job(source="/in/a.mkv"), await desk.job(source="/in/b.mkv", number=None)
    for job_id, name in ((named, "ABC-123"), (unknown, "b.mkv"), (999, "")):
        monkeypatch.setattr(service, "live", (job_id, Progress(stage=Stage.ENCODING, done=30, total=90, fps=12.5)))
        expected = {"job_id": job_id, "name": name, "stage": "encoding", "done": 30, "total": 90, "fps": 12.5}
        assert (await desk.status())["progress"] == expected


async def test_missing_service_is_reported(app: FastAPI, client: AsyncClient) -> None:
    service, app.state.runtime.transcode = app.state.runtime.transcode, None
    try:
        assert (await client.get(f"{URL}/status")).status_code == 503
    finally:
        app.state.runtime.transcode = service


async def test_originals_of_the_fetch_folder(desk: Desk) -> None:
    fetched, plain = desk.video("取回/ABC-123/ABC-123.mp4"), desk.video("取回/DEF-456-CD2.mp4")
    desk.video("取回/ABC-123/说明.txt")
    files = [{"name": fetched.name, "size": 5, "sha1": "AB", "local_path": str(fetched)}]
    plan: dict[str, object] = {"files": files, "version": "DMM", "transcoded": True}
    row = await desk.repo.cloud115_add_job(
        Cloud115Job(kind=Cloud115JobKind.FETCH, number="ABC-123", match_key="abc-123", plan=plan)
    )
    await desk.repo.cloud115_change_job(row.id or 0, status=Cloud115JobStatus.DONE)
    library = await desk.repo.create_library("lib", str(desk.home / "lib"))
    film = await desk.repo.upsert_metadata("ABC-123")
    copy = str(desk.home / "lib" / "ABC-123.mp4")
    await desk.repo.create_media_file(library.id or 0, path=copy, size=77, metadata_id=film.id)
    await desk.job(source=str(plain), status=TranscodeStatus.PROBLEM)

    found = await desk.post("/originals", {})

    assert found["folders"] == [str(desk.home / "取回")]
    assert found["items"] == [
        {
            "path": str(fetched),
            "size": 5,
            "number": "ABC-123",
            "cd": None,
            "version": "DMM",
            "transcoded": True,
            "fetched": True,
            "library_size": 77,
            "status": None,
        },
        {
            "path": str(plain),
            "size": 5,
            "number": "DEF-456",
            "cd": 2,
            "version": None,
            "transcoded": False,
            "fetched": False,
            "library_size": None,
            "status": "problem",
        },
    ]
    assert await desk.post("", {"files": [{"path": str(fetched)}]}, 202) == {"changed": 0}, "转码过的不再转"
    desk.fetch_to("")
    assert await desk.post("/originals", {}) == {"folders": [], "items": []}


async def test_adds_files_once_with_the_given_number(desk: Desk) -> None:
    named, unknown = desk.video("取回/ABC-123.mp4"), desk.video("in/holiday.mp4")
    files = [{"path": str(named)}, {"path": str(unknown), "number": " DEF-456 "}]

    assert await desk.post("", {"files": files}, 202) == {"changed": 2}
    assert await desk.post("", {"files": files}, 202) == {"changed": 0}

    assert [(item["number"], item["origin"], item["source"]) for item in await desk.items()] == [
        ("ABC-123", "folder", str(named)),
        ("DEF-456", "picked", str(unknown)),
    ]
    assert [item["number"] for item in await desk.items(number="def456")] == ["DEF-456"]


@pytest.mark.parametrize(
    ("path", "code", "text"),
    [("in/ABC-123.mp4", 422, "完整路径"), ("{home}/没有.mp4", 404, "不存在"), ("{home}/../secret", 403, "不在允许")],
)
async def test_bad_paths(desk: Desk, path: str, code: int, text: str) -> None:
    path = path.format(home=desk.home)
    for url, body in (("", {"files": [{"path": path}]}), ("/originals", {"paths": [path]})):
        assert text in str((await desk.post(url, body, code))["detail"])


async def test_needs_folders_first(desk: Desk) -> None:
    desk.transcode(output_folder="", replaced_folder="")
    path = desk.video("in/ABC-123.mp4")
    assert "放在哪" in str((await desk.post("", {"files": [{"path": str(path)}]}, 409))["detail"])
    assert "放在哪" in str((await desk.post("/replace", {"ids": [1]}, 409))["detail"])


async def test_what_can_be_done_with_each(desk: Desk) -> None:
    output = str(desk.home / "out" / "ABC-123.mp4")
    done: dict[str, object] = {"status": TranscodeStatus.DONE, "output": output, "output_size": 40}
    now = datetime.now(UTC)
    cases: dict[int, set[str]] = {
        await desk.job(source="a"): {"cancel", "top"},
        await desk.job(status=TranscodeStatus.WORKING, source="b"): {"cancel"},
        await desk.job(status=TranscodeStatus.WAITING, source="c"): {"cancel", "retry", "restart"},
        await desk.job(status=TranscodeStatus.PROBLEM, problem=TranscodeProblem.GONE, source="d"): {
            "cancel",
            "retry",
            "restart",
        },
        await desk.job(status=TranscodeStatus.CANCELED): {"retry", "restart"},
        await desk.job(**done, verdict=TranscodeVerdict.BETTER): {"recompare", "replace", "restart"},
        await desk.job(**done, verdict=TranscodeVerdict.WORSE): {"recompare", "restart"},
        await desk.job(**done, verdict=TranscodeVerdict.ORIGINAL): {"replace", "restart"},
        await desk.job(**done, origin=TranscodeOrigin.REPACK, verdict=TranscodeVerdict.WORSE): {"recompare"},
        await desk.job(**done, verdict=TranscodeVerdict.BETTER, replaced_at=now): {"upload"},
        await desk.job(**done, verdict=TranscodeVerdict.BETTER, replaced_at=now, uploaded_at=now): set(),
        await desk.job(**done, plan=_plan(kept="/old/a.mp4"), replaced_at=now, uploaded_at=now): {"restore"},
        await desk.job(**done, plan=_plan(back=False), verdict=TranscodeVerdict.BETTER): {"replace", "half"},
        await desk.job(**done, plan=_plan(back=False), replaced_at=now, uploaded_at=now): {"replace", "half"},
        await desk.job(**done, plan=_plan(back=True), verdict=TranscodeVerdict.BETTER): {"restore", "half"},
    }
    names = ("retry", "restart", "cancel", "top", "recompare", "replace", "upload", "restore")
    found = {
        item["id"]: {name for name in names if item[f"can_{name}"]} | ({"half"} if item["half_done"] else set())
        for item in await desk.items()
    }
    assert found == cases
    status = await desk.status()
    for name, flag in (("replaceable", "replace"), ("restorable", "restore")):
        listed = {item["id"] for item in await desk.items(**{name: "true"})}
        assert listed == {key for key, can in cases.items() if flag in can}, f"{name} 列出的与能点的一致"
        assert status[name] == len(listed)
    assert [item["status"] for item in await desk.items(status="canceled")] == ["canceled"]
    assert (await desk.client.get(URL, params={"status": "x"})).status_code == 422


@pytest.mark.parametrize("chosen_beats", [True, False])
async def test_worse_ones_follow_the_switch_of_their_profile(desk: Desk, chosen_beats: bool) -> None:
    """转好以后改开关也算数; 记的档位名不在设置里时看现在选用的."""
    done: dict[str, object] = {"status": TranscodeStatus.DONE, "output_size": 40, "verdict": TranscodeVerdict.WORSE}
    ids = {
        name: await desk.job(**done, source=name, plan=TranscodePlan(profile=name).model_dump(mode="json"))
        for name in ("开着", "关着", "改过名", "")
    }
    unrecorded = await desk.job(**done, source="unrecorded")
    for source, verdict in (("unknown", TranscodeVerdict.UNKNOWN), ("absent", TranscodeVerdict.ABSENT)):
        plan = TranscodePlan(profile="关着").model_dump(mode="json")
        await desk.job(**done | {"verdict": verdict}, source=source, plan=plan)
    chosen = TranscodeProfile(beat_library=chosen_beats)
    profiles = {"开着": TranscodeProfile(), "关着": TranscodeProfile(beat_library=False), "选用": chosen}
    desk.transcode(profiles=profiles, profile="选用")

    expected = {ids["关着"]}
    if not chosen_beats:
        expected |= {ids["改过名"], ids[""], unrecorded}
    assert {item["id"] for item in await desk.items() if item["can_replace"]} == expected
    assert {item["id"] for item in await desk.items(replaceable="true")} == expected
    assert (await desk.status())["replaceable"] == len(expected)


def _plan(*, kept: str | None = None, back: bool | None = None) -> dict[str, object]:
    swap = Swap(back=back, old="a", aside="b", fresh="c", final="a", kept="d") if back is not None else None
    return TranscodePlan(kept=kept, swap=swap).model_dump(mode="json")


async def test_the_result_is_described(desk: Desk) -> None:
    video = VideoFacts(index=0, codec="h264", width=1920, height=1080, frame_rate="30000/1001", time_base="1/90000")
    facts = MediaFacts(size=100, duration=10.0, video=video)
    compared = Compared(path="/lib/ABC-123.mp4", size=60, codec="hevc", old_score=88.0, new_score=93.5)
    plan = TranscodePlan(facts=facts, cq=27, estimate=39, scores=[93.0, 95.0], compare=compared, kept="/old/a.mp4")
    film = await desk.repo.upsert_metadata("ABC-123")
    await desk.job(plan=plan.model_dump(mode="json"), version="DMM")

    [item] = await desk.items()

    assert item["picture"] == {
        "codec": "h264",
        "width": 1920,
        "height": 1080,
        "fps": 29.97,
        "bitrate": 80.0,
        "duration": 10.0,
    }
    assert (item["cq"], item["estimate"], item["score"], item["kept"]) == (27, 39, 94.0, "/old/a.mp4")
    assert item["compare"] == compared.model_dump()
    assert (item["metadata_id"], item["version"]) == (film.id, "DMM")


async def test_queue_actions(desk: Desk) -> None:
    first, second = await desk.job(source="a"), await desk.job(source="b")
    await desk.post(f"/{second}/top", code=204)
    assert [item["id"] for item in await desk.items()] == [second, first]
    assert await desk.post("/cancel", {"ids": [first, 999]}) == {"changed": 1}
    await desk.post(f"/{first}/top", code=404)
    await desk.post("/999/top", code=404)
    assert await desk.post("/retry", {"ids": [first, second]}) == {"changed": 1}
    [again] = [job for job in (await desk.repo.query_transcode_jobs(list(TranscodeStatus)))[0] if job.id == first]
    assert again.status == TranscodeStatus.PENDING
    for bad in ({"ids": []}, {"ids": list(range(1001))}, {}):
        await desk.post("/cancel", bad, 422)


async def test_recompare_needs_the_original(desk: Desk) -> None:
    source = desk.video("in/ABC-123.mkv")
    known = {"source": str(source), "source_size": 5, "source_mtime_ns": source.stat().st_mtime_ns}
    done: dict[str, object] = {"status": TranscodeStatus.DONE, "step": TranscodeStep.FINISHED}
    here = await desk.job(**known, **done, verdict=TranscodeVerdict.UNKNOWN)
    gone = await desk.job(**done, verdict=TranscodeVerdict.UNKNOWN)
    replaced = await desk.job(**known, **done, replaced_at=datetime.now(UTC))

    assert await desk.post("/recompare", {"ids": [here, gone, replaced, 999]}) == {"changed": 1}

    row = await desk.repo.transcode_job(here)
    assert row is not None
    assert (row.status, row.step, row.verdict) == (TranscodeStatus.PENDING, TranscodeStep.FINISHED, None)


@pytest.mark.parametrize(("path", "restore"), [("/replace", False), ("/restore", True)])
async def test_replacing_and_restoring_are_tasks(desk: Desk, path: str, restore: bool) -> None:
    job = await desk.job(status=TranscodeStatus.DONE, verdict=TranscodeVerdict.BETTER)
    queued = await desk.post(path, {"ids": [job]}, 202)
    [task] = await desk.repo.list_tasks(task_types=[TaskType.TRANSCODE_REPLACE])
    assert task.id == queued["task_id"]
    assert (task.payload["job_ids"], task.payload["restore"]) == ([job], restore)


async def test_replaced_files_are_uploaded_or_dropped(desk: Desk) -> None:
    library = await desk.repo.create_library("lib", str(desk.home / "lib"))
    kept = desk.video("lib/ABC-123.mp4")
    media = await desk.repo.create_media_file(library.id or 0, path=str(kept), size=5)
    done: dict[str, object] = {"status": TranscodeStatus.DONE, "output_size": 5, "media_file_id": media.id}
    outputs = [desk.video(f"out/ABC-123/{name}.mp4") for name in ("cd1", "cd2")]
    now = datetime.now(UTC)
    ids = [await desk.job(**done, output=str(path), replaced_at=now, cd=cd) for cd, path in enumerate(outputs, 1)]
    waiting = await desk.job(**done, output=str(desk.home / "x.mp4"))
    assert (await desk.status())["unsent"] == 2

    assert await desk.post("/upload", {"ids": [*ids, waiting]}, 202) == {"changed": 1}
    rows, _ = await desk.repo.cloud115_query_jobs(list(Cloud115JobStatus), offset=0, limit=10)
    assert [(row.kind, row.number, row.match_key) for row in rows] == [("transcoded", "ABC-123", "abc-123")]

    assert await desk.post("/drop-output", {"ids": [ids[0], waiting]}) == {"changed": 1}
    assert [path.exists() for path in outputs] == [False, True]
    assert (await desk.status())["unsent"] == 1
    assert [item["id"] for item in await desk.items(unsent="true")] == [ids[1]]


async def test_requeued_turn_is_reset_when_the_task_appears(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    """任务一能被认领, 转码记录就已经改好; 之后不再有迟到的写盖掉处理器记下的问题."""
    job = await desk.job(
        status=TranscodeStatus.DONE,
        verdict=TranscodeVerdict.BETTER,
        plan={"turn": {"stage": "saving", "problem": "旧问题", "tries": 3}},
    )
    database = desk.runtime.config.cold.data_dir / "amane.db"
    seen: list[dict[str, Any]] = []
    notify = desk.repo._notify_groups

    def read_then_notify(groups: Any) -> None:
        with closing(sqlite3.connect(database)) as connection:
            [(plan,)] = connection.execute("SELECT plan FROM transcode_jobs WHERE id = ?", (job,)).fetchall()
        seen.append(json.loads(plan)["turn"])
        notify(groups)

    monkeypatch.setattr(desk.repo, "_notify_groups", read_then_notify)
    queued = await desk.post("/replace", {"ids": [job]}, 202)

    [turn] = seen
    assert (turn["problem"], turn["tries"], turn["task_id"]) == ("", 0, queued["task_id"])
    assert turn["moved_at"] is not None
