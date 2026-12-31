"""重新打包测试共用: 内存里的 115、直接拷贝的传输、一部能整份走完的环境."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING

from amane.cloud115.budget import SpaceBudget
from amane.cloud115.classify import Classifier
from amane.cloud115.rar_headers import RarHeaderError, RarItem, RarListing, read_rar
from amane.cloud115.repack.inspect import DurationRule
from amane.cloud115.repack.pipeline import Repacker, RepackSetup
from amane.cloud115.repack.runtimes import FilmRuntimes
from amane.cloud115.repack.table import FilmFolders, refresh_originals
from amane.cloud115.scan import Scanner
from amane.cloud115.scope import Scope
from amane.cloud115.transfer.upload import Uploaded
from amane.config import DiscardConfig
from amane.config.manager import Cloud115Config, DiscardKey
from amane.db.cloud115_models import Cloud115OriginalProblem

from ..fake import FakeCloud115

if TYPE_CHECKING:
    from amane.cloud115.rar_headers import HeaderReader
    from amane.cloud115.repack.pipeline import Intake
    from amane.cloud115.transfer.courier import RemoteFile
    from amane.crawlers.r18dev import R18Database
    from amane.db.cloud115_models import Cloud115Original
    from amane.db.repository import Repository

VIDEO = (Path(__file__).parents[2] / "media" / "video_samples" / "mp4_faststart_1920x1080.mp4").read_bytes()
KEY = DiscardKey(id="key-1", password="新密码")
CONFIG = Cloud115Config.model_validate(
    {
        "include_paths": ["/片"],
        "trusted_paths": ["/片"],
        "folder_rules": [{"path": "/片", "version": "DMM"}],
        "archive_root": "原档",
        "archive_mode": "move",
    }
)
TARGET = "/原档/未分类/ABC/ABC-001/DMM-原版/ABC-001-DMM-原版-1080P-30fps.rar"


def sha1_of(content: bytes) -> str:
    return hashlib.sha1(content, usedforsecurity=False).hexdigest().upper()


def archive(files: dict[str, bytes], password: str | None = None) -> bytes:
    """``tests/fake_rar.py`` 认的压缩包."""
    return json.dumps({"password": password, "files": {name: body.hex() for name, body in files.items()}}).encode()


async def headers(read: Callable[[int, int], Awaitable[bytes]], size: int) -> RarListing:
    try:
        data = json.loads(await read(0, size))
    except ValueError:
        raise RarHeaderError("不是 rar 压缩包") from None
    secret = data["password"] is not None
    items = [RarItem(name, len(body) // 2, encrypted=secret) for name, body in data["files"].items()]
    return RarListing(5, items=items, is_volume="more" in data, more_volumes=bool(data.get("more")))


class DiskCourier:
    """115 上的内容放在内存里; 传输都是直接拷贝."""

    def __init__(self, cloud: FakeCloud115) -> None:
        self.cloud = cloud
        self.content: dict[str, bytes] = {}
        self.fail: dict[str, list[Exception]] = {"read": [], "download": [], "upload": []}
        self.downloads = 0
        self.uploads = 0
        self.active = 0
        self.most_active = 0

    @property
    def rates(self) -> tuple[float, float]:
        return 10.0, 20.0

    @property
    def moved(self) -> tuple[int, int]:
        return 0, sum(map(len, self.content.values()))

    def put(self, path: str, content: bytes) -> str:
        file_id = self.cloud.add(path, size=len(content), sha1=sha1_of(content))
        self.content[file_id] = content
        return file_id

    def _maybe_fail(self, what: str) -> None:
        if self.fail[what]:
            raise self.fail[what].pop(0)

    async def read(self, source: RemoteFile, start: int, length: int) -> bytes:
        self._maybe_fail("read")
        return self.content[source.id][start : start + length]

    async def download(self, source: RemoteFile, target: Path) -> None:
        self._maybe_fail("download")
        self.downloads += 1
        self.active += 1
        self.most_active = max(self.most_active, self.active)
        try:
            await asyncio.sleep(0.01)
        finally:
            self.active -= 1
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(self.content[source.id])

    async def upload(self, path: Path, *, folder_id: str, name: str, sha1: str) -> Uploaded:
        self._maybe_fail("upload")
        self.uploads += 1
        content = path.read_bytes()
        assert sha1_of(content) == sha1
        self.put(f"{self.cloud.path_of(folder_id)}/{name}", content)
        return Uploaded("code")


class Bench:
    def __init__(self, repo: Repository, rar: str, work: Path) -> None:
        self.repo = repo
        self.cloud = FakeCloud115()
        self.courier = DiskCourier(self.cloud)
        self.work = work
        self.discard = DiscardConfig(rar_path=rar, password=KEY.password, keys=[KEY], recovery_percent=0)
        self.limit = 10**9
        self.read_headers: HeaderReader | None = headers
        """``None``: 按真的 rar 格式读."""
        self.waited: list[float] = []
        self.mirror: R18Database | None = None
        self.intake: Intake | None = None
        self.config = CONFIG
        self.exported = True
        """打包钥匙导出过没有; 默认导出过, 换包照常删旧文件."""

    async def scan(self) -> None:
        scope, classifier = Scope.from_config(CONFIG), Classifier.from_config(CONFIG)
        report = await Scanner(self.cloud, self.repo, classifier, scope=scope, page_size=100).run()
        assert report.finished
        if self.exported:
            await self.repo.note_keys_exported([KEY.id])
        await refresh_originals(self.repo, self.config)

    async def rows(self) -> list[Cloud115Original]:
        return await self.repo.cloud115_next_originals(100)

    async def only(self) -> Cloud115Original:
        [row] = await self.rows()
        return row

    def repacker(self) -> Repacker:
        async def sleep(seconds: float) -> None:
            self.waited.append(seconds)

        setup = RepackSetup(
            scope=Scope.from_config(CONFIG),
            classifier=Classifier.from_config(CONFIG),
            video_extensions=CONFIG.video_extensions,
            duration=DurationRule(10, 5),
            page_size=100,
            scan_id=1,
            work=self.work,
            copying=self.config.archive_mode == "copy",
        )
        return Repacker(
            self.repo,
            self.cloud,
            self.courier,
            setup,
            budget=SpaceBudget(self.limit),
            discard=lambda: self.discard,
            film_folders=FilmFolders(self.repo, CONFIG, tuple),
            runtimes=FilmRuntimes(self.repo, lambda: self.mirror),
            intake=self.intake,
            read_headers=self.read_headers or read_rar,
            sleep=sleep,
        )

    async def process(self, row: Cloud115Original) -> Cloud115Original:
        assert row.id is not None
        return await self.repacker().process(row.id)

    async def again(self, row: Cloud115Original, accept: Cloud115OriginalProblem | None = None) -> Cloud115Original:
        assert row.id is not None
        await self.repo.cloud115_reset_originals([row.id], accept=accept)
        return await self.process(row)

    def packed(self, path: str = TARGET) -> dict[str, bytes]:
        [content] = [self.courier.content[i] for i in self.cloud.nodes if self.cloud.path_of(i) == path]
        data = json.loads(content)
        assert data["password"] == KEY.password
        return {name: bytes.fromhex(body) for name, body in data["files"].items()}

    def files(self) -> set[str]:
        return set(self.cloud.tree())
