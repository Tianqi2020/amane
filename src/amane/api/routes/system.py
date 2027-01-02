"""桌面契约 / 重启 / 版本检查. 不进入任务队列."""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack  # (fork)

from fastapi import APIRouter, BackgroundTasks, FastAPI, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict  # (fork)

from ... import failures  # (fork)
from ...app.alerts import CODE_MANUAL_OPS_RECOVERED, raise_recovery_alert
from ...handlers.op_recovery import RecoveryReport, offline_count, retry_offline_ops
from ...library import op_intents
from ...release import is_newer
from ...version import get_version
from ..deps import ConfigDep, RepoDep, RuntimeDep  # (fork)
from ..models import DesktopResponse, ReleaseResponse, SystemAlertResponse, SystemAlertsResponse
from ..support.seen import STALE


class AlertDismissRequest(BaseModel):
    key: str


router = APIRouter(prefix="/system", tags=["system"])

# 与 amane.server.EXIT_RESTART 一致; 本模块不 import server, 以免与 create_app 成环.
EXIT_RESTART = 3
_SHUTDOWN_DELAY_S = 0.3


async def _trigger_shutdown(app: FastAPI) -> None:
    await asyncio.sleep(_SHUTDOWN_DELAY_S)
    server = app.state.server
    if server is not None:
        server.should_exit = True


@router.get("/desktop", response_model=DesktopResponse)
async def desktop_info(runtime: RuntimeDep) -> DesktopResponse:
    return DesktopResponse(
        version=get_version(), data_dir=str(runtime.config.cold.data_dir), supervised=runtime.config.cold.supervised
    )


@router.post("/restart", status_code=202)
async def restart_server(request: Request, background: BackgroundTasks, config: ConfigDep) -> Response:
    """优雅停机并以退出码 3 退出. 仅监督者在场时可用."""
    if not config.cold.supervised:
        raise HTTPException(status_code=403, detail="未受监督, 不允许重启")
    request.app.state.exit_code = EXIT_RESTART
    background.add_task(_trigger_shutdown, request.app)
    return Response(status_code=202)


@router.get("/release", response_model=ReleaseResponse)
async def get_release(runtime: RuntimeDep) -> ReleaseResponse:
    """查 GitHub latest; 失败时 latest 为空, 不 5xx."""
    current = get_version()
    snapshot = await runtime.release_checker.fetch(
        proxy=runtime.config.hot.network.proxy or None, url=runtime.config.cold.update_url
    )
    latest = snapshot.latest
    return ReleaseResponse(
        current=current,
        latest=latest,
        html_url=snapshot.html_url,
        newer=is_newer(latest, current) if latest is not None else False,
    )


class ManualOpsSeenRequest(BaseModel):
    """(fork) 告警上看到的那几条记录 (``params.seen_kept`` / ``params.seen_offline``)."""

    model_config = ConfigDict(extra="forbid")

    tokens: list[str]


def _require_listed(req: ManualOpsSeenRequest, current: list[str]) -> None:
    """现在要处理的记录里有告警上没列过的: 什么都不做."""
    if set(current) - set(req.tokens):
        raise HTTPException(status_code=409, detail=STALE)


@router.post("/alerts/manual-ops/dismiss", status_code=204)
async def dismiss_manual_ops_alert(req: ManualOpsSeenRequest, runtime: RuntimeDep) -> None:
    """(fork) 中断的写盘操作里拿不准、保留的记录, 用户处理完后消掉: 只删记录, 不碰任何文件. 盘读不到的记录不删."""
    _require_listed(req, [t["token"] for t in op_intents.pending() if t.get("kept") and not t.get("offline")])
    op_intents.dismiss_kept(req.tokens)
    runtime.alerts.clear(CODE_MANUAL_OPS_RECOVERED)
    left = [r["kept"] for r in op_intents.pending() if r.get("offline")]
    raise_recovery_alert(runtime.alerts, RecoveryReport(kept=left), offline=len(left))


@router.post("/alerts/manual-ops/retry", status_code=204)
async def retry_manual_ops(req: ManualOpsSeenRequest, runtime: RuntimeDep, repo: RepoDep) -> None:
    """(fork) 盘接上后再处理一次读不到而留下的记录. 按库 id 升序持有全部库锁, 与整理、删除、弃置互斥."""
    libraries = await repo.list_libraries()
    async with AsyncExitStack() as stack:
        for library_id in sorted(lib.id for lib in libraries if lib.id is not None):
            await stack.enter_async_context(await runtime.library_locks.get(library_id))
        _require_listed(req, [t["token"] for t in op_intents.pending() if t.get("offline")])
        report = await retry_offline_ops(repo, req.tokens)
    runtime.alerts.clear(CODE_MANUAL_OPS_RECOVERED)
    raise_recovery_alert(runtime.alerts, report, offline=offline_count())


@router.post("/alerts/background/dismiss", status_code=204)
async def dismiss_background_alert(body: AlertDismissRequest) -> None:
    """(fork) 后台出错告警点「知道了」: 撤掉这一条, 计数清零; 再出错会重新报."""
    failures.dismiss(body.key)


@router.get("/alerts", response_model=SystemAlertsResponse)
async def get_system_alerts(runtime: RuntimeDep) -> SystemAlertsResponse:
    """需要用户处理的系统状态 (站点登录失效、缺可选依赖); 界面在每页顶部显示. 状态消失后条目自动撤掉."""
    return SystemAlertsResponse(
        items=[
            SystemAlertResponse(key=a.key, code=a.code, severity=a.severity, params=a.params, since=a.since)
            for a in runtime.alerts.items()
        ]
    )
