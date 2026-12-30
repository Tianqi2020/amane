"""数据管理的清除: 先整批校验, 再逐条执行并回报每条的结果."""

from __future__ import annotations

import os
from contextlib import nullcontext
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ...concurrency.detached import Stalled, progressing  # (fork)
from ...db.backup_retention import get_cleanup_runner  # (fork)
from ...handlers.file import collect_live_resource_refs
from ...library.delete import DeleteTally, delete_target
from ...library.journal import get_journal
from ...library.recycle import IGNORE_FILE_NAME
from ...library.rules import TRASH_DIRNAME
from ...media.resource_store import META_PLACED
from ...media.trailer_retention import sweep_test_mode_state
from ...observability import shared_config  # (fork)
from ...observability.log_retention import TASKS_DIRNAME  # (fork)
from ...undo import UndoWriteError  # (fork)
from ...utils.threads import in_thread
from .fs import child_usage, files_usage, remove_entry
from .models import (
    DATA_LOCATION,
    DATA_TYPES,
    LIBRARY_LOCATION_PREFIX,
    LIBRARY_TYPES,
    LOG_LOCATION,
    LOG_TYPES,
    POLICIES,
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
    import threading
    from collections.abc import Callable

    from ..runtime import AppRuntime

logger = structlog.get_logger()

_ERROR_SAMPLE = 3
"""单条结果里最多带几条具体失败原因."""

TRASH_LIST_TIMEOUT = 30.0
"""(fork) 清库回收目录前列一遍目录最多等多少秒."""
TRASH_ENTRY_PATIENCE = 600.0
"""(fork) 清库回收目录时单独一项最多多少秒没做完就放下 (网络盘没有响应); 一批里可能有几万张图, 给得宽."""

_RESOURCE_TYPES = frozenset(
    {DataUsageType.IMAGE_CACHE, DataUsageType.TRAILER_CACHE, DataUsageType.UNREFERENCED_RESOURCES}
)
_SNAPSHOT_TYPES = frozenset({DataUsageType.LIBRARY_TRASH, DataUsageType.UNDO_RECORDS})
"""(fork) 清了找不回、且统计之后还会进新东西的条目: 清除请求要带统计时看到的内容."""
_RECHECK_EVERY = 500
"""(fork) 清资源时每删这么多行, 重新核一次引用."""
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


async def _clear_agent_sessions(runtime: AppRuntime) -> _Outcome:
    """经助理服务删会话 (数据库行与会话目录一起走), 回合进行中的会话跳过."""
    service = runtime.agent_service
    if service is None:
        return _Outcome(errors=["助理未启用"])
    agent_dir = runtime.config.cold.data_dir / "agent"
    before = await _usage_bytes([agent_dir])
    outcome = _Outcome()
    for session in await runtime.repo.list_agent_sessions():
        if session.id is None:
            continue
        if service.is_turn_running(session.id):
            outcome.errors.append(f"会话 {session.id} 正在回答, 已跳过")
            continue
        if await service.delete_session(session.id):
            outcome.removed += 1
    after = await _usage_bytes([agent_dir])
    outcome.freed = max(0, before - after)
    return outcome


async def _clear_resources(runtime: AppRuntime, kind: DataUsageType) -> _Outcome:
    """资源记录与文件一起经 ``ResourceStore`` 删; 范围按此刻的引用情况重新判定, 不信任之前的扫描."""
    live_urls, live_hashes = await collect_live_resource_refs(runtime.repo)
    rows = await runtime.resource_store.list_all()
    # 测试模式开着或账本里还有可撤回记录时, 带落盘记录的行不动 (撤回后库里那份会消失, 本机文件是唯一的一份)
    skip, ledger_open = await sweep_test_mode_state(runtime.config.hot)
    protect = skip or ledger_open
    chosen = [
        row
        for row in rows
        if classify_resource(row, live_urls, live_hashes) is kind
        and not (protect and (row.meta or {}).get(META_PLACED))
    ]
    outcome = _Outcome()
    for start in range(0, len(chosen), _RECHECK_EVERY):
        # (fork) 删之前再核一次: 列行之后 (或上一批删的时候) 才被引用上的不删.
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
        return _Outcome(errors=["该库有整理或删除任务在运行, 请稍后再试"])
    async with lock:
        trash = root / TRASH_DIRNAME
        # (fork) 网络盘没有响应时放下线程、放掉库锁; 列目录和删除都不占默认线程池.
        try:
            children = await runtime.library_reads.read(
                f"list:{trash}", partial(_list_children, trash), timeout=TRASH_LIST_TIMEOUT
            )
        except FileNotFoundError:
            return _Outcome()
        except Stalled:
            return _Outcome(errors=["媒体库没有响应, 没有清, 请稍后再试"])
        except OSError as exc:
            return _Outcome(errors=[f"{type(exc).__name__}: {exc}"])
        tally = DeleteTally()
        errors: list[str] = []
        # (fork) 只删用户统计时看到、之后没变过的项.
        seen = {e.name: (e.size_bytes, e.file_count) for e in snapshot.trash_entries or []}
        try:
            await progressing(
                partial(_delete_entries, children, root, seen, tally, errors), patience=TRASH_ENTRY_PATIENCE, path=trash
            )
        except Stalled:
            errors.insert(0, "媒体库没有响应, 已停下 (正在删的那一项之后可能还会删完), 请稍后重新统计")
        outcome = _Outcome(errors=list(errors))
        outcome.freed = tally.freed_bytes
        outcome.removed = tally.deleted
        outcome.moved_to_undo = tally.deleted > 0 and get_journal().active
        return outcome


def _list_children(directory: Path) -> list[Path]:
    with os.scandir(directory) as entries:
        return sorted(Path(entry.path) for entry in entries)


def _delete_entries(
    children: list[Path],
    root: Path,
    seen: dict[str, tuple[int, int]],
    tally: DeleteTally,
    errors: list[str],
    stop: threading.Event,
    step: Callable[[], None],
) -> None:
    """(fork) 在单独的线程里逐项删; 调用方放下以后做完手上这一项就停, 不再动别的."""
    for child in children:
        if stop.is_set():
            return
        if child.name == IGNORE_FILE_NAME:
            continue  # 让媒体服务器跳过回收目录的标记, 清空后仍要保留
        if child.name not in seen:
            continue  # 统计之后才进来的
        try:
            now = child_usage(child)
        except FileNotFoundError:
            continue
        except OSError as exc:
            errors.append(f"{child.name}: {exc}")
            continue
        if now != seen[child.name]:
            errors.append(f"{child.name}: 统计之后有变化, 没有清, 请重新统计")
            step()
            continue
        # 经库内删除执行单元: 边界复核、测试模式记账 (挪进 .amane_undo) 都由它负责.
        result = delete_target.sync(child, library_root=root)
        tally.record(result)
        if result.status == "failed":
            errors.append(f"{child.name}: {result.error}")
        step()


async def _clear_one(runtime: AppRuntime, parsed: ParsedKey, snapshot: DataSnapshot) -> _Outcome:
    kind = parsed.kind
    if POLICIES[kind].needs_idle_worker and runtime.running_task_count > 0:
        return _Outcome(errors=["有任务开始执行, 已跳过"])
    match kind:
        case DataUsageType.DATABASE_BACKUP:  # (fork)
            return await _clear_backups(runtime)
        case (
            DataUsageType.GFRIENDS_INDEX
            | DataUsageType.SR_TOOLS
            | DataUsageType.SR_POSTERS
            | DataUsageType.SERIES_CATALOG_CACHE
            | DataUsageType.SEMANTIC_MODELS
        ):
            return await _clear_file_group(runtime, kind)
        case DataUsageType.TRANSLATION_CACHE:
            return await _clear_translation_cache(runtime)
        case DataUsageType.SEMANTIC_INDEX:
            return await _clear_semantic_index(runtime)
        case DataUsageType.AGENT_SESSIONS:
            return await _clear_agent_sessions(runtime)
        case DataUsageType.UNDO_RECORDS:  # (fork)
            assert snapshot.undo is not None  # clear_data_usage 整批校验过
            done = await runtime.repo.clear_undo(
                through_id=snapshot.undo.through_id, through_at=snapshot.undo.through_at
            )
            return _Outcome(freed=done.bytes, removed=done.records)
        case DataUsageType.IMAGE_CACHE | DataUsageType.TRAILER_CACHE | DataUsageType.UNREFERENCED_RESOURCES:
            return await _clear_resources(runtime, kind)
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
    idle = any(POLICIES[p.kind].needs_idle_worker for p in parsed)
    # (fork) 要空闲的条目: 清的整个过程中不认领新任务 (查过「没有任务在跑」之后不能又开跑一个).
    async with runtime.worker.claim_gate.hold() if idle else nullcontext():
        running = runtime.running_task_count
        if running > 0 and idle:
            raise DataUsageBusy(f"有 {running} 个任务正在执行, 请先到任务页暂停队列并等进行中的任务结束")
        return await _clear_all(runtime, parsed, seen)


def _has_snapshot(parsed: ParsedKey, snapshot: DataSnapshot | None) -> bool:
    if snapshot is None:
        return False
    if parsed.kind is DataUsageType.UNDO_RECORDS:
        return snapshot.undo is not None
    return snapshot.trash_entries is not None


async def _clear_all(runtime: AppRuntime, parsed: list[ParsedKey], seen: dict[str, DataSnapshot]) -> DataClearResponse:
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
    return DataClearResponse(results=results, freed_bytes=sum(r.freed_bytes for r in results))
