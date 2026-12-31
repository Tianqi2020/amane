"""(fork) 外部通道的确认闸门: 会删除记录、会改动文件的调用必须带 ``confirm: true``.

内置助理有审批弹窗, 外部通道没有: 不认这一项就一律拒绝. ``confirm`` 是保留入参名, 派发前取走,
放在 ``args`` 里是为了现有 CLI 不改也能传.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException
from pydantic import ValidationError

from ..api.human_only import GUARDED_TASK_TYPES, syncs_nfo
from ..api.support.task_resolve import resolve_submission  # (fork)
from .payload_schema import TASK_SUBMISSION
from .tools import AgentDeps, nfo_sync_enabled

if TYPE_CHECKING:
    from ..db.repository import Repository

CONFIRM_ARG = "confirm"

ALWAYS_CONFIRM = frozenset(
    {
        "delete_comment",
        "delete_metadata",
        "batch_delete_metadata",
        "delete_library",
        "delete_saved_queries",
        "delete_schedule",
        "delete_feed",
        "merge_facets",
        "batch_delete_facets",
        "batch_delete_facet_rules",
    }
)
_DESTRUCTIVE_TASKS = frozenset(str(t) for t in GUARDED_TASK_TYPES) | {"cleanup", "upscale"}
_DESTRUCTIVE_ROUTINES = _DESTRUCTIVE_TASKS  # (fork) 定时任务同直接提交


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _task_is_destructive(submission: object) -> bool:
    body = _mapping(submission)
    kind = str(body.get("type"))
    if kind == "refresh":
        return "remove" in (body.get("scan") or ())
    return kind in _DESTRUCTIVE_TASKS


async def submission_syncs_nfo(submission: object, repo: Repository) -> bool:
    """(fork) 这份提交做下去会不会同步 NFO. 解析不了的不建任务, 错误由工具自己报."""
    try:
        task_type, payload = await resolve_submission(TASK_SUBMISSION.validate(dict(_mapping(submission))), repo)
    except ValidationError, HTTPException, ValueError:
        return False
    return syncs_nfo(task_type, payload)


async def needs_confirm(name: str, args: Mapping[str, Any], deps: AgentDeps) -> bool:
    """这一次调用会不会删除记录或改动文件. 看不清入参时交给工具自己的校验, 不在这里猜."""
    if name in ALWAYS_CONFIRM:
        return True
    match name:
        case "batch_feed_items":
            return str(_mapping(args.get("request")).get("action")) == "delete"
        case "submit_task":
            submission = args.get("submission")
            return _task_is_destructive(submission) or (
                nfo_sync_enabled(deps) and await submission_syncs_nfo(submission, deps.repo)
            )
        case "enqueue_actor_scrape":
            return nfo_sync_enabled(deps)
        case "enqueue_library_refresh":
            return bool(args.get("scan_remove"))
        case "create_schedule":
            return str(_mapping(args.get("submission")).get("type")) in _DESTRUCTIVE_ROUTINES
        case "trigger_schedule":
            schedule_id = args.get("schedule_id")
            schedule = await deps.repo.get_schedule(schedule_id) if isinstance(schedule_id, int) else None
            return schedule is not None and str(schedule.task_type) in _DESTRUCTIVE_ROUTINES
        case "retry_task":
            task_id = args.get("task_id")
            task = await deps.repo.get_task(task_id) if isinstance(task_id, int) else None
            return task is not None and (
                str(task.type) in _DESTRUCTIVE_TASKS or (nfo_sync_enabled(deps) and syncs_nfo(task.type, task.payload))
            )
        case _:
            return False


def targets(args: Mapping[str, Any]) -> dict[str, Any]:
    """日志里记的对象编号: 只取键名是编号的整数, 别的取值 (可能含用户数据) 不记."""
    found: dict[str, Any] = {}

    def walk(body: Mapping[str, Any], prefix: str) -> None:
        for key, value in body.items():
            if isinstance(value, Mapping):
                walk(value, f"{prefix}{key}.")
            elif key == "id" or key == "ids" or key.endswith(("_id", "_ids")):
                items = value if isinstance(value, list) else [value]
                numbers = [item for item in items if type(item) is int]
                if numbers:
                    found[f"{prefix}{key}"] = numbers if isinstance(value, list) else numbers[0]

    walk(args, "")
    return found
