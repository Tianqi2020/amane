"""助理工具结果里的本机路径与局域网地址不发给模型; 模型带回的占位符在本机还原 (路径都是假的)."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic_ai import Agent, RunContext
from pydantic_ai.messages import ModelMessage, ModelMessagesTypeAdapter, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.toolsets import FunctionToolset

from amane.agent.bridge import AgentRuntimeBridge
from amane.agent.cache import ResultCache
from amane.agent.executor import QueryExecutor
from amane.agent.path_mask import PathMaskCapability
from amane.agent.sql import ReadonlySqlSandbox
from amane.agent.tools import AgentDeps
from amane.db.repository import Repository

_SECRETS = ("fakeuser", "FAKEHOST", "192.168.77.5", "Q:\\", "films")


@pytest.mark.parametrize(
    "text",
    [
        r"C:\Users\fakeuser",
        r"failed: C:\Users\fakeuser\a.mp4",
        r"\\FAKEHOST\share\dir\a.mp4",
        '{"path": "Q:\\\\films\\\\a.mp4"}',
        "http://192.168.77.5:8096/x",
        "/home/fakeuser/a.mp4",
    ],
)
def test_mask_hides_local_details_and_restores_them(text: str) -> None:
    mask = PathMaskCapability()
    masked = mask.mask(text, [])
    assert not [s for s in _SECRETS if s in masked], masked
    assert mask.unmask(masked) == text


def test_mask_leaves_web_urls_alone() -> None:
    text = "https://example.com/home/page 与相对路径 a/b.mp4"
    assert PathMaskCapability().mask(text, []) == text


@pytest.mark.asyncio
async def test_model_sees_library_relative_paths_and_tools_get_real_ones(tmp_path: Path, repo: Repository) -> None:
    root = str(tmp_path / "films")
    library = await repo.create_library(name="films-lib", path=root)
    film = str(tmp_path / "films" / "sub" / "a.mp4")
    received: list[str] = []
    seen: list[str] = []

    toolset: FunctionToolset[AgentDeps] = FunctionToolset()

    @toolset.tool
    def locate(ctx: RunContext[AgentDeps]) -> dict[str, list[str]]:
        return {"files": [film]}

    @toolset.tool
    def open_file(ctx: RunContext[AgentDeps], path: str) -> str:
        received.append(path)
        return f"opened {path}"

    def model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen.append(ModelMessagesTypeAdapter.dump_json(messages).decode())
        if len(seen) == 1:
            return ModelResponse(parts=[ToolCallPart("locate", {})])
        if len(seen) == 2:
            masked = f"[lib:{library.id}]{film[len(root) :]}"
            return ModelResponse(parts=[ToolCallPart("open_file", {"path": masked})])
        return ModelResponse(parts=[TextPart("好了")])

    db = tmp_path / "ops.db"
    db.touch()
    deps = AgentDeps(
        repo=repo,
        executor=QueryExecutor(ReadonlySqlSandbox(db), ResultCache(ttl_s=60, max_entries=8)),
        session_id=None,
        sql_timeout_ms=2000,
        bridge=AgentRuntimeBridge(safe_dirs=[tmp_path.resolve()]),
    )
    agent = Agent(FunctionModel(model), deps_type=AgentDeps, toolsets=[toolset], capabilities=[PathMaskCapability()])
    await agent.run("看看", deps=deps)

    assert received == [film]
    assert f"[lib:{library.id}]" in seen[-1]
    assert tmp_path.name not in "".join(seen)
