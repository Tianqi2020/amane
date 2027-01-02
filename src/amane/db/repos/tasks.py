import asyncio
import json
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple, cast

import structlog
from pydantic import BaseModel
from sqlalchemy import (
    Integer,
    String,
    and_,
    asc,
    bindparam,
    case,
    func,
    insert,
    literal_column,
    or_,
    text,
    union,
    update,
)
from sqlalchemy import delete as sqla_delete
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.functions import coalesce, count
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlmodel.sql.expression import SelectOfScalar

from ... import task_issues  # (fork)
from ...aggregate.actor_identity import FILL_ONLY  # (fork)
from ...lineage.guard import detached_scope  # (fork)
from ...operator_context import UNATTENDED, UnattendedRefused, current_consent, current_operator  # (fork)
from ...parsing.placeholder import is_placeholder
from ...task_warnings import RESULT_KEY as WARNINGS_KEY  # (fork)
from ...transient import RESULT_KEY as TRANSIENT_KEY  # (fork)
from ...undo import BATCH_SIZE, new_batch, staged  # (fork)
from ...utils.language import is_romanized  # (fork)
from ...utils.name_key import match_key  # (fork)
from ..actor_lookup import CAST_CREDITS_KEY, CREATED_ACTORS_KEY, IDENTITY_RECHECK_KEY, RELINK_NAMES_KEY
from ..actor_recheck import PARTNER_RECHECK_KEY, PartnerRecheck
from ..models import (
    RESULT_RETRIED_BY_KEY,
    Actor,
    ActorIdentityRecord,
    MediaFile,
    Metadata,
    MetadataActor,
    SortOrder,
    Task,
    TaskGroup,
    TaskGroupKind,
    TaskGroupStatus,
    TaskIdCounter,
    TaskLink,
    TaskSortField,
    TaskStatus,
    TaskType,
    metadata_not_discarded,
)
from ..repo_types import _TASK_SORT_COLUMNS, _order_clause, _utcnow
from ..series_state import SERIES_INHERITED_KEY, SERIES_TOUCHED_KEY, activate_due
from ..sql_casefold import folded  # (fork)
from ..task_group_context import current_group_id, system_origin
from ..task_ids import (
    allocate_task_ids,
    max_task_id_in_logs,
    max_task_id_in_side_databases,
    raise_task_id_floor,
    read_floor_file,
    write_floor_file,
)
from .actor_field_reviews import IDENTITY_INPUTS_KEY, actor_inputs_fingerprints  # (fork)
from .base import (
    ENQUEUED_GROUPS_KEY,
    PERFORMER_FLAG_PENDING_KEY,
    RELINK_AFTER_COMMIT_KEY,
    RepositoryMixinBase,
    acquire_write_lock,
    chunks,
    no_index,
)
from .rescue_failures import rescue_failed_clause  # (fork)
from .task_cancelled import cancel_error_clause, not_cancelled_clause  # (fork)
from .task_transient import (  # (fork)
    NFO_LAG_TYPES,
    ORGANIZE_DROPPED_KEY,
    ORGANIZE_TRIGGERS,
    announce_organize_dropped,
    transient_due_clause,
    wake,
    without_organize,
)

logger = structlog.get_logger()

_LISTED_IDS = 200


def listed_ids(ids: Sequence[int | None]) -> list[int | None]:
    """(fork, Q491) 日志里最多列这么多个任务号, 总数另记."""
    return list(ids[:_LISTED_IDS])


#: 批量产生的演员任务不能抢占影片任务 (与刮削后继一致).
ACTOR_FOLLOWUP_PRIORITY = -1
PARTNER_RECHECK_PRIORITY = -1
"""(fork, 审查第 3 轮) 连带要重核的别的演员: 与演员刮削后继同级."""
#: 身份没定的核对状态 (``handlers/actor_scrape.py::_has_unsettled_identity`` 同一口径): 性别 / 影片变了要重算.
UNSETTLED_IDENTITY_STATUSES = ("held", "suspect", "unchecked")
_ACTIVE_STATUSES = (TaskStatus.QUEUED, TaskStatus.RUNNING)
# 单条 INSERT 的行数: 每行至多 9 个绑定变量, 100 行合 900, 仍在 SQLite 旧默认的 999 变量上限内.
_INSERT_CHUNK_SIZE = 100
# 互斥键在 payload 里; 同键已有 queued/running 则复用, 不另建行.
# 其余类型每次新建; 同库串行由 handler 内的锁保证.
_EXCLUSIVE_FIELDS: dict[TaskType, str] = {
    TaskType.ACTOR_SCRAPE: "actor_id",
    TaskType.DISCARD: "metadata_id",
    TaskType.DISCARD_RESTORE: "metadata_id",
    TaskType.FILE_MARKS: "media_file_id",  # (fork) 同一视频排了多次只跑一次
}

_SERIAL_FIELDS: dict[TaskType, str] = {
    TaskType.REFRESH: "library_id",
    TaskType.FACET_DEDUP: "kind",  # (fork) 同一分类的查重一个接一个跑 (手动提交与批量刮削后自动排的可能撞上)
    TaskType.ACTOR_SCRAPE: "actor_id",  # (fork, Q229 复审) 完整重刮与补抓 (only_sites) 分成两条行时不同时刮同一个演员
}
"""同一个键同一时刻只跑一个的类型 (台账 Q195): 有同类型同键的任务在跑时, 排队中的那个本轮不认领, 等前一个跑完.

与 ``_EXCLUSIVE_FIELDS`` 不同, 这里不合并: 同一个库的两次刷新选项可能不同 (只扫描 / 扫描后刮削), 要各跑各的,
只是不同时遍历同一个库 (两个同时跑会重复入库判定、互相抢写同一批文件行)."""


def _serial_conflict(task_type: TaskType, field: str) -> ColumnElement[bool]:
    """候选 (``Task``) 是 ``task_type``、且有同类型同 ``field`` 值的任务正在跑.

    在跑的键用不相关子查询 (``IN``) 取, 整条语句只算一次. 写成逐行的相关子查询时, 规划器按启动时刷新的统计
    (``sqlite_stat1``) 可能改走 ``ix_tasks_type``, 每个排队候选都把同类型全部历史行扫一遍; 认领持写锁, 慢了会拖住所有写入.
    键为空的两边都排除: ``IN`` 遇到 NULL 得 NULL, 取反后候选会被误挡.
    """
    running = aliased(Task)
    path = f"$.{field}"
    key = func.json_extract(col(Task.payload), path)
    running_key = func.json_extract(col(running.payload), path)
    running_keys = select(running_key).where(
        col(running.status) == TaskStatus.RUNNING,
        no_index(col(running.type)) == task_type,  # (fork) 走状态索引, 否则每次把同类型全部历史行读一遍
        running_key.is_not(None),
    )
    return and_(col(Task.type) == task_type, key.is_not(None), key.in_(running_keys))


def _not_only_sites(blocked: Collection[str]) -> ColumnElement[bool]:
    """候选不是「只补抓 ``blocked`` 里的站」的刮削任务 (``only_sites`` 为空 / 缺省的、含不在 ``blocked`` 里的站的都算)."""
    clause = text(
        "(tasks.type != :scrape_type OR COALESCE(json_array_length(tasks.payload, '$.only_sites'), 0) = 0 "
        "OR EXISTS (SELECT 1 FROM json_each(tasks.payload, '$.only_sites') je WHERE je.value NOT IN :blocked_sites))"
    ).bindparams(
        bindparam("scrape_type", TaskType.SCRAPE.name),
        bindparam("blocked_sites", sorted(set(blocked)), expanding=True),
    )
    return cast("ColumnElement[bool]", clause)


def _not_only_actor_sites(held: Collection[str]) -> ColumnElement[bool]:
    """(fork) 候选不是「只补抓 ``held`` 里的站、且没有别的事要做」的演员刮削 (带离线重算 / 重解析 / 重核 / NFO 同步的照常认领)."""
    clause = text(
        "(tasks.type != :actor_type OR COALESCE(json_array_length(tasks.payload, '$.only_sites'), 0) = 0 "
        "OR EXISTS (SELECT 1 FROM json_each(tasks.payload, '$.only_sites') ja WHERE ja.value NOT IN :held_sites) "
        "OR COALESCE(json_array_length(tasks.payload, '$.reparse_sites'), 0) > 0 "
        "OR COALESCE(json_array_length(tasks.payload, '$.refetch_sites'), 0) > 0 "
        "OR COALESCE(json_extract(tasks.payload, '$.offline'), 0) "
        "OR COALESCE(json_extract(tasks.payload, '$.recheck'), 0) "
        "OR COALESCE(json_extract(tasks.payload, '$.sync_nfo'), 0))"
    ).bindparams(
        # unique: 同一条查询里可能用多次 (暂停的站 + 各个到了在跑上限的站)
        bindparam("actor_type", TaskType.ACTOR_SCRAPE.name, unique=True),
        bindparam("held_sites", sorted(set(held)), expanding=True, unique=True),
    )
    return cast("ColumnElement[bool]", clause)


async def _running_only_actor_site(session: AsyncSession, site: str) -> int:
    """(fork) 在跑 (含让位等待中) 的「只点 ``site``、没有别的事要做」的演员刮削个数, 口径同 ``_not_only_actor_sites``."""
    running = select(count()).where(
        col(Task.status) == TaskStatus.RUNNING,
        no_index(col(Task.type)) == TaskType.ACTOR_SCRAPE,  # 走状态索引
    )
    total = (await session.exec(running)).one()
    others = (await session.exec(running.where(_not_only_actor_sites([site])))).one()
    return total - others


def _is_translation_retry() -> ColumnElement[bool]:
    """(fork) 简介译文不合格后排到队尾的重译 (``ScrapePayload.translation_retry``)."""
    retry = func.coalesce(func.json_extract(col(Task.payload), "$.translation_retry", type_=Integer), 0)
    return and_(col(Task.type) == TaskType.SCRAPE, retry > 0)


def _is_held_retry() -> ColumnElement[bool]:
    """(fork) 译文连续不合格时先留队的重译: 影片简介的, 和演员简介的 (载荷 ``retried``)."""
    retried = func.coalesce(func.json_extract(col(Task.payload), "$.retried", type_=Integer), 0)
    return or_(_is_translation_retry(), and_(col(Task.type) == TaskType.ACTOR_OVERVIEW_TRANSLATE, retried > 0))


def _is_translation_only() -> ColumnElement[bool]:
    """(fork) 只重做翻译的刮削任务 (``parts == ["translation"]``: 手动重译、自动重译、「仅翻译」重刮)."""
    parts = func.coalesce(func.json_extract(col(Task.payload), "$.parts", type_=String), "")
    return and_(col(Task.type) == TaskType.SCRAPE, parts == '["translation"]')


def _scrape_by_offline(*, offline: bool) -> ColumnElement[bool]:
    """(fork) 离线 (``payload.offline`` 为真) 或联网的刮削任务, 见 ``scheduler/offline_lane.py``."""
    flag = func.coalesce(func.json_extract(col(Task.payload), "$.offline", type_=Integer), 0)
    return and_(col(Task.type) == TaskType.SCRAPE, flag != 0 if offline else flag == 0)


def _latest_scrape_ids(since: int | None = None) -> SelectOfScalar[int | None]:
    """每部影片 (``result.metadata_id``) 最近一次完成且跑过翻译的刮削任务 id (不相关子查询, 整条语句只算一次).

    必须用别名: 同一张 ``tasks`` 表若不别名, SQLAlchemy 会把内层自动关联到外层, 变成逐行执行的相关子查询.
    先后按任务 id 判断 (id 单调递增, 与创建顺序一致; 重新翻译 / 重刮总是新建任务, 不会倒序完成后再改旧行).
    没跑翻译 (``translation_ran`` 为假: 翻译器未启用) 的刮削不算补译, 不参与覆盖.

    (fork) ``since``: 只扫任务号不小于它的. 要核对的任务号都不小于它时结果不变 (更早的任务盖不过更晚的), 不必解析全部刮削结果.
    """
    later = aliased(Task)
    metadata_id = func.json_extract(col(later.result), "$.metadata_id")
    stmt = (
        select(func.max(col(later.id)))
        .where(
            col(later.type) == TaskType.SCRAPE,
            col(later.status) == TaskStatus.DONE,
            metadata_id.is_not(None),
            coalesce(func.json_extract(col(later.result), "$.translation_ran"), 1) != 0,
        )
        .group_by(metadata_id)
    )
    return stmt if since is None else stmt.where(col(later.id) >= since)


def _records_translation_failure() -> ColumnElement[bool]:
    """已完成的刮削任务, 自己的结果里记了翻译失败字段."""
    return and_(
        col(Task.type) == TaskType.SCRAPE,
        col(Task.status) == TaskStatus.DONE,
        func.json_extract(col(Task.result), "$.translation_failed").is_not(None),
    )


def translation_failed_clause(since: int | None = None) -> ColumnElement[bool]:
    """刮削任务的结果里记了翻译失败字段, 且这是该影片最近一次完成的刮削.

    ``translation_failed`` 为空时载荷里没有这个键. 同一影片之后若又有完成且跑过翻译的刮削 (重新翻译 / 重刮),
    以后一次为准: 补译成功则不再计; 仍失败则由后一次计, 多次失败只算一次. 结果里没有 ``metadata_id`` 的照旧计.
    (fork) 只核对给定的一批任务时传它们的最小任务号作 ``since``.
    """
    return and_(
        _records_translation_failure(),
        or_(
            func.json_extract(col(Task.result), "$.metadata_id").is_(None),
            col(Task.id).in_(_latest_scrape_ids(since)),
        ),
    )


def has_warnings_clause() -> ColumnElement[bool]:
    """(fork) 结果里记了「完成但有问题」."""
    return func.json_extract(col(Task.result), f"$.{WARNINGS_KEY}").is_not(None)


def _scope_tasks[T](
    stmt: SelectOfScalar[T],
    *,
    task_ids: Iterable[int] | None = None,
    statuses: Iterable[TaskStatus] | None = None,
    task_types: Iterable[TaskType] | None = None,
    translation_failed: bool = False,
    rescue_failed: bool = False,  # (fork)
    has_warnings: bool = False,  # (fork)
    group_id: int | None = None,  # (fork) 限定到一个请求分组 (任务页按请求取消)
) -> SelectOfScalar[T]:
    if task_ids is not None:
        stmt = stmt.where(col(Task.id).in_(list(task_ids)))
    if group_id is not None:  # (fork)
        stmt = stmt.where(col(Task.group_id) == group_id)
    if statuses:
        stmt = stmt.where(col(Task.status).in_(list(statuses)))
        stmt = stmt.where(not_cancelled_clause())  # (fork) 按「失败」取时不含已取消
    if task_types:
        stmt = stmt.where(col(Task.type).in_(list(task_types)))
    if translation_failed:
        stmt = stmt.where(translation_failed_clause())
    if rescue_failed:  # (fork) 兜底站失败 (未解决的失败行记在该任务上)
        stmt = stmt.where(rescue_failed_clause())
    if has_warnings:  # (fork) 结果里记了「完成但有问题」
        stmt = stmt.where(has_warnings_clause())
    return stmt


def _str_list(value: object) -> list[str]:
    return [str(v) for v in value] if isinstance(value, list) else []


def _is_partial_scrape(payload: dict[str, object]) -> bool:
    """按部分重刮或只补抓指定站 (其余站只用快照) 的载荷."""
    return bool(payload.get("parts")) or bool(payload.get("only_sites"))


def _merge_queued_scrape(old: dict[str, object], new: dict[str, object]) -> dict[str, object]:  # (fork)
    """排队中的刮削被同一文件的新提交覆盖时合并.

    - 新的是整部: 取代旧的.
    - 新的是「部分」(``parts`` 或 ``only_sites`` 非空) 而旧的是整部: 保留旧的整部, 新的 ``only_sites`` / ``fresh_sites`` 并进旧的 ``fresh_sites``
      (整部带缓存重刮时也强制重取它们).
    - 两个都是「部分」: ``parts`` 取并集 (有一方为空 = 全部步骤, 并集也是全部), ``only_sites`` / ``fresh_sites`` 取并集.
    两种合并下 ``use_cache`` 取交集 (更严的一方生效), ``legacy_nfo`` / ``readjudicate`` / ``no_organize`` 取「或」;
    ``reimport_reset`` 取「或」, 重置字段: 只有一方要重置用那一方的, 两方都要取并集, 有一方为空 (全部字段) 就是全部字段.
    """
    if not _is_partial_scrape(new):
        # 用户要过重取图片的, 被整部任务取代后仍要做到
        return {**new, "refetch_images": True} if old.get("refetch_images") else new
    if not _is_partial_scrape(old):
        merged = dict(old)
        fresh = list(
            dict.fromkeys(
                [
                    *_str_list(old.get("fresh_sites")),
                    *_str_list(new.get("only_sites")),
                    *_str_list(new.get("fresh_sites")),
                ]
            )
        )
        if fresh:
            merged["fresh_sites"] = fresh
    else:
        merged = dict(new)
        for key in ("only_sites", "fresh_sites"):
            merged[key] = list(dict.fromkeys([*_str_list(old.get(key)), *_str_list(new.get(key))]))
        old_parts, new_parts = _str_list(old.get("parts")), _str_list(new.get("parts"))
        if old_parts and new_parts:
            merged["parts"] = sorted({*old_parts, *new_parts})
        else:
            merged.pop("parts", None)
    old_cache, new_cache = old.get("use_cache"), new.get("use_cache")
    if isinstance(old_cache, list) and isinstance(new_cache, list):
        merged["use_cache"] = sorted(set(map(str, old_cache)) & set(map(str, new_cache)))
    for flag in ("legacy_nfo", "readjudicate", "no_organize", "refetch_images"):
        if old.get(flag) or new.get(flag):
            merged[flag] = True
    if old.get("reimport_reset") or new.get("reimport_reset"):
        merged["reimport_reset"] = True
        # 只有一方要重置: 用那一方的字段; 两方都要: 并集, 有一方的字段为空 (= 全部字段) 就是全部字段.
        sides = [side for side in (old, new) if side.get("reimport_reset")]
        fields = [_str_list(side.get("reimport_fields")) for side in sides]
        merged_fields = [] if any(not f for f in fields) else sorted({name for f in fields for name in f})
        if merged_fields:
            merged["reimport_fields"] = merged_fields
        else:
            merged.pop("reimport_fields", None)
    return merged


def _payload_dict(payload: dict[str, object] | BaseModel) -> dict[str, object]:
    return payload.model_dump(mode="json") if isinstance(payload, BaseModel) else payload


def _local_now() -> datetime:
    """本地时区的当前时刻 (分组按本地日期; 测试里替换它来换天)."""
    return datetime.now().astimezone()


async def _day_group_id(session: AsyncSession, kind: TaskGroupKind, day: str | None = None) -> int:
    """``kind`` 类 (零散 / 系统) 的「当天」组 (``params.day`` 为本地日期); 当天还没有就建一行, 隔天自然是新的一组."""
    day = day or _local_now().date().isoformat()
    found = (
        await session.exec(
            select(col(TaskGroup.id))
            .where(col(TaskGroup.kind) == kind, func.json_extract(col(TaskGroup.params), "$.day") == day)
            .order_by(col(TaskGroup.id))
            .limit(1)
        )
    ).first()
    if found is not None:
        return found
    group = TaskGroup(kind=kind, title=day[5:], params={"day": day}, status=TaskGroupStatus.FINISHED)
    session.add(group)
    await session.flush()
    assert group.id is not None
    return group.id


async def _loose_group_id(session: AsyncSession, *, system: bool = False) -> int:
    """没有显式分组、也不在任务里入队时的归属: 手动的归当天的「零散任务」组, 系统自动排的 (``system`` 或 ``as_system_origin``) 归当天的「系统任务」组."""
    return await _day_group_id(session, TaskGroupKind.SYSTEM if system or system_origin.get() else TaskGroupKind.LOOSE)


async def _resolve_group_id(session: AsyncSession, explicit: int | None, *, system: bool = False) -> int:
    """入队归属: 显式指定 > 当前任务所在组 (任务内再入队的继承) > 当天的零散 / 系统任务组."""
    for candidate in (explicit, current_group_id.get()):
        # 组可能已被清除 (审核行里记的旧组号, 任务上下文里的组): 不存在就继续往下找.
        if candidate is not None and await session.get(TaskGroup, candidate) is not None:
            return candidate
    return await _loose_group_id(session, system=system)


def _organize_file_ids(payload: dict[str, object]) -> list[int]:
    raw = payload.get("media_file_ids")
    if not isinstance(raw, list):
        return []
    return [i for i in raw if isinstance(i, int) and not isinstance(i, bool)]


async def _reusable_queued_organize(
    session: AsyncSession, payload: dict[str, object], *, exclude: set[int]
) -> Task | None:
    """可被刮削后继接管的排队整理 (最早的一条): 同库、文件范围有交集, 且只限「刮削派生的自动整理」.

    旧任务的载荷须带 ``skip_organized`` (自动整理后继独有的标志), 新载荷也须带; 例外: PR 62 之前建的旧版自动整理
    载荷没有该键 (不是显式 False), 只要有刮削类 (SCRAPE / RESCRAPE) 父任务入边且选项一致也算; 并且 ``library_id`` /
    ``path`` / ``write_nfo`` / ``copy_resources`` / ``prune_empty_dirs`` 都与新载荷一致. 手动 / 批量提交与
    分类改名同步 (``nfo_field_sync``) 建的整理有自己的选项与意图, 绝不被接管; 不满足就新建.
    """
    ids = _organize_file_ids(payload)
    if not ids or payload.get("skip_organized") is not True:
        return None
    stmt = text(
        "SELECT DISTINCT t.id FROM tasks t, json_each(t.payload, '$.media_file_ids') je "
        "WHERE t.type = :type AND t.status = :status AND je.value IN :ids ORDER BY t.id"
    ).bindparams(bindparam("ids", expanding=True))
    connection = await session.connection()
    rows = await connection.execute(
        stmt, {"type": TaskType.ORGANIZE.name, "status": TaskStatus.QUEUED.name, "ids": ids}
    )
    for (candidate_id,) in rows.all():
        if candidate_id in exclude:
            continue
        task = await session.get(Task, candidate_id)
        if task is None:
            continue
        old = task.payload or {}
        if _same_auto_organize(old, payload) or (
            "skip_organized" not in old
            and _same_auto_organize({**old, "skip_organized": True}, payload, defaults=True)
            and await _has_scrape_parent(session, candidate_id)
        ):
            return task
    return None


async def _has_scrape_parent(session: AsyncSession, task_id: int) -> bool:
    """有入边来自刮削类父任务 (SCRAPE / RESCRAPE): 旧版 (无 ``skip_organized`` 键) 自动整理的出身证明."""
    found = (
        await session.exec(
            select(col(TaskLink.id))
            .join(Task, col(Task.id) == col(TaskLink.parent_task_id))
            .where(col(TaskLink.child_task_id) == task_id, col(Task.type).in_((TaskType.SCRAPE, TaskType.RESCRAPE)))
            .limit(1)
        )
    ).first()
    return found is not None


_AUTO_ORGANIZE_KEYS = ("library_id", "path", "write_nfo", "copy_resources", "prune_empty_dirs")
# OrganizePayload 各键的缺省值: 旧载荷缺键时按它与新载荷比较 (db 层不反向依赖 handlers, 故在此镜像).
_AUTO_ORGANIZE_DEFAULTS: dict[str, object] = {
    "path": "",
    "write_nfo": None,
    "copy_resources": None,
    "prune_empty_dirs": True,
}


def _same_auto_organize(old: dict[str, object], new: dict[str, object], *, defaults: bool = False) -> bool:
    """``defaults`` 为真时旧载荷缺的选项键按 OrganizePayload 缺省值比较 (旧版载荷不带 skip_organized 等后加字段)."""
    if old.get("skip_organized") is not True:
        return False
    if not defaults:
        return all(old.get(k) == new.get(k) for k in _AUTO_ORGANIZE_KEYS)
    return all(
        old.get(k, _AUTO_ORGANIZE_DEFAULTS.get(k)) == new.get(k, _AUTO_ORGANIZE_DEFAULTS.get(k))
        for k in _AUTO_ORGANIZE_KEYS
    )


# 单入口去重比较的键: 与自动整理的五项相同, 不含 skip_organized (它只跳过已整理过的文件, 对未整理的文件
# 两者都会整理; False 是 True 的超集), 缺键按缺省.
_SINGLE_ENTRY_KEYS = _AUTO_ORGANIZE_KEYS
_SINGLE_ENTRY_DEFAULTS: dict[str, object] = _AUTO_ORGANIZE_DEFAULTS


def _same_organize_options(old: dict[str, object], new: dict[str, object]) -> bool:
    return all(
        old.get(k, _SINGLE_ENTRY_DEFAULTS.get(k)) == new.get(k, _SINGLE_ENTRY_DEFAULTS.get(k))
        for k in _SINGLE_ENTRY_KEYS
    )


def _retarget_organize(task: Task, payload: dict[str, object], priority: int, root_id: int, group: int) -> None:
    """既有排队整理改挂到新的刮削父任务: 载荷以新的为准, 文件范围并上旧的 (不丢原先覆盖的文件), 移入新组."""
    merged = dict(payload)
    new_ids = _organize_file_ids(payload)
    merged["media_file_ids"] = [*new_ids, *(i for i in _organize_file_ids(task.payload or {}) if i not in new_ids)]
    task.payload = merged
    task.priority = max(task.priority, priority)
    task.root_task_id = root_id
    task.group_id = group


def _exclusive_value(payload: dict[str, object], field: str) -> int | None:
    raw = payload.get(field)
    if isinstance(raw, bool) or not isinstance(raw, int):
        return None
    return raw


async def last_backfill_started_at(session: AsyncSession) -> datetime | None:
    """最近一次 DONE 的**全范围** ``SOURCES_BACKFILL`` 任务的开始时间; 还没有成功做过为 ``None``. 全范围 = 没限定站点
    (``site_keys`` 空)、没限定影片 (``metadata_ids`` 空) 且补了第 0 期归档 (``include_archive`` 不是 false): 只补一个站 / 几部片的
    回填没有把各站刮削结果补进来源库, 不能让刮削记录因它被当成「已补进去」而可清."""
    payload = col(Task.payload)
    full_scope = and_(
        func.coalesce(func.json_array_length(func.json_extract(payload, "$.site_keys")), 0) == 0,
        func.coalesce(func.json_array_length(func.json_extract(payload, "$.metadata_ids")), 0) == 0,
        func.coalesce(func.json_extract(payload, "$.include_archive"), 1) != 0,
    )
    row = await session.exec(
        select(func.max(coalesce(col(Task.started_at), col(Task.created_at)))).where(
            col(Task.type) == TaskType.SOURCES_BACKFILL, col(Task.status) == TaskStatus.DONE, full_scope
        )
    )
    return row.first()


def retained_scrapes(
    types: Collection[TaskType], backfilled_at: datetime | None, live_since: datetime | None
) -> ColumnElement[bool] | None:
    """批量清除时要保留的刮削类任务 (``types`` 里的类型); ``None`` 表示一条也不留.

    来源库启用 (``live_since``, 见 ``SourcesStore.live_since``) 之后的刮削每次都把真抓到的快照连同任务号与抓取时间写进来源库
    (``handlers/scrape.py::_record_sources``), 回填遇到同内容的当前行不再写, 这些记录对回填没用. 只有开始时间早于 ``live_since``
    的记录在全范围回填 (``backfilled_at``) 做过之前要留; 回填做过就一条不留. ``live_since`` 为空 (来源库没启用 / 读不到) 时按全部早于它算."""
    if backfilled_at is not None:
        return None
    in_types = col(Task.type).in_(list(types))
    if live_since is None:
        return in_types
    return and_(in_types, coalesce(col(Task.started_at), col(Task.created_at)) < _utc(live_since))


def scrape_retained(task: Task, backfilled_at: datetime | None, live_since: datetime | None) -> bool:
    """``retained_scrapes`` 的逐条版本 (调用方已按类型筛过): 这条刮削类任务记录是否保留."""
    if backfilled_at is not None:
        return False
    if live_since is None:
        return True
    return _utc(task.started_at or task.created_at) < _utc(live_since)


def _utc(at: datetime) -> datetime:
    """比较前统一成带时区的 UTC (任务表读回已带时区; 不带时区的按 UTC 算)."""
    return at.astimezone(UTC) if at.tzinfo is not None else at.replace(tzinfo=UTC)


class _PendingTask(NamedTuple):
    """一条待入队任务. ``root_task_id`` 是所属链根, 裸任务为空; ``group_id`` 是所属请求分组."""

    task_type: TaskType
    payload: dict[str, object]
    priority: int
    root_task_id: int | None = None
    group_id: int | None = None


async def _active_exclusive_ids(session: AsyncSession, task_type: TaskType, field: str) -> dict[int, int]:
    """一次查出该类型全部活跃行的互斥键 → 行 id, 供整批判重.

    只认 JSON 整数: ``true`` / ``1.0`` / 字符串与 ``_exclusive_value`` 的口径一致, 都不参与互斥.
    逐条 payload 各查一次时, 每条都要读出全部活跃行再在 Python 里比较, 后继一多就是平方级.
    """
    path = f"$.{field}"
    extracted = func.json_extract(col(Task.payload), path)
    offline = func.json_type(col(Task.payload), "$.offline")
    stmt = select(extracted, col(Task.id), col(Task.status), offline).where(
        col(Task.type) == task_type,
        col(Task.status).in_(_ACTIVE_STATUSES),
        func.json_type(col(Task.payload), path) == "integer",
    )
    best: dict[int, tuple[int, int]] = {}
    for value, task_id, status, is_offline in (await session.exec(stmt)).all():
        assert task_id is not None
        # (fork, 问题 13) 同一键同时有 RUNNING 与 QUEUED 两条时 (运行中又为完整刮削另排了一条) 确定地取 QUEUED 那条来复用:
        # 它还没开始读载荷, 合并才有效; 取到 RUNNING 那条会让新请求被已读走载荷的任务吞掉. 离线重算与点名站的补抓可以同时在排
        # (见 ``_insert_tasks``), 取补抓那条, 否则每次补抓都会再排一条.
        rank = 2 if status != TaskStatus.QUEUED else 1 if is_offline == "true" else 0
        found = (rank, task_id)
        best[int(value)] = min(best.get(int(value), found), found)
    return {key: task_id for key, (_, task_id) in best.items()}


async def _queued_offline_ids(session: AsyncSession) -> dict[int, int]:
    """(fork) 还在排队的演员离线重算: 演员 id -> 任务 id (最早的一条)."""
    path = func.json_extract(col(Task.payload), "$.actor_id")
    stmt = select(path, func.min(col(Task.id))).where(
        col(Task.type) == TaskType.ACTOR_SCRAPE,
        col(Task.status) == TaskStatus.QUEUED,
        func.json_type(col(Task.payload), "$.actor_id") == "integer",
        func.json_type(col(Task.payload), "$.offline") == "true",
    )
    rows = (await session.exec(stmt.group_by(path))).all()
    return {int(value): task_id for value, task_id in rows if task_id is not None}


async def _queued_overview_translate(session: AsyncSession, payload: Mapping[str, object]) -> Task | None:
    """(fork) 还在排队、载荷完全相同的补译简介任务; 已经在跑的可能读过旧简介, 不算."""
    stmt = (
        select(Task)
        .where(
            col(Task.type) == TaskType.ACTOR_OVERVIEW_TRANSLATE,
            col(Task.status) == TaskStatus.QUEUED,
            func.json_extract(col(Task.payload), "$.actor_ids")
            == json.dumps(payload.get("actor_ids"), separators=(",", ":")),
        )
        .order_by(col(Task.id))
    )
    return next((t for t in (await session.exec(stmt)).all() if t.payload == payload), None)


def _adopt_identity(payload: Mapping[str, object]) -> str | None:
    """(fork, Q337) 离线采用刮削的同一性: 除来源 (``adopt_run_id`` / ``adopt_also``) 以外的载荷; 不是离线采用返回 ``None``."""
    if payload.get("offline") is not True or not payload.get("number"):
        return None
    rest = {k: v for k, v in payload.items() if k not in ("adopt_run_id", "adopt_also")}
    return json.dumps(rest, sort_keys=True, ensure_ascii=False)


def _add_adopt_source(task: Task, payload: Mapping[str, object], source: str | None = None) -> None:
    """(fork, Q337) 并进排着的采用时记下这次的来源 (重算运行编号, 没有的用 ``source``), 演员表改动的触发归因据此读."""
    new = payload.get("adopt_run_id") or source
    merged = dict(task.payload or {})
    also = list(merged.get("adopt_also") or [])
    if new and new != merged.get("adopt_run_id") and new not in also:
        merged["adopt_also"] = [*also, new]
        task.payload = merged


async def _queued_adopt_scrapes(session: AsyncSession) -> dict[str, Task]:
    """(fork, Q337) 还在排队的离线采用刮削 (已经在跑的可能读过旧的输入, 不算)."""
    stmt = (
        select(Task)
        .where(
            col(Task.type) == TaskType.SCRAPE,
            col(Task.status) == TaskStatus.QUEUED,
            func.json_extract(col(Task.payload), "$.offline") == 1,
        )
        .order_by(col(Task.id).desc())
    )
    return {key: task for task in (await session.exec(stmt)).all() if (key := _adopt_identity(task.payload))}


async def _insert_tasks(session: AsyncSession, pending: Sequence[_PendingTask]) -> list[Task]:
    """一批入队, 返回值与 ``pending`` 同序.

    调用方须在读取前取得 SQLite 写锁, 覆盖互斥判定与新行 id 分配. 返回行按显式 id 对应输入,
    不依赖 ``RETURNING`` 顺序; SQLite 的有序 RETURNING 会退回逐行插入. 提交后属性仍可读.
    """
    if not pending:
        return []
    # (fork, Q505) 兜底: 无人模式放行的请求不许排整理, 防以后新增的入口漏查
    if current_consent() == UNATTENDED and any(row.task_type == TaskType.ORGANIZE for row in pending):
        raise UnattendedRefused("整理（落盘）不在无人模式之内，只能由你在软件里发起")

    active: dict[TaskType, dict[int, int]] = {}
    for task_type in dict.fromkeys(row.task_type for row in pending):
        field = _EXCLUSIVE_FIELDS.get(task_type)
        if field is not None:
            active[task_type] = await _active_exclusive_ids(session, task_type, field)

    values: list[int | None] = []
    for row in pending:
        field = _EXCLUSIVE_FIELDS.get(row.task_type)
        values.append(_exclusive_value(row.payload, field) if field is not None else None)

    offline_ids: dict[int, int] = {}
    if any(row.task_type == TaskType.ACTOR_SCRAPE and row.payload.get("offline") is True for row in pending):
        offline_ids = await _queued_offline_ids(session)
    # 命中的活跃行按 id 一次取回; 逐个 session.get 会让复用型的大批入队退化成逐行查询.
    hit_ids = {
        active[row.task_type][value]
        for row, value in zip(pending, values, strict=True)
        if value is not None and value in active[row.task_type]
    }
    hit_ids |= {offline_ids[v] for v in values if v is not None and v in offline_ids}
    reused: dict[int, Task] = {}
    for chunk in chunks(sorted(hit_ids)):
        for task in (await session.exec(select(Task).where(col(Task.id).in_(chunk)))).all():
            assert task.id is not None
            reused[task.id] = task

    slots: list[Task | None] = [None] * len(pending)
    aliases: dict[int, int] = {}
    first_index: dict[tuple[TaskType, int], int] = {}
    new_rows: list[_PendingTask] = []
    new_indexes: list[int] = []
    for index, row in enumerate(pending):
        value = values[index]
        if value is not None:
            key = (row.task_type, value)
            existing_id = active[row.task_type].get(value)
            existing = reused.get(existing_id) if existing_id is not None else None
            if (
                existing is not None
                and existing.type == TaskType.ACTOR_SCRAPE
                and existing.status == TaskStatus.RUNNING
                and (
                    (existing.payload.get("only_sites") and not row.payload.get("only_sites"))
                    or (existing.payload.get("offline") is True and not row.payload.get("offline"))
                    # (审查第 3 轮) 在跑的那条可能已读过旧的数据: 另一位的判定 / 影片变了引出的重核要在它之后再跑一次
                    or row.payload.get("recheck")
                    # (fork) 手动重刮要重问「没有」的站: 在跑的那条可能已沿用旧答复
                    or (row.payload.get("recheck_misses") and not existing.payload.get("recheck_misses"))
                    # (fork) 解析改了要先重解析的站: 在跑的那条没带就另排
                    or not set(_str_list(row.payload.get("reparse_sites")))
                    <= set(_str_list(existing.payload.get("reparse_sites")))
                )
            ):
                # (fork, Q229 复审) 在跑的是只补抓部分站的跟进任务 / 只用快照的离线重算: 用户要的完整重刮 (要联网) 不能被它顶替
                # (载荷在运行中已读走, 改了也不生效), 另排一条; 串行键 (``_SERIAL_FIELDS``) 保证两条不同时刮同一个演员.
                existing = None
            if (
                existing is not None
                and existing.type == TaskType.ACTOR_SCRAPE
                and existing.status == TaskStatus.QUEUED
                and existing.payload.get("offline") is True
                and row.payload.get("only_sites")
            ):
                # (fork) 点名站的补抓与排着的离线重算各排一条: 重算连带失败标记的快照也使用, 又被规则重跑按分组等待, 补抓不能顶替它.
                existing = None
            elif (
                existing is not None
                and value is not None
                and existing.type == TaskType.ACTOR_SCRAPE
                and existing.status == TaskStatus.QUEUED
                and existing.payload.get("only_sites")
                and row.payload.get("offline") is True
            ):
                # (fork) 反过来也各排一条: 补抓要等站点放行, 可能排上一天, 重算不能跟着等; 已有排着的重算就复用那条.
                existing = reused.get(offline_ids.get(value, 0))
            if existing is not None:
                # 被多个请求共享的互斥任务 (如演员刮削) 只留首个组: 计数按 group_id 记, 后来的请求不改归属.
                if row.root_task_id is not None and existing.root_task_id is None:
                    existing.root_task_id = row.root_task_id
                    session.add(existing)
                if existing.group_id is None and row.group_id is not None:
                    existing.group_id = row.group_id
                    session.add(existing)
                # (fork) 排队中的月度核对 (only_changed) 被一次普通刮削请求复用时, 以新请求的载荷为准, 去掉 only_changed,
                # 免得用户要的完整流程被核对模式「全部没变就跳过」吞掉. 反方向不动: 完整任务不降级成核对.
                # 新来的是点名站的补抓 (only_sites) 时不替换: 月度核对本来就逐站先请求 (没有快照的站也请求), 已经覆盖补抓,
                # 换成补抓会让这位演员本月的核对丢掉; 点名先联网的站 (refresh_sites) 由下面并进去.
                # (fork, B2) 新来的是离线重算 (只用快照) 时只复用已有任务、不改它的载荷: 已有任务本来就会做更多的事, 换成 offline 会让它不联网.
                incoming_offline = row.payload.get("offline") is True
                # (fork) 有一方是用户发起的 (sync_nfo) 就算用户发起的, 不论下面哪条分支替换载荷
                sync_nfo = row.payload.get("sync_nfo") is True or existing.payload.get("sync_nfo") is True
                # (fork) 重问类请求 (手动重刮 / 新增点名站) 并进排着的任务: 被打断过的任务不能沿用此前取到的 (``resume_since``)
                resume_since = existing.payload.get("resume_since")
                ask_again = row.payload.get("recheck_misses") is True or any(
                    set(_str_list(row.payload.get(key))) - set(_str_list(existing.payload.get(key)))
                    for key in ("refresh_sites", "refetch_sites", "reparse_sites")
                )
                # (fork) 手动重刮的 ``recheck_misses`` 同样取「或」
                recheck_misses = (
                    row.payload.get("recheck_misses") is True or existing.payload.get("recheck_misses") is True
                )
                # (fork) 点名先联网请求的站 (``refresh_sites``) 两边取并集, 不论下面哪条分支替换载荷都要并回去
                refresh_union = list(
                    dict.fromkeys(
                        [
                            *_str_list(existing.payload.get("refresh_sites")),
                            *_str_list(row.payload.get("refresh_sites")),
                        ]
                    )
                )
                # (fork) 要先重解析 / 补抓的站同样两边取并集: 并进联网刮削也不能丢 (它做完盖了时间, 不会再排重解析)
                reparse_union = {
                    key: list(dict.fromkeys([*_str_list(existing.payload.get(key)), *_str_list(row.payload.get(key))]))
                    for key in ("reparse_sites", "refetch_sites")
                }
                if incoming_offline:
                    # (审查第 3 轮) 连带重核并进了排着的普通任务: 记上层数, 规则重跑据此等它做完 (``actor_rechecks_active``)
                    if row.payload.get("recheck") and not existing.payload.get("recheck"):
                        existing.payload = {**existing.payload, "recheck": row.payload["recheck"]}
                        session.add(existing)
                elif (
                    existing.type == TaskType.ACTOR_SCRAPE
                    and existing.status == TaskStatus.QUEUED
                    and existing.payload.get("only_changed") is True
                    and not row.payload.get("only_changed")
                    and not _str_list(row.payload.get("only_sites"))
                ) or (
                    # (fork) 排队中的 javdb 补抓 (no_defer) 被一次不带 no_defer 的请求 (用户手动重刮等) 复用时, 同样以新请求的载荷为准
                    # (补抓只请求被放一边的站, 用户要的完整刮削不能被它吞掉).
                    existing.type == TaskType.ACTOR_SCRAPE
                    and existing.status == TaskStatus.QUEUED
                    and (
                        (
                            (existing.payload.get("no_defer") is True or existing.payload.get("only_sites"))
                            and not row.payload.get("no_defer")
                            and not row.payload.get("only_sites")
                        )
                        # 排队中的离线重算身份 (offline) 被一次要联网的演员刮削复用时同样以新请求为准: 完整刮削不能被只用快照的重算吞掉
                        or (existing.payload.get("offline") is True and not row.payload.get("offline"))
                    )
                ):
                    existing.payload = dict(row.payload)
                    session.add(existing)
                if (  # (fork) 两条点名站的补抓 (站点失败重试 / 新站补抓) 并在一起: 站取并集, 免得后来的站被吞掉
                    existing.type == TaskType.ACTOR_SCRAPE
                    and existing.status == TaskStatus.QUEUED
                    and not incoming_offline
                    and _str_list(existing.payload.get("only_sites"))
                    and _str_list(row.payload.get("only_sites"))
                ):
                    union = list(
                        dict.fromkeys(
                            [*_str_list(existing.payload.get("only_sites")), *_str_list(row.payload.get("only_sites"))]
                        )
                    )
                    if union != _str_list(existing.payload.get("only_sites")):
                        existing.payload = {**existing.payload, "only_sites": union}
                        session.add(existing)
                if (
                    existing.type == TaskType.ACTOR_SCRAPE
                    and existing.status == TaskStatus.QUEUED
                    and not incoming_offline
                    and refresh_union != _str_list(existing.payload.get("refresh_sites"))
                ):
                    existing.payload = {**existing.payload, "refresh_sites": refresh_union}
                    session.add(existing)
                if existing.type == TaskType.ACTOR_SCRAPE and existing.status == TaskStatus.QUEUED:
                    lost = {k: v for k, v in reparse_union.items() if v != _str_list(existing.payload.get(k))}
                    if lost:
                        existing.payload = {**existing.payload, **lost}
                        session.add(existing)
                if (
                    existing.type == TaskType.ACTOR_SCRAPE
                    and existing.status == TaskStatus.QUEUED
                    and sync_nfo
                    and not existing.payload.get("sync_nfo")
                ):
                    existing.payload = {**existing.payload, "sync_nfo": sync_nfo}
                    session.add(existing)
                if (
                    existing.type == TaskType.ACTOR_SCRAPE
                    and existing.status == TaskStatus.QUEUED
                    and recheck_misses
                    and not existing.payload.get("recheck_misses")
                ):
                    existing.payload = {**existing.payload, "recheck_misses": True}
                    session.add(existing)
                if (
                    existing.type == TaskType.ACTOR_SCRAPE
                    and existing.status == TaskStatus.QUEUED
                    and not incoming_offline
                ):
                    if ask_again:
                        resume_since = datetime.now(UTC).isoformat(timespec="seconds")
                    if resume_since and resume_since != existing.payload.get("resume_since"):  # 换载荷时也不丢
                        existing.payload = {**existing.payload, "resume_since": resume_since}
                        session.add(existing)
                # (fork) 并进排队中的任务时优先级取两者较大的: 高优先的请求 (离线重算等) 不被低优先的补抓拖慢
                if existing.status == TaskStatus.QUEUED:
                    existing.priority = max(existing.priority, row.priority)
                wake(existing)  # (fork)
                session.add(existing)
                slots[index] = existing
                continue
            first = first_index.get(key)
            if first is not None:
                aliases[index] = first
                continue
            first_index[key] = index
        new_rows.append(row)
        new_indexes.append(index)

    if new_rows:
        first_id = await allocate_task_ids(session, len(new_rows))  # (fork) 任务号只增不复用
        stmt = insert(Task).returning(Task)
        for start in range(0, len(new_rows), _INSERT_CHUNK_SIZE):
            batch = new_rows[start : start + _INSERT_CHUNK_SIZE]
            inserted = (
                await session.exec(
                    stmt,
                    params=[
                        {
                            "id": first_id + start + offset,
                            "type": row.task_type,
                            "payload": row.payload,
                            "priority": row.priority,
                            "root_task_id": row.root_task_id,
                            "group_id": row.group_id,
                            "operator": current_operator(),  # (fork) 批量插入监听不到行, 这里带上
                        }
                        for offset, row in enumerate(batch)
                    ],
                )
            ).scalars()
            by_id = {task.id: task for task in inserted}
            for offset, index in enumerate(new_indexes[start : start + _INSERT_CHUNK_SIZE]):
                slots[index] = by_id[first_id + start + offset]
    for index, first in aliases.items():
        slots[index] = slots[first]
    # 新入队的任务让所属组回到活跃 (整组做完后又追加任务的情形).
    touched = {row.group_id for row in new_rows if row.group_id is not None}
    if touched:
        await session.exec(
            update(TaskGroup)
            .where(col(TaskGroup.id).in_(sorted(touched)), col(TaskGroup.status) != TaskGroupStatus.ACTIVE)
            .values(status=TaskGroupStatus.ACTIVE)
        )
    assert all(slot is not None for slot in slots)
    return [slot for slot in slots if slot is not None]


_IS_CHAIN_ROOT = (col(Task.root_task_id).is_(None)) | (col(Task.root_task_id) == col(Task.id))


def _matching_root_ids(
    statuses: Iterable[TaskStatus] | None,
    task_types: Iterable[TaskType] | None,
    rescue_failed: bool = False,  # (fork)
) -> SelectOfScalar[int | None]:
    """含匹配任务的链的根任务 id (裸任务即自身).

    (fork) 任务行带着很长的载荷与结果, ``root_task_id`` 排在它们后面, 按主键逐行读它要翻完整行 (台账 Q251):
    这里只从索引取它. ``+id`` 让 SQLite 走 ``root_task_id`` 索引而不是主键.
    """
    matched = _scope_tasks(
        select(col(Task.id)),
        statuses=statuses,
        task_types=task_types,
        rescue_failed=rescue_failed,  # (fork)
    )
    has_root = col(Task.root_task_id).is_not(None)
    parents = select(col(Task.root_task_id)).where(has_root, literal_column("+tasks.id", Integer).in_(matched))
    candidates = union(matched.correlate(None), parents.correlate(None)).subquery()
    non_roots = select(col(Task.id)).where(has_root, col(Task.root_task_id) != col(Task.id))
    return select(candidates.c.id).where(candidates.c.id.not_in(non_roots.correlate(None)))


def _chain_roots_clause(
    statuses: Iterable[TaskStatus] | None,
    task_types: Iterable[TaskType] | None,
    translation_failed: bool = False,
    rescue_failed: bool = False,  # (fork)
    has_warnings: bool = False,  # (fork)
) -> ColumnElement[bool]:
    """(fork) 这条任务是含匹配任务的链的根. 按翻译失败 / 有问题筛时条件本身要解析结果, 只从索引取根号的写法反而慢一倍, 用原写法."""
    if translation_failed or has_warnings:
        stmt = select(coalesce(col(Task.root_task_id), col(Task.id)))
        matched = _scope_tasks(
            stmt,
            statuses=statuses,
            task_types=task_types,
            translation_failed=translation_failed,
            rescue_failed=rescue_failed,
            has_warnings=has_warnings,
        ).distinct()
        return and_(col(Task.id).in_(matched), _IS_CHAIN_ROOT)
    return col(Task.id).in_(_matching_root_ids(statuses, task_types, rescue_failed=rescue_failed))


class ChainCounts(NamedTuple):  # (fork)
    pending: int = 0
    failed: int = 0
    translation_failed: int = 0


async def _descend(session: AsyncSession, ids: Sequence[int]) -> tuple[dict[int, list[int]], list[int]]:
    """(fork) 从 ``ids`` 往下按层取任务关系: ``({父: [子, ...]}, 走到的全部子任务)``."""
    children_of: dict[int, list[int]] = {}
    below: dict[int, None] = {}
    walked = set(ids)
    frontier = list(ids)
    while frontier:
        next_frontier: list[int] = []
        for chunk in chunks(frontier):
            rows = await session.exec(
                select(TaskLink.parent_task_id, TaskLink.child_task_id).where(col(TaskLink.parent_task_id).in_(chunk))
            )
            for parent, child in rows.all():
                children_of.setdefault(parent, []).append(child)
                below[child] = None
                if child not in walked:
                    walked.add(child)
                    next_frontier.append(child)
        frontier = next_frontier
    return children_of, list(below)


async def _states_among(
    session: AsyncSession, task_ids: list[int], *, translation: bool = False
) -> tuple[set[int], set[int], set[int]]:
    """(fork) ``task_ids`` 里 (排队 / 运行中的, 失败的, 仍算翻译失败的刮削任务); 被取消的不算失败.

    ``translation`` 为假时不查翻译失败. 为真时先只按任务自己的结果挑候选, 有候选才用 ``translation_failed_clause`` 核对:
    它要读全部刮削结果算每部影片最近一次, 不能每批算一遍.
    """
    pending: set[int] = set()
    failed: set[int] = set()
    candidates: list[int] = []
    wanted = and_(
        col(Task.status).in_((TaskStatus.QUEUED, TaskStatus.RUNNING, TaskStatus.FAILED)), not_cancelled_clause()
    )
    if translation:
        wanted = or_(wanted, _records_translation_failure())
    for chunk in chunks(task_ids):
        for tid, status in (
            await session.exec(select(Task.id, Task.status).where(col(Task.id).in_(chunk), wanted))
        ).all():
            if tid is None:
                continue
            if status == TaskStatus.DONE:
                candidates.append(tid)
            else:
                (failed if status == TaskStatus.FAILED else pending).add(tid)
    untranslated: set[int] = set()
    for chunk in chunks(candidates):
        rows = await session.exec(select(Task.id).where(col(Task.id).in_(chunk), translation_failed_clause(min(chunk))))
        untranslated.update(tid for tid in rows.all() if tid is not None)
    return pending, failed, untranslated


def _count_below(
    ids: Iterable[int], children_of: Mapping[int, list[int]], marks: Sequence[Collection[int]]
) -> dict[int, tuple[int, ...]]:
    """(fork) 每个起点的后裔里落在各个 ``marks`` 集合中的个数 (菱形多父只算一次, 不含起点自己); 全为 0 的不出现."""
    out: dict[int, tuple[int, ...]] = {}
    if not any(marks):
        return out
    for start in ids:
        seen = {start}
        stack = [start]
        while stack:
            for child in children_of.get(stack.pop(), []):
                if child not in seen:
                    seen.add(child)
                    stack.append(child)
        seen.discard(start)
        numbers = tuple(sum(1 for tid in seen if tid in mark) for mark in marks)
        if any(numbers):
            out[start] = numbers
    return out


async def _ids_with_external_descendants(session: AsyncSession, ids: Sequence[int]) -> set[int]:
    """待删集合里存在集合外后裔的那些 id (含菱形多父).
    有未纳入本次删除的后裔时祖先须跳过, 否则剩余子任务失去链根后无法在列表中显示.
    """
    id_set = set(ids)
    if not id_set:
        return set()
    children_of: dict[int, list[int]] = {}
    frontier = list(id_set)
    visited = set(id_set)
    while frontier:
        next_frontier: list[int] = []
        # 每层可达上千个节点, 整批放进一条 IN 会超过绑定变量上限.
        for chunk in chunks(frontier):
            rows = await session.exec(
                select(TaskLink.parent_task_id, TaskLink.child_task_id).where(col(TaskLink.parent_task_id).in_(chunk))
            )
            for parent, child in rows.all():
                if parent is None or child is None:
                    continue
                children_of.setdefault(parent, []).append(child)
                if child not in visited:
                    visited.add(child)
                    next_frontier.append(child)
        frontier = next_frontier
    external = visited - id_set
    if not external:
        return set()
    parents_of: dict[int, list[int]] = {}
    for parent, kids in children_of.items():
        for child in kids:
            parents_of.setdefault(child, []).append(parent)
    protected: set[int] = set()
    stack = list(external)
    seen = set(external)
    while stack:
        node = stack.pop()
        for parent in parents_of.get(node, []):
            if parent in id_set:
                protected.add(parent)
            if parent not in seen:
                seen.add(parent)
                stack.append(parent)
    return protected


PERFORMER_FLAG_RECOMPUTE_PRIORITY = -2  # (fork)
"""刮削后的标记重算: 低于刮削与一般任务."""


async def _queue_performer_flag_recompute(session: AsyncSession) -> tuple[bool, int | None]:  # (fork)
    """排一条「变性/伪娘类标记重算」: 已有排队中 (还没开始跑) 的同类任务就不再排 (它开跑时读的是最新数据). 返回 (新建了吗, 所属分组).

    调用方须已持有写锁 (写会话内). 一律放当天的「系统任务」组, 不挂在触发它的刮削请求组下; 正在运行的重算看不到之后的变动, 所以只认排队中的.
    """
    task_type = TaskType.PERFORMER_FLAG_RECOMPUTE
    queued = (
        await session.exec(
            select(Task)
            .where(col(Task.type) == task_type, col(Task.status) == TaskStatus.QUEUED)
            .order_by(col(Task.id))
        )
    ).first()
    if queued is not None:
        return False, queued.group_id
    group = await _loose_group_id(session, system=True)
    await _insert_tasks(session, [_PendingTask(task_type, {}, PERFORMER_FLAG_RECOMPUTE_PRIORITY, None, group)])
    return True, group


async def _without_placeholder_actors(session: AsyncSession, actor_ids: Collection[int]) -> list[int]:
    """去掉名字是占位符的演员 id (按批读名字)."""
    ids = sorted({int(i) for i in actor_ids})
    names: dict[int, str] = {}
    for chunk in chunks(ids):
        rows = await session.exec(select(col(Actor.id), col(Actor.name)).where(col(Actor.id).in_(chunk)))
        names.update({int(i): n for i, n in rows.all() if i is not None})
    return [i for i in ids if i not in names or not is_placeholder(names[i])]


class TasksRepoMixin(RepositoryMixinBase):
    _task_floor_dir: Path | None = None  # (fork) 记号文件所在的数据目录

    async def seed_task_id_floor(self, data_dir: Path, log_dir: Path) -> None:
        """(fork) 启动时: 任务日志目录、别的库与记号文件里见过更大的任务号就抬高起点 (``db/task_ids.py``).

        记号文件里记过的库每张表只看最新一段; 没记过的 (含文件没有或坏了) 整表扫.
        """
        self._task_floor_dir = data_dir
        known, scanned = await asyncio.to_thread(read_floor_file, data_dir)
        side, scanned = await asyncio.to_thread(max_task_id_in_side_databases, data_dir, scanned)
        seen = max(known, side, await asyncio.to_thread(max_task_id_in_logs, log_dir))
        async with self._write_session() as session:
            last = await raise_task_id_floor(session, seen)
            await session.commit()
        await asyncio.to_thread(write_floor_file, data_dir, last, scanned)

    async def save_task_id_floor(self) -> None:
        """(fork) 关停时把这一轮发出的号记进记号文件 (主库之后被备份覆盖也不倒退)."""
        data_dir = self._task_floor_dir
        if data_dir is None:
            return
        _, scanned = await asyncio.to_thread(read_floor_file, data_dir)
        async with self._session() as session:
            counter = await session.get(TaskIdCounter, 1)
        if counter is not None:
            await asyncio.to_thread(write_floor_file, data_dir, counter.last, scanned)

    async def _relink_after_commit(self, names: Iterable[str]) -> None:
        """(B11) 提交后补挂: 名字刚能解析到演员实体, 名单里有它却没挂上的影片补挂 (Q185 旧 NFO 独有的名字).

        先在只读会话里找候选影片 (全表扫描, 不占写锁), 再开一个短写事务只对候选影片重做关联; 一次提交里记下的名字合并成一批.
        提交已完成, 这里出错只记日志、不影响调用方 (下次触发或「补挂未挂上的演员」会再补).
        """
        from .facet_helpers import film_ids_with_actor_names, relink_unlinked_actor_films

        wanted = sorted(set(names))
        try:
            async with self._session() as read_session:
                candidates = await film_ids_with_actor_names(read_session, wanted)
            if not candidates:
                return
            async with self._write_session() as session:
                await acquire_write_lock(session)
                with detached_scope():  # (fork, Q336) 提交可能发生在刮削的范围里, 补挂到别的片要有自己的记录
                    relinked = await relink_unlinked_actor_films(session, candidates)
                session.info.pop(RELINK_NAMES_KEY, None)  # 补挂里新建的实体不再引出下一轮
                await session.commit()
            if relinked:
                logger.info("unlinked actor names relinked", names=wanted, films=len(relinked))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            task_issues.warn("按名字补挂影片", "、".join(wanted[:5]), exc)
            logger.warning("unlinked actor names relink failed", names=wanted, exc_info=True)

    async def _enqueue_created_actors(self, session: AsyncSession) -> None:
        """提交前钩子 (见 ``_write_session``): 本事务新建的演员排 ACTOR_SCRAPE, 与写入同事务.

        开关关着 (或没挂接) 不排; 同一演员已有 queued / running 的 ACTOR_SCRAPE 时 ``_insert_tasks`` 复用、不另建 (L7).
        刮削路径 (``upsert_metadata``) 在提交前丢弃该记录, 新演员由刮削任务的后继统一排.
        """
        await self._activate_touched_series(session)  # (fork, 12-21 系列门槛)
        await self._enqueue_partner_rechecks(session)  # (fork, 审查第 3 轮)
        # (fork) 改了别名的演员: 记「待重算」 (重算按最短间隔另排, 见 ``performer_flag.auto``).
        pending_flags = session.info.pop(PERFORMER_FLAG_PENDING_KEY, None)  # (fork)
        flag_gate = self._performer_flag_gate  # (fork)
        if pending_flags and flag_gate is not None and flag_gate():  # (fork)
            self.mark_performer_flags_pending()  # (fork)
        relink_names = session.info.pop(RELINK_NAMES_KEY, None)
        if relink_names:
            # 名字刚能解析到演员实体 (新建实体 / 加别名 / 展示名互换): 名单里有它却没挂上的影片要补挂 (Q185 旧 NFO 独有的名字).
            # (B11) 找这些影片要扫全部影片的名单 (O(全部影片)), 不在这个事务的写锁里做: 只记下名字, 提交后 ``_relink_after_commit`` 另做.
            session.info.setdefault(RELINK_AFTER_COMMIT_KEY, set()).update(relink_names)
        created = session.info.pop(CREATED_ACTORS_KEY, None)
        gate = self._actor_scrape_gate
        recheck = session.info.pop(IDENTITY_RECHECK_KEY, None)
        credits = session.info.pop(CAST_CREDITS_KEY, None)  # (fork, Q601)
        if credits and gate is not None and gate():
            await self._enqueue_credit_rechecks(session, credits)
        if recheck and gate is not None and gate():
            await self._enqueue_identity_rechecks(session, {int(i) for i in recheck} - {int(i) for i in created or ()})
        if not created or gate is None or not gate():
            return
        # (Q236) 名字是来源占位符的 (``-`` / ``---`` ...) 不排演员刮削
        created = await _without_placeholder_actors(session, created)
        if not created:
            return
        group = await _resolve_group_id(session, None)
        await _insert_tasks(
            session,
            [
                _PendingTask(
                    TaskType.ACTOR_SCRAPE, {"actor_id": i, "no_organize": True}, ACTOR_FOLLOWUP_PRIORITY, None, group
                )
                for i in sorted(created)
            ],
        )
        session.info.setdefault(ENQUEUED_GROUPS_KEY, set()).add(group)
        logger.info("new actor scrape enqueued", actor_ids=sorted(created))

    async def _enqueue_partner_rechecks(self, session: AsyncSession) -> None:
        """(fork, 审查第 3 轮) 提交前钩子: 本事务的写入影响到的别的演员 (``db/actor_recheck.py``) 排离线重算, 与写入同事务."""
        noted: PartnerRecheck | None = session.info.pop(PARTNER_RECHECK_KEY, None)
        if noted is None:
            return
        await session.flush()
        ids = [i for i in sorted(noted.actor_ids) if await session.get(Actor, i) is not None]
        if not ids:
            return
        group = await _resolve_group_id(session, None)
        extra = {"sync_nfo": True} if noted.sync_nfo else {}
        await _insert_tasks(
            session,
            [
                _PendingTask(
                    TaskType.ACTOR_SCRAPE,
                    {"actor_id": i, "offline": True, "no_organize": True, "recheck": noted.depth, **extra},
                    PARTNER_RECHECK_PRIORITY,
                    None,
                    group,
                )
                for i in ids
            ],
        )
        session.info.setdefault(ENQUEUED_GROUPS_KEY, set()).add(group)
        logger.info("actor partner rechecks enqueued", actor_ids=ids, depth=noted.depth)

    async def _activate_touched_series(self, session: AsyncSession) -> None:
        """(fork, 12-21 系列门槛) 提交前钩子: 本事务涉及的系列里, 没弃置的影片到了 2 部的写 ``activated_at``; 刚激活的系列 NFO 要从「不写系列」
        变成「写系列」, 给它下面每部片排一次 NFO 过期检查 (只读清单与主库, 不读 NAS, 不排整理). 与写入同一事务."""
        touched = session.info.pop(SERIES_TOUCHED_KEY, None)
        inherited = session.info.pop(SERIES_INHERITED_KEY, None)
        if not touched and not inherited:
            return
        activated = await activate_due(session, touched or (), inherited or ())
        if not activated:
            return
        ids = sorted({i for item in activated for i in item.metadata_ids})
        group = await _resolve_group_id(session, None, system=True)
        await _insert_tasks(
            session,
            [_PendingTask(TaskType.OUTPUTS_STALE_CHECK, {"metadata_id": i}, -1, None, group) for i in ids],
        )
        session.info.setdefault(ENQUEUED_GROUPS_KEY, set()).add(group)
        logger.info("series activated", series=[a.name for a in activated], films=len(ids))

    async def _enqueue_identity_rechecks(self, session: AsyncSession, actor_ids: set[int]) -> None:
        """性别刚定下来、或新挂上了影片的演员里, 身份没定 (有 held / suspect / unchecked 的站) 的, 排一次「用已存快照重算身份」
        (``ActorScrapePayload.offline``: 不联网). 同一演员已有排队 / 运行中的演员刮削时由入队层复用. 与写入同一事务."""
        unsettled: list[int] = []
        for chunk in chunks(sorted(actor_ids)):
            rows = await session.exec(
                select(col(ActorIdentityRecord.actor_id))
                .where(
                    col(ActorIdentityRecord.actor_id).in_(chunk),
                    col(ActorIdentityRecord.status).in_(UNSETTLED_IDENTITY_STATUSES),
                )
                .distinct()
            )
            unsettled.extend(int(i) for i in rows.all())
        # (fork) 输入 (性别 + 名下影片集合) 与上次核对时一样的演员不再排: 影片被重新刮削只是把同一批演员关联删掉再插回, 快照没变, 重算结果必然一样.
        current = await actor_inputs_fingerprints(session, unsettled)
        assessed: dict[int, set[str | None]] = {}
        for chunk in chunks(sorted(unsettled)):
            for record in (
                await session.exec(
                    select(ActorIdentityRecord).where(
                        col(ActorIdentityRecord.actor_id).in_(chunk),
                        col(ActorIdentityRecord.status).in_(UNSETTLED_IDENTITY_STATUSES),
                    )
                )
            ).all():
                assessed.setdefault(record.actor_id, set()).add((record.detail or {}).get(IDENTITY_INPUTS_KEY))
        pending = [i for i in unsettled if assessed.get(i) != {current.get(i)}]
        if len(pending) < len(unsettled):
            logger.info(
                "actor identity recheck skipped, inputs unchanged",
                skipped=len(unsettled) - len(pending),
                enqueued=len(pending),
            )
        if pending:
            await self._enqueue_offline_actor_scrapes(session, pending)

    async def _enqueue_credit_rechecks(self, session: AsyncSession, credits: Mapping[int, set[str]]) -> None:
        """(fork, Q601) 影片的网上出演名单多出名字 (``credits``: 影片 -> 名字) 时, 挂在这部片上、有只填空或身份没定的站、
        而新名字正是那一页写着的名字 (展示名除外: 它本来就对得上) 的演员, 排离线复核. 影片侧佐证变了, 快照没变, 不看输入指纹."""
        pending: list[int] = []
        for metadata_id, names in credits.items():
            new = {key for name in names if (key := match_key(name))}
            rows = await session.exec(
                select(ActorIdentityRecord, Actor)
                .join(Actor, col(Actor.id) == col(ActorIdentityRecord.actor_id))
                .join(MetadataActor, col(MetadataActor.actor_id) == col(ActorIdentityRecord.actor_id))
                .where(col(MetadataActor.metadata_id) == metadata_id)
            )
            for record, actor in rows.all():
                if record.status not in UNSETTLED_IDENTITY_STATUSES and not (record.detail or {}).get(FILL_ONLY):
                    continue
                page = (actor.raw or {}).get(record.site)
                if not isinstance(page, Mapping):
                    continue
                written = [page.get("name"), page.get("current_name"), *(page.get("aliases") or ())]
                if new & ({match_key(n) for n in written if isinstance(n, str)} - {match_key(actor.name), ""}):
                    pending.append(record.actor_id)
        if pending:
            await self._enqueue_offline_actor_scrapes(session, pending)

    async def _enqueue_offline_actor_scrapes(self, session: AsyncSession, actor_ids: Collection[int]) -> None:
        pending = sorted(set(actor_ids))
        group = await _resolve_group_id(session, None)
        await _insert_tasks(
            session,
            [
                _PendingTask(
                    TaskType.ACTOR_SCRAPE,
                    {"actor_id": i, "offline": True, "no_organize": True},
                    ACTOR_FOLLOWUP_PRIORITY,
                    None,
                    group,
                )
                for i in pending
            ],
        )
        session.info.setdefault(ENQUEUED_GROUPS_KEY, set()).add(group)
        logger.info("actor identity recheck enqueued (offline)", actor_ids=pending)

    def _notify_groups(self, group_ids: Iterable[int | None]) -> None:
        """分组计数变了: 交给推送节流合并 (由运行时挂接; 没挂接时无操作)."""
        notifier = self._group_notifier
        if notifier is not None:
            notifier([g for g in group_ids if g is not None])

    async def create_task(
        self,
        task_type: TaskType,
        payload: dict[str, object] | BaseModel,
        priority: int = 0,
        *,
        group_id: int | None = None,
    ) -> Task:
        tasks = await self.create_tasks(task_type, [payload], priority=priority, group_id=group_id)
        return tasks[0]

    async def create_task_in_new_group(
        self,
        kind: TaskGroupKind,
        title: str,
        params: dict[str, object],
        task_type: TaskType,
        payload: dict[str, object] | BaseModel,
    ) -> Task:
        """(fork) 建请求组和它的任务在同一事务里: 任务建不出来时不留空组."""
        async with self._write_session() as session:
            connection = await session.connection()
            await connection.exec_driver_sql("BEGIN IMMEDIATE")
            group = TaskGroup(kind=kind, title=title, params=params)
            session.add(group)
            await session.flush()
            pending = _PendingTask(task_type, _payload_dict(payload), 0, None, group.id)
            task = (await _insert_tasks(session, [pending]))[0]
            await session.commit()
        self._notify_groups([group.id])
        return task

    async def queue_performer_flag_recompute(self) -> int | None:  # (fork)
        """排一条标记重算 (已有排队中的就不再排); 返回新建任务所在分组, 没新建返回 ``None``. 刮削 / 改别名不走这里, 只记「待重算」."""
        async with self._write_session() as session:
            connection = await session.connection()
            await connection.exec_driver_sql("BEGIN IMMEDIATE")
            created, group = await _queue_performer_flag_recompute(session)
            await session.commit()
        if created:
            self._notify_groups([group])
            return group
        return None

    async def list_task_finish_times(self) -> dict[int, datetime | None]:  # (fork) 数据管理页
        """全部任务的 ``id -> finished_at``, 只取这两列."""
        async with self._session() as session:
            rows = await session.exec(select(Task.id, Task.finished_at))
            return {task_id: finished for task_id, finished in rows.all() if task_id is not None}

    async def list_queued_deferred_actor_scrapes(self) -> list[tuple[int, int]]:  # (fork) javdb 按需
        """排队中的 javdb 补抓任务 (``ActorScrapePayload.no_defer`` 为真的演员刮削): ``(task_id, actor_id)``."""
        async with self._session() as session:
            rows = await session.exec(
                select(Task.id, Task.payload).where(
                    col(Task.type) == TaskType.ACTOR_SCRAPE,
                    col(Task.status) == TaskStatus.QUEUED,
                    func.json_extract(col(Task.payload), "$.no_defer") == 1,
                )
            )
            return [(tid, int(p["actor_id"])) for tid, p in rows.all() if tid is not None and "actor_id" in p]

    async def align_interactive_priority(
        self, value: int, *, legacy_marker: int = 10
    ) -> int:  # (fork) ``scheduler/interactive.py``
        """交互任务提档关闭 (``value`` = 0) 时, 排队中优先级等于 ``legacy_marker`` (本功能的默认值, 只有它会用) 的任务改回 0; 返回改动的行数."""
        if value != 0:
            return 0
        async with self._write_session() as session:
            result = await session.exec(
                update(Task)
                .where(col(Task.status) == TaskStatus.QUEUED, col(Task.priority) == legacy_marker)  # type: ignore[arg-type]
                .values(priority=0)
            )
            await session.commit()
            return result.rowcount  # type: ignore[attr-defined]

    async def list_site_ok_numbers(self, site: str, numbers: Collection[str], since: datetime) -> set[str]:
        """这些番号里, 在 ``since`` 之后已有刮削任务成功取到 ``site`` 站 (结果里该站 ``outcome == ok``, 真的请求成功, 不含缓存命中) 的番号 (大写).

        补抓任务开跑前判断「该站这部片已有比任务创建时间新的结果」、批量提交判重 (「该站该号已 ok」) 共用."""
        wanted = sorted({n.strip().upper() for n in numbers if n.strip()})
        if not wanted:
            return set()
        stamp = since.astimezone(UTC).replace(tzinfo=None) if since.tzinfo is not None else since
        # type / status 写字面量、番号表达式与部分索引 ix_tasks_scrape_done_number 一字不差, 才用得上它 (绑定参数不行).
        stmt = text(
            "SELECT DISTINCT UPPER(json_extract(t.payload, '$.number')) FROM tasks t, json_each(t.result, '$.outcomes') o "
            "WHERE t.type = 'SCRAPE' AND t.status = 'DONE' AND t.finished_at > :since "
            "AND UPPER(json_extract(t.payload, '$.number')) IN :numbers "
            "AND json_extract(o.value, '$.outcome') = 'ok' "
            "AND (json_extract(o.value, '$.site') = :site OR json_extract(o.value, '$.site') LIKE :site_prefix)"
        ).bindparams(bindparam("numbers", expanding=True))
        found: set[str] = set()
        async with self._session() as session:
            connection = await session.connection()
            for batch in chunks(wanted):
                rows = await connection.execute(
                    stmt,
                    {
                        "since": str(stamp),
                        "numbers": batch,
                        "site": site,
                        "site_prefix": f"{site}:%",
                    },
                )
                found.update(str(row[0]) for row in rows.all() if row[0])
        return found

    async def create_task_if_none_active(
        self,
        task_type: TaskType,
        payload: dict[str, object] | BaseModel,
        priority: int = 0,
        *,
        group_id: int | None = None,
    ) -> Task | None:
        """同类型任务没有排队 / 运行中的才新建, 否则返回 ``None``. 查与建在同一个 ``BEGIN IMMEDIATE`` 事务里, 两个并发请求不会都建出来.

        (fork, Q588) 论坛的续登录任务 (``keepalive``) 不挡论坛搜索: 排着的那条直接改成这次搜索 (合并), 在跑的不算, 搜索另排一条等它跑完
        (该类型并发上限 1)."""
        data = _payload_dict(payload)
        search = task_type == TaskType.FORUM_SEARCH and not data.get("keepalive")
        async with self._write_session() as session:
            connection = await session.connection()
            await connection.exec_driver_sql("BEGIN IMMEDIATE")
            active = (
                await session.exec(
                    select(Task).where(col(Task.type) == task_type, col(Task.status).in_(_ACTIVE_STATUSES))
                )
            ).all()
            if any(not (search and row.payload.get("keepalive")) for row in active):
                return None
            group = await _resolve_group_id(session, group_id)
            queued = next((row for row in active if row.status == TaskStatus.QUEUED), None)
            if queued is None:
                (task,) = await _insert_tasks(session, [_PendingTask(task_type, data, priority, None, group)])
                groups = [group]
            else:
                groups = [queued.group_id, group]
                queued.payload, queued.priority, queued.group_id = data, priority, group
                session.add(queued)
                task = queued
            await session.commit()
        self._notify_groups(groups)
        return task

    async def has_active_scrapes(self) -> bool:
        """(fork, Q589) 有没有刮削还在排队或运行."""
        async with self._session() as session:
            found = await session.exec(
                select(Task.id)
                .where(col(Task.type) == TaskType.SCRAPE, col(Task.status).in_(_ACTIVE_STATUSES))
                .limit(1)
            )
            return found.first() is not None

    async def has_active_adopt_scrapes(self) -> bool:
        """(fork, Q337) 有没有重算排出的离线采用刮削还在排队或运行."""
        async with self._session() as session:
            found = await session.exec(
                select(Task.id)
                .where(
                    col(Task.type) == TaskType.SCRAPE,
                    col(Task.status).in_(_ACTIVE_STATUSES),
                    func.json_extract(col(Task.payload), "$.adopt_run_id").is_not(None),
                )
                .limit(1)
            )
            return found.first() is not None

    async def create_task_unless_same_active(
        self,
        task_type: TaskType,
        payload: dict[str, object] | BaseModel,
        *,
        same: Collection[str],
        priority: int = 0,
    ) -> Task:
        """(fork) 同类型任务里已有 ``same`` 这些载荷键的值都相同的排队 / 运行中任务就返回它, 否则新建. 查与建在同一个写事务里."""
        data = _payload_dict(payload)
        async with self._write_session() as session:
            await acquire_write_lock(session)
            active = await session.exec(
                select(Task)
                .where(col(Task.type) == task_type, col(Task.status).in_(_ACTIVE_STATUSES))
                .order_by(col(Task.id))
            )
            for existing in active:
                if all(existing.payload.get(key) == data.get(key) for key in same):
                    return existing
            group = await _resolve_group_id(session, None)
            (task,) = await _insert_tasks(session, [_PendingTask(task_type, data, priority, None, group)])
            await session.commit()
        self._notify_groups([group])
        return task

    async def queue_outputs_stale_check(self, metadata_ids: Collection[int] | None = None) -> Task | None:
        """(fork) 自动排一次 NFO 过期检查 (``metadata_ids`` 为 ``None`` = 全部), 归「系统任务」组; 返回排上的那条, 已有排队中的全量检查时返回 ``None``.

        已有排队中的自动检查就并进去 (查重一次合并几十组, 不各排一条); 只有在跑的仍另排: 它可能已经看过这些片. 用户提交的
        只查某库 / 某片的不动."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            queued = (
                await session.exec(
                    select(Task)
                    .where(col(Task.type) == TaskType.OUTPUTS_STALE_CHECK, col(Task.status) == TaskStatus.QUEUED)
                    .order_by(col(Task.id))
                )
            ).all()
            mine: Task | None = None
            for task in queued:
                if task.payload.get("library_id") is not None or task.payload.get("metadata_id") is not None:
                    continue
                if not task.payload.get("metadata_ids"):
                    return None
                mine = task
            wanted = None if metadata_ids is None else {int(i) for i in metadata_ids}
            if wanted is not None and mine is not None:
                wanted |= {int(i) for i in mine.payload["metadata_ids"]}
            payload = {"metadata_ids": sorted(wanted)} if wanted is not None else {}
            if mine is not None:
                mine.payload = payload
                session.add(mine)
                await session.commit()
                return mine
            group = await _loose_group_id(session, system=True)
            (task,) = await _insert_tasks(
                session, [_PendingTask(TaskType.OUTPUTS_STALE_CHECK, dict(payload), -1, None, group)]
            )
            await session.commit()
        self._notify_groups([group])
        return task

    async def create_tasks(
        self,
        task_type: TaskType,
        payloads: Sequence[dict[str, object] | BaseModel],
        priority: int = 0,
        *,
        group_id: int | None = None,
    ) -> list[Task]:
        """``group_id`` 缺省时: 在任务内入队的继承当前任务的组, 其余归「零散任务」组."""
        if not payloads:
            return []
        async with self._write_session() as session:
            connection = await session.connection()
            await connection.exec_driver_sql("BEGIN IMMEDIATE")
            group = await _resolve_group_id(session, group_id)
            pending = [_PendingTask(task_type, _payload_dict(payload), priority, None, group) for payload in payloads]
            tasks = await _insert_tasks(session, pending)
            await session.commit()
        self._notify_groups([group])
        return tasks

    async def submit_adopt_scrapes(
        self, payloads: Sequence[BaseModel], *, group_id: int | None = None, source: str | None = None
    ) -> list[Task]:
        """(fork, Q337) 离线采用刮削入队: 同一部片的采用还排着就并进去, 不另排; 给了 ``group_id`` 时并进的任务改归这个组,
        没给时留在原组. ``source`` 是没有重算运行编号的来源名. 返回与 ``payloads`` 同序的任务; 查找与新建在同一个
        ``BEGIN IMMEDIATE`` 事务里."""
        if not payloads:
            return []
        async with self._write_session() as session:
            connection = await session.connection()
            await connection.exec_driver_sql("BEGIN IMMEDIATE")
            group = await _resolve_group_id(session, group_id)
            queued = await _queued_adopt_scrapes(session)
            reused: dict[int, Task] = {}
            pending: list[_PendingTask] = []
            for index, payload in enumerate(payloads):
                data = _payload_dict(payload)
                identity = _adopt_identity(data)
                if identity is not None and (task := queued.get(identity)) is not None:
                    if group_id is not None:
                        task.group_id = group
                    _add_adopt_source(task, data, source)
                    session.add(task)
                    reused[index] = task
                    continue
                pending.append(_PendingTask(TaskType.SCRAPE, data, 0, None, group))
            fresh = iter(await _insert_tasks(session, pending))
            tasks = [reused[i] if i in reused else next(fresh) for i in range(len(payloads))]
            await session.commit()
        self._notify_groups([group])
        return tasks

    async def enqueue_organize(
        self,
        payload: dict[str, object] | BaseModel,
        priority: int = 0,
        *,
        group_id: int | None = None,
    ) -> list[tuple[Task, bool]]:
        """提交整理的统一入口 (Q07): 已被排队整理覆盖的文件不再新建. 返回 ``(任务, 是否复用既有任务)`` 列表.

        载荷带显式 ``media_file_ids`` 时, 其中已出现在某个 ``QUEUED`` ORGANIZE 里、且那条整理的选项 (``library_id`` /
        ``path`` / ``write_nfo`` / ``copy_resources`` / ``prune_empty_dirs``, 缺键按
        ``OrganizePayload`` 缺省) 与本次一致的文件视为已覆盖. 全部覆盖则只返回既有任务 (按 id 升序, 不改它们的
        分组与载荷); 部分覆盖只为剩下的文件新建一个任务 (排在列表末尾, 归 ``group_id`` 或缺省组); 都没覆盖就新建.
        选项不一致的照常新建 (意图不同); ``RUNNING`` 的不算覆盖 (可能已经处理过该文件). 没有 ``media_file_ids``
        (按路径 / 整库) 的载荷无法逐文件判断, 直接新建. 查询与新建在同一个 ``BEGIN IMMEDIATE`` 事务里,
        并发的两次提交不会都新建.
        """
        data = _payload_dict(payload)
        ids = list(dict.fromkeys(_organize_file_ids(data)))
        async with self._write_session() as session:
            connection = await session.connection()
            await connection.exec_driver_sql("BEGIN IMMEDIATE")
            covered: dict[int, Task] = {}
            if ids:
                stmt = text(
                    "SELECT DISTINCT t.id, je.value FROM tasks t, json_each(t.payload, '$.media_file_ids') je "
                    "WHERE t.type = :type AND t.status = :status AND je.value IN :ids ORDER BY t.id"
                ).bindparams(bindparam("ids", expanding=True))
                hits: dict[int, list[int]] = {}
                for chunk in chunks(ids):
                    rows = await connection.execute(
                        stmt, {"type": TaskType.ORGANIZE.name, "status": TaskStatus.QUEUED.name, "ids": chunk}
                    )
                    for task_id, file_id in rows.all():
                        hits.setdefault(int(task_id), []).append(int(file_id))
                for task_id in sorted(hits):
                    task = await session.get(Task, task_id)
                    if task is None or not _same_organize_options(task.payload or {}, data):
                        continue
                    if priority > task.priority:  # (fork) 并进排队中的整理: 优先级取较大的
                        task.priority = priority
                        session.add(task)
                    for file_id in hits[task_id]:
                        covered.setdefault(file_id, task)
            rest = [i for i in ids if i not in covered]
            out: list[tuple[Task, bool]] = []
            seen: set[int] = set()
            for task in covered.values():
                if task.id is not None and task.id not in seen:
                    seen.add(task.id)
                    out.append((task, True))
            group: int | None = None
            if rest or not ids:
                group = await _resolve_group_id(session, group_id)
                new_payload = {**data, "media_file_ids": rest} if ids else data
                created = await _insert_tasks(
                    session, [_PendingTask(TaskType.ORGANIZE, new_payload, priority, None, group)]
                )
                out.extend((task, False) for task in created)
            await session.commit()
        if group is not None:
            self._notify_groups([group])
        return out

    async def submit_scrape_tasks(
        self, payloads: Sequence[BaseModel], *, group_id: int | None = None
    ) -> list[tuple[Task, bool]]:
        """刮削任务入队, 与 ``payloads`` 同序返回 ``(任务, 是否覆盖了既有排队任务)``.

        带 ``media_file_id`` 的载荷若该文件已有 QUEUED 的刮削任务, 就用新载荷 (``use_cache`` / ``legacy_nfo`` 等)
        覆盖它, 不再新建. 查找、覆盖与新建在同一个 ``BEGIN IMMEDIATE`` 事务里, 并发提交与 worker 认领都不会插进中间;
        已被认领 (RUNNING) 的不覆盖, 照常新建. 查询只取命中的文件 id, 不读全部排队行.

        ``group_id`` 显式指定时, 被覆盖的排队任务改归该组 (这次请求接管了它); 缺省时覆盖不动归属, 新建的按
        ``create_tasks`` 的缺省规则归组.
        """
        if not payloads:
            return []
        dumped = [_payload_dict(payload) for payload in payloads]
        media_ids = sorted(
            {v for d in dumped if isinstance(v := d.get("media_file_id"), int) and not isinstance(v, bool)}
        )
        async with self._write_session() as session:
            connection = await session.connection()
            await connection.exec_driver_sql("BEGIN IMMEDIATE")
            group = await _resolve_group_id(session, group_id)
            queued: dict[int, int] = {}
            extracted = func.json_extract(col(Task.payload), "$.media_file_id")
            for chunk in chunks(media_ids):
                rows = await session.exec(
                    select(extracted, col(Task.id))
                    .where(
                        col(Task.type) == TaskType.SCRAPE,
                        col(Task.status) == TaskStatus.QUEUED,
                        extracted.in_(chunk),
                    )
                    .order_by(col(Task.id).asc())
                )
                for media_id, task_id in rows.all():
                    if task_id is not None:
                        queued.setdefault(int(media_id), task_id)
            slots: list[tuple[Task, bool] | None] = [None] * len(dumped)
            fresh: list[int] = []
            for index, data in enumerate(dumped):
                media_id = data.get("media_file_id")
                task_id = queued.get(media_id) if isinstance(media_id, int) else None
                task = await session.get(Task, task_id) if task_id is not None else None
                if task is None:
                    fresh.append(index)
                    continue
                task.payload = _merge_queued_scrape(task.payload or {}, data)  # (fork)
                task.priority = max(task.priority, 0)  # (fork) 不低于新建时的优先级 (原来可能是低优先的补问 / 重试)
                wake(task)  # (fork)
                if group_id is not None or task.group_id is None:
                    task.group_id = group
                session.add(task)
                slots[index] = (task, True)
            created = await _insert_tasks(
                session, [_PendingTask(TaskType.SCRAPE, dumped[i], 0, None, group) for i in fresh]
            )
            for index, task in zip(fresh, created, strict=True):
                slots[index] = (task, False)
            await session.commit()
        self._notify_groups([group])
        return [slot for slot in slots if slot is not None]

    async def has_queued_offline_scrape(self, number: str, variant: str = "") -> bool:
        """(fork) 这部片已经有一条排着、还没开跑的按缓存重算."""
        stmt = (
            select(col(Task.id))
            .where(
                col(Task.type) == TaskType.SCRAPE,
                col(Task.status) == TaskStatus.QUEUED,
                func.json_extract(col(Task.payload), "$.number") == number,
                func.coalesce(func.json_extract(col(Task.payload), "$.variant"), "") == variant,
                func.json_extract(col(Task.payload), "$.offline") == 1,
            )
            .limit(1)
        )
        async with self._session() as session:
            return (await session.exec(stmt)).first() is not None

    async def queued_scrape_tasks_for_files(self, media_ids: Sequence[int]) -> list[Task]:
        """这些文件的 QUEUED 刮削任务 (载荷 ``media_file_id`` 命中), 按 id 升序. 过滤在 SQL 里做, 不读其它排队行."""
        if not media_ids:
            return []
        extracted = func.json_extract(col(Task.payload), "$.media_file_id")
        found: list[Task] = []
        async with self._session() as session:
            for chunk in chunks(sorted(set(media_ids))):
                stmt = (
                    select(Task)
                    .where(
                        col(Task.type) == TaskType.SCRAPE,
                        col(Task.status) == TaskStatus.QUEUED,
                        extracted.in_(chunk),
                    )
                    .order_by(col(Task.id).asc())
                )
                found.extend((await session.exec(stmt)).all())
        return sorted(found, key=lambda task: task.id or 0)

    async def undo_scrape_submission(self, created: Sequence[int], restored: Mapping[int, dict[str, object]]) -> None:
        """撤销一次 ``submit_scrape_tasks``: 新建的任务删掉, 被覆盖的任务恢复原载荷; 只动仍在排队 (QUEUED) 的行,
        已被 worker 认领的不碰. 单个事务."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            for task_id in created:
                task = await session.get(Task, task_id)
                if task is not None and task.status is TaskStatus.QUEUED:
                    await session.exec(
                        sqla_delete(TaskLink).where(
                            (col(TaskLink.parent_task_id) == task_id) | (col(TaskLink.child_task_id) == task_id)
                        )
                    )
                    await session.delete(task)
            for task_id, payload in restored.items():
                task = await session.get(Task, task_id)
                if task is not None and task.status is TaskStatus.QUEUED:
                    task.payload = payload
                    session.add(task)
            await session.commit()

    async def queued_scrape_legacy_nfo(self, media_ids: Sequence[int]) -> dict[int, bool]:
        """这些文件各自最早一条 QUEUED 刮削任务载荷里的 ``legacy_nfo``; 没有排队任务的文件不在结果里."""
        out: dict[int, bool] = {}
        if not media_ids:
            return out
        extracted = func.json_extract(col(Task.payload), "$.media_file_id")
        legacy = func.json_extract(col(Task.payload), "$.legacy_nfo")
        async with self._session() as session:
            for chunk in chunks(list(media_ids)):
                rows = await session.exec(
                    select(extracted, legacy)
                    .where(
                        col(Task.type) == TaskType.SCRAPE,
                        col(Task.status) == TaskStatus.QUEUED,
                        extracted.in_(chunk),
                    )
                    .order_by(col(Task.id).asc())
                )
                for media_id, flag in rows.all():
                    out.setdefault(int(media_id), bool(flag))
        return out

    async def submit_redo_scrapes(
        self,
        payloads: Sequence[BaseModel],
        covers: Callable[[dict[str, object]], bool],
        *,
        group_id: int | None = None,
    ) -> list[Task | None]:
        """按步骤重做的刮削入队, 与 ``payloads`` 同序; 同番号已有 QUEUED / RUNNING 的刮削且 ``covers(其载荷)`` 为真的, 不再新建 (该项为 None).

        与 ``submit_scrape_tasks`` 不同, 不覆盖排队任务的载荷: 重做要的缓存组合可能比排队的更弱, 覆盖会把已排的整步重做降级.
        查找与新建在同一个 ``BEGIN IMMEDIATE`` 事务里.
        """
        if not payloads:
            return []
        dumped = [_payload_dict(payload) for payload in payloads]
        numbers = sorted({str(d["number"]).casefold() for d in dumped})
        async with self._write_session() as session:
            connection = await session.connection()
            await connection.exec_driver_sql("BEGIN IMMEDIATE")
            group = await _resolve_group_id(session, group_id)
            # 同号的两部片 (variant 不同) 是两个条目, 各自的重做互不覆盖; 番号忽略大小写.
            active: dict[tuple[str, str], list[dict[str, object]]] = {}
            extracted = func.json_extract(col(Task.payload), "$.number")
            for chunk in chunks(numbers):
                rows = await session.exec(
                    select(extracted, col(Task.payload)).where(
                        col(Task.type) == TaskType.SCRAPE,
                        col(Task.status).in_(_ACTIVE_STATUSES),
                        folded(extracted, "".join(chunk)).in_(chunk),
                    )
                )
                found = [(str(number), payload or {}) for number, payload in rows.all()]
                # 按文件发起的刮削载荷里没有 variant: 它刮的是文件当前绑定的条目, 按那个条目的 (番号, variant) 算.
                bound: dict[int, tuple[str, str]] = {}
                file_ids = [int(data["media_file_id"]) for _, data in found if data.get("media_file_id")]
                for id_chunk in chunks(file_ids):
                    bound_rows = await session.exec(
                        select(col(MediaFile.id), col(Metadata.number), col(Metadata.variant))
                        .join(Metadata, col(Metadata.id) == col(MediaFile.metadata_id))
                        .where(col(MediaFile.id).in_(id_chunk))
                    )
                    for file_id, bound_number, bound_variant in bound_rows.all():
                        assert file_id is not None
                        bound[file_id] = (str(bound_number).casefold(), str(bound_variant))
                for number, data in found:
                    file_id = data.get("media_file_id")
                    film = bound.get(int(file_id)) if file_id else None
                    if film is None:
                        film = (number.casefold(), str(data.get("variant") or ""))
                    active.setdefault(film, []).append(data)
            fresh: list[int] = []
            seen_in_batch: set[tuple[str, str, object]] = set()
            for index, data in enumerate(dumped):
                film = (str(data["number"]).casefold(), str(data.get("variant") or ""))
                if any(covers(old) for old in active.get(film, ())):
                    continue
                # 同一批里同一部片 (同文件) 的重复请求只留第一条, 也把它当作已有任务.
                batch_key = (*film, data.get("media_file_id"))
                if batch_key in seen_in_batch:
                    continue
                seen_in_batch.add(batch_key)
                fresh.append(index)
            created = await _insert_tasks(
                session, [_PendingTask(TaskType.SCRAPE, dumped[i], 0, None, group) for i in fresh]
            )
            await session.commit()
        self._notify_groups([group])
        out: list[Task | None] = [None] * len(dumped)
        for index, task in zip(fresh, created, strict=True):
            out[index] = task
        return out

    async def active_organize_file_ids(self, media_ids: Sequence[int]) -> set[int]:
        """这些文件里已被某条 QUEUED / RUNNING 的整理 (显式 ``media_file_ids`` 且没有关掉 ``write_nfo``) 覆盖的."""
        ids = list(dict.fromkeys(media_ids))
        out: set[int] = set()
        if not ids:
            return out
        stmt = text(
            "SELECT DISTINCT je.value FROM tasks t, json_each(t.payload, '$.media_file_ids') je "
            "WHERE t.type = :type AND t.status IN :statuses AND je.value IN :ids "
            "AND COALESCE(json_extract(t.payload, '$.write_nfo'), 1) != 0"
        ).bindparams(bindparam("ids", expanding=True), bindparam("statuses", expanding=True))
        async with self._session() as session:
            connection = await session.connection()
            for chunk in chunks(ids):
                rows = await connection.execute(
                    stmt,
                    {
                        "type": TaskType.ORGANIZE.name,
                        "statuses": [status.name for status in _ACTIVE_STATUSES],
                        "ids": chunk,
                    },
                )
                out.update(int(row[0]) for row in rows.all())
        return out

    async def get_task(self, task_id: int) -> Task | None:
        async with self._session() as session:
            return await session.get(Task, task_id)

    async def task_initiators(self, task_ids: Collection[int]) -> dict[int, str]:
        """(fork) 任务号 → 发起它的操作者; 派生任务自己没记, 取链根的. 程序自己发起的与已删掉的任务不在结果里."""
        columns = select(col(Task.id), col(Task.operator), col(Task.root_task_id))
        found: dict[int, str] = {}
        roots: dict[int, int] = {}
        async with self._session() as session:
            for chunk in chunks(list(task_ids)):
                for task_id, operator, root in (await session.exec(columns.where(col(Task.id).in_(chunk)))).all():
                    assert task_id is not None
                    if operator is not None:
                        found[task_id] = operator
                    elif root is not None and root != task_id:
                        roots[task_id] = root
            for chunk in chunks(sorted(set(roots.values()))):
                for root, operator, _ in (await session.exec(columns.where(col(Task.id).in_(chunk)))).all():
                    if operator is not None:
                        found.update({child: operator for child, parent in roots.items() if parent == root})
        return found

    async def queued_types(self, exclude_types: Collection[TaskType] = ()) -> set[TaskType]:
        """(fork) 有排队任务的类型 (``exclude_types`` 不算); 供 worker 公平分配工作位."""
        query = select(col(Task.type)).where(col(Task.status) == TaskStatus.QUEUED).distinct()
        if exclude_types:
            query = query.where(col(Task.type).not_in(list(exclude_types)))
        async with self._session() as session:
            return set((await session.exec(query)).all())

    async def claim_next_task(
        self,
        exclude_types: Collection[TaskType] = (),
        *,
        only_types: Collection[TaskType] | None = None,
        min_priority: int | None = None,
        skip_only_sites: Collection[str] = (),
        skip_actor_sites: Collection[str] = (),
        actor_site_limits: Mapping[str, int] | None = None,
        skip_translation_retries: bool = False,
        skip_translation_only: bool = False,
        skip_offline_scrapes: bool = False,
        skip_online_scrapes: bool = False,
        held_now: Callable[[], Collection[TaskType]] | None = None,
    ) -> Task | None:
        """认领优先级最高的 QUEUED 行, 标为 RUNNING; ``exclude_types`` 里的类型不参与认领 (留在队列里).

        (fork) ``skip_only_sites`` 给出时, 只补抓这些站 (刮削载荷的 ``only_sites`` 非空且全部落在其中) 的刮削任务不参与认领: 站点现在发不出请求
        (暂停 / 预算用完 / 登录熔断), 任务留在队列里等它恢复, 不白跑整条管线 (见 ``scheduler/site_hold.py``).

        (fork) ``skip_actor_sites``: 同上, 用于演员刮削 (只放任务结果报过「来源暂停」的站).

        (fork) ``actor_site_limits`` (站 -> 上限): 只点该站、没有别的事要做的演员刮削, 在跑的已到上限时其余不认领.

        (fork) ``skip_translation_retries`` 为真时, 译文不合格的重译任务 (见 ``_is_held_retry``) 不参与认领 (见 ``scheduler/translation_hold.py``).

        (fork) ``skip_translation_only`` 为真 (翻译后端在等条件) 时, 只重做翻译的刮削任务留在队列里, 恢复后接着做.

        (fork) ``skip_offline_scrapes`` / ``skip_online_scrapes`` 为真时, 离线 (``payload.offline``) / 联网的刮削任务留在队列里 (见 ``scheduler/offline_lane.py``).

        (fork) ``only_types`` 给出时只从这些类型里取; ``min_priority`` 给出时只取优先级不低于它的行 (公平分配工作位用, 见 ``scheduler/worker.py``).

        ``_SERIAL_FIELDS`` 里的类型: 同类型同键的任务在跑时跳过 (留在队列里, 不挡别的任务).

        (fork) ``held_now`` 给出时在拿到写事务之后再问一次现在扣住的类型, 一并排除: ``exclude_types`` 是调用方排队等写锁之前算的,
        其间「扣住类型并建任务」的请求落在前面时, 旧清单挡不住它. 扣住总在建任务之前落下, 这里看得到的行其扣住一定已经生效.

        选择与写入分两条语句, 因此 UPDATE 再带 ``status == QUEUED``: 候选在两步之间被取消,
        或被并发的认领取走时命中 0 行, 本轮不认领 (下一轮再取).
        """
        async with self._write_session() as session:
            if held_now is not None:  # (fork)
                exclude_types = {*exclude_types, *held_now()}
            query = select(col(Task.id)).where(col(Task.status) == TaskStatus.QUEUED)
            query = query.where(transient_due_clause())  # (fork) 一时资源不够退回来的任务到点才认领
            if exclude_types:
                query = query.where(col(Task.type).not_in(list(exclude_types)))
            if only_types is not None:
                query = query.where(col(Task.type).in_(list(only_types)))
            if min_priority is not None:
                query = query.where(col(Task.priority) >= min_priority)
            if skip_only_sites:
                query = query.where(_not_only_sites(skip_only_sites))
            if skip_actor_sites:  # (fork)
                query = query.where(_not_only_actor_sites(skip_actor_sites))
            if actor_site_limits and TaskType.ACTOR_SCRAPE not in exclude_types:  # (fork)
                for site, limit in actor_site_limits.items():
                    if await _running_only_actor_site(session, site) >= limit:
                        query = query.where(_not_only_actor_sites([site]))
            if skip_translation_retries:
                query = query.where(~_is_held_retry())
            if skip_translation_only:
                query = query.where(~_is_translation_only())
            if skip_offline_scrapes:  # (fork)
                query = query.where(~_scrape_by_offline(offline=True))
            if skip_online_scrapes:  # (fork)
                query = query.where(~_scrape_by_offline(offline=False))
            for serial_type, field in _SERIAL_FIELDS.items():
                if serial_type not in exclude_types:
                    query = query.where(~_serial_conflict(serial_type, field))
            candidate = (
                await session.exec(
                    query.order_by(col(Task.priority).desc(), asc(col(Task.created_at)), col(Task.id).asc()).limit(1)
                )
            ).first()
            if candidate is None:
                return None
            updated = await session.exec(
                update(Task)
                .where(col(Task.id) == candidate, col(Task.status) == TaskStatus.QUEUED)
                .values(status=TaskStatus.RUNNING, started_at=_utcnow(), error=None)  # (fork) 清掉「稍后再试」的说明
            )
            if not updated.rowcount:
                await session.rollback()
                return None
            task = await session.get(Task, candidate)
            await session.commit()
            return task

    async def complete_task(self, task_id: int, result: dict[str, object] | None = None) -> bool:
        """仅 ``RUNNING → DONE``, 返回是否命中. 已进入终态的行不被覆盖."""
        async with self._write_session() as session:
            updated = await session.exec(
                update(Task)
                .where(col(Task.id) == task_id, col(Task.status) == TaskStatus.RUNNING)
                .values(status=TaskStatus.DONE, result=result, finished_at=_utcnow())
            )
            await session.commit()
            return bool(updated.rowcount)

    async def complete_task_with_followups(
        self,
        task_id: int,
        result: dict[str, object] | None,
        followups: Sequence[tuple[str, TaskType, dict[str, object], int]],
        *,
        error: str | None = None,
    ) -> list[Task]:
        """(fork) ``error`` 给出时父任务记失败、后继照建 (结果改判为全失败的). 父完成与子创建须在同一事务. 同父同 key 只留第一条, UNIQUE(parent, key) 拒绝重复.

        先以条件 UPDATE 取得 ``RUNNING → DONE``; 命中 0 行说明父任务不在运行中 (已终态或已删除), 不创建后继.
        """
        async with self._write_session() as session:
            updated = await session.exec(
                update(Task)
                .where(col(Task.id) == task_id, col(Task.status) == TaskStatus.RUNNING)
                .values(
                    status=TaskStatus.DONE if error is None else TaskStatus.FAILED,
                    error=error,
                    retries=col(Task.retries) + (0 if error is None else 1),
                    result=result,
                    finished_at=_utcnow(),
                    # 裸任务成为链根: 指向自己.
                    root_task_id=coalesce(col(Task.root_task_id), col(Task.id)),
                )
            )
            if not updated.rowcount:
                await session.rollback()
                return []
            task = await session.get(Task, task_id)
            assert task is not None
            root_id = task.root_task_id or task_id
            # 后继沿用父任务的组; 不依赖当前上下文, 迁移前没有归属的父任务落到零散任务组.
            group = task.group_id if task.group_id is not None else await _loose_group_id(session)
            seen_keys: set[str] = set()
            pending: list[_PendingTask] = []
            keys: list[str] = []
            # 位置 -> 复用的既有排队任务 (Q07: 同一文件已有排队整理时不再新建; 补译简介同理).
            reused: dict[int, Task] = {}
            claimed_reuse: set[int] = set()
            queued_adopts: dict[str, Task] | None = None  # (fork, Q337) 用到时读一次
            for key, task_type, payload, priority in followups:
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                if task_type is TaskType.ORGANIZE:
                    existing = await _reusable_queued_organize(session, payload, exclude=claimed_reuse)
                    if existing is not None:
                        assert existing.id is not None
                        claimed_reuse.add(existing.id)
                        _retarget_organize(existing, payload, priority, root_id, group)
                        session.add(existing)
                        reused[len(keys)] = existing
                        keys.append(key)
                        continue
                elif task_type is TaskType.SCRAPE and (identity := _adopt_identity(payload)) is not None:
                    # (fork, Q337) 同一部片的离线采用还排着就并进去: 它开跑时才读快照, 一次够用
                    if queued_adopts is None:
                        queued_adopts = await _queued_adopt_scrapes(session)
                    if (queued := queued_adopts.get(identity)) is not None:
                        queued.priority = max(queued.priority, priority)
                        _add_adopt_source(queued, payload)
                        session.add(queued)
                        reused[len(keys)] = queued
                        keys.append(key)
                        continue
                elif task_type is TaskType.ACTOR_OVERVIEW_TRANSLATE:
                    # (fork) 同一演员连着刮两次 (重算与连带重核) 时, 排着的那条开跑才读简介, 够用了
                    queued = await _queued_overview_translate(session, payload)
                    if queued is not None:
                        queued.priority = max(queued.priority, priority)
                        session.add(queued)
                        reused[len(keys)] = queued
                        keys.append(key)
                        continue
                pending.append(_PendingTask(task_type, payload, priority, root_id, group))
                keys.append(key)
            fresh = iter(await _insert_tasks(session, pending))
            children = [reused[i] if i in reused else next(fresh) for i in range(len(keys))]
            if claimed_reuse:
                # 改挂到新的父任务: 旧入边作废 (它们属于已经被取代的那次刮削).
                for chunk in chunks(sorted(claimed_reuse)):
                    await session.exec(sqla_delete(TaskLink).where(col(TaskLink.child_task_id).in_(chunk)))
            links: list[dict[str, object]] = []
            for child, key in zip(children, keys, strict=True):
                assert child.id is not None
                links.append({"parent_task_id": task_id, "child_task_id": child.id, "key": key})
            for start in range(0, len(links), _INSERT_CHUNK_SIZE):
                await session.exec(insert(TaskLink), params=links[start : start + _INSERT_CHUNK_SIZE])
            await session.commit()
        self._notify_groups([group])
        return children

    async def fail_task(self, task_id: int, error: str, result: dict[str, object] | None = None) -> bool:
        """把 QUEUED / RUNNING 标为 FAILED, 返回是否命中; 终态不覆盖.

        排队中与已认领的任务都可能走到失败路径, 谓词因此是两种活动状态.
        失败也可带结果载荷: 刮削失败时站点明细仍要能展示; None 会清掉上一次运行的残留.
        """
        async with self._write_session() as session:
            updated = await session.exec(
                update(Task)
                .where(
                    col(Task.id) == task_id,
                    col(Task.status).in_((TaskStatus.QUEUED, TaskStatus.RUNNING)),
                )
                .values(
                    status=TaskStatus.FAILED,
                    error=error,
                    result=result,
                    retries=col(Task.retries) + 1,
                    finished_at=_utcnow(),
                )
            )
            await session.commit()
            return bool(updated.rowcount)

    async def fail_running_task(self, task_id: int, error: str, result: dict[str, object] | None = None) -> bool:
        """仅当任务仍为 RUNNING 时标记失败; 返回是否命中.

        取消回退与取消兜底使用: 已进入终态的任务不得被覆盖为 FAILED. 取消同样落库载荷.
        """
        async with self._write_session() as session:
            updated = await session.exec(
                update(Task)
                .where(col(Task.id) == task_id, col(Task.status) == TaskStatus.RUNNING)
                .values(
                    status=TaskStatus.FAILED,
                    error=error,
                    result=result,
                    retries=col(Task.retries) + 1,
                    finished_at=_utcnow(),
                )
            )
            await session.commit()
            return bool(updated.rowcount)

    async def clear_interrupt_count(self, task_id: int) -> bool:
        """(B8) 运行中的任务撑过宽限期或有了进度: 把累计的被中断次数 (``retries``) 清零; 返回是否改了行. 只动仍为 RUNNING 且次数非零的行."""
        async with self._write_session() as session:
            updated = await session.exec(
                update(Task)
                .where(col(Task.id) == task_id, col(Task.status) == TaskStatus.RUNNING, col(Task.retries) > 0)
                .values(retries=0)
            )
            await session.commit()
            return bool(updated.rowcount)

    async def recover_interrupted_tasks(
        self,
        requeue_types: Iterable[TaskType] = (TaskType.SCRAPE, TaskType.ACTOR_SCRAPE),
        *,
        error: str = "上次运行异常退出, 任务被中断",
        count_types: Iterable[TaskType] = (),
        max_interrupts: int = 3,
        grace_seconds: float | None = None,
        swept: list[tuple[int, bool]] | None = None,
    ) -> tuple[int, int]:
        """清扫残留的 RUNNING: 启动时 (进程被强杀, 没走优雅关停) 须在 worker 认领前调用; 优雅关停在全部 worker 处置完后调用.

        ``requeue_types`` 只读网络、重跑无副作用, 放回 QUEUED (清 started_at, 不加 retries) 自动重跑;
        其余类型可能已半途改过文件, 标 FAILED (``error`` 为失败原因) 交人工处理. 返回 (放回队列数, 标失败数).

        (fork, Q229 复审) ``count_types`` 里的类型放回时 ``retries`` 加 1, 加完达到 ``max_interrupts`` 就改标 FAILED (防止某个任务每次一跑就
        把进程弄崩、启动清扫又放回去的崩溃循环). 只在启动清扫 (上次是强杀 / 崩溃) 时传; 优雅关停不是崩溃, 不计数.
        (B8) 这个 ``retries`` 是「连续一跑就崩的次数」而不是累计次数: worker 在任务撑过宽限期 (``INTERRUPT_GRACE_SECONDS``) 或有了进度时
        调 ``clear_interrupt_count`` 清零, 所以长任务被强杀重启多少次都不会攒到上限. ``grace_seconds`` 只用于错误文案.
        """
        types = list(requeue_types)
        counted = [t for t in count_types if t in types]
        # (fork) 重审的预估 (``dry_run``) 只读, 多半在请求里算着: 请求没了就记失败, 再点一次即可, 不放回队列
        not_preview = or_(
            col(Task.type) != TaskType.REVIEW_REJUDGE,
            func.coalesce(func.json_extract(col(Task.payload), "$.dry_run"), 0) == 0,
        )
        if lagging := [t for t in types if t in NFO_LAG_TYPES]:
            async with self._session() as session:
                stmt = select(Task.id).where(
                    col(Task.status) == TaskStatus.RUNNING, col(Task.type).in_(lagging), not_preview
                )
                found = (await session.exec(stmt.limit(1))).first()
            if found is not None:  # (fork) 先排检查再放回: 两步之间被杀, 下次启动还会看到它们在 RUNNING
                await self.queue_outputs_stale_check()
        async with self._write_session() as session:
            requeued = 0
            looped = 0
            running = list((await session.exec(select(Task.id).where(col(Task.status) == TaskStatus.RUNNING))).all())
            if counted:
                result = await session.exec(
                    update(Task)
                    .where(
                        col(Task.status) == TaskStatus.RUNNING,
                        col(Task.type).in_(counted),
                        col(Task.retries) + 1 >= max_interrupts,
                    )
                    .values(
                        {
                            col(Task.status): TaskStatus.FAILED,
                            col(Task.error): f"{error} (连续 {max_interrupts} 次一跑就被中断"
                            + (f", 每次都不到 {grace_seconds:g} 秒、没有进展" if grace_seconds else "")
                            + ", 不再自动重跑)",
                            col(Task.finished_at): _utcnow(),
                            col(Task.retries): col(Task.retries) + 1,
                        }
                    )
                )
                looped = result.rowcount
            told: list[tuple[int, dict]] = []  # (fork) 放回的不带整理 (记失败的不动, 用户按重试时照旧)
            if triggering := [t for t in types if t in ORGANIZE_TRIGGERS]:
                deferred = func.json_extract(col(Task.result), f"$.{TRANSIENT_KEY}").is_not(None)  # 早先退回、还在等的
                stmt = select(Task).where(
                    col(Task.type).in_(triggering),
                    or_(col(Task.status) == TaskStatus.RUNNING, and_(col(Task.status) == TaskStatus.QUEUED, deferred)),
                )
                for task in (await session.exec(stmt)).all():
                    if (dropped := without_organize(task.type, task.payload)) is not None:
                        task.payload = dropped
                        session.add(task)
                        told.append((task.id or 0, dropped))
                await session.flush()
            if types:
                result = await session.exec(
                    update(Task)
                    .where(col(Task.status) == TaskStatus.RUNNING, col(Task.type).in_(types), not_preview)
                    .values(
                        {
                            col(Task.status): TaskStatus.QUEUED,
                            col(Task.started_at): None,
                            col(Task.retries): col(Task.retries) + case((col(Task.type).in_(counted), 1), else_=0),
                        }
                    )
                )
                requeued = result.rowcount
            result = await session.exec(
                update(Task)
                .where(col(Task.status) == TaskStatus.RUNNING)
                .values(
                    {
                        col(Task.status): TaskStatus.FAILED,
                        col(Task.error): error,
                        col(Task.finished_at): _utcnow(),
                    }
                )
            )
            await session.commit()
            back: set[int | None] = set()  # (fork, Q491)
            for part in chunks(running):
                stmt = select(Task.id).where(col(Task.id).in_(part), col(Task.status) == TaskStatus.QUEUED)
                back.update((await session.exec(stmt)).all())
        for task_id, payload in told:
            announce_organize_dropped(task_id, payload)
        if running:
            logger.warning(
                "interrupted tasks swept",
                requeued_ids=listed_ids([i for i in running if i in back]),
                failed_ids=listed_ids([i for i in running if i not in back]),
            )
        if swept is not None:
            swept.extend((task_id or 0, task_id in back) for task_id in running)
        return requeued, result.rowcount + looped

    async def active_exclusive_ids(self, task_types: Iterable[TaskType], key: str, ids: Sequence[int]) -> set[int]:
        """载荷整数键 ``key`` 落在 ``ids`` 里、且仍在排队或运行的任务的键值; 只查本批 id, 不受条数上限影响."""
        types = list(task_types)
        path = f"$.{key}"
        found: set[int] = set()
        async with self._session() as session:
            for chunk in chunks(list(ids)):
                extracted = func.json_extract(col(Task.payload), path)
                stmt = select(extracted).where(
                    col(Task.type).in_(types),
                    col(Task.status).in_(_ACTIVE_STATUSES),
                    func.json_type(col(Task.payload), path) == "integer",
                    extracted.in_(chunk),
                )
                found.update(int(value) for value in (await session.exec(stmt)).all())
        return found

    async def list_task_ids(self, statuses: Iterable[TaskStatus]) -> set[int]:  # (fork)
        """这些状态的任务 id, 只取这一列 (排队几万条时整行连载荷读进来太费内存)."""
        async with self._session() as session:
            rows = await session.exec(select(Task.id).where(col(Task.status).in_(list(statuses))))
            return {task_id for task_id in rows.all() if task_id is not None}

    async def list_tasks(
        self,
        statuses: Iterable[TaskStatus] | None = None,
        task_types: Iterable[TaskType] | None = None,
        limit: int = 50,
        offset: int = 0,
        sort_by: TaskSortField = TaskSortField.CREATED_AT,
        order: SortOrder = SortOrder.DESC,
        *,
        roots_only: bool = False,
        translation_failed: bool = False,
        rescue_failed: bool = False,  # (fork)
        has_warnings: bool = False,  # (fork)
    ) -> list[Task]:
        """``translation_failed``: 只要结果里记了翻译失败的刮削任务 (``roots_only`` 时返回含它们的链根).

        ``rescue_failed`` (fork): 只要记过未解决的兜底站失败的任务 (同样返回链根)."""
        async with self._session() as session:
            if roots_only and (statuses or task_types or translation_failed or rescue_failed or has_warnings):
                # roots_only 只约束列表显示哪一层: 筛选仍匹配全部任务, 再还原链根.
                stmt = select(Task).where(
                    _chain_roots_clause(statuses, task_types, translation_failed, rescue_failed, has_warnings)
                )
            else:
                stmt = _scope_tasks(
                    select(Task),
                    statuses=statuses,
                    task_types=task_types,
                    translation_failed=translation_failed,
                    rescue_failed=rescue_failed,  # (fork)
                    has_warnings=has_warnings,  # (fork)
                )
                if roots_only:
                    stmt = stmt.where(_IS_CHAIN_ROOT)
            stmt = (
                stmt.order_by(_order_clause(_TASK_SORT_COLUMNS[sort_by], order), col(Task.id).asc())
                .offset(offset)
                .limit(limit)
            )
            result = await session.exec(stmt)
            return list(result.all())

    async def auto_retranslate_history(self) -> dict[int, tuple[int, datetime]]:
        """(fork) 自动重译的历史: ``{media_file_id: (已排次数, 最近一次排的时间)}``.

        来自「自动」翻译重译组 (``TaskGroupKind.RETRANSLATE`` 且 ``params.auto``) 下的刮削任务, 以及任何组里译文不合格后排到队尾的重译
        (``ScrapePayload.translation_retry``); 存在库里, 重启不清零.
        """
        async with self._session() as session:
            groups = (
                await session.exec(select(TaskGroup).where(col(TaskGroup.kind) == TaskGroupKind.RETRANSLATE))
            ).all()
            auto_ids = [g.id for g in groups if g.id is not None and g.params.get("auto")]
            tasks = {t.id: t for t in (await session.exec(select(Task).where(_is_translation_retry()))).all()}
            for chunk in chunks(auto_ids):
                rows = (await session.exec(select(Task).where(col(Task.group_id).in_(chunk)))).all()
                tasks.update((t.id, t) for t in rows)
            # 离线重算替影片排的重译不带文件, 按结果里的影片找它的文件
            unbound = {
                t.result["metadata_id"]
                for t in tasks.values()
                if t.payload.get("media_file_id") is None and t.result and t.result.get("metadata_id")
            }
            files: dict[int, list[int]] = {}
            for chunk in chunks(sorted(unbound)):
                pairs = select(col(MediaFile.metadata_id), col(MediaFile.id)).where(
                    col(MediaFile.metadata_id).in_(chunk)
                )
                for metadata_id, media_id in (await session.exec(pairs)).all():
                    if metadata_id is not None and media_id is not None:
                        files.setdefault(metadata_id, []).append(media_id)
            out: dict[int, tuple[int, datetime]] = {}
            for task in tasks.values():
                bound = task.payload.get("media_file_id")
                for media_id in [bound] if bound else files.get((task.result or {}).get("metadata_id", 0), []):
                    count_so_far, last = out.get(media_id, (0, task.created_at))
                    out[media_id] = (count_so_far + 1, max(last, task.created_at))
            return out

    async def count_tasks(
        self,
        statuses: Iterable[TaskStatus] | None = None,
        task_types: Iterable[TaskType] | None = None,
        *,
        roots_only: bool = False,
        translation_failed: bool = False,
        rescue_failed: bool = False,  # (fork)
        has_warnings: bool = False,  # (fork)
        min_priority: int | None = None,  # (fork) 只计算优先级不低于它的; 不与 roots_only 同用
    ) -> int:
        async with self._session() as session:
            if roots_only and (statuses or task_types or translation_failed or rescue_failed or has_warnings):
                stmt = select(count()).where(
                    _chain_roots_clause(statuses, task_types, translation_failed, rescue_failed, has_warnings)
                )
            else:
                base = _scope_tasks(
                    select(Task),
                    statuses=statuses,
                    task_types=task_types,
                    translation_failed=translation_failed,
                    rescue_failed=rescue_failed,  # (fork)
                    has_warnings=has_warnings,  # (fork)
                )
                if roots_only:
                    base = base.where(_IS_CHAIN_ROOT)
                if min_priority is not None:  # (fork)
                    base = base.where(col(Task.priority) >= min_priority)
                stmt = select(count()).select_from(base.subquery())
            result = await session.exec(stmt)
            return result.one() or 0

    async def list_task_links(
        self, *, parent_task_id: int | None = None, child_task_id: int | None = None
    ) -> list[TaskLink]:
        """可按父或子过滤."""
        async with self._session() as session:
            stmt = select(TaskLink)
            if parent_task_id is not None:
                stmt = stmt.where(col(TaskLink.parent_task_id) == parent_task_id)
            if child_task_id is not None:
                stmt = stmt.where(col(TaskLink.child_task_id) == child_task_id)
            stmt = stmt.order_by(col(TaskLink.id))
            result = await session.exec(stmt)
            return list(result.all())

    async def list_tasks_by_root(self, root_task_id: int) -> list[Task]:
        """同一链全部任务 (含根). root_task_id 在完成事务内写入."""
        async with self._session() as session:
            result = await session.exec(
                select(Task).where(col(Task.root_task_id) == root_task_id).order_by(col(Task.created_at), col(Task.id))
            )
            return list(result.all())

    async def list_children(
        self, parent_task_id: int, *, limit: int | None = None, offset: int = 0
    ) -> list[tuple[Task, str]]:
        """直接子任务, 按边创建顺序, 每项带出边 key."""
        async with self._session() as session:
            stmt = (
                select(Task, col(TaskLink.key))
                .join(TaskLink, col(TaskLink.child_task_id) == col(Task.id))
                .where(col(TaskLink.parent_task_id) == parent_task_id)
                .order_by(col(TaskLink.id))
            )
            if offset:
                stmt = stmt.offset(offset)
            if limit is not None:
                stmt = stmt.limit(limit)
            rows = (await session.exec(stmt)).all()
            return [(task, key) for task, key in rows]

    async def child_status_counts(self, parent_task_ids: Iterable[int]) -> dict[int, dict[TaskStatus, int]]:
        """返回 {parent_id: {status: n}}."""
        ids = list(parent_task_ids)
        if not ids:
            return {}
        async with self._session() as session:
            stmt = (
                select(col(TaskLink.parent_task_id), col(Task.status), count())
                .join(Task, col(Task.id) == col(TaskLink.child_task_id))
                .where(col(TaskLink.parent_task_id).in_(ids))
                .group_by(col(TaskLink.parent_task_id), col(Task.status))
            )
            out: dict[int, dict[TaskStatus, int]] = {}
            for parent_id, status, n in (await session.exec(stmt)).all():
                bucket = out.setdefault(parent_id, {})
                st = status if isinstance(status, TaskStatus) else TaskStatus(status)
                bucket[st] = int(n)
            return out

    async def cancelled_child_counts(self, parent_task_ids: Iterable[int]) -> dict[int, int]:
        """(fork) 返回 {parent_id: 直接后继里已取消的个数} (``child_status_counts`` 里它们记在 ``FAILED`` 名下)."""
        out: dict[int, int] = {}
        async with self._session() as session:
            for chunk in chunks(list(parent_task_ids)):
                stmt = (
                    select(col(TaskLink.parent_task_id), count())
                    .join(Task, col(Task.id) == col(TaskLink.child_task_id))
                    .where(
                        col(TaskLink.parent_task_id).in_(chunk),
                        col(Task.status) == TaskStatus.FAILED,
                        cancel_error_clause(),
                    )
                    .group_by(col(TaskLink.parent_task_id))
                )
                out.update((int(parent), int(n)) for parent, n in (await session.exec(stmt)).all())
        return out

    async def translation_failed_task_ids(self, task_ids: Iterable[int]) -> set[int]:
        """``task_ids`` 里仍算翻译失败的刮削任务 id (与组徽标、筛选同一口径)."""
        out: set[int] = set()
        async with self._session() as session:
            for chunk in chunks(list(dict.fromkeys(task_ids))):
                rows = await session.exec(
                    select(Task.id).where(col(Task.id).in_(chunk), translation_failed_clause(min(chunk)))
                )
                out.update(tid for tid in rows.all() if tid is not None)
        return out

    async def descendant_counts(self, task_ids: Iterable[int]) -> dict[int, tuple[int, int]]:
        """返回 {id: (排队/运行中的后裔数, 失败的后裔数)} (含多层, 菱形多父只算一次); 都为 0 的不出现.
        按层批量取边与状态, 不对每个任务单独查询.
        """
        ids = list(dict.fromkeys(task_ids))
        async with self._session() as session:
            children_of, below = await _descend(session, ids)
            pending, failed, _ = await _states_among(session, below)
        return {tid: (p, f) for tid, (p, f) in _count_below(ids, children_of, (pending, failed)).items()}

    async def chain_counts(self, task_ids: Iterable[int]) -> dict[int, ChainCounts]:
        """(fork) 任务列表用: 在 ``descendant_counts`` 之外再数翻译失败的后裔刮削任务, 任务关系只走一遍; 全为 0 的不出现."""
        ids = list(dict.fromkeys(task_ids))
        async with self._session() as session:
            children_of, below = await _descend(session, ids)
            marks = await _states_among(session, below, translation=True)
        counted = _count_below(ids, children_of, marks)
        return {tid: ChainCounts(*numbers) for tid, numbers in counted.items()}

    async def pending_descendant_ids(self, task_ids: Iterable[int]) -> list[int]:  # (fork)
        """这些任务排队 / 运行中的后裔 id (含多层, 菱形多父只算一次, 不含起点本身); 任务页按影片取消时连同后续一起取消."""
        start = list(dict.fromkeys(task_ids))
        if not start:
            return []
        visited = set(start)
        frontier = start
        async with self._session() as session:
            while frontier:
                next_frontier: list[int] = []
                for chunk in chunks(frontier):
                    rows = await session.exec(
                        select(TaskLink.child_task_id).where(col(TaskLink.parent_task_id).in_(chunk))
                    )
                    for child in rows.all():
                        if child is not None and child not in visited:
                            visited.add(child)
                            next_frontier.append(child)
                frontier = next_frontier
            descendants = list(visited.difference(start))
            pending: list[int] = []
            for chunk in chunks(descendants):
                rows = await session.exec(
                    select(Task.id).where(
                        col(Task.id).in_(chunk), col(Task.status).in_((TaskStatus.QUEUED, TaskStatus.RUNNING))
                    )
                )
                pending.extend(tid for tid in rows.all() if tid is not None)
        return sorted(pending)

    async def last_backfill_started_at(self) -> datetime | None:
        """见模块级 ``last_backfill_started_at``: 批量清除按它判断哪些刮削类记录要保留."""
        async with self._session() as session:
            return await last_backfill_started_at(session)

    async def task_payloads_since(self, task_type: TaskType, priority: int, since: datetime) -> list[dict[str, Any]]:
        """(fork) 某时刻之后建的、这一类型和优先级的任务载荷. 只取一列: 任务表很大."""
        async with self._session() as session:
            stmt = select(col(Task.payload)).where(
                col(Task.type) == task_type, col(Task.priority) == priority, col(Task.created_at) >= since
            )
            return [payload or {} for payload in (await session.exec(stmt)).all()]

    async def find_tasks(
        self,
        *,
        task_ids: Iterable[int] | None = None,
        statuses: Iterable[TaskStatus] | None = None,
        task_types: Iterable[TaskType] | None = None,
        group_id: int | None = None,  # (fork)
    ) -> list[Task]:
        """不分页. task_ids 为空可迭代视为无匹配; 大批 id 分批绑定. (fork) ``group_id`` 只在不给 task_ids 时生效."""
        async with self._session() as session:
            if task_ids is None:
                stmt = _scope_tasks(select(Task), statuses=statuses, task_types=task_types, group_id=group_id)
                return list((await session.exec(stmt)).all())
            ids = list(task_ids)
            if not ids:
                return []
            found: list[Task] = []
            for chunk in chunks(ids):
                stmt = _scope_tasks(select(Task), task_ids=chunk, statuses=statuses, task_types=task_types)
                found.extend((await session.exec(stmt)).all())
            return found

    async def fail_queued_tasks(
        self,
        *,
        error: str,
        task_ids: Iterable[int] | None = None,
        task_types: Iterable[TaskType] | None = None,
        group_id: int | None = None,  # (fork) 限定到一个请求分组
    ) -> int:
        """只标 QUEUED. 返回更新行数."""
        if task_ids is not None:
            ids = list(task_ids)
            if not ids:
                return 0
        else:
            ids = None
        conditions = [col(Task.status) == TaskStatus.QUEUED]
        if task_types:
            conditions.append(col(Task.type).in_(list(task_types)))
        if group_id is not None:
            conditions.append(col(Task.group_id) == group_id)
        cancelled: list[int] = []  # (fork, Q491) 日志里逐件列出
        parts = [conditions] if ids is None else [[*conditions, col(Task.id).in_(part)] for part in chunks(ids)]
        values = {
            col(Task.status): TaskStatus.FAILED,
            col(Task.error): error,
            col(Task.finished_at): _utcnow(),
            col(Task.retries): col(Task.retries) + 1,
        }
        groups: list[int | None] = []
        changed = 0
        async with self._write_session() as session:
            for part in parts:
                # 先取受影响的组: 取消 / 失败标记不经 worker, 分组计数的推送要靠这里通知.
                for task_id, group in (await session.exec(select(col(Task.id), col(Task.group_id)).where(*part))).all():
                    cancelled.append(task_id or 0)
                    groups.append(group)
                changed += (await session.exec(update(Task).where(*part).values(values))).rowcount
            await session.commit()
        if changed:
            logger.info("queued tasks cancelled", count=changed, task_ids=listed_ids(cancelled), error=error)
        self._notify_groups(list(dict.fromkeys(groups)))
        return changed

    async def parent_scrape_tasks(self, child_task_ids: Iterable[int]) -> dict[int, Task]:
        """子任务 id -> 派生它的 SCRAPE 父任务 (经 TaskLink); 没有 SCRAPE 父任务的不在结果里."""
        out: dict[int, Task] = {}
        async with self._session() as session:
            for chunk in chunks(list(child_task_ids)):
                stmt = (
                    select(col(TaskLink.child_task_id), Task)
                    .join(TaskLink, col(TaskLink.parent_task_id) == col(Task.id))
                    .where(col(TaskLink.child_task_id).in_(chunk), col(Task.type) == TaskType.SCRAPE)
                    .order_by(col(TaskLink.id))
                )
                for child_id, parent in (await session.exec(stmt)).all():
                    out[int(child_id)] = parent
        return out

    async def organized_media_file_ids(self, files: Iterable[MediaFile]) -> set[int]:
        """已有 DONE 的 ORGANIZE 真正把文件整理落盘 (``organized`` + ``misfit`` 计数) 的 MediaFile id 子集.

        ORGANIZE 只在文件被放到目标位置时累加这两个计数 (冲突 / 失败 / 搁置待审都不计), 所以它是
        「文件已按模板落盘」最可靠的现成记录. 单文件范围 (自动整理与各审核页的提交) 计数 ≥ 1 即该文件已落盘;
        多文件快照分不清是哪几个, 须计数 ≥ 快照长度才全部算数. 无文件范围 (按目录 / 整库) 的任务不计入.

        两道时间闸防止旧记录误认: 整理完成时间须晚于该行 ``created_at`` (文件 id 删除后会被复用, 旧记录属于别的文件),
        且晚于最近一次 DONE 的测试模式撤回 (撤回把落盘的文件还原, 此前的整理记录作废).
        还须在该文件最近一次 DONE 刮削完成之后「开始」(不是结束: 整理在刮削运行中就开始的用的是旧元数据): 已落盘的影片被重刮后, 新元数据要等新的整理才写进磁盘, 在此之前算未落盘.
        """
        by_id = {mf.id: mf for mf in files if mf.id is not None}
        if not by_id:
            return set()
        placed = coalesce(func.json_extract(col(Task.result), "$.organized"), 0) + coalesce(
            func.json_extract(col(Task.result), "$.misfit"), 0
        )
        stmt = select(
            func.json_extract(col(Task.payload), "$.media_file_ids"),
            placed,
            col(Task.finished_at),
            col(Task.started_at),
        ).where(
            col(Task.type) == TaskType.ORGANIZE,
            col(Task.status) == TaskStatus.DONE,
            func.json_type(col(Task.payload), "$.media_file_ids") == "array",
            placed > 0,
        )
        done: set[int] = set()
        scrape_stmt_key = func.json_extract(col(Task.payload), "$.media_file_id")
        async with self._session() as session:
            # 每个文件最近一次 DONE 刮削的完成时间: 整理须晚于它, 否则新刮的元数据还没写进磁盘.
            last_scrape: dict[int, datetime] = {}
            for chunk in chunks(sorted(by_id)):
                rows = await session.exec(
                    select(scrape_stmt_key, func.max(col(Task.finished_at)))
                    .where(
                        col(Task.type) == TaskType.SCRAPE,
                        col(Task.status) == TaskStatus.DONE,
                        func.json_type(col(Task.payload), "$.media_file_id") == "integer",
                        scrape_stmt_key.in_(chunk),
                    )
                    .group_by(scrape_stmt_key)
                )
                last_scrape.update({int(fid): at for fid, at in rows.all() if at is not None})
            undo_at = (
                await session.exec(
                    select(func.max(col(Task.finished_at))).where(
                        col(Task.type) == TaskType.TEST_MODE_UNDO, col(Task.status) == TaskStatus.DONE
                    )
                )
            ).one()
            for raw_ids, placed_n, finished_at, started_at in (await session.exec(stmt)).all():
                ids = json.loads(raw_ids) if isinstance(raw_ids, str) else raw_ids
                if not isinstance(ids, list) or not ids or placed_n < len(ids) or finished_at is None:
                    continue
                if undo_at is not None and finished_at <= undo_at:
                    continue
                for file_id in ids:
                    media = by_id.get(file_id) if isinstance(file_id, int) else None
                    if media is None or finished_at <= media.created_at:
                        continue
                    scraped_at = last_scrape.get(file_id)
                    # 按整理的「开始」时间对比刮削完成时间: 整理在刮削运行中就开始的, 用的是旧元数据,
                    # 哪怕它在刮削完成之后才结束, 也不算按当前结果整理过.
                    if scraped_at is None or (started_at or finished_at) > scraped_at:
                        done.add(file_id)
        return done

    async def retry_tasks(
        self,
        tasks: Sequence[Task],
        *,
        group_id: int | None = None,
        payloads: Mapping[int | None, dict[str, object]] | None = None,
    ) -> list[Task]:
        """克隆为无根裸任务, 一批提交. 不保留原链归属, 否则会与原有后继冲突; 请求分组按 ``group_id`` (缺省同 ``create_tasks``).

        (fork) 每个原任务的 ``result`` 记下新任务 id (``RESULT_RETRIED_BY_KEY``). ``payloads`` 按原任务 id 换掉克隆的载荷
        (重新翻译时只改缓存选项), 没给的沿用原载荷.

        (fork) 「重试」没写整理: 载荷里会引出整理的字段一律去掉并告警 (第一次可能还没排过整理就失败了)."""
        if not tasks:
            return []
        async with self._write_session() as session:
            connection = await session.connection()
            await connection.exec_driver_sql("BEGIN IMMEDIATE")
            group = await _resolve_group_id(session, group_id)
            overrides = payloads or {}
            pending: list[_PendingTask] = []
            dropped_at: dict[int, dict] = {}
            for index, task in enumerate(tasks):
                source = overrides.get(task.id, task.payload or {})
                payload = {k: v for k, v in source.items() if k != ORGANIZE_DROPPED_KEY}
                if (dropped := without_organize(task.type, payload)) is not None:
                    payload = dropped_at[index] = dropped
                pending.append(_PendingTask(task.type, payload, task.priority, None, group))
            clones = await _insert_tasks(session, pending)
            # (fork) 原失败任务记下「已由哪个任务重试」: 任务页显示「已重试 → #新编号」, 不再计入请求组的失败数.
            marks = {
                original.id: clone.id
                for original, clone in zip(tasks, clones, strict=True)
                if original.id is not None and clone.id is not None and clone.id != original.id
            }
            for chunk in chunks(sorted(marks)):
                current = dict(
                    (await session.exec(select(col(Task.id), col(Task.result)).where(col(Task.id).in_(chunk)))).all()
                )
                updates = [
                    {"id": task_id, "result": {**(current[task_id] or {}), RESULT_RETRIED_BY_KEY: marks[task_id]}}
                    for task_id in chunk
                    if task_id in current
                ]
                if updates:  # 按主键批量更新, 一批一条语句
                    await session.exec(update(Task), params=updates)
            await session.commit()
        self._notify_groups([group])
        for index, payload in dropped_at.items():
            announce_organize_dropped(clones[index].id or 0, payload)
        created: list[Task] = []
        seen: set[int] = set()
        for clone in clones:
            assert clone.id is not None
            if clone.id in seen:
                continue
            seen.add(clone.id)
            created.append(clone)
        return created

    async def delete_task(self, task_id: int) -> bool:
        """有未纳入本次删除的后裔时拒绝, 否则剩余子任务失去链根后无法在列表中显示."""
        async with self._write_session() as session, staged(session) as records:
            task = await session.get(Task, task_id)
            if task is None:
                return False
            if await _ids_with_external_descendants(session, [task_id]):
                return False
            entry = records.new(
                kind="task_delete", title=f"删除任务 #{task_id}", action="delete", entity="tasks", entity_id=task_id
            )
            await entry.capture("tasks", [task_id])
            await session.exec(
                sqla_delete(TaskLink).where(
                    (col(TaskLink.parent_task_id) == task_id) | (col(TaskLink.child_task_id) == task_id)
                )
            )
            await session.delete(task)
            await entry.stage()
            await records.commit()
            return True

    async def delete_tasks(self, task_ids: Iterable[int | None], *, record: bool = True) -> int:
        """含相关后继边. 存在集合外后裔的行跳过. 边与行都分批删除, 一次提交."""
        ids = [i for i in task_ids if i is not None]
        if not ids:
            return 0
        async with self._write_session() as session, staged(session) as records:
            protected = await _ids_with_external_descendants(session, ids)
            deletable = [i for i in ids if i not in protected]
            if not deletable:
                return 0
            batch = new_batch() if len(deletable) > BATCH_SIZE else None
            deleted = 0
            # 整批任务组可达上万行, 单条语句绑定全部 id 会超过 SQLite 变量上限: 分批删, 一次提交.
            for at in range(0, len(deletable), BATCH_SIZE):
                part = deletable[at : at + BATCH_SIZE]
                if record:  # (fork)
                    entry = records.new(
                        kind="task_delete",
                        title=f"删除任务 #{part[0]}" if len(part) == 1 else f"删除任务 {len(part)} 条",
                        action="delete",
                        entity="tasks",
                        batch=batch,
                    )
                    await entry.capture("tasks", part)
                await session.exec(
                    sqla_delete(TaskLink).where(
                        (col(TaskLink.parent_task_id).in_(part)) | (col(TaskLink.child_task_id).in_(part))
                    )
                )
                result = await session.exec(sqla_delete(Task).where(col(Task.id).in_(part)))
                deleted += result.rowcount or 0
                if record:
                    await entry.stage()
            await records.commit()
            return deleted

    # 规则变更登记表 (``lineage/rule_changes.py``) 用: 只读.

    async def live_metadata_ids(self) -> list[int]:
        """未弃置的条目 id."""
        async with self._session() as session:
            result = await session.exec(select(Metadata.id).where(metadata_not_discarded()))
            return [i for i in result.all() if i is not None]

    async def metadata_ids_with_marked_images(self) -> list[int]:
        """(fork) 未弃置、且图片 / 预告片地址里有一个在资源表里打了占位 / 坏文件标记的条目 id."""
        hits = " OR ".join(
            f"EXISTS (SELECT 1 FROM json_tree(metadata.{column}) AS t WHERE t.type = 'text' AND t.value IN marked)"
            for column in ("thumb_urls", "poster_urls", "trailer_urls", "extrafanart_urls")
        )
        stmt = text(
            "WITH marked(url) AS MATERIALIZED (SELECT url FROM resources "
            "WHERE json_extract(meta, '$.placeholder') IS NOT NULL) "
            f"SELECT id FROM metadata WHERE discarded_at IS NULL AND ({hits}) ORDER BY id"
        )
        async with self._session() as session:
            return [int(row[0]) for row in (await session.execute(stmt)).all()]  # type: ignore[deprecated]  # ty: ignore[deprecated]

    async def metadata_ids_filtered(self, *, fields: Sequence[str] = (), sites: Sequence[str] = ()) -> set[int]:
        """未弃置的条目里: 主库里至少有一个所选字段组的值 (``fields``) 且 ``raw`` 里至少有一个所选来源站的快照 (``sites``) 的 id (两类条件都给时取交集).

        字段组: ``actors`` / ``tags`` (列表非空)、``studio`` (片商或发行商非空)、``dates`` (任一发行日期非空)、``rating`` (有综合评分);
        ``translation`` 不在这里 (依据是上次重算记下的「要模型」标签, 见 ``lineage.recompute.translation_pending_movie_ids``).
        """
        clauses: list[Any] = [metadata_not_discarded()]
        by_field: dict[str, ColumnElement[bool]] = {
            "actors": func.json_array_length(col(Metadata.actors)) > 0,
            "tags": func.json_array_length(col(Metadata.tags)) > 0,
            "studio": or_(col(Metadata.studio).is_not(None), col(Metadata.publisher).is_not(None)),
            "dates": or_(
                col(Metadata.release).is_not(None),
                col(Metadata.release_physical).is_not(None),
                col(Metadata.release_digital).is_not(None),
            ),
            "rating": col(Metadata.rating).is_not(None),
        }
        wanted = [by_field[name] for name in fields if name in by_field]
        if wanted:
            clauses.append(or_(*wanted))
        if sites:
            clauses.append(
                text(
                    "EXISTS (SELECT 1 FROM json_each(metadata.raw) AS j WHERE j.key IN (SELECT value FROM json_each(:sites)))"
                ).bindparams(sites=json.dumps(sorted(set(sites))))
            )
        async with self._session() as session:
            result = await session.exec(select(Metadata.id).where(*clauses))
            return {i for i in result.all() if i is not None}

    async def romanized_plot_ids(self) -> set[int]:
        """(fork) 未弃置、简介是罗马字写法 (英文等, 没有假名与汉字) 的条目 id: 调模型的重算把它们排到最后 (见 ``handlers/recompute.py``)."""
        async with self._session() as session:
            result = await session.exec(
                select(Metadata.id, Metadata.plot).where(
                    metadata_not_discarded(), col(Metadata.plot).op("GLOB")("*[A-Za-z]*")
                )
            )
            return {i for i, plot in result.all() if i is not None and plot and is_romanized(plot)}

    async def all_actor_ids(self) -> list[int]:
        async with self._session() as session:
            result = await session.exec(select(Actor.id))
            return [i for i in result.all() if i is not None]

    async def actor_last_scraped_times(self) -> dict[int, datetime]:
        """演员 id -> ``Actor.last_scraped_at`` (UTC); 没刮过 (空) 的不在结果里."""
        async with self._session() as session:
            result = await session.exec(
                select(Actor.id, Actor.last_scraped_at).where(col(Actor.last_scraped_at).is_not(None))
            )
            return {
                actor_id: when if when.tzinfo else when.replace(tzinfo=UTC)
                for actor_id, when in result.all()
                if actor_id is not None and when is not None
            }
