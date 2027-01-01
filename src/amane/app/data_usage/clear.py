"""数据管理的清除: 先整批校验, 再逐条执行并回报每条的结果."""

from __future__ import annotations

import os
import stat
import threading
from contextlib import nullcontext, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ...concurrency.detached import Stalled, progressing  # (fork)
from ...db.backup_retention import get_cleanup_runner  # (fork)
from ...handlers.file import collect_live_resource_refs
from ...library.delete import DeleteTally, delete_target
from ...library.journal import get_journal
from ...library.recycle import IGNORE_FILE_NAME, is_reparse
from ...library.rules import TRASH_DIRNAME
from ...media.resource_store import META_PLACED
from ...media.trailer_retention import sweep_test_mode_state
from ...observability import shared_config  # (fork)
from ...observability.log_retention import TASKS_DIRNAME  # (fork)
from ...undo import UndoWriteError  # (fork)
from ...utils.path import is_name_surrogate  # (fork)
from ...utils.threads import in_thread
from ..alerts import CODE_TRASH_CLEAR_STUCK
from .fs import child_usage, files_usage, remove_entry
from .models import (
    DATA_LOCATION,
    DATA_TYPES,
    LIBRARY_LOCATION_PREFIX,
    LIBRARY_TYPES,
    LOG_LOCATION,
    LOG_TYPES,
    POLICIES,
    SEEN_THROUGH_TYPES,
    DataClearResponse,
    DataClearResult,
    DataClearStatus,
    DataSnapshot,
    DataUsageBusy,
    DataUsageLevel,
    DataUsageRefusal,
    DataUsageType,
)
from .scan import active_task_ids, forget_scans
from .scope import classify_resource, data_dir_groups, log_files, task_log_dirs

if TYPE_CHECKING:
    from collections.abc import Callable

    from ..runtime import AppRuntime

logger = structlog.get_logger()

_ERROR_SAMPLE = 3
"""单条结果里最多带几条具体失败原因."""


_RESOURCE_TYPES = frozenset(
    {DataUsageType.IMAGE_CACHE, DataUsageType.TRAILER_CACHE, DataUsageType.UNREFERENCED_RESOURCES}
)
_SNAPSHOT_TYPES = frozenset({DataUsageType.LIBRARY_TRASH, DataUsageType.UNDO_RECORDS}) | SEEN_THROUGH_TYPES
"""(fork) 清了找不回、且统计之后还会进新东西的条目: 清除请求要带统计时看到的内容."""
_RECHECK_EVERY = 50
"""(fork) 清资源时每删这么多行看一次库有没有被写过 (``repo.write_generation``), 写过就整表重核引用.
每批都整表重核的话, 行数多时光读库就要很久, 这期间一直不认领任务. 内部批量大小, 不做设置项."""
_ACTIVE_LOG_NAMES = frozenset({"app.log", "request.log"})


@dataclass(frozen=True)
class ParsedKey:
    key: str
    kind: DataUsageType
    library_id: int | None = None


def parse_key(key: str) -> ParsedKey:
    """``{位置}/{类型}`` → 条目; 位置与类型不匹配或不认识一律拒绝."""
    location, _, type_part = key.rpartition("/")
    try:
        kind = DataUsageType(type_part)
    except ValueError:
        raise DataUsageRefusal(f"未知条目: {key}") from None
    if location == DATA_LOCATION and kind in DATA_TYPES:
        return ParsedKey(key, kind)
    if location == LOG_LOCATION and kind in LOG_TYPES:
        return ParsedKey(key, kind)
    if location.startswith(LIBRARY_LOCATION_PREFIX) and kind in LIBRARY_TYPES:
        raw_id = location.removeprefix(LIBRARY_LOCATION_PREFIX)
        if raw_id.isascii() and raw_id.isdigit():
            return ParsedKey(key, kind, int(raw_id))
    raise DataUsageRefusal(f"未知条目: {key}")


@dataclass
class _Outcome:
    freed: int = 0
    removed: int = 0
    errors: list[str] = field(default_factory=list)
    moved_to_undo: bool = False
    started: bool = False
    """(fork) 交给后台做了, 结果另查."""

    def result(self, key: str) -> DataClearResult:
        error = "; ".join(self.errors[:_ERROR_SAMPLE]) or None
        if error is not None and len(self.errors) > _ERROR_SAMPLE:
            error += f" (另有 {len(self.errors) - _ERROR_SAMPLE} 项失败)"
        if self.started:
            status = DataClearStatus.STARTED
        elif self.errors:
            status = DataClearStatus.PARTIAL if self.removed or self.freed else DataClearStatus.FAILED
        elif self.removed or self.freed or self.moved_to_undo:
            status = DataClearStatus.CLEARED
        else:
            status = DataClearStatus.NOTHING
        return DataClearResult(
            key=key,
            status=status,
            freed_bytes=self.freed,
            removed=self.removed,
            moved_to_undo=self.moved_to_undo,
            error=error,
        )


@in_thread
def _remove_paths_sync(paths: list[Path], root: Path) -> _Outcome:
    """逐个删除 ``root`` 下的条目; 释放量按删前删后的占用差计, 删到一半失败也如实反映."""
    outcome = _Outcome()
    for path in paths:
        before_size, before_files = files_usage([path])
        try:
            remove_entry(path, root)
        except OSError as exc:
            outcome.errors.append(f"{path.name}: {exc}")
        after_size, after_files = files_usage([path])
        outcome.freed += before_size - after_size
        outcome.removed += before_files - after_files
    return outcome


@in_thread
def _clear_logs_sync(paths: list[Path], log_dir: Path) -> _Outcome:
    """轮转备份删除; 正被日志处理器打开的当前文件只清空内容 (打开中的文件删不掉)."""
    outcome = _Outcome()
    for path in paths:
        try:
            size = path.stat().st_size
            if path.name in _ACTIVE_LOG_NAMES:
                if size == 0:
                    continue
                with path.open("r+b") as handle:
                    handle.truncate(0)
            else:
                remove_entry(path, log_dir)
        except OSError as exc:
            outcome.errors.append(f"{path.name}: {exc}")
            continue
        outcome.freed += size
        outcome.removed += 1
    return outcome


@in_thread
def _usage_bytes(paths: list[Path]) -> int:
    return files_usage(paths)[0]


async def _clear_file_group(runtime: AppRuntime, kind: DataUsageType) -> _Outcome:
    data_dir = runtime.config.cold.data_dir
    paths = data_dir_groups(data_dir).get(kind, [])
    return await _remove_paths_sync(paths, data_dir)


async def _clear_backups(runtime: AppRuntime) -> _Outcome:
    """(fork) 手动清理与自动清理同一套保留规则, 交给后台执行器: 核对大备份很慢, 请求不等它. 关了每日备份也可以手动清."""
    if not runtime.config.hot.backup.auto_cleanup:
        return _Outcome(errors=["暂不自动清理备份, 备份只增不删; 以后补好再开"])
    runner = get_cleanup_runner()
    if runner is None:
        return _Outcome(errors=["备份清理执行器未启动"])
    runner.request(manual=True)
    return _Outcome(started=True)


async def _clear_translation_cache(runtime: AppRuntime) -> _Outcome:
    cache = runtime.translation_cache
    if cache is None:
        return _Outcome(errors=["译文缓存未启用"])
    paths = data_dir_groups(runtime.config.cold.data_dir).get(DataUsageType.TRANSLATION_CACHE, [])
    before = await _usage_bytes(paths)
    try:  # (fork) 先整库备一份进修改记录, 备不成就不清
        await runtime.repo.record_translation_clear(runtime.config.cold.data_dir / "translations.db")
    except UndoWriteError as exc:
        return _Outcome(errors=[str(exc)])
    removed = await cache.clear()
    after = await _usage_bytes(paths)
    return _Outcome(freed=max(0, before - after), removed=removed)


async def _clear_semantic_index(runtime: AppRuntime) -> _Outcome:
    embeddings = runtime.repo.embeddings
    if embeddings is None:
        return _Outcome(errors=["语义索引未启用"])
    paths = data_dir_groups(runtime.config.cold.data_dir).get(DataUsageType.SEMANTIC_INDEX, [])
    before = await _usage_bytes(paths)
    removed = await embeddings.clear()
    after = await _usage_bytes(paths)
    return _Outcome(freed=max(0, before - after), removed=removed)


def _seen(when: datetime, through: datetime) -> bool:
    """(fork, Q510) ``when`` (库里读出的可能不带时区, 按 UTC) 不晚于统计开始时刻."""
    return (when if when.tzinfo else when.replace(tzinfo=UTC)) <= through


def _collect_nofollow(directory: Path, found: list[Path]) -> None:
    """(fork, Q510) 列出 ``directory`` 里的文件与链接, 不进任何链接 (写法同 ``fsops._remove_tree_nofollow``:
    ``os.walk`` 只认符号链接, 会钻进 junction)."""
    with os.scandir(directory) as entries:
        children = [Path(entry.path) for entry in entries]
    for child in children:
        with suppress(FileNotFoundError):
            st = child.lstat()
            if stat.S_ISDIR(st.st_mode) and not is_name_surrogate(st):
                _collect_nofollow(child, found)
            else:
                found.append(child)


@in_thread
def _clear_files_through(paths: list[Path], root: Path, through: datetime) -> _Outcome:
    """(fork, Q510) 只删统计开始前就有的文件 (按修改时间). 链接 (符号链接、junction 等) 当作一项, 删只删链接本身,
    不进去. 删空的目录留着, 下次扫描不计大小."""
    files: list[Path] = []
    for path in paths:
        if is_reparse(path) or not path.is_dir():
            files.append(path)  # 不存在的下面 lstat 时跳过
        else:
            _collect_nofollow(path, files)
    limit = through.timestamp()
    chosen: list[Path] = []
    for file in files:
        with suppress(FileNotFoundError):
            if file.lstat().st_mtime <= limit:
                chosen.append(file)
    outcome = _Outcome()
    for file in chosen:
        try:
            size = file.lstat().st_size
            remove_entry(file, root)
        except OSError as exc:
            outcome.errors.append(f"{file.name}: {exc}")
            continue
        outcome.freed += size
        outcome.removed += 1
    return outcome


async def _clear_agent_sessions(runtime: AppRuntime, through: datetime) -> _Outcome:
    """经助理服务删会话 (数据库行与会话目录一起走), 回合进行中的会话跳过."""
    service = runtime.agent_service
    if service is None:
        return _Outcome(errors=["助理未启用"])
    agent_dir = runtime.config.cold.data_dir / "agent"
    before = await _usage_bytes([agent_dir])
    outcome = _Outcome()
    for session in await runtime.repo.list_agent_sessions():
        if session.id is None or not _seen(session.created_at, through):  # (fork, Q510)
            continue
        if service.is_turn_running(session.id):
            outcome.errors.append(f"会话 {session.id} 正在回答, 已跳过")
            continue
        if await service.delete_session(session.id):
            outcome.removed += 1
    after = await _usage_bytes([agent_dir])
    outcome.freed = max(0, before - after)
    return outcome


async def _clear_resources(runtime: AppRuntime, kind: DataUsageType, snapshot: DataSnapshot) -> _Outcome:
    """资源记录与文件一起经 ``ResourceStore`` 删; 范围按此刻的引用情况重新判定, 不信任之前的扫描."""
    checked = runtime.repo.write_generation  # (fork) 读引用之前记, 读的当中有写入下面会重读
    live_urls, live_hashes = await collect_live_resource_refs(runtime.repo)
    rows = await runtime.resource_store.list_all()
    through, through_id = snapshot.through, snapshot.resources_through_id  # (fork, Q510)
    # 测试模式开着或账本里还有可撤回记录时, 带落盘记录的行不动 (撤回后库里那份会消失, 本机文件是唯一的一份)
    skip, ledger_open = await sweep_test_mode_state(runtime.config.hot)
    protect = skip or ledger_open
    chosen = [
        row
        for row in rows
        if classify_resource(row, live_urls, live_hashes) is kind
        # (fork, Q510) 只清统计时就有的行: 之后放回库里的 (恢复弃置片) 带着原来的下载时间, 只看时间分不出.
        and (through is None or _seen(row.downloaded_at, through))
        and (through_id is None or (row.id is not None and row.id <= through_id))
        and not (through is not None and runtime.resource_store.adopted_after(row.url, through))
        and not (protect and (row.meta or {}).get(META_PLACED))
    ]
    outcome = _Outcome()
    for start in range(0, len(chosen), _RECHECK_EVERY):
        # (fork) 列行之后 (或删的时候) 库被写过: 重新核对, 刚被引用上的不删.
        if checked != runtime.repo.write_generation:
            checked = runtime.repo.write_generation
            live_urls, live_hashes = await collect_live_resource_refs(runtime.repo)
        urls = [
            row.url
            for row in chosen[start : start + _RECHECK_EVERY]
            if classify_resource(row, live_urls, live_hashes) is kind
        ]
        # 带落盘记录 / 重下历史的行只删本机文件、记录保留 (和整理清理同一套判断); 其余整行删.
        purged = await runtime.resource_store.purge_urls(
            urls, keep_provenance=True, protect_placed=protect, reason=f"data_page_clear:{kind.value}"
        )
        outcome.freed += purged.freed_bytes
        outcome.removed += purged.removed
        outcome.errors.extend(f"{url}: {reason}" for url, reason in purged.failed)
    return outcome


async def _clear_task_logs(runtime: AppRuntime) -> _Outcome:
    log_dir = runtime.config.cold.log_dir
    # 先列目录再取活动任务: 任务先置为执行中才建日志目录, 列到的目录属于活动任务的必在这个集合里.
    listed = await _list_task_dirs(log_dir)
    active = await active_task_ids(runtime)
    targets = {task_id: path for task_id, path in listed.items() if task_id not in active}
    try:
        outcome = await _remove_paths_sync(list(targets.values()), log_dir)
        await _sweep_shared_configs(log_dir, outcome, busy=bool(await active_task_ids(runtime)))  # (fork)
        return outcome
    finally:  # (fork) 删一半失败时目录修改时间可能不变, 记住的大小一并丢掉
        runtime.task_log_usage.forget(targets)


@in_thread
def _sweep_shared_configs(log_dir: Path, outcome: _Outcome, *, busy: bool) -> None:
    """(fork) 清掉没人引用的共用设置副本; 有活动任务时, 刚用过的照样留着."""
    tasks_dir = log_dir / TASKS_DIRNAME
    swept = shared_config.sweep(tasks_dir) if busy else shared_config.sweep(tasks_dir, min_age=0)
    outcome.freed += swept.freed
    outcome.removed += swept.removed
    outcome.errors.extend(swept.errors)


@in_thread
def _list_task_dirs(log_dir: Path) -> dict[int, Path]:
    return task_log_dirs(log_dir)


async def _clear_library_trash(runtime: AppRuntime, library_id: int, snapshot: DataSnapshot) -> _Outcome:
    lib = await runtime.repo.get_library(library_id)
    if lib is None:
        return _Outcome(errors=["媒体库不存在"])
    root = Path(lib.path)
    lock = await runtime.library_locks.get(library_id)
    if lock.locked():
        if runtime.lingering.busy(str(root / TRASH_DIRNAME)):
            return _Outcome(errors=["上次清空还在后台收尾, 请等它结束后再试"])
        return _Outcome(errors=["该库有整理或删除任务在运行, 请稍后再试"])
    await lock.acquire()
    handed = False
    """(fork) 库锁交给删除线程以后由它结束时放开: 请求可能先返回, 线程还在写."""
    try:
        trash = root / TRASH_DIRNAME
        limits = runtime.config.hot.trash
        # (fork) 网络盘没有响应时放下线程; 列目录和删除都不占默认线程池.
        try:
            children = await runtime.library_reads.read(
                f"list:{trash}", partial(_list_children, trash), timeout=limits.clear_list_timeout_seconds
            )
        except FileNotFoundError:
            return _Outcome()
        except Stalled:
            return _Outcome(errors=["媒体库没有响应, 没有清, 请稍后再试"])
        except OSError as exc:
            return _Outcome(errors=[f"{type(exc).__name__}: {exc}"])
        # (fork) 只删用户统计时看到、之后没变过的项.
        seen = {e.name: (e.size_bytes, e.file_count, e.stamp) for e in snapshot.trash_entries or []}
        job = _TrashJob(children=children, root=root, seen=seen)
        closing = runtime.lingering.closing
        finished = threading.Event()
        alert = f"{CODE_TRASH_CLEAR_STUCK}:{library_id}"

        def returned() -> None:
            lock.release()
            runtime.alerts.clear(alert)

        done = runtime.lingering.track(str(trash), returned)
        handed = True
        try:
            await progressing(
                partial(_run_trash_job, job, closing, finished, done),
                patience=limits.clear_entry_timeout_seconds,
                path=trash,
            )
        except Stalled:
            if not finished.is_set():  # 线程结束时 ``returned`` 撤掉
                runtime.alerts.raise_alert(alert, CODE_TRASH_CLEAR_STUCK, "warning", library=lib.name)
            job.errors.insert(
                0,
                "媒体库没有响应, 已停下, 请稍后重新统计"
                if finished.is_set()
                else "媒体库没有响应, 清空在后台收尾, 结束前这个库不能整理或删除, 之后请重新统计",
            )
        except _Closing:
            job.errors.insert(0, "程序正在关闭, 已停下")
        with job.guard:  # 线程可能还在记数
            freed, deleted = job.tally.freed_bytes, job.tally.deleted
        outcome = _Outcome(errors=list(job.errors))
        outcome.freed = freed
        outcome.removed = deleted
        outcome.moved_to_undo = deleted > 0 and get_journal().active
        return outcome
    finally:
        if not handed:
            lock.release()


def _list_children(directory: Path) -> list[Path]:
    with os.scandir(directory) as entries:
        return sorted(Path(entry.path) for entry in entries)


class _Closing(Exception):
    """(fork) 程序正在关闭, 删除线程停在两个文件之间."""


@dataclass
class _TrashJob:
    """(fork) 一次清库回收目录: 删除线程写, 请求读."""

    children: list[Path]
    root: Path
    seen: dict[str, tuple[int, int, str]]
    tally: DeleteTally = field(default_factory=DeleteTally)
    errors: list[str] = field(default_factory=list)
    guard: threading.Lock = field(default_factory=threading.Lock)


def _run_trash_job(
    job: _TrashJob,
    closing: threading.Event,
    finished: threading.Event,
    done: Callable[[], None],
    _stop: threading.Event,
    step: Callable[[], None],
) -> None:
    def report() -> None:
        """每个文件动手之前: 报进展; 请求已经放下 (``step`` 抛异常) 或程序在关就停."""
        if closing.is_set():
            raise _Closing
        step()

    try:
        _delete_entries(job, report)
    finally:
        finished.set()
        done()


def _delete_entries(job: _TrashJob, report: Callable[[], None]) -> None:
    for child in job.children:
        report()
        if child.name == IGNORE_FILE_NAME:
            continue  # 让媒体服务器跳过回收目录的标记, 清空后仍要保留
        if (known := job.seen.get(child.name)) is None:
            continue  # 统计之后才进来的
        try:
            now = child_usage(child, report)
        except FileNotFoundError:
            continue
        except OSError as exc:
            job.errors.append(f"{child.name}: {exc}")
            continue
        if not known[2] or not now[2]:
            job.errors.append(f"{child.name}: 里面有读不出的内容, 无法核对, 没有清, 请重新统计")
            continue
        if now != known:
            job.errors.append(f"{child.name}: 统计之后有变化, 没有清, 请重新统计")
            continue
        report()
        # 经库内删除执行单元: 边界复核、测试模式记账 (挪进 .amane_undo) 都由它负责.
        result = delete_target.sync(child, library_root=job.root, on_file=report)
        with job.guard:
            job.tally.record(result)
        if result.status == "failed":
            job.errors.append(f"{child.name}: {result.error}")


async def _clear_one(runtime: AppRuntime, parsed: ParsedKey, snapshot: DataSnapshot) -> _Outcome:
    kind = parsed.kind
    if POLICIES[kind].needs_idle_worker and runtime.running_task_count > 0:
        return _Outcome(errors=["有任务开始执行, 已跳过"])
    match kind:
        case DataUsageType.DATABASE_BACKUP:  # (fork)
            return await _clear_backups(runtime)
        case DataUsageType.SERIES_CATALOG_CACHE:  # (fork, Q510)
            assert snapshot.through is not None
            data_dir = runtime.config.cold.data_dir
            paths = data_dir_groups(data_dir).get(kind, [])
            return await _clear_files_through(paths, data_dir, snapshot.through)
        case (
            DataUsageType.GFRIENDS_INDEX
            | DataUsageType.SR_TOOLS
            | DataUsageType.SR_POSTERS
            | DataUsageType.SEMANTIC_MODELS
        ):
            return await _clear_file_group(runtime, kind)
        case DataUsageType.TRANSLATION_CACHE:
            return await _clear_translation_cache(runtime)
        case DataUsageType.SEMANTIC_INDEX:
            return await _clear_semantic_index(runtime)
        case DataUsageType.AGENT_SESSIONS:
            assert snapshot.through is not None  # (fork)
            return await _clear_agent_sessions(runtime, snapshot.through)
        case DataUsageType.UNDO_RECORDS:  # (fork)
            assert snapshot.undo is not None  # clear_data_usage 整批校验过
            done = await runtime.repo.clear_undo(
                through_id=snapshot.undo.through_id, through_at=snapshot.undo.through_at
            )
            return _Outcome(freed=done.bytes, removed=done.records)
        case DataUsageType.IMAGE_CACHE | DataUsageType.TRAILER_CACHE | DataUsageType.UNREFERENCED_RESOURCES:
            return await _clear_resources(runtime, kind, snapshot)  # (fork)
        case DataUsageType.APP_LOGS:
            log_dir = runtime.config.cold.log_dir
            return await _clear_logs_sync(log_files(log_dir), log_dir)
        case DataUsageType.TASK_LOGS:
            return await _clear_task_logs(runtime)
        case DataUsageType.LIBRARY_TRASH if parsed.library_id is not None:
            return await _clear_library_trash(runtime, parsed.library_id, snapshot)
    raise DataUsageRefusal(f"条目不可清除: {parsed.key}")


async def clear_data_usage(
    runtime: AppRuntime,
    keys: list[str],
    *,
    confirm_lossy: bool = False,
    snapshots: dict[str, DataSnapshot] | None = None,
) -> DataClearResponse:
    """整批先校验 (未知、受保护、缺统计时的内容、有任务在跑), 全部通过才开始删; 之后逐条执行, 单条失败不影响其它条."""
    parsed = [parse_key(key) for key in dict.fromkeys(keys)]
    if not parsed:
        raise DataUsageRefusal("没有选择要清除的条目")
    protected = [p.key for p in parsed if POLICIES[p.kind].level is DataUsageLevel.PROTECTED]
    if protected:
        raise DataUsageRefusal(f"这些条目不可清除: {', '.join(protected)}")
    lossy = [p.key for p in parsed if POLICIES[p.kind].level is DataUsageLevel.LOSSY]
    if lossy and not confirm_lossy:
        raise DataUsageRefusal(f"这些条目清除后可能找不回, 须明确确认 (confirm_lossy): {', '.join(lossy)}")
    seen = snapshots or {}
    if missing := [p.key for p in parsed if p.kind in _SNAPSHOT_TYPES and not _has_snapshot(p, seen.get(p.key))]:
        raise DataUsageRefusal(f"这些条目须带统计时看到的内容 (snapshots), 请重新统计后再清: {', '.join(missing)}")
    waiting = [p for p in parsed if POLICIES[p.kind].needs_idle_worker]
    results: dict[str, DataClearResult] = {}
    # (fork) 要空闲的条目放在前面一起清, 只在这一段不认领新任务 (查过「没有任务在跑」之后不能又开跑一个).
    async with runtime.worker.claim_gate.hold() if waiting else nullcontext():
        running = runtime.running_task_count
        if running > 0 and waiting:
            raise DataUsageBusy(f"有 {running} 个任务正在执行, 请先到任务页暂停队列并等进行中的任务结束")
        results.update({r.key: r for r in await _clear_all(runtime, waiting, seen)})
    others = [p for p in parsed if not POLICIES[p.kind].needs_idle_worker]
    results.update({r.key: r for r in await _clear_all(runtime, others, seen)})
    ordered = [results[p.key] for p in parsed]
    return DataClearResponse(results=ordered, freed_bytes=sum(r.freed_bytes for r in ordered))


def _has_snapshot(parsed: ParsedKey, snapshot: DataSnapshot | None) -> bool:
    if snapshot is None:
        return False
    if parsed.kind is DataUsageType.UNDO_RECORDS:
        return snapshot.undo is not None
    if parsed.kind in SEEN_THROUGH_TYPES:  # (fork, Q510)
        if parsed.kind in _RESOURCE_TYPES and snapshot.resources_through_id is None:
            return False
        return snapshot.through is not None
    return snapshot.trash_entries is not None


async def _clear_all(
    runtime: AppRuntime, parsed: list[ParsedKey], seen: dict[str, DataSnapshot]
) -> list[DataClearResult]:
    results: list[DataClearResult] = []
    forget_scans(runtime)  # (fork)
    for item in parsed:
        try:
            result = (await _clear_one(runtime, item, seen.get(item.key, DataSnapshot()))).result(item.key)
        except Exception as exc:
            logger.exception("data usage clear failed", key=item.key)
            result = DataClearResult(key=item.key, status=DataClearStatus.FAILED, error=f"{type(exc).__name__}: {exc}")
        finally:
            forget_scans(runtime)  # (fork) 清除期间开始的扫描看到的也是半途的数据; 清除被打断也一样
        logger.info(
            "data usage cleared",
            key=item.key,
            status=result.status,
            freed_bytes=result.freed_bytes,
            removed=result.removed,
            error=result.error,
        )
        results.append(result)
    return results
