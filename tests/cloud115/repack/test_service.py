"""后台服务: 开关与重启、让给盘点、试做几份、不具备条件时停下并说明原因."""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio
from sqlmodel import select
from structlog.testing import capture_logs

from amane.app.alerts import AlertBoard
from amane.cloud115.api import Cloud115LoginApp, LoginLost, Session
from amane.cloud115.apply import Applier
from amane.cloud115.classify import Classifier
from amane.cloud115.connection import Connection, ConnectionHub, connect_web
from amane.cloud115.repack.pipeline import Repacker, batch_of
from amane.cloud115.repack.service import (
    Cloud115PauseReason,
    Cloud115RepackPhase,
    NotReady,
    RepackService,
)
from amane.cloud115.scope import Scope
from amane.cloud115.session_store import load_session, save_session
from amane.cloud115.stops import REPACK_FOLDER
from amane.cloud115.transfer.courier import TransferSlots
from amane.cloud115.transfer.slots import Lane, Slots
from amane.config import HotSettings
from amane.config.manager import Cloud115Config, NetworkConfig, SurfsharkConfig
from amane.db.cloud115_models import Cloud115OriginalProblem, Cloud115OriginalStatus
from amane.db.models import DiscardPack, Library
from amane.db.repos.cloud115_originals import OriginalQuery
from amane.enums import TaskType
from amane.llm.service_process import terminate_tree
from amane.net.mihomo_line import WireGuardNode, mihomo_line
from amane.net.surfshark import NodeCatalog
from tests.helpers import LOAD_TOLERANT_TIMEOUT

from ..fake_mihomo import PRIVATE_KEY, node
from ..jobs.links import FakeLinks
from .bench import CONFIG, VIDEO, Bench, archive, headers

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

    from amane.cloud115.transfer.courier import Courier
    from amane.db.cloud115_models import Cloud115RepackState
    from amane.db.repository import Repository

    from ..fake_mihomo import Mihomo


_PACKED = "*/new/*.rar"


class Stage:
    """一个连着内存里的 115 的后台服务."""

    def __init__(self, bench: Bench, data_dir: Path) -> None:
        self.bench = bench
        self.data_dir = data_dir
        self.hot = HotSettings(discard=bench.discard, cloud115=CONFIG)
        self.alerts = AlertBoard()
        self.connected = 0
        self.lines: list[str | None] = []
        """每次连接用的专用线路."""
        self.slots = TransferSlots(5, 5)
        self.gate: asyncio.Event | None = None
        self.service = self.make()

    def make(self) -> RepackService:
        def connect(_session: Session, _cfg: Cloud115Config, _data_dir: Path, line: str | None) -> Connection:
            self.connected += 1
            self.lines.append(line)
            return Connection(
                self.bench.cloud, self.slots, lambda _lane: self._courier(), FakeLinks(self.bench.courier)
            )

        async def sleep(_seconds: float) -> None:
            await asyncio.sleep(0)

        make_repacker = partial(Repacker, read_headers=headers, sleep=sleep)
        return RepackService(
            self.bench.repo,
            lambda: self.hot,
            self.data_dir,
            alerts=self.alerts,
            hub=ConnectionHub(lambda: self.hot, self.data_dir, repo=self.bench.repo, connect=connect),
            make_repacker=make_repacker,
            poll=0.01,
        )

    def _courier(self) -> Courier:
        return self.bench.courier

    def change(self, **cloud115: object) -> None:
        self.hot = self.hot.model_copy(update={"cloud115": CONFIG.model_copy(update=cloud115)})

    async def state(self) -> Cloud115RepackState:
        return await self.bench.repo.cloud115_repack_state()

    async def counts(self) -> dict[Cloud115OriginalStatus, int]:
        return {status: n for status, n in (await self.bench.repo.cloud115_original_totals()).counts.items() if n}

    def reason(self) -> str | None:
        return next((alert.params["reason"] for alert in self.alerts.items()), None)


async def _until(check: Callable[[], object]) -> None:
    async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
        while not check():
            await asyncio.sleep(0.01)


async def _settled(stage: Stage) -> Cloud115RepackState:
    """等到自己停下. 状态先写进库再登记告警, 告警也要等到."""
    async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
        while (state := await stage.state()).running:
            await asyncio.sleep(0.01)
    if state.stopped is not None:
        await _until(lambda: stage.reason() == state.stopped)
    return state


@pytest_asyncio.fixture
async def stage(repo: Repository, fake_rar: str, tmp_path: Path, holds_ready: None) -> AsyncGenerator[Stage]:
    bench = Bench(repo, fake_rar, tmp_path / "work")
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    save_session(data_dir, Session({"UID": "1"}, "1", None, Cloud115LoginApp.TV, datetime.now(UTC)))
    for index in range(1, 5):
        bench.courier.put(f"/片/ABC-{index:03d}.rar", archive({f"ABC-{index:03d}.mp4": VIDEO}))
    await bench.scan()
    stage = Stage(bench, data_dir)
    yield stage
    await stage.service.aclose()


@pytest.mark.asyncio
async def test_trial_stops_then_continues_to_the_end(stage: Stage) -> None:
    stage.service.start()
    await stage.service.begin(trial=3)
    state = await _settled(stage)
    assert (state.stopped, state.trial_left) == (Cloud115PauseReason.TRIAL_DONE, None)
    assert await stage.counts() == {Cloud115OriginalStatus.VERIFIED: 3, Cloud115OriginalStatus.PENDING: 1}
    assert stage.reason() == Cloud115PauseReason.TRIAL_DONE and stage.service.live.phase is Cloud115RepackPhase.OFF

    await stage.service.begin()
    assert stage.reason() is None
    await _until(lambda: stage.service.live.phase is Cloud115RepackPhase.IDLE)
    assert await stage.counts() == {Cloud115OriginalStatus.VERIFIED: 4}
    assert (await stage.state()).running  # 有新的原档还会接着做
    assert not any((stage.data_dir / REPACK_FOLDER).iterdir())


@pytest.mark.asyncio
async def test_new_original_is_picked_up(stage: Stage) -> None:
    stage.service.start()
    await stage.service.begin()
    await _until(lambda: stage.service.live.phase is Cloud115RepackPhase.IDLE)
    async with stage.service.hub.quiet():
        stage.bench.courier.put("/片/ABC-009.mp4", VIDEO)
        await stage.bench.scan()
    async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
        while (await stage.counts()).get(Cloud115OriginalStatus.VERIFIED) != 5:
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_quiet_and_pause_keep_progress(stage: Stage, monkeypatch: pytest.MonkeyPatch) -> None:
    """让给盘点时停在半路, 出来接着做; 暂停后重启仍停着."""
    gate = asyncio.Event()
    upload = stage.bench.courier.upload

    async def slow(*args: object, **kwargs: object) -> object:
        await gate.wait()
        return await upload(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(stage.bench.courier, "upload", slow)
    stage.service.start()
    await stage.service.begin(trial=2)
    async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
        while (await stage.counts()).get(Cloud115OriginalStatus.WORKING) != 2:
            await asyncio.sleep(0.01)
    async with stage.service.hub.quiet():
        connected = stage.connected
        await _until(lambda: stage.service.live.phase is Cloud115RepackPhase.WAITING)
        await asyncio.sleep(0.05)
        assert stage.connected == connected and stage.service.live.phase is Cloud115RepackPhase.WAITING
    await _until(lambda: stage.connected > connected)
    await stage.service.pause()
    assert await stage.counts() == {Cloud115OriginalStatus.WORKING: 2, Cloud115OriginalStatus.PENDING: 2}
    await stage.service.aclose()

    gate.set()
    stage.service = stage.make()
    stage.service.start()
    await asyncio.sleep(0.05)
    assert stage.reason() is None and await stage.counts() == {
        Cloud115OriginalStatus.WORKING: 2,
        Cloud115OriginalStatus.PENDING: 2,
    }
    await stage.service.begin(trial=2)
    await _settled(stage)
    assert await stage.counts() == {Cloud115OriginalStatus.VERIFIED: 2, Cloud115OriginalStatus.PENDING: 2}


@pytest.mark.asyncio
async def test_restart_goes_on(stage: Stage) -> None:
    await stage.service.begin()
    stage.service = stage.make()
    stage.service.start()
    await _until(lambda: stage.service.live.phase is Cloud115RepackPhase.IDLE)
    assert await stage.counts() == {Cloud115OriginalStatus.VERIFIED: 4}


@pytest.mark.asyncio
async def test_abort_clears_local_files(stage: Stage, monkeypatch: pytest.MonkeyPatch) -> None:
    async def stuck(*_args: object, **_kwargs: object) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(stage.bench.courier, "upload", stuck)
    stage.service.start()
    await stage.service.begin()
    work = stage.data_dir / REPACK_FOLDER
    await _until(lambda: list(work.glob(_PACKED)))
    await stage.service.abort()
    assert not work.exists() and await stage.counts() == {Cloud115OriginalStatus.PENDING: 4}
    assert not (await stage.state()).running and stage.reason() is None


@pytest.mark.asyncio
async def test_login_lost_stops_and_forgets_login(stage: Stage) -> None:
    stage.bench.courier.fail["download"] = [LoginLost("登录失效")]
    with capture_logs() as logs:
        stage.service.start()
        await stage.service.begin()
        state = await _settled(stage)
        await _until(stage.reason)
    [stopped] = [entry for entry in logs if entry["event"] == "cloud115 repack stopped"]
    assert (stopped["log_level"], stopped["reason"], stopped["detail"]) == ("warning", "login_lost", "登录失效")
    assert (state.stopped, state.error) == (Cloud115PauseReason.LOGIN_LOST, "登录失效")
    await _until(stage.reason)  # 告警在记完状态之后才挂
    assert load_session(stage.data_dir) is None and stage.reason() == Cloud115PauseReason.LOGIN_LOST
    with pytest.raises(NotReady) as refused:
        await stage.service.begin()
    assert refused.value.reason is Cloud115PauseReason.NOT_LOGGED_IN


@pytest.mark.asyncio
async def test_no_room_on_115(stage: Stage) -> None:
    stage.bench.cloud.space = (100 * 1024**3, 60 * 1024**3)
    stage.service.start()
    await stage.service.begin()
    assert (await _settled(stage)).stopped == Cloud115PauseReason.CLOUD_FULL
    assert await stage.counts() == {Cloud115OriginalStatus.PENDING: 4}


async def _bad_password(stage: Stage) -> None:
    stage.hot = stage.hot.model_copy(update={"discard": stage.bench.discard.model_copy(update={"password": ""})})


async def _no_rar(stage: Stage) -> None:
    stage.hot = stage.hot.model_copy(
        update={"discard": stage.bench.discard.model_copy(update={"rar_path": str(stage.data_dir / "没有")})}
    )


async def _missing_folder(stage: Stage) -> None:
    stage.change(repack_folder=str(stage.data_dir / "没有"))


async def _relative_folder(stage: Stage) -> None:
    stage.change(repack_folder="临时")


async def _inside_library(stage: Stage) -> None:
    async with stage.bench.repo._session() as session:
        session.add(Library(name="库", path=str(stage.data_dir)))
        await session.commit()


@pytest.mark.parametrize(
    ("spoil", "reason", "text"),
    [
        pytest.param(_bad_password, Cloud115PauseReason.NO_PASSWORD, "密码", id="没设密码"),
        pytest.param(_no_rar, Cloud115PauseReason.NO_RAR, "rar", id="找不到 rar"),
        pytest.param(_missing_folder, Cloud115PauseReason.BAD_FOLDER, "不存在", id="临时文件夹不存在"),
        pytest.param(_relative_folder, Cloud115PauseReason.BAD_FOLDER, "完整路径", id="临时文件夹不是完整路径"),
        pytest.param(_inside_library, Cloud115PauseReason.BAD_FOLDER, "媒体库", id="临时文件夹在媒体库里"),
    ],
)
@pytest.mark.asyncio
async def test_not_ready(
    stage: Stage, spoil: Callable[[Stage], object], reason: Cloud115PauseReason, text: str
) -> None:
    """开始时说清缺什么; 开着时条件变了就停下, 原因相同."""
    await stage.service.begin()
    await spoil(stage)  # type: ignore[misc]
    with pytest.raises(NotReady, match=text) as refused:
        await stage.service.begin()
    assert refused.value.reason is reason
    stage.service.start()
    assert (await _settled(stage)).stopped == reason
    assert stage.reason() == reason and stage.connected == 0


@pytest.mark.asyncio
async def test_waits_for_unfinished_scan(stage: Stage) -> None:
    await stage.bench.repo.cloud115_open_scan()
    stage.service.start()
    await stage.service.begin()
    await _until(lambda: stage.service.live.phase is Cloud115RepackPhase.WAITING)
    await asyncio.sleep(0.05)
    assert stage.connected == 0 and (await stage.state()).running


@pytest.mark.asyncio
async def test_makes_way_for_disk_tasks(stage: Stage, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(stage.bench.courier, "upload", _stuck)
    monkeypatch.setattr("amane.cloud115.repack.runner._LOOK_EVERY_S", 0.01)
    task = await stage.bench.repo.create_task(TaskType.ORGANIZE, {"metadata_id": 1})
    stage.service.start()
    await stage.service.begin()
    await _until(lambda: stage.service.live.phase is Cloud115RepackPhase.WORKING)
    claimed = await stage.bench.repo.claim_next_task()
    assert claimed is not None and claimed.id == task.id
    await _until(lambda: stage.service.live.phase is Cloud115RepackPhase.YIELDING)
    assert (await _free(stage.slots.downloads), await _free(stage.slots.uploads)) == (3, 5)


async def _free(slots: Slots) -> int:
    """一共能同时占几个."""
    async with AsyncExitStack() as stack:
        taken = 0
        while True:
            try:
                await asyncio.wait_for(stack.enter_async_context(slots.take(Lane.BACKGROUND)), 0.5)
            except TimeoutError:
                return taken
            taken += 1


async def _until_free(stage: Stage, expected: tuple[int, int]) -> None:
    """等到下载、上传名额是 ``expected`` (设置改了要过一轮才生效)."""
    async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
        while (await _free(stage.slots.downloads), await _free(stage.slots.uploads)) != expected:
            await asyncio.sleep(0.01)


async def _stuck(*_args: object, **_kwargs: object) -> None:
    await asyncio.Event().wait()


@pytest.mark.asyncio
async def test_moved_work_folder_leaves_nothing_behind(stage: Stage, monkeypatch: pytest.MonkeyPatch) -> None:
    """做的途中换临时文件夹: 马上换过去, 旧文件夹里的中间文件删掉, 打好没传的包不再占着钥匙."""
    old, new = stage.data_dir / REPACK_FOLDER, stage.data_dir / "别处"
    new.mkdir()
    with monkeypatch.context() as patch:
        patch.setattr(stage.bench.courier, "upload", _stuck)
        patch.setattr("amane.cloud115.repack.runner._LOOK_EVERY_S", 0.01)
        stage.service.start()
        await stage.service.begin()
        await _until(lambda: list(old.glob(_PACKED)))
        stage.change(repack_folder=str(new))
        await _until(lambda: len(list(new.glob(f"{REPACK_FOLDER}/{_PACKED}"))) == 4)
        assert not old.exists() and stage.connected == 2
        async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):  # 写完文件才转正登记
            while True:
                async with stage.bench.repo._session() as session:
                    packs = (await session.exec(select(DiscardPack))).all()
                if [Path(pack.path).is_relative_to(new) for pack in packs if pack.retired_at is None] == [True] * 4:
                    break
                await asyncio.sleep(0.01)
        await stage.service.pause()
    await stage.service.begin()
    await _until(lambda: stage.service.live.phase is Cloud115RepackPhase.IDLE)
    assert await stage.counts() == {Cloud115OriginalStatus.VERIFIED: 4}


@pytest.mark.asyncio
async def test_lines_follow_settings_while_running(stage: Stage, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(stage.bench.courier, "upload", _stuck)
    monkeypatch.setattr("amane.cloud115.repack.runner._LOOK_EVERY_S", 0.01)

    stage.change(repack_downloads=2, repack_uploads=1)
    stage.service.start()
    await stage.service.begin()
    await _until(lambda: stage.service.live.phase is Cloud115RepackPhase.WORKING)
    await _until_free(stage, (2, 1))
    stage.change(repack_downloads=4, repack_uploads=3)
    await _until_free(stage, (4, 3))
    assert stage.connected == 1


@pytest.mark.asyncio
async def test_changes_reach_the_waiting_list(stage: Stage, monkeypatch: pytest.MonkeyPatch) -> None:
    """设置改了不用谁来叫; 用户改选来源时没轮到的那几份马上跟着改, 做的途中也一样."""

    async def total() -> int:
        return sum((await stage.counts()).values())

    async def becomes(expected: int) -> None:
        async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
            while await total() != expected:
                await asyncio.sleep(0.01)

    monkeypatch.setattr(stage.bench.courier, "upload", _stuck)
    monkeypatch.setattr("amane.cloud115.repack.runner._LOOK_EVERY_S", 0.01)
    stage.service.start()
    stage.change(trusted_paths=[])
    await becomes(0)
    stage.change(repack_uploads=1)
    await becomes(4)
    await stage.service.begin()
    await _until(lambda: stage.service.live.phase is Cloud115RepackPhase.WORKING)
    repo = stage.bench.repo
    waiting = (await repo.cloud115_next_originals(9))[-1]
    assert waiting.status == Cloud115OriginalStatus.PENDING
    await repo.cloud115_annotate(waiting.source_id, version="MGSTAGE")
    stage.service.touch()
    assert waiting.id is not None
    async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
        while (row := await repo.cloud115_original(waiting.id)) is None or row.version == waiting.version:
            await asyncio.sleep(0.01)
    assert row.version_folder == "MGSTAGE-原版" and stage.connected == 1


@pytest.mark.asyncio
async def test_daily_limit_waits_until_raised(stage: Stage, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("amane.cloud115.repack.runner._LOOK_EVERY_S", 0.01)
    monkeypatch.setattr("amane.cloud115.repack.service._GB", 1)
    stage.change(repack_daily_gb=1, repack_max_gb=100_000)
    stage.service.start()
    await stage.service.begin(trial=1)
    await _settled(stage)
    await stage.service.begin()
    await _until(lambda: stage.service.live.phase is Cloud115RepackPhase.CAPPED)
    assert (await stage.counts())[Cloud115OriginalStatus.VERIFIED] == 1
    stage.change(repack_daily_gb=0, repack_max_gb=100_000)
    await _until(lambda: stage.service.live.phase is Cloud115RepackPhase.IDLE)
    assert await stage.counts() == {Cloud115OriginalStatus.VERIFIED: 4}


@pytest.mark.asyncio
async def test_too_big_for_the_work_folder(stage: Stage, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("amane.cloud115.repack.service._GB", 1)
    stage.change(repack_max_gb=1)
    stage.service.start()
    await stage.service.begin()
    await _until(lambda: stage.service.live.phase is Cloud115RepackPhase.IDLE)
    assert await stage.bench.repo.cloud115_original_problems() == {Cloud115OriginalProblem.TOO_BIG: 4}


A, B, C = "http://127.0.0.1:1", "http://127.0.0.1:2", "http://127.0.0.1:3"


@pytest.mark.parametrize(
    ("changes", "line", "expected"),
    [
        pytest.param({}, None, [None] * 3, id="直连"),
        pytest.param({"proxy": A}, None, [A] * 3, id="没单独设时用访问 115 的代理"),
        pytest.param({"proxy": A, "repack_proxy": B}, None, [B] * 3, id="单独设了"),
        pytest.param({"proxy": A, "repack_proxy": B}, C, [B, C, C], id="专用线路给下载和上传, 接口照旧"),
        pytest.param({"proxy": A, "repack_download_direct": True}, C, [A, None, C], id="有专用线路时下载也可以直连"),
        pytest.param({"proxy": A, "repack_download_direct": True}, None, [A, None, A], id="只有下载直连"),
    ],
)
@pytest.mark.asyncio
async def test_each_connection_uses_the_set_proxy(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    changes: dict[str, str | bool],
    line: str | None,
    expected: list[str | None],
) -> None:
    """依次是接口、下载、上传."""
    proxies: list[str | None] = []

    class RecordingSession:
        def __init__(self, *, proxy: str | None = None) -> None:
            proxies.append(proxy)

        async def close(self) -> None:
            return None

    monkeypatch.setattr("amane.cloud115.web_api.AsyncSession", RecordingSession)
    monkeypatch.setattr("amane.cloud115.connection.AsyncSession", RecordingSession)
    session = Session({"UID": "1"}, "1", None, Cloud115LoginApp.TV, datetime.now(UTC))
    await connect_web(session, Cloud115Config.model_validate(changes), tmp_path, line).close()
    assert proxies == expected


@pytest.mark.asyncio
async def test_undone_swap_is_left_alone(stage: Stage) -> None:
    """用户撤销了换包: 旧文件回来以后不自己再换一遍; 点「重试」才再做."""
    stage.service.start()
    await stage.service.begin(trial=1)
    await _settled(stage)
    repo = stage.bench.repo
    [row], _ = await repo.cloud115_query_originals(
        OriginalQuery(status=Cloud115OriginalStatus.VERIFIED), offset=0, limit=9
    )
    assert row.id is not None
    async with stage.service.hub.quiet():
        scope, classifier = Scope.from_config(CONFIG), Classifier.from_config(CONFIG)
        applier = Applier(
            stage.bench.cloud,
            repo,
            classifier,
            batch=99,
            scan_id=1,
            scope=scope,
            step_limit=None,
            page_size=100,
            read_only=lambda _: False,
        )
        report = await applier.undo(batch_of(row.id))
    assert (report.failed, report.skipped, report.restored) == (0, 0, 1)
    assert "/片/ABC-001.rar" in stage.bench.files() and row.path not in stage.bench.files()

    await stage.service.begin(trial=9)
    await _until(lambda: stage.service.live.phase is Cloud115RepackPhase.IDLE)
    undone = await repo.cloud115_original(row.id)
    assert undone is not None and (undone.status, undone.detail) == (Cloud115OriginalStatus.IGNORED, "换包撤销过")
    uploads = stage.bench.courier.uploads
    await repo.cloud115_reset_originals([row.id])
    stage.service.touch()
    async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
        while (await stage.counts()) != {Cloud115OriginalStatus.VERIFIED: 4}:
            await asyncio.sleep(0.01)
    assert row.path in stage.bench.files() and stage.bench.courier.uploads == uploads  # 传好的那份直接用


@pytest.mark.asyncio
async def test_transfers_go_through_the_dedicated_line(
    stage: Stage, monkeypatch: pytest.MonkeyPatch, mihomo: Mihomo
) -> None:
    """线路断了就重新起一条接着做; 做完就停."""

    async def probe(_url: str, _site: str, _timeout: float) -> str | None:
        return None

    async def city(code: str, account: SurfsharkConfig, _catalog: NodeCatalog) -> WireGuardNode:
        assert (code, account.private_key) == ("us-bos", PRIVATE_KEY)
        return node()

    async def program(data_dir: Path, proxy: str | None) -> Path:
        assert (data_dir, proxy) == (stage.data_dir, "http://proxy.example")
        return mihomo.program

    monkeypatch.setattr("amane.cloud115.connection.surfshark_city", city)
    monkeypatch.setattr("amane.cloud115.connection.ensure_mihomo", program)
    monkeypatch.setattr("amane.cloud115.connection.mihomo_line", partial(mihomo_line, probe=probe))
    stage.hot.network = NetworkConfig(proxy="http://proxy.example", surfshark=SurfsharkConfig(private_key=PRIVATE_KEY))
    gate = asyncio.Event()
    upload = stage.bench.courier.upload

    async def held(*args: object, **kwargs: object) -> object:
        await gate.wait()
        return await upload(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(stage.bench.courier, "upload", held)
    home = mihomo.install(stage.data_dir / "cloud115" / "line")
    stage.change(repack_line_city="us-bos")
    stage.service.start()
    await stage.service.begin()
    await _until(lambda: stage.service.live.phase is Cloud115RepackPhase.WORKING)

    assert terminate_tree(int((home / "mihomo.pid").read_text()), force=True)
    await _until(lambda: stage.connected == 2)
    gate.set()
    await _until(lambda: stage.service.live.phase is Cloud115RepackPhase.IDLE)

    assert (await stage.counts())[Cloud115OriginalStatus.VERIFIED] == 4
    assert len(set(stage.lines)) == 2 and None not in stage.lines
    assert not (home / "mihomo.pid").exists()


@pytest.mark.asyncio
async def test_a_broken_dedicated_line_stops_instead_of_using_the_slow_proxy(stage: Stage) -> None:
    stage.change(repack_line_city="us-bos")
    stage.service.start()
    await stage.service.begin()
    state = await _settled(stage)
    assert (state.stopped, stage.connected) == (Cloud115PauseReason.NO_LINE, 0)
    assert state.error is not None and "密钥" in state.error
