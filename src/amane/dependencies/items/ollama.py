"""(fork) 本机翻译服务 Ollama. 启停沿用 ``llm/local_service.py``; 更新后改用本程序下载的版本, 用户自己安装的那一份不动."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

import httpx2
from pydantic import BaseModel, ValidationError

from ...llm.local_service import LocalServiceError, model_in_list, parse_tag_names
from ...net.mihomo_line import free_port
from ..base import DependencyAction, DependencyError, DependencyState, Probe, TrialError
from ..releases import github_latest
from ..replacements import OLLAMA
from .managed import ManagedProgram, folder_size

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Mapping
    from pathlib import Path

    from ...llm.local_service import LocalServiceManager
    from ..base import Context, Latest, Report

_START_S = 60.0
_SPEAK_S = 600.0
"""第一次回答要先把模型读进显存."""


class _Version(BaseModel):
    version: str


class _Said(BaseModel):
    response: str


def _serve(path: Path, env: Mapping[str, str]) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [str(path), "serve"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
    )


class Ollama(ManagedProgram):
    name = OLLAMA.name
    program = OLLAMA
    service = True

    def __init__(self, context: Context, manager: LocalServiceManager) -> None:
        super().__init__(context)
        self._manager = manager

    @property
    def checks(self) -> bool:
        return self._managed()

    @property
    def updates(self) -> bool:
        return OLLAMA.supported and self._managed()

    def _managed(self) -> bool:
        return self.hot.llm.local_service.enabled

    def wanted(self) -> bool:
        return self._managed()

    async def probe(self) -> Probe:
        status = await self._manager.status()
        updated = await asyncio.to_thread(OLLAMA.updated_path, self.context.data_dir)
        previous = await asyncio.to_thread(self.previous)
        path = str(updated) if updated else self.hot.llm.local_service.command
        actions: list[DependencyAction] = []
        if self._managed() and status.local:
            actions = [DependencyAction.RESTART, DependencyAction.STOP] if status.running else [DependencyAction.START]
        if previous:
            actions.append(DependencyAction.ROLLBACK)
        detail = None
        if status.running and status.model_listed is False:
            detail = f"没有设置里的翻译模型 {status.model}"
        elif status.running:
            detail = f"翻译模型 {status.model}" + ("" if status.models else " (现在没有载入显存)")
        return Probe(
            state=DependencyState.RUNNING if status.running else DependencyState.STOPPED,
            version=status.version or await asyncio.to_thread(OLLAMA.updated, self.context.data_dir),
            path=path or None,
            size=await asyncio.to_thread(folder_size, updated.parent) if updated else None,
            detail=detail,
            previous=previous,
            actions=actions,
        )

    async def latest(self) -> Latest | None:
        asset = OLLAMA.asset().name if self.updates else None
        return await github_latest(self.context.fetch, OLLAMA.repo, asset)

    async def current(self) -> str | None:
        return (await self._manager.status()).version or await super().current()

    async def busy(self) -> str | None:
        running = (await self._manager.impact()).running
        return f"有 {running} 个任务正在用翻译, 等它们做完再更新或退回" if running else None

    async def trial(self, path: Path, report: Report) -> None:
        """在另一个端口启动新版, 确认能启动、看得到翻译模型. 不载入模型, 不影响正在运行的服务."""
        model = self.hot.llm.model
        async with self._serving(path) as origin, httpx2.AsyncClient(timeout=10, trust_env=False) as http:
            try:
                tags = parse_tag_names((await http.get(f"{origin}/api/tags")).json())
            except (httpx2.HTTPError, ValueError) as exc:
                raise TrialError(f"新版没有正常回答: {type(exc).__name__}") from None
        if model_in_list(model, tags) is False:
            raise TrialError(f"新版看不到翻译模型 {model}")
        report.step(f"新版能启动, 看得到翻译模型 {model}")

    @asynccontextmanager
    async def _serving(self, path: Path) -> AsyncGenerator[str]:
        settings = self.hot.llm.local_service
        origin = f"http://127.0.0.1:{free_port()}"
        # NOPRUNE: 两个版本共用模型文件夹, 试运行的这个不许清理里面的文件.
        env = os.environ | self._manager.start_env(settings) | {"OLLAMA_HOST": origin, "OLLAMA_NOPRUNE": "1"}
        try:
            process = await asyncio.to_thread(_serve, path, env)
        except OSError as exc:
            raise TrialError(f"新版起不来: {exc.strerror or type(exc).__name__}") from None
        try:
            await self._answers(process, origin)
            yield origin
        finally:
            process.kill()
            await asyncio.shield(asyncio.to_thread(process.wait))

    async def _answers(self, process: subprocess.Popen[bytes], origin: str) -> None:
        clock = asyncio.get_running_loop().time
        deadline = clock() + _START_S
        async with httpx2.AsyncClient(timeout=3, trust_env=False) as http:
            while clock() < deadline:
                if process.poll() is not None:
                    raise TrialError(f"新版一启动就退出了 (返回值 {process.returncode})")
                try:
                    _Version.model_validate_json((await http.get(f"{origin}/api/version")).content)
                except httpx2.HTTPError, ValidationError:
                    await asyncio.sleep(0.5)
                else:
                    return
        raise TrialError(f"新版启动 {_START_S:g} 秒后仍没有回答")

    async def activate(self, report: Report) -> None:
        """原来在运行就换新版重启, 再请翻译模型说一句话."""
        if not (await self._manager.status()).running:
            report.step("服务没有运行, 下次启动时用新版")
            return
        report.step("用新版重新启动服务")
        try:
            result = await self._manager.restart()
        except LocalServiceError as exc:
            raise TrialError(exc.message) from None
        if not result.ok:
            raise TrialError(result.message)
        report.step("请翻译模型说一句话")
        await self._speaks()

    async def _speaks(self) -> None:
        port = (await self._manager.status()).port
        body = {"model": self.hot.llm.model, "prompt": "こんにちは", "stream": False, "options": {"num_predict": 8}}
        try:
            async with httpx2.AsyncClient(timeout=_SPEAK_S, trust_env=False) as http:
                reply = await http.post(f"http://127.0.0.1:{port}/api/generate", json=body)
                reply.raise_for_status()
                _Said.model_validate_json(reply.content)
        except (httpx2.HTTPError, ValidationError) as exc:
            raise TrialError(f"新版的翻译模型没有正常回答: {type(exc).__name__}") from None

    async def restore(self, report: Report) -> None:
        if not (await self._manager.status()).running:
            return
        report.step("用原来的版本重新启动服务")
        await self._operate(DependencyAction.RESTART)

    async def act(self, action: DependencyAction, report: Report) -> None:
        if action in (DependencyAction.START, DependencyAction.STOP, DependencyAction.RESTART):
            report.step(await self._operate(action))
        else:
            await super().act(action, report)

    async def _operate(self, action: DependencyAction) -> str:
        manager = self._manager
        operation = {
            DependencyAction.START: manager.start,
            DependencyAction.STOP: manager.stop,
            DependencyAction.RESTART: manager.restart,
        }[action]
        try:
            result = await operation()
        except LocalServiceError as exc:
            raise DependencyError(exc.message) from None
        if not result.ok:
            raise DependencyError(result.message)
        return result.message

    def output(self) -> Path | None:
        return self._manager.log_file()
