"""传输自检: 假网盘 (``fake.py``) 与假传输服务 (``transfer_server.py``) 接在一起跑."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio
from curl_cffi.requests import AsyncSession

from amane.cloud115.api import Cloud115LoginApp, Page, Session, Throttled
from amane.cloud115.transfer.api import TransferApi
from amane.cloud115.transfer.check import TransferCheck
from amane.cloud115.transfer.oss import OssClient
from amane.cloud115.web_api import WebApi

from .fake import FakeCloud115, Node
from .transfer_server import USER_ID, Fake115, endpoints, serve

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable
    from pathlib import Path

pytestmark = pytest.mark.asyncio(loop_scope="function")

KIB = 1024
STEPS = [
    "上传中断后接着传",
    "115 上的大小与 SHA-1 一致",
    "相同内容不重复传数据",
    "同名文件的处理",
    "下载中断后接着下",
    "内容不对时能发现",
    "几个文件同时下载",
    "速度 (1 个文件)",
    "速度 (5 个文件)",
    "速度 (8 个文件)",
    "清理",
]


@dataclass
class LinkedCloud115(FakeCloud115):
    """传完的文件出现在网盘里; 同名时像 115 一样改名为「名字(1)」."""

    server: Fake115 = field(default_factory=Fake115)
    seen: set[str] = field(default_factory=set)

    async def list_page(self, dir_id: str, offset: int, limit: int) -> Page:
        for code, (target, name, content) in self.server.stored.items():
            if code in self.seen:
                continue
            self.seen.add(code)
            folder = target.removeprefix("U_1_")
            stem, dot, suffix = name.rpartition(".")
            if any(node.name == name for node in self._children(folder)):
                name = f"{stem}(1){dot}{suffix}"
            sha1 = hashlib.sha1(content).hexdigest().upper()
            self.nodes[code] = Node(code, folder, name, False, len(content), sha1, code)
            self.server.files[code] = content
            self.server.known.add(sha1)
        return await super().list_page(dir_id, offset, limit)


@dataclass
class Rig:
    cloud: LinkedCloud115
    make: Callable[[], TransferCheck]


@pytest_asyncio.fixture(loop_scope="function")
async def rig(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> AsyncIterator[Rig]:
    server = Fake115()
    server.install_keys(monkeypatch)
    cloud = LinkedCloud115(server=server)
    cloud.add("/别的/不要动.mp4", size=5, sha1="1" * 40)
    session = Session(
        cookies={"UID": f"{USER_ID}_A1_x"},
        user_id=USER_ID,
        user_name=None,
        app=Cloud115LoginApp.TV,
        logged_in_at=datetime.now(UTC),
    )

    async def settle(seconds: float) -> None:
        pass

    with serve(server) as base:
        web = WebApi(session, gap=(0.0, 0.0))
        http: AsyncSession[Any] = AsyncSession()

        def make() -> TransferCheck:
            return TransferCheck(
                cloud,
                TransferApi(web, endpoints=endpoints(base)),
                http,
                root="归档",
                workdir=tmp_path / "自检",
                size=800 * KIB,
                speed_size=200 * KIB,
                speed_files=(1, 5, 8),
                part_size=100 * KIB,
                oss=OssClient(http, endpoint=base, virtual_host=False),
                settle=settle,
            )

        yield Rig(cloud, make)
        await http.close()
        await web.close()


async def test_check_passes_and_leaves_only_recycled_files(rig: Rig) -> None:
    report = await rig.make().run()
    assert [(step.name, step.ok) for step in report.steps] == [(name, True) for name in STEPS], report.steps
    assert report.ok
    assert "自检(1).bin" in next(step.detail for step in report.steps if step.name == "同名文件的处理")
    assert list(rig.cloud.tree()) == ["/别的/不要动.mp4"]
    assert rig.cloud.dirs() == {"/别的", "/归档", "/归档/打包暂存"}


async def test_speed_starts_after_every_file_is_registered(rig: Rig) -> None:
    """测速不含向 115 的接口排队: 几个文件都登记完才一起传, 下载地址都取好才一起下. 看最后一轮 (8 个文件)."""
    await rig.make().run()
    requests = rig.cloud.server.requests
    last_link = max(index for index, name in enumerate(requests) if name == "downurl")
    before = max(index for index, name in enumerate(requests[:last_link]) if name == "cdn")
    last_round = requests[before + 1 : last_link + 1]
    assert last_round.count("downurl") == 8
    registering = last_round[: max(index for index, name in enumerate(last_round) if name == "init")]
    assert registering.count("bucket") < 8  # 只有各文件的开始请求, 还没有传数据


async def test_check_reports_corrupt_download(rig: Rig) -> None:
    rig.cloud.server.corrupt = True
    report = await rig.make().run()
    failed = [step for step in report.steps if not step.ok]
    assert [step.name for step in failed] == [
        "下载中断后接着下",
        "几个文件同时下载",
        "速度 (1 个文件)",
        "速度 (5 个文件)",
        "速度 (8 个文件)",
    ] and "不一致" in failed[0].detail
    assert not report.ok


@pytest.mark.parametrize(
    ("endpoint", "status", "failed", "cleaned"),
    [
        ("init", 405, "上传中断后接着传", False),
        ("cdn", 429, "下载中断后接着下", False),
        ("init", 502, "上传中断后接着传", True),
    ],
    ids=["throttled-upload", "throttled-download", "server-down"],
)
async def test_check_stops_at_once_when_refused(
    rig: Rig, endpoint: str, status: int, failed: str, cleaned: bool
) -> None:
    server = rig.cloud.server
    server.status_once[endpoint] = [status] * 20
    seen: list[str] = []
    check = rig.make()
    check._on_step = lambda step: seen.append(step.name)
    report = await check.run()
    assert next(step.name for step in report.steps if not step.ok) == failed
    assert [step.name for step in report.steps][-2:] == [failed, "清理"]
    assert report.steps[-1].ok is cleaned and ("/归档/打包暂存/传输自检" in rig.cloud.dirs()) is not cleaned
    assert server.requests[-1] == endpoint and server.status_once[endpoint] == [status] * 19
    assert ("delete" in rig.cloud.calls) is cleaned
    assert seen == [step.name for step in report.steps]


async def test_check_refuses_folder_with_existing_content(rig: Rig) -> None:
    rig.cloud.add("/归档/打包暂存/传输自检/别人的.bin", size=1)
    report = await rig.make().run()
    assert [(step.name, step.ok) for step in report.steps] == [("准备", False)]
    assert "/归档/打包暂存/传输自检/别人的.bin" in rig.cloud.tree()


async def test_check_clears_what_an_earlier_run_left(rig: Rig) -> None:
    rig.cloud.server.status_once["cdn"] = [429]
    assert not (await rig.make().run()).ok
    assert any("传输自检" in path for path in rig.cloud.tree())
    report = await rig.make().run()
    assert report.ok, report.steps
    assert list(rig.cloud.tree()) == ["/别的/不要动.mp4"]


async def test_check_propagates_errors_before_it_starts(rig: Rig) -> None:
    rig.cloud.fail["list_page"] = Throttled("操作太频繁", code=990009)
    with pytest.raises(Throttled):
        await rig.make().run()


async def test_check_reads_files_off_the_event_loop(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """(fork, Q248) 自检核对下载内容时整份读两个文件: 放线程里读, 不在事件循环上读盘 (大文件会把别的页面一起卡住)."""
    import threading
    from pathlib import Path

    on_loop: list[str] = []
    real = Path.read_bytes

    def spy(self: Path) -> bytes:
        if threading.current_thread() is threading.main_thread():
            on_loop.append(self.name)
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", spy)
    report = await rig.make().run()

    assert report.ok, report.steps
    assert on_loop == []
