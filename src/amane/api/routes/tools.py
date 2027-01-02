"""面向外部智能体的工具目录与派发.

工具定义来自助理工具层 (见 ``agent/external.py``), 这里只做参数校验与错误映射:

- 工具自身的 ``{"error": ...}`` 保持 200, 它是工具结果而不是传输失败;
- 入参校验失败 422, 未知工具 404, 未预期异常 500.

外部通道没有审批, 因此每次派发留一条审计: 改了什么只能事后从日志回答.

目录分三级, 按「什么时候需要」拆开, 避免每次都付全量成本:

- ``GET /tools``: 索引, 每个工具一行签名, 用来选工具;
- ``GET /tools/{name}``: 单个工具的完整入参, 只在参数不确定时取;
- ``GET /db-schema``: 库结构, 只有写 SQL 时才需要. 不叫 ``/schema``: 那与 OpenAPI
  和各资源自己的表单 Schema 撞名.
"""

from typing import Any

import structlog
from fastapi import APIRouter, HTTPException, Request  # (fork)
from pydantic import ValidationError

from ...agent.external import ToolCallContext, catalog, dispatch, validated_args  # (fork)
from ...agent.external_guard import CONFIRM_ARG, needs_confirm, submission_syncs_nfo, targets
from ...agent.schema_docs import build_schema_docs
from ...agent.tools import (
    AgentDeps,
    nfo_sync_enabled,  # (fork)
)
from ...enums import TaskType  # (fork)
from ...operator_context import refuse_unattended_organize  # (fork)
from ...version import get_version
from ..deps import AgentDep, ConfigDep
from ..human_only import (  # (fork)
    GUARDED_TASK_TYPES,
    require_approval,
    syncs_nfo,
    touches_library_guard,
)
from ..models.tools import (
    RuntimePaths,
    ToolCallRequest,
    ToolCatalog,
    ToolDetail,
    ToolSummary,
)

logger = structlog.get_logger("amane.external")

router = APIRouter(tags=["tools"])


@router.get("/tools")
async def get_tool_catalog(agent: AgentDep, config: ConfigDep) -> ToolCatalog:
    """工具索引: 客户端据此选工具, 不必内置工具清单."""
    cold = config.cold
    return ToolCatalog(
        version=get_version(),
        paths=RuntimePaths(
            data_dir=str(cold.data_dir.resolve()),
            log_dir=str(cold.log_dir.resolve()),
            db_path=str(cold.db_path.resolve()),
            config_path=str(cold.config_path.resolve()),
            env=["AMANE_DATA_DIR", "AMANE_LOG_DIR"],
        ),
        tools=[
            ToolSummary(
                name=spec.name,
                group=spec.group,
                summary=spec.summary,
                signature=spec.signature,
            )
            for spec in catalog(agent.tool_registry)
        ],
    )


@router.get("/tools/{name}")
async def get_tool_detail(name: str, agent: AgentDep) -> ToolDetail:
    """单个工具的完整入参."""
    spec = agent.tool_registry.get(name)
    if spec is None:
        raise HTTPException(status_code=404, detail=f"未知工具: {name}")
    return ToolDetail(
        name=spec.name,
        group=spec.group,
        description=spec.description,
        params=spec.params,
    )


@router.get("/db-schema")
async def get_db_schema() -> dict[str, str]:
    """库结构摘要, 供编写只读 SQL 时参考."""
    return {"schema_doc": build_schema_docs()}


@router.post("/tools/{name}")
async def call_tool(name: str, body: ToolCallRequest, agent: AgentDep, request: Request) -> Any:  # (fork)
    """派发一次工具调用.

    上下文固定为「已批准」且无会话: 外部通道没有可等用户点击的界面, 审批只对内置助理生效;
    无会话使交付的查询预设直接保留并进入预设列表.
    (fork) 会删除、改动文件的调用要在 ``args`` 里带 ``confirm: true``, 否则 409.

    (fork) 只给程序 / 脚本用 (助理与外部程序调用工具), 界面没有入口.
    """
    registry = agent.tool_registry
    if name not in registry:
        logger.info("external tool rejected", tool=name, outcome="unknown_tool")
        raise HTTPException(404, detail=f"工具 {name} 不存在")

    deps = AgentDeps(
        repo=agent.repo,
        executor=agent.executor,
        session_id=None,
        sql_timeout_ms=agent.config.sql_timeout_ms,
        bridge=agent.bridge,
        external=True,  # (fork)
    )
    args = dict(body.args)  # (fork)
    confirmed = args.pop(CONFIRM_ARG, False) is True
    ids = targets(args)
    checked = validated_args(registry, name, args)
    await _check_approval(name, checked, deps, request)
    if not confirmed and await needs_confirm(name, checked, deps):
        logger.info("external tool rejected", tool=name, outcome="needs_confirm", targets=ids)
        raise HTTPException(
            409,
            detail=f"工具 {name} 会删除记录或改动文件: 向用户确认后, 在入参里加 {CONFIRM_ARG}: true 再调用",
        )
    try:
        result = await dispatch(registry, name, args, ToolCallContext(deps=deps, tool_call_approved=True))  # (fork)
    except ValidationError as exc:
        logger.info("external tool rejected", tool=name, outcome="invalid_args", fields=list(body.args))
        raise HTTPException(422, detail=_format_validation_error(exc)) from exc
    except Exception:
        # 工具抛出未被处理的异常时也要留痕: 否则这次调用只剩请求日志里的路径,
        # 事后无法回答「被拒的是哪个工具」.
        logger.info(
            "external tool called",  # (fork)
            tool=name,
            group=registry[name].group,
            outcome="exception",
            fields=sorted(body.args),
            targets=ids,
        )
        raise

    # 只记字段名不记取值: 入参可能含用户数据, 审计需要的是「动了哪个工具」而不是内容.
    logger.info(
        "external tool called",
        tool=name,
        group=registry[name].group,
        outcome="error" if isinstance(result, dict) and "error" in result else "ok",
        fields=sorted(body.args),
        targets=ids,  # (fork)
    )
    return result


async def _check_approval(name: str, args: dict[str, Any], deps: AgentDeps, request: Request) -> None:
    """(fork) 按请求内容只认本人的工具调用, 口径同对应的 REST 接口. ``args`` 是按工具 schema 校验后的值."""
    match name:
        case "submit_task":
            submission = args.get("submission")
            if isinstance(submission, dict) and (
                str(submission.get("type")) in GUARDED_TASK_TYPES
                or (nfo_sync_enabled(deps) and await submission_syncs_nfo(submission, deps.repo))
            ):
                organize = isinstance(submission, dict) and str(submission.get("type")) == TaskType.ORGANIZE
                require_approval(request, organize=organize)
        case "enqueue_actor_scrape":
            if nfo_sync_enabled(deps):
                require_approval(request)
        case "retry_task":
            task_id = args.get("task_id")
            task = await deps.repo.get_task(task_id) if isinstance(task_id, int) else None
            if task is not None and (
                task.type in GUARDED_TASK_TYPES or (nfo_sync_enabled(deps) and syncs_nfo(task.type, task.payload))
            ):
                require_approval(request, organize=task.type == TaskType.ORGANIZE)
        case "create_schedule":
            submission = args.get("submission")
            if isinstance(submission, dict) and str(submission.get("type")) in GUARDED_TASK_TYPES:
                require_approval(request, organize=str(submission.get("type")) == TaskType.ORGANIZE)
        case "update_schedule" | "trigger_schedule":
            schedule_id = args.get("schedule_id")
            schedule = await deps.repo.get_schedule(schedule_id) if isinstance(schedule_id, int) else None
            if schedule is not None and str(schedule.task_type) in GUARDED_TASK_TYPES:
                require_approval(request, organize=str(schedule.task_type) == TaskType.ORGANIZE)
        case "create_library":  # 口径同 REST: 建开着自动整理的库不在无人模式之内
            if args.get("auto_organize"):
                refuse_unattended_organize()
        case "update_library":
            patch = args.get("patch")
            if isinstance(patch, dict) and touches_library_guard(patch):
                require_approval(request, organize=True)


def _format_validation_error(exc: ValidationError) -> str:
    """只回字段路径与原因, 不带 pydantic 的整段文档链接."""
    parts = [f"{'.'.join(str(p) for p in err['loc']) or '<args>'}: {err['msg']}" for err in exc.errors()]
    return "; ".join(parts[:5])
