"""只扫描的库在扫描后的同番号提醒: 只提醒, 不搁置、不改库、不动文件. 判定规则复用 ``organize/duplicates.py::are_duplicates``.

只扫描的库: 自己没配整理去向与纠错去向 (多半是去向库, 或纯只扫描的库), 也不自动整理. 配了去向的来源库由整理阶段的
重复影片检查 (``handlers/duplicates.py``) 处理, 这里不重复提醒. 局限: 去向都为空时库也可以原地整理, 这类库同样算
只扫描库, 整理阶段的查重照常生效, 两处各自提醒不冲突.

规模: 文件多半没刮削 (``MediaFile.number`` 为空), 所以番号取文件名解析的结果, 全部在内存里按番号分组; 只有成员 2 个及以上
且含只扫描库文件的组才去读盘 (存在性、NFO 版本).
"""

import asyncio
import weakref
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol

import structlog

from .. import (
    failures,  # (fork)
    task_issues,  # (fork)
)
from ..db.models import Library, MediaFile
from ..enum_text import enum_text  # (fork)
from ..library.rules import is_in_reserved_dir
from ..organize.duplicates import (
    DuplicateVersion,
    FileVersion,
    VersionSource,
    are_duplicates,
    file_version,
    web_runtimes_of,
)
from ..parsing import ContentType, parse_file_info
from ..utils.threads import existing_disk_path

if TYPE_CHECKING:
    from ..app.alerts import SystemAlert
    from ..db.repository import Repository

logger = structlog.get_logger()

SCAN_ONLY_DUPLICATES_ALERT = "scan_only_duplicates"
"""系统告警 code: 只扫描的库里有同番号的重复文件, ``params = {"library", "count", "detail", "detail_en"}``; 告警 key 按库区分."""
_DETAIL_GROUPS = 3
"""告警正文里最多列出的组数, 完整清单写日志."""


class _AlertSink(Protocol):
    def raise_alert(self, key: str, code: str, severity: Literal["warning", "error"], **params: str) -> bool: ...

    def clear(self, key: str) -> bool: ...

    def items(self) -> Sequence[SystemAlert]: ...


@dataclass(frozen=True)
class DuplicateMember:
    library_id: int
    library_name: str
    path: str
    version: FileVersion


@dataclass(frozen=True)
class DuplicateGroup:
    number: str
    members: tuple[DuplicateMember, ...]


def scan_only_library_ids(libraries: Sequence[Library]) -> set[int]:
    """自己没配整理去向与纠错去向、也不自动整理的库."""
    return {
        lib.id
        for lib in libraries
        if lib.id is not None
        and not lib.auto_organize
        and lib.organize_target_id is None
        and lib.misfit_target_id is None
    }


def _numbered(files: Sequence[MediaFile]) -> list[MediaFile]:
    """带上番号的文件: 还没刮削的 (``number`` 为空) 取文件名里解析出的, 解析不出的丢弃. 纯 CPU, 调用方放线程里跑."""
    out: list[MediaFile] = []
    for media in files:
        number = media.number or parse_file_info(path=Path(media.path)).number
        if number:
            out.append(media if media.number else media.model_copy(update={"number": number}))
    return out


async def find_scan_only_duplicates(
    repo: Repository, library_ids: set[int] | None = None
) -> dict[int, list[DuplicateGroup]]:
    """每个只扫描库 (``library_ids`` 为空取全部) 的同番号重复组, 每组至少含该库的一个文件, 按番号排序.

    文件须仍在磁盘上、不在保留目录. 已绑定条目的两个文件须是同一条目 (兄弟条目不算), 没绑定的按番号相同算.
    """
    libraries = {lib.id: lib for lib in await repo.list_libraries() if lib.id is not None}
    targets = scan_only_library_ids(list(libraries.values()))
    if library_ids is not None:
        targets &= library_ids
    result: dict[int, list[DuplicateGroup]] = {lid: [] for lid in targets}
    if not targets:
        return result
    files = await asyncio.to_thread(_numbered, await repo.list_media_files(limit=None))
    by_number: dict[str, list[MediaFile]] = {}
    for media in files:
        if not is_in_reserved_dir(Path(media.path)):
            by_number.setdefault(str(media.number).upper(), []).append(media)
    trailer_patterns = {lid: lib.trailer_pattern for lid, lib in libraries.items()}
    candidates = {
        number: members
        for number, members in by_number.items()
        if len(members) > 1 and any(m.library_id in targets for m in members)
    }
    metadata_ids = {m.metadata_id for members in candidates.values() for m in members if m.metadata_id is not None}
    entries = await repo.get_metadata_by_ids(sorted(metadata_ids))
    content_types = {md.id: md.content_type for md in entries}
    web_runtimes = {md.id: web_runtimes_of(md.raw) for md in entries}  # 库里网上刮到的各商品片长: 内容比对的参照
    versions: dict[int, FileVersion] = {}

    def content_type_of(media: MediaFile) -> ContentType | None:
        return content_types.get(media.metadata_id) or parse_file_info(path=Path(media.path)).content_type

    async def version_of(media: MediaFile) -> FileVersion:
        assert media.id is not None
        if media.id not in versions:
            versions[media.id] = await asyncio.to_thread(
                file_version, media, content_type_of(media), trailer_patterns.get(media.library_id)
            )
        return versions[media.id]

    present: dict[int, bool] = {}

    async def on_disk(media: MediaFile) -> bool:
        assert media.id is not None
        if media.id not in present:
            present[media.id] = await existing_disk_path(Path(media.path)) is not None
        return present[media.id]

    for number, members in sorted(candidates.items()):
        grouped: dict[int, MediaFile] = {}
        for media in members:
            if media.library_id not in targets or not await on_disk(media):
                continue
            for other in members:
                if other.id == media.id or not await on_disk(other):
                    continue
                if await asyncio.to_thread(
                    partial(
                        are_duplicates,
                        media,
                        other,
                        content_type_of(media),
                        trailer_patterns,
                        await version_of(media),
                        unbound_by_number=True,
                        web_runtimes=web_runtimes.get(media.metadata_id, ()),
                    )
                ):
                    assert media.id is not None and other.id is not None
                    grouped[media.id] = media
                    grouped[other.id] = other
        if not grouped:
            continue
        out = []
        for media in sorted(grouped.values(), key=lambda f: f.id or 0):
            lib = libraries.get(media.library_id)
            out.append(
                DuplicateMember(
                    media.library_id, lib.name if lib is not None else "", media.path, await version_of(media)
                )
            )
        group = DuplicateGroup(number, tuple(out))
        for lid in {m.library_id for m in group.members} & targets:
            result[lid].append(group)
    return result


_EN_VERSION = {"uncensored": "uncensored", "cracked": "cracked", "leaked": "leaked"}
_EN_SOURCE = {
    "nfo": "from NFO",
    "folder": "from source folder",
    "filename": "from file name",
    "content_type": "from content type",
}


def _version_note(version: FileVersion, *, english: bool) -> str:
    """(fork) 版本与判定依据; 默认值 (普通版) 不写."""
    parts: list[str] = []
    if version.version is not DuplicateVersion.NORMAL:
        parts.append(_EN_VERSION[version.version.value] if english else enum_text(version.version))
        if version.source is not VersionSource.NONE:
            parts.append(_EN_SOURCE[version.source.value] if english else enum_text(version.source))
    if version.special_edition:
        parts.append("special edition" if english else "特典版")
    return f" ({', '.join(parts)})" if parts else ""


def _describe(group: DuplicateGroup, *, english: bool = False) -> str:
    items = " | ".join(f"[{m.library_name}] {m.path}{_version_note(m.version, english=english)}" for m in group.members)
    return f"{group.number}: {items}"


def related_library_ids(library: Library) -> set[int]:
    """``library`` 自己与它的整理 / 纠错去向库: 来源库变动后这些库的提醒都要重算."""
    return {i for i in (library.id, library.organize_target_id, library.misfit_target_id) if i is not None}


def _alert_key(library_id: int) -> str:
    return f"{SCAN_ONLY_DUPLICATES_ALERT}:{library_id}"


def _alerted_library_ids(alerts: _AlertSink) -> set[int]:
    """告警栏里已有同番号告警的库: 它们的提醒可能随别的库的变动失效, 重算时要一并带上."""
    prefix = f"{SCAN_ONLY_DUPLICATES_ALERT}:"
    out: set[int] = set()
    for alert in alerts.items():
        if alert.code == SCAN_ONLY_DUPLICATES_ALERT and alert.key.startswith(prefix):
            tail = alert.key[len(prefix) :]
            if tail.isdigit():
                out.add(int(tail))
    return out


@dataclass
class _Coordinator:
    """一个事件循环里所有告警重算的协调: ``lock`` 让读库、读盘、写告警栏整段串行 (后拿到锁的读到的库更新,
    最后写的就是最新的); ``task`` / ``pending`` 让后台全量重算单飞, 运行中又来的请求只记一笔, 跑完再补跑一次."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    task: asyncio.Task[None] | None = None
    pending: tuple[Repository, _AlertSink] | None = None
    timer: asyncio.Task[None] | None = None
    """(fork) 攒一批再重算的定时器, 见 ``request_scan_alert_rebuild_soon``."""


_coordinators: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _Coordinator] = weakref.WeakKeyDictionary()


def _coordinator() -> _Coordinator:
    loop = asyncio.get_running_loop()
    coordinator = _coordinators.get(loop)
    if coordinator is None:
        coordinator = _coordinators[loop] = _Coordinator()
    return coordinator


async def refresh_scan_only_alerts(
    repo: Repository, alerts: _AlertSink | None, library_ids: set[int] | None = None
) -> int:
    """与别的重算串行地 (见 ``_Coordinator``) 更新只扫描库的同番号告警, 参数与返回值同 ``_refresh_unlocked``."""
    async with _coordinator().lock:
        return await _refresh_unlocked(repo, alerts, library_ids)


async def _refresh_unlocked(repo: Repository, alerts: _AlertSink | None, library_ids: set[int] | None = None) -> int:
    """按库里现状更新只扫描库的同番号告警 (按库一条): 有重复就登记, 没有了、库已删或不再是只扫描库就清掉.

    告警内容不变时不重复登记也不重复写日志. 只读; 任何失败只写日志.
    ``library_ids`` 限定从这些库出发 (扫描一个库后); 为空处理全部库 (启动补算与全量重算). 限定时还会带上:
    同组里出现的其它库 (只扫描库 X、Y 同组, 扫 X 后 Y 的提醒也要更新), 以及已有告警的库 (组散了要清掉).
    返回 ``library_ids`` 本身 (为空则全部) 涉及的重复组数合计.
    """
    try:
        scope: set[int] | None = None
        if library_ids is not None:
            scope = set(library_ids) | (_alerted_library_ids(alerts) if alerts is not None else set())
        found = await find_scan_only_duplicates(repo, scope)
        if scope is not None:
            peers = {m.library_id for groups in found.values() for g in groups for m in g.members} - scope
            if peers:
                scope |= peers
                found = await find_scan_only_duplicates(repo, scope)
        names = {lib.id: lib.name for lib in await repo.list_libraries()}
    except Exception as exc:
        task_issues.warn("扫描库的同番号检查 (原有提醒保持不变)", "", exc)  # (fork)
        logger.warning("scan-only duplicate check failed", exc_info=True)
        return 0
    asked = found.keys() if library_ids is None else library_ids & found.keys()
    total = sum(len(found[lid]) for lid in asked)
    if alerts is None:
        return total
    for lid, groups in found.items():
        if not groups:
            alerts.clear(_alert_key(lid))
            continue
        shown = groups[:_DETAIL_GROUPS]
        more = f"; ... (+{len(groups) - _DETAIL_GROUPS})" if len(groups) > _DETAIL_GROUPS else ""
        detail = "; ".join(_describe(g) for g in shown) + more
        detail_en = "; ".join(_describe(g, english=True) for g in shown) + more  # (fork) 界面为英文时用
        if alerts.raise_alert(
            _alert_key(lid),
            SCAN_ONLY_DUPLICATES_ALERT,
            "warning",
            library=names.get(lid, ""),
            count=str(len(groups)),
            detail=detail,
            detail_en=detail_en,
        ):
            logger.warning(
                "scan-only library has duplicate numbers",
                library=names.get(lid, ""),
                groups=len(groups),
                items=[_describe(g) for g in groups],
            )
    # 库已删或不再是只扫描库: 它的告警清掉.
    for lid in (scope or set()) - found.keys():
        alerts.clear(_alert_key(lid))
    if library_ids is None:
        for alert in alerts.items():
            if alert.code == SCAN_ONLY_DUPLICATES_ALERT and alert.key not in {_alert_key(lid) for lid in found}:
                alerts.clear(alert.key)
    return total


SCAN_ALERT_REBUILD_TIMEOUT = 120.0
"""后台全量重算只扫描库同番号告警的时限 (秒); 超时放弃, 下次扫描会补上."""
_background: set[asyncio.Task[None]] = set()


async def rebuild_scan_alerts(repo: Repository, alerts: _AlertSink | None) -> None:
    """全量重算告警, 限时: 候选组要读盘, NAS 离线时会卡住, 超时放弃 (下次扫描会补上).

    超时只取消协程, 卡在 ``to_thread`` 里的读盘线程要等系统调用返回才结束. 不会累积: 读盘逐个 ``await``,
    一次重算同时最多占一个线程; 后台重算单飞 (``request_scan_alert_rebuild``), 同一时刻只有一次在跑,
    运行中来的请求合并成一次补跑, 只有新的触发 (启动、删库、改了相关字段) 才会再起一次."""
    try:
        with failures.startup("scan_alerts", "启动时重算重复告警超时放弃"):
            await asyncio.wait_for(refresh_scan_only_alerts(repo, alerts), SCAN_ALERT_REBUILD_TIMEOUT)
    except TimeoutError:
        logger.warning("scan-only duplicate alerts rebuild timed out", timeout=SCAN_ALERT_REBUILD_TIMEOUT)


async def _run_rebuilds(coordinator: _Coordinator) -> None:
    while coordinator.pending is not None:
        repo, alerts = coordinator.pending
        coordinator.pending = None
        await rebuild_scan_alerts(repo, alerts)


def request_scan_alert_rebuild(repo: Repository, alerts: _AlertSink) -> asyncio.Task[None]:
    """在后台限时全量重算 (启动补算、删库、改库共用), 不等读盘. 已有一次在跑时不并行起第二次, 只记下要补跑:
    它跑完后再跑一次, 读到的是请求之后的库. 返回负责这次请求的后台任务. 须在事件循环里调用."""
    coordinator = _coordinator()
    coordinator.pending = (repo, alerts)
    if coordinator.task is None or coordinator.task.done():
        task = asyncio.create_task(_run_rebuilds(coordinator))
        coordinator.task = task
        _background.add(task)
        task.add_done_callback(_background.discard)
    return coordinator.task


SCAN_ALERT_BATCH_SECONDS = 5.0
"""(fork) 库监控新发现文件后等这么久再重算: 期间到达的合并成一次."""


def request_scan_alert_rebuild_soon(repo: Repository, alerts: _AlertSink | None) -> None:
    """(fork) 过一会儿做一次后台全量重算 (库监控新登记了带番号的文件时). 已有定时在等时什么都不做, 所以一批文件只算一次;
    定时到点之后到达的另起一次. 须在事件循环里调用."""
    if alerts is None:
        return
    coordinator = _coordinator()
    if coordinator.timer is not None and not coordinator.timer.done():
        return

    async def later() -> None:
        await asyncio.sleep(SCAN_ALERT_BATCH_SECONDS)
        coordinator.timer = None
        request_scan_alert_rebuild(repo, alerts)

    coordinator.timer = task = asyncio.create_task(later())
    _background.add(task)
    task.add_done_callback(_background.discard)


def _alert_view(library: Library) -> tuple[object, ...]:
    """决定「谁是只扫描库」与告警正文里库名的字段."""
    return (library.name, library.auto_organize, library.organize_target_id, library.misfit_target_id)


def library_changed(
    repo: Repository,
    alerts: _AlertSink | None,
    library_id: int,
    *,
    deleted: bool = False,
    before: Library | None = None,
    after: Library | None = None,
) -> None:
    """库被改或被删后的告警维护 (HTTP 路由与 AI 助手共用): 删库立即清掉它自己的告警; 删库或改库前后
    ``_alert_view`` 的值变了时请求一次后台全量重算 (别的库的同组告警、去向变化、库名都靠它更新).
    按改前改后的值比较, 不看请求里带了哪些字段: 前端每次保存都发整张表单. 不等待读盘. 须在事件循环里调用."""
    if alerts is None:
        return
    if deleted:
        alerts.clear(_alert_key(library_id))
    elif before is not None and after is not None and _alert_view(before) == _alert_view(after):
        return
    request_scan_alert_rebuild(repo, alerts)


async def cancel_scan_alert_rebuilds() -> None:
    """进程关闭时取消还在跑的后台重算."""
    pending = list(_background)
    for task in pending:
        task.cancel()
    for task in pending:
        with suppress(asyncio.CancelledError):
            await task
