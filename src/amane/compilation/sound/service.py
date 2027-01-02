"""声纹的常驻服务: 一次取一部片的声音, 取完与该比的片比, 有新结果就让合集重算一次.

先后: 用户要求核对的 -> 转码刚转好的 (读本机的成品) -> 片库里现有的 (只在设定的时段). 只读视频, 取声音不经过显卡, 也不影响转码.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING

import structlog

from ... import failures  # (fork)
from ...db.repos.sound import file_seconds_of
from ...db.task_group_context import as_system_origin
from ...dependencies.fetch import WebFetch
from ...dependencies.programs import ProgramError
from ...enums import TaskType
from ...handlers.models import CompilationSyncPayload
from ...transcode.memory import free_memory
from ...transcode.process import ToolFailed
from ...transcode.program import ensure_ffmpeg
from ...transcode.service import in_hours
from ..kinds import SoundPhase, SoundScope
from ..models import LibraryFilm
from ..numbers import number_key
from .extract import UNREADABLE, ReadStalled, take_print, video_there
from .match import compare
from .plan import Candidates, candidates_for
from .prints import NoSound
from .store import SOUND_DB_NAME, SoundStore

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from ...config import HotSettings
    from ...db.repos import SoundFile
    from ...db.repository import Repository
    from .prints import SoundPrint
    from .store import Usage

__all__ = ["SoundService", "SoundStatus"]

logger = structlog.get_logger()

_POLL_S = 20.0
_RETRY = timedelta(days=7)
"""没取到声音的隔这么久再试; 用户要求核对时马上再试."""
_PAUSE = timedelta(minutes=30)
"""没有 ffmpeg、网络盘不在或没有响应时隔这么久再看."""
_SKIP = timedelta(days=1)
"""读到一半盘没有响应的影片隔这么久再读: 先读别的, 不让同一部反复挡住后面的."""
_READ_EVERY_S = 300.0
"""片库一直在变 (例如正在刮削) 时, 隔这么久才重新读一次."""
_MIN_MEMORY = 4 * 1024**3
_SLACK_S, _SLACK = 60.0, 0.02
"""声纹的长度与现在的文件差得更多时, 当成换了视频, 重新取."""
_WHOLE = 0.9
"""取到的声音至少要有片长的这个比例, 否则算没读完."""


@dataclass(frozen=True, slots=True)
class SoundStatus:
    phase: SoundPhase
    number: str | None
    """正在取或正在比的影片."""
    usage: Usage
    waiting: int
    """片库里还要取的文件数."""
    asked: int
    """用户要求核对、还没做完的合集数."""


@dataclass(frozen=True, slots=True)
class _Take:
    film: str
    file: SoundFile


@dataclass(slots=True)
class _Known:
    """片库的情况; 影片、视频有变化或合集重算过才重新读."""

    asked: tuple[object, ...] | None = None
    signature: str = ""
    read_at: float = 0.0
    candidates: tuple[Candidates, ...] = ()
    files: dict[str, tuple[SoundFile, ...]] = field(default_factory=dict)
    """候选影片 (范围是全部时为全部影片) 的视频."""


class SoundService:
    def __init__(
        self,
        repo: Repository,
        hot: Callable[[], HotSettings],
        data_dir: Path,
        *,
        find_ffmpeg: Callable[[], Awaitable[Path]] | None = None,
        take: Callable[[Path, Path], Awaitable[SoundPrint]] = take_print,
        there: Callable[[Path], Awaitable[bool]] = video_there,
        memory: Callable[[], int] = free_memory,
        clock: Callable[[], datetime] = lambda: datetime.now().astimezone(),
        poll: float = _POLL_S,
    ) -> None:
        self._repo = repo
        self._hot = hot
        self.store = SoundStore(data_dir / SOUND_DB_NAME)
        fetch = WebFetch(lambda: hot().network.proxy)

        async def managed() -> Path:
            return (await ensure_ffmpeg(data_dir, fetch)).ffmpeg

        self._find_ffmpeg = find_ffmpeg or managed
        self._take_print = take
        self._there = there
        self._memory = memory
        self._clock = clock
        self._poll = poll
        self._wake = asyncio.Event()
        self._loop_task: asyncio.Task[None] | None = None
        self._known = _Known()
        self._later: dict[str, datetime] = {}
        """过一会再看的文件."""
        self._absent: dict[tuple[str, int], str] = {}
        """(fork, Q611) 哪一份视频都不在的分集 → 最大那份的路径. 用户要求的核对不记做完, 原因经接口给界面."""
        self._stalled: dict[str, datetime] = {}
        """没有响应的盘 (``Path.anchor``) 过多久再读. 别的盘照常读."""
        self._no_ffmpeg_until: datetime | None = None
        self._waiting = 0
        self._number: str | None = None
        self._sent: str | None = None
        """已经为哪些新结果排过重算 (``SoundStore.unjudged`` 的记号)."""
        self.phase = SoundPhase.IDLE

    def start(self) -> None:
        if self._loop_task is None:
            self._loop_task = asyncio.create_task(self._loop())

    async def aclose(self) -> None:
        task, self._loop_task = self._loop_task, None
        if task is not None:
            task.cancel()
            await asyncio.wait({task})
        await self.store.close()

    def wake(self) -> None:
        self._wake.set()

    @property
    def busy(self) -> bool:
        """正在用 ffmpeg."""
        return self.phase is SoundPhase.TAKING

    async def status(self) -> SoundStatus:
        asked = await self.store.asked()
        return SoundStatus(self.phase, self._number, await self.store.usage(), self._waiting, len(asked))

    def waiting_for_files(self) -> list[tuple[str, int, str]]:
        """(fork, Q611) 视频不在、还在等的分集: (番号键, 分集, 路径)."""
        return [(film, part, path) for (film, part), path in sorted(self._absent.items())]

    async def asked(self, number: str) -> bool:
        """用户要求核对这部合集, 还没做完."""
        return number_key(number) in await self.store.asked()

    async def recheck(self, metadata_id: int) -> bool:
        """用声纹重新核对一部合集, 不等时段. 影片不在返回假."""
        film = await self._repo.get_metadata(metadata_id)
        if film is None:
            return False
        key = number_key(film.number)
        await self.store.ask(key, self._around(await self._look([key]), key))
        self._later.clear()
        self._absent.clear()
        self._stalled.clear()
        self._no_ffmpeg_until = None
        self.wake()
        return True

    # --- 运行 ---

    async def _loop(self) -> None:
        while True:
            again = False
            try:
                # (fork) 连着几轮出错进告警栏, 做成一轮自动撤掉.
                with failures.watch("compilation_sound", "合集声纹比对一直出错"):
                    again = await self.step()
            except Exception:
                logger.exception("sound print step failed")
                self.phase = SoundPhase.FAILED  # (fork, Q422) 不显示成「空闲」
            finally:
                self._number = None
            if again:
                continue
            with suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), self._poll)
            self._wake.clear()

    async def step(self) -> bool:
        """做一件. 返回真 = 马上再来一次."""
        cfg = self._hot().compilation
        if not cfg.enabled:
            self.phase, self._waiting = SoundPhase.OFF, 0
            return False
        asked = await self.store.asked()
        lengths = await self.store.lengths()
        if not (asked or cfg.sound_take or lengths or cfg.sound_fill is not SoundScope.OFF):
            self.phase, self._waiting = SoundPhase.IDLE, 0
            return False
        known = await self._look(asked)
        self._absent = {  # (fork, Q611) 片库里已经没有这个分集了的不再等
            (film, part): path
            for (film, part), path in self._absent.items()
            if any(f.part == part for f in known.files.get(film, ()))
        }
        rush, fill = await self._to_take(known, asked, lengths)
        self._waiting = len(fill)
        if cfg.sound_find or asked:
            films = set(asked) if not cfg.sound_find else None
            if await self._compare_one(known, lengths, films):
                return True
        idle = SoundPhase.STALLED if self._waits_for_disk() else SoundPhase.IDLE
        if rush or (fill and in_hours(self._clock(), cfg.sound_hours_start, cfg.sound_hours_end)):
            took = await self._take((rush or fill)[0])
            if took is None:
                return True
            idle = took
        elif fill:
            idle = SoundPhase.OFF_HOURS
        self.phase = idle
        blocked = {take.film for take in rush} | {film for film, _ in self._absent}  # (fork, Q611)
        compared = [film for film in asked if not blocked & set(self._around(known, film))]
        await self._send()
        if compared and await self.store.unjudged() is None:  # 结果写进合集才算核对完, 否则用户看到的仍是旧名单
            for film in compared:
                await self.store.answered(film)
        return False

    async def _look(self, asked: Iterable[str]) -> _Known:
        """片库里该比的片与它们的视频."""
        everything = self._hot().compilation.sound_fill is SoundScope.ALL
        keys = frozenset(asked)
        signature = await self._repo.sound_signature()
        fresh = monotonic() - self._known.read_at < _READ_EVERY_S
        if self._known.asked == (keys, everything) and (fresh or self._known.signature == signature):
            return self._known
        films = [
            LibraryFilm(
                id=row.id,
                number=row.number,
                title=row.judging_title,
                release=row.judging_release,
                runtime=row.judging_runtime,
                studio=row.judging_studio,
                series=row.series or "",
                actors=row.judging_actors,
            )
            async for page in self._repo.compilation_film_pages(with_raw=False)
            for row in page
        ]
        every = await self._repo.film_sound_files()  # 全库只扫这一遍, 下面挑视频也用它
        seconds = file_seconds_of(every)
        films = [replace(film, file_seconds=seconds.get(film.id)) for film in films]
        numbers = {film.id: number_key(film.number) for film in films}
        by_key = {key: film_id for film_id, key in numbers.items()}
        twins = [
            (later, earlier)
            for a, b in (await self._repo.series_work_facts()).reissues
            if (later := by_key.get(number_key(a))) is not None and (earlier := by_key.get(number_key(b))) is not None
        ]
        found = await asyncio.to_thread(
            candidates_for,
            films,
            await self._repo.all_movie_compilations(),
            await self._repo.all_compilation_links(),
            [film.id for film in films if numbers[film.id] in keys],
            twins,
        )
        files = every
        if not everything:
            ids = {film.id for entry in found for film in (entry.film, *entry.to_take)}
            files = {i: parts for i, parts in every.items() if i in ids}
        self._known = _Known(
            asked=(keys, everything),
            signature=signature,
            read_at=monotonic(),
            candidates=tuple(found),
            files={numbers[i]: tuple(parts) for i, parts in files.items() if i in numbers},
        )
        return self._known

    @staticmethod
    def _around(known: _Known, film: str) -> list[str]:
        """一部合集与该为它取声纹的片, 合集在前."""
        around = [
            number_key(source.number)
            for entry in known.candidates
            for source in entry.to_take
            if number_key(entry.film.number) == film
        ]
        return list(dict.fromkeys([film, *around]))

    async def _to_take(
        self, known: _Known, asked: list[str], lengths: dict[str, dict[int, float]]
    ) -> tuple[list[_Take], list[_Take]]:
        """(不等时段的, 只在时段里取的), 各按先后排好."""
        cfg = self._hot().compilation
        failures = await self.store.failures()
        now = datetime.now(UTC)
        files = known.files

        def missing(film: str, file: SoundFile) -> bool:
            seconds = lengths.get(film, {}).get(file.part)
            if seconds is not None and not _changed(seconds, file.seconds):
                return False
            failed = failures.get((film, file.part))
            if failed is not None and _lately(failed.tried_at, now):
                return False
            return max(self._later.get(file.path, now), self._stalled.get(Path(file.path).anchor, now)) <= now

        def of(film: str) -> list[_Take]:
            return [_Take(film, file) for file in files.get(film, ()) if missing(film, file)]

        rush = [take for owner in asked for film in self._around(known, owner) for take in of(film)]
        if cfg.sound_take:
            seen = {(take.film, take.file.part) for take in rush}
            for file in await self._repo.transcoded_sound_files():
                key = number_key(file.number)
                if (key, file.part) not in seen and missing(key, file):
                    seen.add((key, file.part))
                    rush.append(_Take(key, file))
        if cfg.sound_fill is SoundScope.OFF:
            return rush, []
        first = [number_key(film.number) for entry in known.candidates for film in (entry.film, *entry.to_take)]
        rest = files if cfg.sound_fill is SoundScope.ALL else ()
        return rush, [take for film in dict.fromkeys([*first, *rest]) for take in of(film)]

    async def _take(self, take: _Take) -> SoundPhase | None:
        """取一个文件. 没有别的要做时返回该显示的状态, 做完了一件返回空."""
        now = datetime.now(UTC)
        if self._no_ffmpeg_until is not None and now < self._no_ffmpeg_until:
            return SoundPhase.NO_FFMPEG
        if self._memory() < _MIN_MEMORY:
            return SoundPhase.LOW_MEMORY
        file = take.file
        path = Path(file.path)
        try:
            return await self._read(take, path)
        except ReadStalled:
            now = datetime.now(UTC)
            logger.warning("sound print source not responding", number=file.number, disk=path.anchor)
            self._stalled[path.anchor], self._later[file.path] = now + _PAUSE, now + _SKIP
            return None

    async def _read(self, take: _Take, path: Path) -> SoundPhase | None:
        file = take.file
        for candidate in (file, *file.fallbacks):  # (fork, Q611) 最大那份不在就换同一分集里在的下一份
            path = Path(candidate.path)
            if await self._there(path):
                break
        else:
            self._later[file.path] = datetime.now(UTC) + _PAUSE
            if (take.film, file.part) not in self._absent:
                logger.info("sound print source missing", number=file.number, path=file.path)
            self._absent[take.film, file.part] = file.path
            return None
        self._absent.pop((take.film, file.part), None)
        file = candidate
        if path.suffix.lower() in UNREADABLE:
            await self.store.fail(take.film, file.part, "光盘镜像或网址文件, 取不了声音")
            return None
        try:
            ffmpeg = await self._find_ffmpeg()
        except ProgramError as exc:
            logger.warning("sound prints need ffmpeg", error=str(exc))
            self._no_ffmpeg_until = datetime.now(UTC) + _PAUSE
            return SoundPhase.NO_FFMPEG
        self.phase, self._number = SoundPhase.TAKING, file.number
        try:
            taken = await self._take_print(ffmpeg, path)
            if file.seconds and taken.seconds < file.seconds * _WHOLE:
                raise ToolFailed(f"只读到 {taken.seconds / 60:.0f} 分钟的声音, 片长 {file.seconds / 60:.0f} 分钟")
        except (ToolFailed, NoSound) as exc:
            if not await self._there(path):  # 取到一半网络盘断开, 不算影片的问题
                self._later[file.path] = datetime.now(UTC) + _PAUSE
                return None
            logger.info("sound print failed", number=file.number, error=str(exc))
            await self.store.fail(take.film, file.part, str(exc))
            return None
        await self.store.put_print(take.film, file.part, taken)
        logger.info("sound print taken", number=file.number, minutes=round(taken.seconds / 60))
        return None

    def _waits_for_disk(self) -> bool:
        now = datetime.now(UTC)
        return any(until > now for until in self._stalled.values())

    async def _compare_one(self, known: _Known, lengths: dict[str, dict[int, float]], only: set[str] | None) -> bool:
        """一部合集与还没比过的片都比一次. 没有要比的返回假."""
        done = {(result.compilation_key, result.source_key) for result in await self.store.results()}
        files = known.files

        def whole(film: str) -> bool:
            """每个分集都取过; 片库里没有视频的 (只转码过) 有一份就算."""
            have = lengths.get(film, {})
            return bool(have) and all(file.part in have for file in files.get(film, ()))

        for entry in known.candidates:
            owner = number_key(entry.film.number)
            if not whole(owner) or (only is not None and owner not in only):
                continue
            keys = dict.fromkeys(number_key(film.number) for film in (*entry.linked, *entry.suspects))
            waiting = [key for key in keys if key != owner and (owner, key) not in done and whole(key)]
            if not waiting:
                continue
            self.phase, self._number = SoundPhase.COMPARING, entry.film.number
            mine = await self.store.load(owner)
            for key in waiting:
                other = await self.store.load(key)
                if mine is not None and other is not None:
                    heard = await asyncio.to_thread(compare, mine, other)
                    await self.store.put_pair(owner, key, heard)
                    logger.info("sound prints compared", compilation=owner, source=key, seconds=heard.seconds)
            return True
        return False

    async def _send(self) -> None:
        """有新结果时排一次合集重算. 已有一个在排队或运行时等它: 它会算进新结果, 没赶上的下次再排."""
        mark = await self.store.unjudged()
        if mark is None or mark == self._sent:  # 排过的失败了不重复排, 有新结果或重启后再排
            return
        with as_system_origin():
            task = await self._repo.create_task_if_none_active(
                TaskType.COMPILATION_SYNC, CompilationSyncPayload(online=False)
            )
        if task is not None:
            self._sent = mark


def _lately(tried_at: str, now: datetime) -> bool:
    return now - datetime.fromisoformat(tried_at) < _RETRY


def _changed(seconds: float, now: float | None) -> bool:
    return now is not None and abs(seconds - now) > max(_SLACK_S, now * _SLACK)
