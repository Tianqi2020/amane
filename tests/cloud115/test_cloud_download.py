"""云下载的接口与自检: 假网盘 (``fake.py``) 与假云下载服务 (``cloud_server.py``) 接在一起跑."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio
from curl_cffi.requests.exceptions import Timeout

from amane.cloud115.api import ROOT_ID, Cloud115LoginApp, LoginLost, Session, Throttled, Unreachable
from amane.cloud115.cloud_download.api import AddOutcome, CloudTaskStatus, WebCloudDownload, find_tasks, parse_added
from amane.cloud115.cloud_download.check import SAMPLE, CloudDownloadCheck
from amane.cloud115.web_api import WebApi

from .cloud_server import FakeCloud, serve_cloud
from .fake import FakeCloud115, Node
from .transfer_server import USER_ID

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

pytestmark = pytest.mark.asyncio(loop_scope="function")

A, B, C = (f"magnet:?xt=urn:btih:{letter * 40}" for letter in "abc")
SAMPLE_HASH = SAMPLE.split("btih:")[1][:40]
FOLDER = "/Amane/打包暂存/云下载自检"


async def _no_wait(_seconds: float) -> None:
    return None


@dataclass
class Bench:
    drive: FakeCloud115
    cloud: FakeCloud
    web: WebApi
    api: WebCloudDownload

    def check(self, **kwargs: Any) -> CloudDownloadCheck:
        return CloudDownloadCheck(self.drive, self.api, root="Amane", settle=_no_wait, **kwargs)


@pytest_asyncio.fixture
async def bench(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Bench]:
    drive = FakeCloud115()

    def deliver(name: str, folder: str) -> str:
        new_id = f"done-{name}"
        drive.nodes[new_id] = Node(new_id, folder, name, True)
        return new_id

    cloud = FakeCloud(deliver, seeded={SAMPLE_HASH})
    cloud.crypto.install_keys(monkeypatch)
    session = Session(
        cookies={"UID": "1", "CID": "2", "SEID": "3"},
        user_id=USER_ID,
        user_name=None,
        app=Cloud115LoginApp.TV,
        logged_in_at=datetime.now(UTC),
    )
    with serve_cloud(cloud) as base:
        web = WebApi(session, gap=(0.0, 0.0))
        yield Bench(drive, cloud, web, WebCloudDownload(web, base=base))
        await web.close()


async def test_add_reports_each_link(bench: Bench) -> None:
    bench.cloud.quota = 2
    assert [link.outcome for link in await bench.api.add([A], "9")] == [AddOutcome.ADDED]
    links = await bench.api.add([A, "ftp://坏链接", B, C], "9")
    assert [(link.url, link.outcome, link.info_hash) for link in links] == [
        (A, AddOutcome.EXISTS, "a" * 40),
        ("ftp://坏链接", AddOutcome.BAD_LINK, None),
        (B, AddOutcome.ADDED, "b" * 40),
        (C, AddOutcome.NO_QUOTA, None),
    ]
    assert links[0].message == "任务已存在"
    quota = await bench.api.quota()
    assert (quota.total, quota.left) == (2, 0)


@pytest.mark.parametrize("sealed", [False, True])
@pytest.mark.parametrize(
    ("code", "outcome"),
    [
        (10008, AddOutcome.EXISTS),
        (10004, AddOutcome.BAD_LINK),
        (10010, AddOutcome.NO_QUOTA),
        (911, AddOutcome.REFUSED),
        (12345, AddOutcome.REFUSED),
    ],
)
async def test_refused_link_is_a_result_not_an_error(
    bench: Bench, code: int, outcome: AddOutcome, sealed: bool
) -> None:
    """没收下时 115 把原因写在最外层."""
    reply: dict[str, Any] = {"state": False, "errno": code, "errcode": code, "error_msg": "没收下"}
    data = bench.cloud.crypto.seal_response(reply) if sealed else "不是密文"
    bench.cloud.fail["add"] = (200, {**reply, "data": data})
    for urls in ([A], [A, B]):
        links = await bench.api.add(urls, "9")
        assert [(link.url, link.outcome, link.code, link.info_hash, link.message) for link in links] == [
            (url, outcome, code, None, "没收下") for url in urls
        ]
    assert bench.cloud.actions == ["add"] * 2


async def test_tasks_are_found_on_later_pages_and_canceled_without_deleting_files(bench: Bench) -> None:
    await bench.api.add([A, B, C], "9")
    found = await find_tasks(bench.api, ["a" * 40, "f" * 40])
    assert {key: (task.status, task.folder_id) for key, task in found.items()} == {
        "a" * 40: (CloudTaskStatus.RUNNING, "9")
    }
    await bench.api.cancel(["a" * 40, "c" * 40])
    assert [task["info_hash"] for task in bench.cloud.tasks] == ["b" * 40]
    assert bench.cloud.delete_flags == ["0"]


@pytest.mark.parametrize(
    ("body", "urls", "outcome"),
    [
        ({"state": True, "info_hash": "x"}, [A], AddOutcome.ADDED),
        ({"state": False, "errcode": "10008", "info_hash": "x"}, [A], AddOutcome.EXISTS),
        ({"state": True}, [A], AddOutcome.REFUSED),
        ({"state": False, "errno": 12345}, [A], AddOutcome.REFUSED),
        ({"state": True, "result": [{"state": True, "info_hash": "x"}]}, [A, B], None),
        ({"state": True, "result": "?"}, [A, B], None),
    ],
)
async def test_odd_replies_to_add(body: dict[str, Any], urls: list[str], outcome: AddOutcome | None) -> None:
    if outcome is None:
        with pytest.raises(Unreachable, match="交了 2 条链接"):
            parse_added(body, urls)
        return
    assert [link.outcome for link in parse_added(body, urls)] == [outcome]


@pytest.mark.parametrize(
    ("reply", "error"),
    [
        ((200, {"state": False, "errno": 990001, "error": "登录超时"}), LoginLost),
        ((405, {}), Throttled),
        ((200, {"state": True, "data": "不是密文"}), Unreachable),
    ],
)
async def test_whole_batch_refused(bench: Bench, reply: tuple[int, dict[str, Any]], error: type[Exception]) -> None:
    bench.cloud.fail["add"] = reply
    with pytest.raises(error):
        await bench.api.add([A], "9")


@pytest.mark.parametrize("single", [False, True])
async def test_check_passes_and_leaves_nothing_behind(bench: Bench, single: bool) -> None:
    bench.cloud.single = single
    await bench.api.add([A], "9")
    report = await bench.check().run()
    assert report.ok, [step for step in report.steps if not step.ok]
    assert "任务给的文件编号对得上" in next(step.detail for step in report.steps if step.name == "等它下完")
    assert [step.name for step in report.steps] == [
        "准备",
        "云下载配额",
        "任务列表",
        "没人做种的磁力",
        "交一条磁力",
        "再交一次同一条",
        "等它下完",
        "取消这个任务, 文件还在",
        "用掉的配额",
        "清理",
    ]
    assert report.steps[-2].detail == "2 个"
    assert [task["info_hash"] for task in bench.cloud.tasks] == ["a" * 40], "原有的任务不动"
    assert not any("任务aaaa" in step.detail for step in report.steps), "不输出别的任务的名称"
    assert FOLDER not in {bench.drive.path_of(node_id) for node_id in bench.drive.nodes}


async def test_check_stops_waiting_and_reports(bench: Bench) -> None:
    bench.cloud.seeded.clear()
    clock = iter(range(0, 10_000, 100))
    report = await bench.check(wait=300.0, now=lambda: float(next(clock))).run()
    failed = {step.name: step.detail for step in report.steps if not step.ok}
    assert failed.keys() == {"等它下完"}
    assert "没有下完: running, 0%" in failed["等它下完"]
    assert bench.cloud.tasks == [], "没下完的任务也取消"


async def test_check_leaves_a_task_the_user_already_has(bench: Bench) -> None:
    await bench.api.add([SAMPLE], "9")
    report = await bench.check().run()
    assert {step.name: step.detail for step in report.steps if not step.ok}.keys() == {"任务列表"}
    assert "列表里本来就有要试的这一条" in next(step.detail for step in report.steps if not step.ok)
    assert [task["info_hash"] for task in bench.cloud.tasks] == [SAMPLE_HASH]
    assert bench.cloud.used == 1, "一个配额也不用"


async def test_check_hands_a_link_over_again_when_the_reply_is_lost(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    hand_over, lost = bench.api.raw_add, []

    async def lose_first(urls: Sequence[str], folder_id: str) -> dict[str, Any]:
        body = await hand_over(urls, folder_id)
        if urls[0] in lost:
            return body
        lost.append(urls[0])
        raise Unreachable("连不上 115: Timeout")

    monkeypatch.setattr(bench.api, "raw_add", lose_first)
    report = await bench.check().run()
    assert report.ok, [step for step in report.steps if not step.ok]
    assert len(lost) == 2 and bench.cloud.used == 2 and bench.cloud.tasks == []


async def test_check_takes_its_task_back_when_115_goes_away(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    raw_page = bench.api.raw_page

    async def gone_once_added(number: int) -> dict[str, Any]:
        if bench.cloud.tasks:
            raise Unreachable("连不上 115: Timeout")
        return await raw_page(number)

    monkeypatch.setattr(bench.api, "raw_page", gone_once_added)
    report = await bench.check().run()
    assert [(step.name, step.ok) for step in report.steps[-3:]] == [
        ("没人做种的磁力", False),
        ("取消留下的任务", True),
        ("清理", True),
    ]
    assert bench.cloud.tasks == []


@pytest.mark.parametrize(
    "body", [{"state": True}, {"state": True, "quota": 5}, {"state": True, "total": "?", "quota": 5}]
)
async def test_unknown_quota_reply(bench: Bench, body: dict[str, Any]) -> None:
    bench.cloud.fail["quota"] = (200, body)
    with pytest.raises(Unreachable, match="配额认不出"):
        await bench.api.quota()


async def test_offline_tells_host_and_stage(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    async def stall(*_args: Any, **_kwargs: Any) -> None:
        raise Timeout(f"Failed to perform, curl: (28) {text}")

    monkeypatch.setattr(bench.web.http, "request", stall)
    for text, stage in (
        ("Connection timed out after 30001 milliseconds", "还没连上"),
        ("Operation timed out after 30001 milliseconds with 0 bytes received", "连上以后"),
    ):
        with pytest.raises(Unreachable) as caught:
            await bench.api.quota()
        assert str(caught.value) == f"连不上 115: Timeout (127.0.0.1, {stage})"


async def test_only_reading_is_sent_again(bench: Bench) -> None:
    bench.web._retry_waits = (0.0, 0.0)
    bench.cloud.fail = dict.fromkeys(("quota", "list", "add", "cancel"), (502, {}))
    for call in (bench.api.quota(), bench.api.page(1), bench.api.add([A], "9"), bench.api.cancel(["a" * 40])):
        with pytest.raises(Unreachable):
            await call
    assert bench.cloud.actions == [*["quota"] * 3, *["list"] * 3, "add", "cancel"]


@pytest.mark.parametrize(
    ("reply", "cleaned"),
    [((405, {}), False), ((502, {}), True)],
    ids=["风控后不再请求", "断网后仍清理"],
)
async def test_check_halts(bench: Bench, reply: tuple[int, dict[str, Any]], cleaned: bool) -> None:
    bench.cloud.fail["list"] = reply
    report = await bench.check().run()
    assert not report.ok and bench.cloud.actions == ["quota", "quota", "list"]
    assert (report.steps[-1].name == "清理") is cleaned


async def test_check_does_not_start_in_a_used_folder(bench: Bench) -> None:
    bench.drive.add(f"{FOLDER}/别的.mp4", size=1, sha1="A")
    report = await bench.check().run()
    assert [(step.name, step.ok) for step in report.steps] == [("准备", False)]
    assert not bench.cloud.actions and ROOT_ID not in bench.drive.nodes
    assert any(node.name == "别的.mp4" for node in bench.drive.nodes.values())
