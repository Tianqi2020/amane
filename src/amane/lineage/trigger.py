"""(fork) 演员表改动由什么触发 (Q336, ``cast_changes.triggered_by``): 刮削 / 离线采用 / 规则重跑 / 共演待审 / 手改 / 改名 / 拆分 / 别名改挂 / 改连接.

**负责: S1 记录底座** (本文件只有签名与说明; 分工见 ``lineage/cast_changes.py`` 顶部).

两种用法:

- **写入时** (``trigger_for_task``): 刮削处理器在写库那一刻知道任务号与载荷. 离线采用的载荷带 ``ScrapePayload.adopt_run_id``
  (``handlers/rule_rerun.py::adopt_payload`` 与 ``POST /api/recompute/adopt`` 填, S3), 再从 ``recompute_runs.params`` 取 ``rule_change_ids``;
  没有 ``adopt_run_id`` 的 ``offline`` 刮削沿任务链找 (同补记).
- **补记时** (``resolve_trigger``): 任务记录可能只在备份里. 由补记 (S4) 把现库与各备份里读到的任务行整理成 ``TaskInfo`` 交进来,
  这里只做纯计算: 采用任务 → 链根 (``root_task_id``) / 同组里的 RECOMPUTE 任务 → 结果里的 ``run_id`` → 运行参数里的 ``rule_change_ids``,
  或 ``rule_change_reruns`` (``run_id`` → 登记编号).

非刮削路径 (``flush_scope``) 用 ``trigger_for_origin``: ``ORIGIN_REASONS`` 给出种类, ``annotate_cast(refs=...)`` 给的引用进 ``refs``.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog

from .. import operator_context
from .cast_changes import ORIGIN_REASONS, CastTrigger, TriggerKind

if TYPE_CHECKING:
    from ..db.repository import Repository
    from .store import LineageStore

logger = structlog.get_logger()

_RECOMPUTE = "recompute"
_NAMED_KINDS = (TriggerKind.COSTAR_DECISION, TriggerKind.REJUDGE)


@dataclass(frozen=True, slots=True, kw_only=True)
class TaskInfo:
    """一条任务记录 (现库或某个备份里的 ``tasks`` 行), 补记时按任务号汇总后交给 ``resolve_trigger``."""

    id: int
    type: str
    """``TaskType`` 取值 (``scrape`` / ``recompute`` ...)."""
    payload: Mapping[str, Any]
    result: Mapping[str, Any] | None = None
    root_task_id: int | None = None
    group_id: int | None = None
    operator: str | None = None
    created_at: str | None = None
    found_in: str = "live"
    """从哪里读到的: ``live`` (现库) 或备份文件名 (不含路径); 进 ``evidence_from`` (``task_result:<号>@<出处>``)."""


def resolve_trigger(
    task_id: int | None,
    *,
    tasks: Mapping[int, TaskInfo],
    runs: Mapping[str, Mapping[str, Any]] | None = None,
    reruns: Mapping[str, Sequence[str]] | None = None,
    source: str = "scrape",
) -> CastTrigger:
    """按任务链推出触发 (纯函数, S1 实现).

    - ``tasks``: 任务号 → ``TaskInfo`` (现库与备份合在一起, 同号以现库为准).
    - ``runs``: ``run_id`` → ``recompute_runs.params`` (JSON 解开).
    - ``reruns``: ``run_id`` → 这次运行落到的规则登记编号 (``rule_change_reruns``).
    - ``source``: 这批 ``field_values`` 的写入路径; 不是 ``scrape`` 时按 ``trigger_for_origin`` 的口径.

    种类: 载荷 ``offline`` 为真 → ``adopt``; 再找得到 ``rule_change_ids`` → ``rule_rerun``; 否则 ``scrape``. 任务号找不到时种类照 ``source`` 定,
    其余字段留空 (调用方据此把可信度降为 ``unknown`` / ``reconstructed``).
    """
    info = tasks.get(task_id) if task_id is not None else None
    if source != "scrape":
        trigger = trigger_for_origin(source, task_id=task_id, operator=info.operator if info else None)
        if info is None:
            return trigger
        return replace(trigger, task_type=info.type, root_task_id=info.root_task_id)
    if info is None:
        return CastTrigger(kind=TriggerKind.SCRAPE, task_id=task_id)
    run_id = _text(info.payload.get("adopt_run_id"))
    offline = bool(info.payload.get("offline")) or run_id is not None
    if offline and run_id is None:
        run_id = _chain_run_id(info, tasks)
    rule_ids = _rule_ids(run_id, runs, reruns) if offline and run_id else ()
    kind = TriggerKind.RULE_RERUN if rule_ids else (TriggerKind.ADOPT if offline else TriggerKind.SCRAPE)
    return CastTrigger(
        kind=kind,
        task_id=task_id,
        root_task_id=info.root_task_id,
        task_type=info.type,
        run_id=run_id if offline else None,
        rule_change_ids=rule_ids,
        operator=info.operator,
    )


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _result_run_id(info: TaskInfo) -> str | None:
    result = info.result or {}
    nested = result.get("result")
    return _text(result.get("run_id")) or (_text(nested.get("run_id")) if isinstance(nested, Mapping) else None)


def _chain_run_id(info: TaskInfo, tasks: Mapping[int, TaskInfo]) -> str | None:
    """采用任务所在链的离线重算运行编号: 链根优先, 其次同链 / 同组里任务号不大于它的最新一个 ``recompute``."""
    root = tasks.get(info.root_task_id) if info.root_task_id is not None else None
    if root is not None and root.type == _RECOMPUTE and (found := _result_run_id(root)):
        return found
    same = [
        other
        for other in tasks.values()
        if other.type == _RECOMPUTE
        and other.id <= info.id
        and (
            (info.root_task_id is not None and other.root_task_id == info.root_task_id)
            or (info.group_id is not None and other.group_id == info.group_id)
        )
    ]
    for other in sorted(same, key=lambda item: item.id, reverse=True):
        if found := _result_run_id(other):
            return found
    return None


def _rule_ids(
    run_id: str,
    runs: Mapping[str, Mapping[str, Any]] | None,
    reruns: Mapping[str, Sequence[str]] | None,
) -> tuple[str, ...]:
    params = (runs or {}).get(run_id) or {}
    listed = params.get("rule_change_ids")
    ids = [str(item) for item in listed] if isinstance(listed, list) else []
    if single := _text(params.get("rule_change_id")):
        ids.append(single)
    ids.extend((reruns or {}).get(run_id) or ())
    return tuple(dict.fromkeys(ids))


async def _task_info(repo: Repository, task_id: int) -> TaskInfo | None:
    task = await repo.get_task(task_id)
    if task is None or task.id is None:
        return None
    return TaskInfo(
        id=task.id,
        type=str(task.type.value),
        payload=task.payload or {},
        result=task.result,
        root_task_id=task.root_task_id,
        group_id=task.group_id,
        operator=task.operator,
    )


async def trigger_for_task(
    repo: Repository,
    store: LineageStore | None,
    task_id: int | None,
    *,
    adopt_run_id: str | None = None,
    operator: str | None = None,
    approval: str | None = None,
) -> CastTrigger:
    """写入时的触发 (S1 实现): 读当前任务与它的链 (``repo.get_task``), ``adopt_run_id`` 给了就直接用它查 ``recompute_runs.params``;
    ``operator`` / ``approval`` 缺省取 ``operator_context`` 当前值 (任务里是 ``task:<号>``). 读不到的字段留空, 不抛异常."""
    trigger = CastTrigger(kind=TriggerKind.ADOPT if adopt_run_id else TriggerKind.SCRAPE, task_id=task_id)
    try:
        tasks: dict[int, TaskInfo] = {}
        if task_id is not None and (info := await _task_info(repo, task_id)) is not None:
            if adopt_run_id:
                info = replace(info, payload={**info.payload, "offline": True, "adopt_run_id": adopt_run_id})
            tasks[info.id] = info
            root_id = info.root_task_id if info.root_task_id != info.id else None
            if root_id is not None and (root := await _task_info(repo, root_id)) is not None:
                tasks[root.id] = root
        elif task_id is not None and adopt_run_id:
            tasks[task_id] = TaskInfo(
                id=task_id, type="scrape", payload={"offline": True, "adopt_run_id": adopt_run_id}
            )
        also = _adopt_also(tasks.get(task_id)) if task_id is not None else ()  # (fork, Q337)
        run_ids = [r for r in (adopt_run_id, *also, *(_result_run_id(t) for t in tasks.values())) if r]
        runs = await load_runs(store, run_ids) if store is not None else {}
        if task_id in tasks:
            trigger = resolve_trigger(task_id, tasks=tasks, runs=runs)
        elif adopt_run_id:
            rule_ids = _rule_ids(adopt_run_id, runs, None)
            kind = TriggerKind.RULE_RERUN if rule_ids else TriggerKind.ADOPT
            trigger = CastTrigger(kind=kind, task_id=task_id, run_id=adopt_run_id, rule_change_ids=rule_ids)
        if also:
            trigger = _merge_also(trigger, also, runs)
    except Exception:
        logger.warning("cast trigger lookup failed", task_id=task_id, exc_info=True)
    if operator is None:
        operator = operator_context.or_current("user")
    return replace(
        trigger,
        operator=None if operator == operator_context.UNKNOWN else operator,
        approval=approval if approval is not None else operator_context.current_approval(),
    )


def _adopt_also(info: TaskInfo | None) -> tuple[str, ...]:
    """(fork, Q337) 排着时并进这个任务的其它采用来源 (载荷 ``adopt_also``)."""
    found = info.payload.get("adopt_also") if info is not None else None
    return tuple(str(item) for item in found) if isinstance(found, list) else ()


def _merge_also(trigger: CastTrigger, also: Sequence[str], runs: Mapping[str, Mapping[str, Any]]) -> CastTrigger:
    """(fork, Q337) 并进来的来源也算: 规则登记取并集, 全部来源写进 ``refs["adopt_also"]``."""
    rule_ids = dict.fromkeys(trigger.rule_change_ids)
    for run_id in also:
        if run_id in runs:
            rule_ids.update(dict.fromkeys(_rule_ids(run_id, runs, None)))
    kind = TriggerKind.RULE_RERUN if rule_ids and trigger.kind is TriggerKind.ADOPT else trigger.kind
    return replace(trigger, kind=kind, rule_change_ids=tuple(rule_ids), refs={**trigger.refs, "adopt_also": list(also)})


def trigger_for_origin(
    origin: str,
    *,
    task_id: int | None = None,
    operator: str | None = None,
    approval: str | None = None,
    refs: Mapping[str, Any] | None = None,
) -> CastTrigger:
    """``flush_scope`` 路径与共演待审的触发 (纯函数, S1 实现): 种类取 ``ORIGIN_REASONS[origin]`` 的第二项; 共演待审 (``costar_decision``)、
    共演重审 (``rejudge``) 直接用同名种类; 表里没有的 origin 记 ``other``. ``refs`` 里总写 ``origin``."""
    if origin in ORIGIN_REASONS:
        kind = ORIGIN_REASONS[origin][1]
    else:
        kind = next((named for named in _NAMED_KINDS if named.value == origin), TriggerKind.OTHER)
    return CastTrigger(
        kind=kind,
        task_id=task_id,
        operator=operator,
        approval=approval or operator_context.current_approval(),
        refs={**(refs or {}), "origin": origin},
    )


async def load_runs(store: LineageStore, run_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
    """``run_id`` → 当前 ``recompute_runs`` 行的 ``params`` (JSON 解开); 第二层没建或查不到的不出现 (S1 实现, S4 也用)."""
    wanted = sorted({run_id for run_id in run_ids if run_id})
    if not wanted or not Path(store.path).exists():
        return {}
    # 在函数里导入: ``lineage.recompute`` 带进 ``aggregate`` → ``db.repos.costars`` → 本模块, 模块层导入会成环
    from .recompute import RUNS

    out: dict[str, dict[str, Any]] = {}
    for run_id in wanted:
        for row in await store.rows(RUNS, {"run_id": run_id}):
            try:
                params = json.loads(row.get("params") or "{}")
            except ValueError:
                continue
            if isinstance(params, dict):
                out[run_id] = params
    return out


__all__ = ["TaskInfo", "load_runs", "resolve_trigger", "trigger_for_origin", "trigger_for_task"]
