"""(fork) 启动后补登记「上次关闭之后才出现的」文件.

每个监视库把最近一次完整遍历到的媒体文件清单存盘 (按库一个文件, 按库目录分开). 启动时与这份清单比: 清单里没有、库里
也没有的才是新文件. 只看「库里没有」会把用户删了记录、文件故意留着的片每次启动都登记回来并自动刮削.

没有清单 (第一次) 只记清单不登记. 列不出来的目录沿用旧清单; 从没列出过的目录记为 ``blind``, 第一次列出时同样只记不登记.
整个库目录露出来是空的 (挂载掉了露出挂载点) 时清单原样保留. 这里从不删库里的记录.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from .. import failures
from ..library import LibraryFileKind
from ..utils.path import path_is_under, path_key

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from ..db.repository import Repository
    from ..library import LibraryScan
    from .watcher_polling import TreeSnapshot

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class Listing:
    """一次遍历: ``files`` 全部文件, ``kept`` 没读到的路径, ``empty`` 库目录下什么也没有."""

    files: list[str]
    kept: list[str]
    empty: bool

    @classmethod
    def of(cls, snapshot: TreeSnapshot) -> Listing:
        return cls(
            [path for path in snapshot.entries if not snapshot.is_dir(path)],
            list(snapshot.kept),
            len(snapshot.entries) == 1,
        )


def _key(path: str) -> str:
    return path_key(Path(path))


def _under_any(path: str, dirs: list[str]) -> bool:
    return any(path_is_under(path, directory) for directory in dirs)


class CatchUp:
    def __init__(self, repo: Repository, directory: Path, register: Callable[[Path, int], Awaitable[None]]) -> None:
        self._repo = repo
        self._directory = directory
        self._register = register
        self._compared: set[tuple[int, str]] = set()
        """本次运行里已经和上次清单比过的 (库, 目录); 之后的遍历只更新清单, 新文件由监视事件登记."""
        self._lock = asyncio.Lock()
        self._last: dict[tuple[int, str], tuple[list[str], list[str]]] = {}

    async def observe(self, library_id: int, root: str, listing: Listing, scan: LibraryScan) -> None:
        """与上次清单比一趟. 比对整段放线程 (几十万个文件要几秒); 这一趟和上一趟一样就直接返回."""
        same = (listing.files, listing.kept)
        if self._last.get((library_id, root)) == same:
            return
        async with self._lock:
            state = await asyncio.to_thread(self._load, library_id)
            old = state.get(root)
            if old is not None and old["files"] and listing.empty:
                return  # 挂载掉了露出空目录: 清单原样留着, 下次再比
            if old is None and listing.empty:
                return  # 第一次就是空的 (可能盘没挂上): 不记, 免得下次把没登记的全当新文件
            old_files = old["files"] if old else []
            rows = await self._repo.list_media_files_under(library_id, root)
            compare = old is not None and (library_id, root) not in self._compared
            known, media, new = await asyncio.to_thread(
                self._diff, listing, old_files, [row.path for row in rows], scan
            )
            skipped: set[str] = set()
            if old is None:
                logger.info(
                    "first file listing recorded, nothing registered",
                    library_id=library_id,
                    path=root,
                    files=len(listing.files),
                    not_in_library=len(new),
                )
            elif compare:
                blind = old["blind"]
                skipped = await self._add(library_id, [path for path in new if not _under_any(path, blind)])
            self._compared.add((library_id, root))
            state[root] = await asyncio.to_thread(self._entry, listing, old, known, media, skipped)
            saved = state[root] == old or await self._store(library_id, state)
            if saved and not skipped:  # 清单没写成、有没登记成的, 都留着下一趟再比清单
                self._last[(library_id, root)] = same

    @staticmethod
    def _diff(
        listing: Listing, old_files: list[str], registered: list[str], scan: LibraryScan
    ) -> tuple[set[str], list[str], list[str]]:
        """(清单里已有的键, 清单外的媒体文件, 其中库里也没有的)."""
        known = {_key(path) for path in old_files}
        unknown = [path for path in listing.files if _key(path) not in known]
        media = [path for path in unknown if scan.classify(Path(path)) is LibraryFileKind.MEDIA]
        have = {_key(path) for path in registered}
        return known, media, [path for path in media if _key(path) not in have]

    @staticmethod
    def _entry(
        listing: Listing,
        old: dict[str, list[str]] | None,
        known: set[str],
        media: list[str],
        skipped: set[str],
    ) -> dict[str, list[str]]:
        old_files = old["files"] if old else []
        current = {_key(path) for path in listing.files}
        kept = [p for p in old_files if _key(p) not in current and _under_any(p, listing.kept)]
        files = [p for p in listing.files if _key(p) in known]
        files += [p for p in media if p not in skipped]
        still_blind = [d for d in (old["blind"] if old else []) if _under_any(d, listing.kept)]
        blind = [d for d in listing.kept if not any(path_is_under(p, d) for p in old_files)]
        return {"files": sorted({*files, *kept}), "blind": sorted({*still_blind, *blind})}

    async def remember(self, library_id: int) -> None:
        """库里现有记录的路径并进清单: 之后删了记录、文件留着, 下次启动不会当成新文件."""
        async with self._lock:
            state = await asyncio.to_thread(self._load, library_id)
            changed = False
            for root, entry in state.items():
                rows = await self._repo.list_media_files_under(library_id, root)
                changed |= await asyncio.to_thread(self._merge, entry, [row.path for row in rows])
            if changed:
                await self._store(library_id, state)

    @staticmethod
    def _merge(entry: dict[str, list[str]], paths: list[str]) -> bool:
        known = {_key(path) for path in entry["files"]}
        added = [path for path in paths if _key(path) not in known]
        if added:
            entry["files"] = sorted([*entry["files"], *added])
        return bool(added)

    async def _add(self, library_id: int, paths: list[str]) -> set[str]:
        """登记新文件, 返回没登记的 (弃置占位目录、出错): 它们不进清单, 下次启动再看."""
        if not paths:
            return set()
        discarded = await self._repo.list_discarded_video_dirs()
        skipped: set[str] = set()
        for path in paths:
            try:
                if _under_any(path, discarded):
                    skipped.add(path)
                    continue
                await self._register(Path(path), library_id)
            except Exception as exc:
                skipped.add(path)
                logger.warning("catch-up registration failed", path=path, exc_info=True)
                failures.note(f"catch_up:{library_id}", "启动后有新文件没登记上", exc, threshold=1, hint="手动扫描一次")
        logger.info("catch-up registered new files", library_id=library_id, count=len(paths) - len(skipped))
        return skipped

    def _path(self, library_id: int) -> Path:
        return self._directory / f"library_{library_id}.json"

    def _load(self, library_id: int) -> dict[str, dict[str, list[str]]]:
        path = self._path(library_id)
        try:
            data = json.loads(path.read_text("utf-8"))
            return {
                str(root): {"files": list(entry["files"]), "blind": list(entry["blind"])}
                for root, entry in data["roots"].items()
            }
        except FileNotFoundError:
            return {}
        except OSError, ValueError, KeyError, TypeError, AttributeError:
            logger.warning("file listing unreadable, recording it again", path=str(path), exc_info=True)
            return {}

    async def _store(self, library_id: int, state: dict[str, dict[str, list[str]]]) -> bool:
        """写清单; 写不进进告警栏, 下次写成撤掉. 返回写成没有."""
        key = f"catch_up_save:{library_id}"
        error = await asyncio.to_thread(self._save, library_id, state)
        if error is None:
            failures.ok(key)
            return True
        hint = "下次启动可能把已移除记录的旧文件当成新文件登记; 请检查数据盘"
        failures.note(key, "启动补登记的文件清单写不进", error, threshold=1, hint=hint)
        return False

    def _save(self, library_id: int, state: dict[str, dict[str, list[str]]]) -> OSError | None:
        path = self._path(library_id)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".json.tmp")
            temporary.write_text(json.dumps({"roots": state}, ensure_ascii=False), "utf-8")
            temporary.replace(path)
        except OSError as exc:
            logger.warning("file listing not saved", path=str(path), exc_info=True)
            return exc
        return None
