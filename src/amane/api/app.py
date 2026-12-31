from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

import structlog
from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from ..app.bootstrap import start_app
from ..concurrency.thread_switch import quick_thread_switch  # (fork)
from ..operator_context import UnattendedRefused  # (fork)
from ..undo import UndoWriteError  # (fork)
from ..version import get_version
from .client_access import ClientAccessMiddleware  # (fork) 允许访问的网段
from .human_only import e2e_mode, require_human  # (fork)
from .middleware import (
    CORSPolicyMiddleware,
    LoggingMiddleware,
    OperationLogMiddleware,
    TokenAuthMiddleware,
    UserRequestMiddleware,
)
from .routes import router
from .spa import mount_spa
from .ui_session import UiSessionMiddleware  # (fork)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from fastapi.routing import APIRoute


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    """进程编排在 ``amane.app.bootstrap``; 此处把 ``AppSession.runtime`` 写入 ``app.state``, 退出时 ``aclose``."""
    quick_thread_switch()  # (fork)
    session = await start_app()
    app.state.runtime = session.runtime
    try:
        yield
    finally:
        await session.aclose()


def generate_operation_id(route: APIRoute) -> str:
    """使用路由函数名, 避免 FastAPI 默认的冗长 operation ID."""
    return route.name


async def _undo_write_failed(_request: Request, exc: Exception) -> JSONResponse:  # (fork)
    return JSONResponse(status_code=500, content={"detail": f"{exc} (什么都没改)"})


async def _unattended_refused(_request: Request, exc: Exception) -> JSONResponse:  # (fork, Q505)
    return JSONResponse(status_code=403, content={"detail": str(exc)})


def create_app() -> FastAPI:
    # 文档与 schema 都放在 /api 下, 从而复用同一道 token 校验 (中间件只拦 /api/*):
    # 它们完整暴露接口结构, 不该对匿名开放. 不再提供根级 /openapi.json 与 /redoc.
    # 顶层路径也会让 SPA catch-all 抢走, 放 /api 下顺带避开.
    app = FastAPI(
        title="Amane API",
        version=get_version(),
        docs_url="/api/docs",
        openapi_url="/api/docs/openapi.json",
        redoc_url=None,
        # 不用 OAuth, 关掉它默认在根级注册的 /docs/oauth2-redirect (那条不受 /api 校验).
        swagger_ui_oauth2_redirect_url=None,
        lifespan=lifespan,
        generate_unique_id_function=generate_operation_id,
        dependencies=[Depends(require_human)],  # (fork) 标记 / 人工判定类写接口只认本人
    )
    if e2e_mode():  # (fork)
        structlog.get_logger().warning("AMANE_E2E is on: automated browsers are treated as the user")
    app.state.exit_code = 0
    app.state.server = None
    app.include_router(router)
    app.add_exception_handler(UndoWriteError, _undo_write_failed)  # (fork) 撤销留档写不进: 什么都没改
    app.add_exception_handler(UnattendedRefused, _unattended_refused)  # (fork)
    mount_spa(app)  # 必须在 API 路由之后, 以免 catch-all 覆盖 API
    app.add_middleware(UserRequestMiddleware)  # (fork) 须在鉴权之内
    # (fork) 写请求总记录: 在网段与鉴权之内, 被它们拒掉的请求不记, 没权限的来源写不大这张表
    app.add_middleware(OperationLogMiddleware)
    app.add_middleware(UiSessionMiddleware)  # (fork, Q501) 须在总记录之外
    app.add_middleware(TokenAuthMiddleware)
    # token 关闭时不放开跨源, 见 CORSPolicyMiddleware
    app.add_middleware(CORSPolicyMiddleware)
    # (fork) 允许访问的网段: 紧贴 LoggingMiddleware 之内, 被拒的请求不进入鉴权与路由, 但仍进访问日志
    app.add_middleware(ClientAccessMiddleware)
    # 最后注册 LoggingMiddleware, 使其位于最外层, 才能记录内层自定义中间件的异常
    app.add_middleware(LoggingMiddleware)
    return app
