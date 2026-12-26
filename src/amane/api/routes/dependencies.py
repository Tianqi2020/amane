"""(fork) 「依赖项」页: 外部程序的状态、检查更新、更新与启停、日志."""

from __future__ import annotations

import asyncio
import functools
import platform
import re
from importlib.metadata import PackageNotFoundError, requires, version
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from ...dependencies.base import DependencyAction
from ...dependencies.journal import Entry
from ...dependencies.service import DependencyBusy, DependencyService, Overview, UnknownDependency
from ...llm.local_service import LogTail, read_log_tail
from ...version import get_version
from ..deps import RuntimeDep

router = APIRouter(prefix="/dependencies", tags=["dependencies"])

_ENTRIES = 300


def get_service(runtime: RuntimeDep) -> DependencyService:
    if runtime.dependencies is None:
        raise HTTPException(503, detail="Amane 未初始化")
    return runtime.dependencies


ServiceDep = Annotated[DependencyService, Depends(get_service)]


class DependencyLog(BaseModel):
    entries: list[Entry]
    """操作记录, 旧的在前."""
    output: LogTail | None
    """程序自己的输出; 没有日志文件的程序为空."""


class PackageItem(BaseModel):
    name: str
    version: str | None
    """空 = 没有安装 (可选的包)."""


class PackageList(BaseModel):
    app: str
    python: str
    packages: list[PackageItem]


@router.get("")
async def list_dependencies(service: ServiceDep) -> Overview:
    """各依赖项的状态、有没有新版、正在做的操作."""
    return await service.overview()


@router.get("/updates")
async def list_dependency_updates(service: ServiceDep) -> list[str]:
    """有新版的依赖项, 供导航上的数字. 取自最近一次查看, 不重新探测."""
    return sorted(service.newer())


@router.post("/check")
async def check_dependencies(service: ServiceDep) -> Overview:
    """现在就查全部依赖项的官方最新版, 查完返回最新的状态."""
    await service.check()
    return await service.overview()


@router.get("/packages")
def list_packages() -> PackageList:
    """本程序直接用到的 Python 包与装着的版本. 随本程序一起更新."""
    return PackageList(
        app=get_version(),
        python=platform.python_version(),
        packages=[PackageItem(name=name, version=_installed(name)) for name in _direct_requirements()],
    )


@functools.cache  # (fork) 读安装目录很慢, 本进程内只读一次; 本路由是同步函数, 在线程池里跑
def _direct_requirements() -> tuple[str, ...]:
    return tuple(sorted({found[0] for line in requires("amane") or [] if (found := re.match(r"[\w.-]+", line))}))


@functools.cache  # (fork)
def _installed(name: str) -> str | None:
    try:
        return version(name)
    except PackageNotFoundError:
        return None


@router.post("/{name}/{action}", status_code=202)
async def run_dependency_action(name: str, action: DependencyAction, service: ServiceDep) -> None:
    """开始一个操作, 不等它做完; 进度见列表里的 ``operation``. 现在做不了返回 409."""
    try:
        await service.run(name, action)
    except UnknownDependency as exc:
        raise HTTPException(404, detail=str(exc)) from None
    except DependencyBusy as exc:
        raise HTTPException(409, detail=str(exc)) from None


@router.get("/{name}/log")
async def get_dependency_log(
    name: str, service: ServiceDep, lines: Annotated[int, Query(ge=1, le=2000)] = 300
) -> DependencyLog:
    """操作记录与程序自己的输出."""
    try:
        item = service.get(name)
    except UnknownDependency as exc:
        raise HTTPException(404, detail=str(exc)) from None
    path = await asyncio.to_thread(item.output)
    return DependencyLog(
        entries=await asyncio.to_thread(service.journal.read, name, _ENTRIES),
        output=await asyncio.to_thread(read_log_tail, path, lines) if path is not None else None,
    )
