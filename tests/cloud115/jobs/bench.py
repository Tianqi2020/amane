"""上传与取回测试共用: 真的弃置流程打出的包, 内存里的 115, 一个能自己跑的传输服务."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from amane.app.alerts import AlertBoard
from amane.cloud115.api import Cloud115LoginApp, Session
from amane.cloud115.classify import Classifier, match_key
from amane.cloud115.connection import Connection, ConnectionHub
from amane.cloud115.jobs.records import JobPlan
from amane.cloud115.jobs.service import WORKERS, JobService
from amane.cloud115.scan import Scanner
from amane.cloud115.scope import Scope
from amane.cloud115.session_store import save_session
from amane.cloud115.transfer.courier import TransferSlots
from amane.db.cloud115_models import Cloud115Job, Cloud115JobKind, Cloud115JobStatus
from amane.db.discard import DiscardRecord
from amane.db.repos.forum import LinkRow, ResourceRow
from amane.handlers.file import companion_targets
from tests.helpers import LOAD_TOLERANT_TIMEOUT

from ..fake import FakeCloud115
from ..repack.bench import CONFIG, DiskCourier, headers
from .links import FakeLinks

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping
    from pathlib import Path

    from amane.cloud115.jobs.records import JobWorker
    from amane.config import HotSettings
    from amane.config.manager import Cloud115Config
    from amane.db.models import DiscardPack
    from amane.db.repository import Repository
    from amane.enums import ForumSource

_LIVE = (Cloud115JobStatus.PENDING, Cloud115JobStatus.WORKING)


class JobBench:
    def __init__(self, repo: Repository, hot: HotSettings, data_dir: Path) -> None:
        self.repo = repo
        self.hot = hot.model_copy(update={"cloud115": CONFIG})
        self.data_dir = data_dir
        self.cloud = FakeCloud115()
        self.courier = DiskCourier(self.cloud)
        self.links = FakeLinks(self.courier)
        self.alerts = AlertBoard()
        self.login()
        self.hub = ConnectionHub(lambda: self.hot, data_dir, repo=repo, connect=self._connect)
        self.service = self.make()

    def make(self, workers: Mapping[Cloud115JobKind, JobWorker] = WORKERS) -> JobService:
        async def sleep(_seconds: float) -> None:
            await asyncio.sleep(0)

        return JobService(
            self.repo,
            lambda: self.hot,
            self.data_dir,
            self.hub,
            companion_targets=companion_targets,
            alerts=self.alerts,
            workers=workers,
            read_headers=headers,
            poll=0.01,
            look_every=0.01,
            sleep=sleep,
        )

    def _connect(self, _session: Session, _cfg: Cloud115Config, _data_dir: Path, _line: str | None) -> Connection:
        return Connection(self.cloud, TransferSlots(5, 5), lambda _lane: self.courier, self.links)

    def login(self) -> None:
        save_session(self.data_dir, Session({"UID": "1"}, "1", None, Cloud115LoginApp.TV, datetime.now(UTC)))

    def change(self, **cloud115: object) -> None:
        self.hot = self.hot.model_copy(update={"cloud115": self.hot.cloud115.model_copy(update=cloud115)})

    async def scan(self) -> None:
        cfg = self.hot.cloud115
        scanner = Scanner(
            self.cloud, self.repo, Classifier.from_config(cfg), scope=Scope.from_config(cfg), page_size=99
        )
        assert (await scanner.run()).finished

    async def upload(self, metadata_id: int) -> Cloud115Job:
        """排上这部片的包, 等它做完或停下."""
        return await self.settled(await self.queue_upload(metadata_id))

    async def queue_upload(self, metadata_id: int) -> Cloud115Job:
        [film] = [film for film in await self.repo.unsent_discards() if film.metadata_id == metadata_id]
        return await self.service.add_upload(film)

    async def fetch(self, number: str, *ids: str) -> Cloud115Job:
        """取回 115 上的这几份, 等它做完或停下."""
        return await self.settled(await self.queue_fetch(number, *ids))

    async def queue_fetch(self, number: str, *ids: str) -> Cloud115Job:
        plan = JobPlan(copies=list(ids)).model_dump(mode="json")
        job = Cloud115Job(kind=Cloud115JobKind.FETCH, number=number, match_key=match_key(number), plan=plan)
        return await self.service.add(job)

    async def post(self, number: str, title: str, *links: tuple[ForumSource, str], password: str | None = None) -> None:
        """论坛上找到的一个帖子."""
        await self.repo.forum_resource_save(ResourceRow(resource_id=title, number=number, title=title))
        await self.repo.forum_links_add(
            [LinkRow(number, title, source.value, url, unzip_password=password) for source, url in links]
        )

    async def download(self, number: str) -> Cloud115Job:
        """交给 115 云下载, 等到做完或停下."""
        return await self.settled(await self.queue_download(number))

    async def queue_download(self, number: str) -> Cloud115Job:
        return await self.service.add_download(number, None)

    async def settled(self, job: Cloud115Job) -> Cloud115Job:
        assert job.id is not None
        self.service.start()
        async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
            while True:
                # 先看停没停再读这一件: 反过来时, 两次读取之间刚好做起来又停下, 拿到的还是没开始的样子
                paused = (await self.repo.cloud115_job_state()).paused
                row = await self.repo.cloud115_job(job.id)
                assert row is not None
                if row.status not in _LIVE or paused:
                    if paused and row.status in _LIVE:
                        logging.getLogger(__name__).warning(
                            "cloud115 transfers paused: %s", await self.why()
                        )  # 失败时看得出为什么停
                    return row
                await asyncio.sleep(0.01)

    async def why(self) -> str:
        """传输服务停没停、为什么停 (放进断言信息)."""
        state = await self.repo.cloud115_job_state()
        return f"paused={state.paused} stopped={state.stopped} error={state.error}"

    async def packs(self, number: str) -> dict[str, DiscardPack]:
        rows = [row for row in await self.repo.list_discard_packs() if match_key(row.number) == match_key(number)]
        return {row.kind: row for row in rows if row.state == "active"}

    async def record(self, metadata_id: int) -> DiscardRecord:
        film = await self.repo.get_metadata(metadata_id)
        assert film is not None
        return DiscardRecord.model_validate(film.discard)

    def on_cloud(self) -> set[str]:
        return set(self.cloud.tree())


async def until(check: Callable[[], object], why: Callable[[], Awaitable[str]] | None = None) -> None:
    """等到 ``check`` 成立. ``why``: 等不到时把它说的现状写进失败信息 (服务的日志测试里看不到)."""
    try:
        async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
            while not check():
                await asyncio.sleep(0.01)
    except TimeoutError:
        if why is None:
            raise
        raise AssertionError(f"{LOAD_TOLERANT_TIMEOUT} 秒没等到: {await why()}") from None
