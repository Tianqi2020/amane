"""下载与上传: 对本机上的假 115 传输服务跑完整流程 (``transfer_server.py``)."""

from __future__ import annotations

import asyncio
import hashlib
import io
import random
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio
from curl_cffi.requests import AsyncSession
from structlog.testing import capture_logs

from amane.cloud115.api import Cloud115LoginApp, Rejected, Session, Throttled, Unreachable
from amane.cloud115.transfer.api import TransferApi
from amane.cloud115.transfer.download import RETRY_WAITS, ChecksumMismatch, Download, run_together
from amane.cloud115.transfer.oss import OssClient
from amane.cloud115.transfer.slots import Lane, Slots
from amane.cloud115.transfer.upload import Upload, part_size_for
from amane.cloud115.web_api import WebApi

from .transfer_server import USER_ID, Fake115, endpoints, serve

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

pytestmark = pytest.mark.asyncio(loop_scope="function")

CONTENT = random.Random(115).randbytes(100_000)
SHA1 = hashlib.sha1(CONTENT).hexdigest().upper()


@dataclass
class Bench:
    fake: Fake115
    api: TransferApi
    oss: OssClient
    http: AsyncSession[Any]
    waits: list[float] = field(default_factory=list)
    moved: list[int] = field(default_factory=list)

    async def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)

    def download(self, target: Path, *, sha1: str = SHA1, slots: Slots | None = None, workers: int = 5) -> Download:
        return Download(
            self.http,
            lambda: self.api.download_link("abc"),
            target,
            size=len(CONTENT),
            sha1=sha1,
            slots=slots or Slots(5),
            lane=Lane.BACKGROUND,
            workers=workers,
            segment=10_000,
            on_bytes=self.moved.append,
            sleep=self.sleep,
        )

    def upload(self, path: Path, *, name: str = "示例.rar", part_size: int = 30_000) -> Upload:
        return Upload(
            self.api,
            self.oss,
            path,
            folder_id="77",
            name=name,
            sha1=hashlib.sha1(path.read_bytes()).hexdigest(),
            slots=Slots(1),
            lane=Lane.USER,
            part_size=part_size,
            on_bytes=self.moved.append,
            sleep=self.sleep,
        )


@pytest_asyncio.fixture(loop_scope="function")
async def bench(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Bench]:
    fake = Fake115(files={"abc": CONTENT})
    fake.install_keys(monkeypatch)
    session = Session(
        cookies={"UID": f"{USER_ID}_A1_x"},
        user_id=USER_ID,
        user_name=None,
        app=Cloud115LoginApp.TV,
        logged_in_at=datetime.now(UTC),
    )
    with serve(fake) as base:
        web = WebApi(session, gap=(0.0, 0.0))
        http: AsyncSession[Any] = AsyncSession()
        api = TransferApi(web, endpoints=endpoints(base))
        yield Bench(fake, api, OssClient(http, endpoint=base, virtual_host=False), http)
        await http.close()
        await web.close()


# --- 下载 ---


async def test_download_in_parallel_within_slots(bench: Bench, tmp_path: Path) -> None:
    bench.fake.delay_s, bench.fake.link_query = 0.02, "?c=5"
    target = tmp_path / "新文件夹" / "示例.rar"
    assert await bench.download(target, slots=Slots(3)).run() == target
    assert target.read_bytes() == CONTENT
    assert [item.name for item in target.parent.iterdir()] == ["示例.rar"]
    assert sum(bench.moved) == len(CONTENT)
    assert 1 < bench.fake.most_active <= 3
    assert bench.fake.requests.count("downurl") == 1


async def test_download_continues_after_cuts(bench: Bench, tmp_path: Path) -> None:
    bench.fake.cut_after = [4_000, 1_000, 2_500]
    target = tmp_path / "a.rar"
    await bench.download(target, workers=1).run()
    assert target.read_bytes() == CONTENT
    assert bench.fake.ranges[:4] == [(0, 9_999), (4_000, 9_999), (5_000, 9_999), (7_500, 9_999)]
    assert bench.waits == [RETRY_WAITS[0]] * 3
    assert sum(bench.moved) == len(CONTENT)


async def test_download_resumes_finished_segments_after_restart(bench: Bench, tmp_path: Path) -> None:
    target = tmp_path / "a.rar"
    bench.fake.cut_after = [10_000, 10_000, 10_000] + [0] * 20
    with pytest.raises(Unreachable, match="下载中断"):
        await bench.download(target, workers=1).run()
    assert not target.exists()
    bench.fake.cut_after = []
    bench.fake.ranges.clear()
    bench.moved.clear()
    await bench.download(target, workers=1).run()
    assert target.read_bytes() == CONTENT
    assert bench.fake.ranges[0] == (30_000, 39_999) and len(bench.fake.ranges) == 7
    assert bench.moved[0] == 30_000 and sum(bench.moved) == len(CONTENT)


async def test_download_ignores_progress_of_another_file(bench: Bench, tmp_path: Path) -> None:
    target = tmp_path / "a.rar"
    (tmp_path / "a.rar.part").write_bytes(bytes(len(CONTENT)))
    (tmp_path / "a.rar.part.json").write_text(
        '{"size": 100000, "sha1": "OTHER", "segment": 10000, "done": [0, 1, 2]}', encoding="utf-8"
    )
    await bench.download(target).run()
    assert target.read_bytes() == CONTENT


async def test_download_checksum_mismatch_leaves_nothing(bench: Bench, tmp_path: Path) -> None:
    bench.fake.corrupt = True
    with pytest.raises(ChecksumMismatch):
        await bench.download(tmp_path / "a.rar").run()
    assert list(tmp_path.iterdir()) == []


async def test_download_renews_expired_link_once(bench: Bench, tmp_path: Path) -> None:
    first = bench.download(tmp_path / "a.rar", workers=1)
    fetch = first._stream

    async def expire_midway(*args: Any) -> str | None:
        if len(bench.fake.ranges) == 4:
            bench.fake.links_valid_from = 2
        return await fetch(*args)

    first._stream = expire_midway  # type: ignore[method-assign]
    await first.run()
    assert (tmp_path / "a.rar").read_bytes() == CONTENT
    assert bench.fake.requests.count("downurl") == 2


@pytest.mark.parametrize(
    ("query", "server_allows", "most", "refused"),
    [
        ("?t=1&c=2&f=3", 2, 2, 0),
        ("?t=1&c=1", 1, 1, 0),
        ("?t=1&c=0", None, 5, 0),
        ("?t=1", 2, 2, 0),
        ("?c=坏", 2, 2, 0),
        ("?c=0", 2, 2, 3),
    ],
    ids=["written-in-link", "single", "unlimited", "not-written", "malformed", "link-is-wrong"],
)
async def test_download_opens_link_no_more_than_allowed(
    bench: Bench, tmp_path: Path, query: str, server_allows: int | None, most: int, refused: int
) -> None:
    bench.fake.link_query, bench.fake.open_limit, bench.fake.delay_s = query, server_allows, 0.05
    target = tmp_path / "a.rar"
    download = bench.download(target)
    stream, refuse, started, seen = download._stream, download._refused, [], []

    async def late(*args: Any) -> str | None:
        started.append(None)  # (fork, Q343) 各条连接错开到达, 像繁忙的机器上那样
        await asyncio.sleep(0.1 * min(len(started) - 1, 4))
        return await stream(*args)

    async def count(*args: Any) -> None:
        await refuse(*args)
        seen.append(None)

    download._stream, download._refused = late, count  # type: ignore[method-assign]
    bench.fake.release_when = lambda: bench.fake.active >= most and len(seen) >= refused
    await download.run()
    assert target.read_bytes() == CONTENT
    assert bench.fake.most_active == most
    if refused:
        # 服务端数到几次拒绝随分段开连接的先后变化: 上限在第一次被拒后就调低, 后开的分段不再去连
        assert 1 <= bench.fake.refused <= 5
    else:
        assert bench.fake.refused == 0
    assert bench.fake.requests.count("downurl") == 1  # 地址没有失效, 不重新取


async def test_download_waiting_for_its_own_link_leaves_slots_to_others(bench: Bench, tmp_path: Path) -> None:
    bench.fake.link_query, bench.fake.open_limit, bench.fake.delay_s = "?c=1", 1, 0.2
    slots = Slots(3)
    await run_together(bench.download(tmp_path / f"{name}.rar", slots=slots).run() for name in "甲乙丙")
    assert bench.fake.most_active == 3 and bench.fake.refused == 0


class SlowToClose(io.BufferedRandom):
    def close(self) -> None:
        time.sleep(0.2)
        super().close()


async def test_download_refused_on_every_connection_stops(bench: Bench, tmp_path: Path) -> None:
    """被拒绝的那一段关文件时, 别的分段还没被取消, 也不能再去连."""
    bench.fake.link_query, bench.fake.open_limit = "?c=5", 0
    download = bench.download(tmp_path / "a.rar")
    download._open_part = lambda: SlowToClose(io.FileIO(download._part, "r+b"))  # type: ignore[method-assign]
    refused, seen = download._refused, []

    async def count(*args: Any) -> None:
        # 数下载端收到的拒绝. 服务端发出的不作数: 拒绝在路上断了连接时, 下载端按中断重试, 服务端会多数几次
        seen.append(args)
        await refused(*args)

    download._refused = count  # type: ignore[method-assign]
    with pytest.raises(Throttled):
        await download.run()
    assert 1 <= len(seen) <= 5 and bench.fake.requests.count("downurl") == 1


async def test_download_renews_link_expired_for_all_connections_once(bench: Bench, tmp_path: Path) -> None:
    bench.fake.link_query, bench.fake.delay_s = "?c=5", 0.02
    download = bench.download(tmp_path / "a.rar")
    fetch = download._stream

    async def expire_midway(*args: Any) -> str | None:
        if len(bench.fake.ranges) >= 5:
            bench.fake.links_valid_from = 2
        return await fetch(*args)

    download._stream = expire_midway  # type: ignore[method-assign]
    await download.run()
    assert (tmp_path / "a.rar").read_bytes() == CONTENT
    assert bench.fake.requests.count("downurl") == 2


async def test_refusal_is_logged_without_address_or_cookie(bench: Bench, tmp_path: Path) -> None:
    bench.fake.link_query, bench.fake.open_limit = "?c=1&u=2", 0
    with capture_logs() as logs, pytest.raises(Throttled):
        await bench.download(tmp_path / "a.rar").run()
    [entry] = [log for log in logs if log["event"] == "cloud115 download refused"]
    assert entry["status"] == 403 and entry["body"] == "<h1>403 Forbidden</h1> /a.rar?…"
    assert "secret" not in str(entry) and "u=2" not in str(entry)


@pytest.mark.parametrize(
    ("statuses", "error"),
    [([403, 403], Throttled), ([429], Throttled), ([502] * 9, Unreachable)],
    ids=["refused-new-link", "too-many-requests", "server-down"],
)
async def test_download_stops_when_refused(
    bench: Bench, tmp_path: Path, statuses: list[int], error: type[Exception]
) -> None:
    bench.fake.status_once["cdn"] = statuses
    with pytest.raises(error):
        await bench.download(tmp_path / "a.rar", workers=1).run()


async def test_download_link_missing_file(bench: Bench) -> None:
    with pytest.raises(Rejected, match="没有给下载地址"):
        await bench.api.download_link("gone")


# --- 上传 ---


def _file(tmp_path: Path, content: bytes = CONTENT) -> Path:
    path = tmp_path / "本机.rar"
    path.write_bytes(content)
    return path


async def test_upload_sends_parts_and_cleans_up(bench: Bench, tmp_path: Path) -> None:
    result = await bench.upload(_file(tmp_path)).run()
    assert (result.reused, result.confirmed) == (False, True)
    assert bench.fake.stored[result.pick_code] == ("U_1_77", "示例.rar", CONTENT)
    assert bench.moved == [30_000, 30_000, 30_000, 10_000]
    assert [item.name for item in tmp_path.iterdir()] == ["本机.rar"]


async def test_upload_small_and_empty_files(bench: Bench, tmp_path: Path) -> None:
    for content in (b"small", b""):
        result = await bench.upload(_file(tmp_path, content)).run()
        assert bench.fake.stored[result.pick_code][2] == content


async def test_upload_reuses_known_content(bench: Bench, tmp_path: Path) -> None:
    bench.fake.known.add(SHA1)
    result = await bench.upload(_file(tmp_path)).run()
    assert result.reused and bench.moved == [] and "bucket" not in bench.fake.requests


async def test_upload_resumes_after_restart(bench: Bench, tmp_path: Path) -> None:
    path = _file(tmp_path)
    # 第一次: 新建任务与两块成功, 之后存储服务一直出错
    first = bench.upload(path)
    put = bench.oss.put_part

    async def fail_third(*args: Any) -> Any:
        if args[3] == 3:
            raise Unreachable("断网")
        return await put(*args)

    bench.oss.put_part = fail_third  # type: ignore[method-assign]
    with pytest.raises(Unreachable):
        await first.run()
    assert len(bench.waits) == 5
    bench.oss.put_part = put  # type: ignore[method-assign]
    bench.moved.clear()
    result = await bench.upload(path).run()
    assert bench.fake.stored[result.pick_code][2] == CONTENT
    assert bench.moved == [60_000, 30_000, 10_000]
    assert bench.fake.requests.count("init") == 2  # 登记一次 + 核对一段, 续传不再登记


async def test_upload_starts_over_when_task_expired_or_file_changed(bench: Bench, tmp_path: Path) -> None:
    path = _file(tmp_path)
    state = tmp_path / "本机.rar.upload.json"
    for sha1 in (SHA1, "OTHER"):
        state.write_text(
            f'{{"size": 100000, "sha1": "{sha1}", "folder_id": "77", "name": "示例.rar", "pick_code": "old",'
            ' "upload_id": "up-old", "part_size": 30000}',
            encoding="utf-8",
        )
        result = await bench.upload(path).run()
        assert result.pick_code != "old" and result.confirmed
        assert bench.fake.stored[result.pick_code][2] == CONTENT


async def test_upload_renews_token_once(bench: Bench, tmp_path: Path) -> None:
    bench.fake.tokens_valid_from = 2
    result = await bench.upload(_file(tmp_path)).run()
    assert result.confirmed and bench.fake.requests.count("token") == 2


async def test_upload_reports_unconfirmed_when_reply_lost(bench: Bench, tmp_path: Path) -> None:
    bench.fake.lose_finish_reply = True
    path = _file(tmp_path)
    result = await bench.upload(path).run()
    assert not result.confirmed and result.pick_code in bench.fake.stored
    # 重启后同样只报未确认, 不会再传一份
    assert await bench.upload(path).run() == result
    assert len(bench.fake.stored) == 1


@pytest.mark.parametrize(
    ("name", "statuses", "error", "message"),
    [
        ("拒绝.rar", [], Rejected, "校验失败"),
        ("a.rar", [405], Throttled, "风控"),
        ("a.rar", [401, 401, 401], Unreachable, "没有接受上传登记"),
    ],
)
async def test_upload_init_failures(
    bench: Bench, tmp_path: Path, name: str, statuses: list[int], error: type[Exception], message: str
) -> None:
    bench.fake.status_once["init"] = statuses
    with pytest.raises(error, match=message):
        await bench.upload(_file(tmp_path), name=name).run()


async def test_upload_init_retries_stray_401(bench: Bench, tmp_path: Path) -> None:
    bench.fake.status_once["init"] = [401]
    assert (await bench.upload(_file(tmp_path)).run()).confirmed


async def test_part_size_keeps_within_part_limit() -> None:
    assert part_size_for(10) == 16 * 1024 * 1024
    big = 115 * 1024**3
    assert -(-big // part_size_for(big, 1024 * 1024)) <= 9000


# --- 名额 ---


async def test_slots_prefer_user_and_cap_background() -> None:
    slots = Slots(2, background_limit=1)
    order: list[str] = []
    release = asyncio.Event()

    async def hold(name: str, lane: Lane) -> None:
        async with slots.take(lane):
            order.append(name)
            await release.wait()

    tasks = [asyncio.create_task(hold(name, Lane.BACKGROUND)) for name in ("b1", "b2")]
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert order == ["b1"]
    tasks += [asyncio.create_task(hold(name, Lane.USER)) for name in ("u1", "u2")]
    for _ in range(4):
        await asyncio.sleep(0)
    assert order == ["b1", "u1"] and slots.used == 2
    tasks[1].cancel()
    release.set()
    await asyncio.gather(*tasks, return_exceptions=True)
    assert order == ["b1", "u1", "u2"] and slots.used == 0


async def test_slots_resize_wakes_waiters_and_rejects_zero() -> None:
    slots = Slots(1)
    async with slots.take(Lane.BACKGROUND):
        waiting = asyncio.create_task(slots.take(Lane.BACKGROUND).__aenter__())
        await asyncio.sleep(0)
        assert slots.used == 1
        slots.resize(2)
        await waiting
        assert slots.used == 2
    with pytest.raises(ValueError, match="至少为 1"):
        slots.resize(0)
