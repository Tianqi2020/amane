"""只扫描的库在扫描后的同番号提醒: 只提醒, 不搁置、不改库、不动文件. 判定规则复用 ``organize/duplicates.py::are_duplicates``.

只扫描的库: 自己没配整理去向与纠错去向 (多半是去向库, 或纯只扫描的库), 也不自动整理. 配了去向的来源库由整理阶段的
重复影片检查 (``handlers/duplicates.py``) 处理, 这里不重复提醒. 局限: 去向都为空时库也可以原地整理, 这类库同样算
只扫描库, 整理阶段的查重照常生效, 两处各自提醒不冲突.

规模: 文件多半没刮削 (``MediaFile.number`` 为空), 所以番号取文件名解析的结果, 全部在内存里按番号分组; 只有成员 2 个及以上
且含只扫描库文件的组才去读盘 (存在性、NFO 版本).
"""

import asyncio
from collections.abc import Collection, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol

import structlog

from ..db.models import Library, MediaFile
from ..library.rules import is_in_reserved_dir
from ..organize.duplicates import FileVersion, are_duplicates, file_version
from ..parsing import ContentType, parse_file_info
from ..utils.threads import existing_disk_path

if TYPE_CHECKING:
    from ..app.alerts import SystemAlert
    from ..db.repository import Repository

logger = structlog.get_logger()

SCAN_ONLY_DUPLICATES_ALERT = "scan_only_duplicates"
"""系统告警 code: 只扫描的库里有同番号的重复文件, ``params = {"library", "count", "detail"}``; 告警 key 按库区分."""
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
    content_types = {md.id: md.content_type for md in await repo.get_metadata_by_ids(sorted(metadata_ids))}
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
                    are_duplicates,
                    media,
                    other,
                    content_type_of(media),
                    trailer_patterns,
                    await version_of(media),
                    unbound_by_number=True,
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


def _describe(group: DuplicateGroup) -> str:
    items = " | ".join(
        f"[{m.library_name}] {m.path} ({m.version.version.value}/{m.version.source.value})" for m in group.members
    )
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


async def refresh_scan_only_alerts(
    repo: Repository, alerts: _AlertSink | None, library_ids: set[int] | None = None
) -> int:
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
    except Exception:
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
        detail = "; ".join(_describe(g) for g in groups[:_DETAIL_GROUPS])
        if len(groups) > _DETAIL_GROUPS:
            detail += f"; ... (+{len(groups) - _DETAIL_GROUPS})"
        if alerts.raise_alert(
            _alert_key(lid),
            SCAN_ONLY_DUPLICATES_ALERT,
            "warning",
            library=names.get(lid, ""),
            count=str(len(groups)),
            detail=detail,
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
LIBRARY_ALERT_FIELDS = frozenset(
    {"name", "auto_organize", "organize_target_id", "misfit_target_id", "organize_target_path", "misfit_target_path"}
)
"""改库时会改变「谁是只扫描库」或告警正文里库名的字段; 只有这些变了才重算."""
_background: set[asyncio.Task[None]] = set()


async def rebuild_scan_alerts(repo: Repository, alerts: _AlertSink | None) -> None:
    """全量重算告警, 限时: 候选组要读盘, NAS 离线时会卡住, 超时放弃 (下次扫描会补上)."""
    try:
        await asyncio.wait_for(refresh_scan_only_alerts(repo, alerts), SCAN_ALERT_REBUILD_TIMEOUT)
    except TimeoutError:
        logger.warning("scan-only duplicate alerts rebuild timed out", timeout=SCAN_ALERT_REBUILD_TIMEOUT)


def library_changed(
    repo: Repository,
    alerts: _AlertSink | None,
    library_id: int,
    *,
    deleted: bool = False,
    fields: Collection[str] = (),
) -> None:
    """库被改或被删后的告警维护 (HTTP 路由与 AI 助手共用): 删库立即清掉它自己的告警; 删库或改了
    ``LIBRARY_ALERT_FIELDS`` 里的字段时, 在后台限时做一次全量重算 (别的库的同组告警、去向变化、库名都靠它更新).
    不等待读盘, 请求不会被慢盘拖住. 须在事件循环里调用."""
    if alerts is None:
        return
    if deleted:
        alerts.clear(_alert_key(library_id))
    elif not LIBRARY_ALERT_FIELDS & set(fields):
        return
    task = asyncio.create_task(rebuild_scan_alerts(repo, alerts))
    _background.add(task)
    task.add_done_callback(_background.discard)


async def cancel_scan_alert_rebuilds() -> None:
    """进程关闭时取消还在跑的后台重算."""
    pending = list(_background)
    for task in pending:
        task.cancel()
    for task in pending:
        with suppress(asyncio.CancelledError):
            await task
