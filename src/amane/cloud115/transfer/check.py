"""传输自检: 用自己生成的小文件在当前账号上走一遍上传与下载, 核对每一步的结果.

只在 ``归档文件夹/打包暂存/传输自检`` 里读写, 结束后把这次生成的文件与文件夹删到 115 回收站; 不读取也不改动其他内容.
上次停下时没清理的, 开始前先删; 里面有不是自检生成的文件就不开始.
遇到风控或登录失效立刻停下, 不再向 115 发任何请求 (包括清理); 网络断开时停下并只尝试清理.
"""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import random
import re
import time
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import structlog

from ..api import ROOT_ID, Cloud115Error, LoginLost, Rejected, Throttled, Unreachable
from ..scan import ensure_folder, list_all
from ..scope import STAGING
from .download import SEGMENT_BYTES, ChecksumMismatch, Download, DownloadLink, run_together
from .oss import OssClient
from .slots import Lane, Slots
from .upload import PART_BYTES, Upload, Uploaded

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
    from pathlib import Path

    from curl_cffi.requests import AsyncSession

    from ..api import Cloud115Api, Entry
    from .api import TransferApi

logger = structlog.get_logger()

FOLDER = "传输自检"
_GENERATED = re.compile(r"(?:自检|自检 \(另一份\)|测速\d*)(?:\(\d+\))?\.bin")
"""自检传上去的文件名; 115 遇到同名会加「(1)」."""
_MIB = 1024 * 1024
_LANES = 5
"""115 客户端最多同时传 5 个文件."""


@dataclass(frozen=True, slots=True)
class CheckStep:
    name: str
    ok: bool
    detail: str


@dataclass(slots=True)
class CheckReport:
    steps: list[CheckStep] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return bool(self.steps) and all(step.ok for step in self.steps)


class _Interrupted(Exception):
    """自检自己制造的中断."""


class _Halt(Exception):
    """后面的步骤不能再做."""

    def __init__(self, *, silent: bool) -> None:
        self.silent = silent
        """不能再向 115 发请求."""
        super().__init__()


def _write_random(path: Path, size: int) -> str:
    content = random.randbytes(size)
    path.write_bytes(content)
    return hashlib.sha1(content, usedforsecurity=False).hexdigest().upper()


class _Pace:
    """只算真正在传的时间: 从 ``start`` 到最后一次传完一段. 向 115 的接口要排队, 文件小时排队比传输还久."""

    def __init__(self) -> None:
        self._from = self._to = 0.0

    def start(self) -> None:
        self._from = self._to = time.monotonic()

    def on_bytes(self, _size: int) -> None:
        self._to = time.monotonic()

    def rate(self, size: int) -> str:
        return f"{size / _MIB / max(self._to - self._from, 0.001):.1f} MB/s"


class TransferCheck:
    def __init__(
        self,
        api: Cloud115Api,
        transfer: TransferApi,
        http: AsyncSession[Any],
        *,
        root: str,
        workdir: Path,
        size: int = 12 * _MIB,
        speed_size: int = 0,
        speed_files: Sequence[int] = (1, _LANES),
        part_size: int = _MIB,
        oss: OssClient | None = None,
        settle: Callable[[float], Awaitable[None]] = asyncio.sleep,
        on_step: Callable[[CheckStep], None] | None = None,
    ) -> None:
        """``speed_size`` 为 0 时不测速; ``speed_files`` 是每一轮同时传几个文件, 可以多于 115 客户端的上限."""
        self._on_step = on_step
        self._api = api
        self._transfer = transfer
        self._http = http
        self._oss = oss or OssClient(http)
        self._root = root
        self._workdir = workdir
        self._size = size
        self._speed_size = speed_size
        self._speed_files = speed_files
        self._part_size = part_size
        self._settle = settle
        self._downloads = Slots(_LANES)
        self._uploads = Slots(max(_LANES, *speed_files))
        self.report = CheckReport()

    def _record(self, name: str, ok: bool, *detail: str) -> None:
        step = CheckStep(name, ok, "; ".join(detail))
        self.report.steps.append(step)
        log = logger.info if ok else logger.warning  # (fork) Q491: 自检结果原来只在内存进度里
        log("cloud115 transfer check step", step=name, ok=ok, detail=step.detail)
        if self._on_step is not None:
            self._on_step(step)

    @asynccontextmanager
    async def _step(self, name: str) -> AsyncGenerator[list[str]]:
        """一步的结果记进报告. 核对不通过只记这一步失败; 风控、登录失效与断网时后面的步骤都不再做."""
        detail: list[str] = []
        try:
            yield detail
        except (LoginLost, Throttled, Unreachable) as exc:
            self._record(name, False, *detail, str(exc))
            raise _Halt(silent=not isinstance(exc, Unreachable)) from exc
        except (Cloud115Error, AssertionError, OSError) as exc:
            self._record(name, False, *detail, str(exc) or type(exc).__name__)
        else:
            self._record(name, True, *detail)

    async def _folder(self, parent: str, name: str) -> tuple[str, bool]:
        return await ensure_folder(self._api, parent, name, 1000)

    def _upload(
        self,
        path: Path,
        folder: str,
        name: str,
        sha1: str,
        on_bytes: Callable[[int], None] | None = None,
        *,
        part_size: int | None = None,
        on_ready: Callable[[], Awaitable[object]] | None = None,
    ) -> Upload:
        return Upload(
            self._transfer,
            self._oss,
            path,
            folder_id=folder,
            name=name,
            sha1=sha1,
            slots=self._uploads,
            lane=Lane.USER,
            part_size=part_size or self._part_size,
            on_ready=on_ready,
            on_bytes=on_bytes,
        )

    def _download(
        self,
        entry: Entry,
        target: Path,
        *,
        sha1: str | None = None,
        on_bytes: Callable[[int], None] | None = None,
        workers: int = 5,
        segment: int | None = None,
        link: DownloadLink | None = None,
    ) -> Download:
        """``link``: 已经取好的下载地址, 失效后再取新的."""
        ready = [link] if link is not None else []

        async def get_link() -> DownloadLink:
            return ready.pop() if ready else await self._link(entry)

        return Download(
            self._http,
            get_link,
            target,
            size=entry.size,
            sha1=sha1 or entry.sha1 or "",
            slots=self._downloads,
            lane=Lane.USER,
            workers=workers,
            segment=segment or self._part_size,
            on_bytes=on_bytes,
        )

    async def _link(self, entry: Entry) -> DownloadLink:
        assert entry.pick_code is not None, "115 没有给出提取码"
        return await self._transfer.download_link(entry.pick_code)

    async def _find(self, folder: str, name: str) -> Entry:
        """列目录确认文件在, 115 登记后偶尔要过几秒才列得出来."""
        for wait in (0.0, 3.0, 8.0):
            await self._settle(wait)
            for entry in await list_all(self._api, folder, 1000):
                if entry.name == name:
                    return entry
        raise Rejected(f"上传后在 115 上没有找到 {name}")

    async def run(self) -> CheckReport:
        await asyncio.to_thread(self._workdir.mkdir, parents=True, exist_ok=True)
        root, _ = await self._folder(ROOT_ID, self._root)
        staging, _ = await self._folder(root, STAGING)
        folder, created = await self._folder(staging, FOLDER)
        left = [] if created else await list_all(self._api, folder, 1000)
        if any(entry.is_dir or _GENERATED.fullmatch(entry.name) is None for entry in left):
            self._record("准备", False, f"115 上的「{FOLDER}」文件夹里有别的内容, 请先移走")
            return self.report
        for entry in left:
            await self._api.delete(entry.id)
        if left and not await self._emptied(folder):
            self._record("准备", False, "上次留下的文件已删, 115 还没更新, 过一会再试")
            return self.report
        try:
            await self._steps(folder)
        except _Halt as halt:
            if halt.silent:
                self._record("清理", False, f"已停下, 没有清理: 115 上可能留有「{STAGING}/{FOLDER}」文件夹")
                return self.report
        with suppress(_Halt):
            await self._clean(folder)
        return self.report

    async def _emptied(self, folder: str) -> bool:
        for wait in (1.0, 3.0, 8.0):
            await self._settle(wait)
            if not await list_all(self._api, folder, 1000):
                return True
        return False

    async def _steps(self, folder: str) -> None:
        local = self._workdir / "自检.bin"
        sha1 = await asyncio.to_thread(_write_random, local, self._size)
        stored: Entry | None = None
        async with self._step("上传中断后接着传") as detail:
            sent = await self._interrupted_upload(local, folder, sha1)
            resumed: list[int] = []
            result = await self._upload(local, folder, "自检.bin", sha1, resumed.append).run()
            assert not result.reused, "115 说已有相同内容, 没有测到续传"
            assert resumed and resumed[0] == sent, f"续传没有从已传的 {sent} 字节接着传"
            detail.append(f"已传 {sent // _MIB} MB 后中断, 从该处接着传完")
        async with self._step("115 上的大小与 SHA-1 一致"):
            stored = await self._find(folder, "自检.bin")
            assert (stored.size, stored.sha1) == (self._size, sha1), "115 登记的大小或 SHA-1 与本机不一致"
        async with self._step("相同内容不重复传数据") as detail:
            again: Uploaded = await self._upload(local, folder, "自检 (另一份).bin", sha1).run()
            detail.append("115 直接建好了文件" if again.reused else "115 仍要求传一遍数据")
        async with self._step("同名文件的处理") as detail:
            other = self._workdir / "同名.bin"
            other_sha1 = await asyncio.to_thread(_write_random, other, self._part_size)
            await self._upload(other, folder, "自检.bin", other_sha1).run()
            await self._settle(3.0)
            names = sorted(entry.name for entry in await list_all(self._api, folder, 1000))
            detail.append("文件夹里现在有: " + "、".join(names))
        if stored is None:
            return
        target = self._workdir / "下载.bin"
        async with self._step("下载中断后接着下") as detail:
            assert stored.pick_code is not None, "115 没有给出提取码"
            limit = (await self._transfer.download_link(stored.pick_code)).open_limit
            detail.append(f"一个文件最多同时开几条连接: {'没写' if limit is None else limit or '不限'}")
            got = await self._interrupted_download(stored, target)
            resumed = []
            await self._download(stored, target, on_bytes=resumed.append).run()
            same = await asyncio.to_thread(lambda: target.read_bytes() == local.read_bytes())  # (fork, Q248)
            assert same, "下载的内容与上传的不一致"
            assert resumed[0] >= got > 0, "续传没有用上已下载的部分"
            detail.append(f"已下 {got // _MIB} MB 后中断, 接着下完, 内容一致")
        async with self._step("内容不对时能发现"):
            try:
                await self._download(stored, self._workdir / "核对.bin", sha1="0" * 40).run()
            except ChecksumMismatch:
                pass
            else:
                raise AssertionError("SHA-1 不一致却没有报错")
        async with self._step("几个文件同时下载") as detail:
            entries = await list_all(self._api, folder, 1000)
            await run_together(
                self._download(entry, self._workdir / f"同时{index}.bin").run() for index, entry in enumerate(entries)
            )
            detail.append(f"{len(entries)} 个文件, 内容一致")
        if self._speed_size:
            numbers = itertools.count(1)  # 每一轮用新的文件名, 免得 115 加「(1)」后认错
            for count in self._speed_files:
                await self._speed(folder, list(itertools.islice(numbers, count)))

    async def _interrupted_upload(self, local: Path, folder: str, sha1: str) -> int:
        sent = 0

        def stop(count: int) -> None:
            nonlocal sent
            sent += count
            if sent * 2 >= self._size:
                raise _Interrupted

        try:
            await self._upload(local, folder, "自检.bin", sha1, stop).run()
        except _Interrupted:
            return sent
        raise AssertionError("115 说已有相同内容, 没有测到续传")

    async def _interrupted_download(self, stored: Entry, target: Path) -> int:
        """单线程下载到一半时中断, 返回已写完的整段字节数."""
        received = 0

        def stop(count: int) -> None:
            nonlocal received
            received += count
            if received * 2 >= stored.size:
                raise _Interrupted

        try:
            await self._download(stored, target, on_bytes=stop, workers=1).run()
        except _Interrupted:
            return max(received - self._part_size, 1)
        raise AssertionError("下载没有中断")

    async def _speed(self, folder: str, numbers: list[int]) -> None:
        """同时传这几个文件. 分块大小与正式传输相同: 分块小时大部分时间花在等应答上, 测不出真实速度."""
        files = {f"测速{number}.bin": self._workdir / f"测速{number}.bin" for number in numbers}
        sha1s = {name: await asyncio.to_thread(_write_random, path, self._speed_size) for name, path in files.items()}
        total = self._speed_size * len(files)
        async with self._step(f"速度 ({len(files)} 个文件)") as detail:
            pace = _Pace()
            registered = asyncio.Barrier(len(files))

            async def together() -> None:
                if await registered.wait() == 0:
                    pace.start()

            await run_together(
                self._upload(
                    path, folder, name, sha1s[name], pace.on_bytes, part_size=PART_BYTES, on_ready=together
                ).run()
                for name, path in files.items()
            )
            detail.append(f"上传 {pace.rate(total)}")
            stored = [await self._find(folder, name) for name in files]
            links = [await self._link(entry) for entry in stored]
            pace.start()
            await run_together(
                self._download(
                    entry,
                    self._workdir / f"下载-{entry.name}",
                    on_bytes=pace.on_bytes,
                    segment=SEGMENT_BYTES,
                    link=link,
                ).run()
                for entry, link in zip(stored, links, strict=True)
            )
            detail.append(f"下载 {pace.rate(total)}")

    async def _clean(self, folder: str) -> None:
        async with self._step("清理") as detail:
            await self._api.delete(folder)
            detail.append(f"115 上的「{FOLDER}」文件夹已进回收站")
