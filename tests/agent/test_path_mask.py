"""助理工具结果里的本机路径与局域网地址不发给模型; 模型带回的占位符在本机还原 (路径都是假的)."""

from __future__ import annotations

import hashlib
import warnings
from pathlib import Path

import pytest
from pydantic_ai import Agent, ModelRetry, RunContext, ToolFailed
from pydantic_ai import messages as pydantic_messages
from pydantic_ai.messages import (
    ModelMessage,
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    RetryFeedbackCause,
    RetryFeedbackPart,
    RetryInfo,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.toolsets import FunctionToolset

from amane.agent.bridge import AgentRuntimeBridge
from amane.agent.cache import ResultCache
from amane.agent.executor import QueryExecutor
from amane.agent.path_mask import PathMaskCapability
from amane.agent.sql import ReadonlySqlSandbox
from amane.agent.tools import AgentDeps
from amane.db.repository import Repository
from amane.utils import lan_hosts

_SECRETS = ("fakeuser", "FAKEHOST", "192.168.77.5", "Q:\\", "films")


@pytest.mark.parametrize(
    "text",
    [
        r"C:\Users\fakeuser",
        r"c:\users\fakeuser",
        r"D:\fakeuser",
        r"\\FAKEHOST\Users\fakeuser",
        "C%3A%5CUsers%5Cfakeuser%5Ca.mp4",
        r"failed: C:\Users\fakeuser\a.mp4",
        r"\\FAKEHOST\share\dir\a.mp4",
        '{"path": "Q:\\\\films\\\\a.mp4"}',
        "http://192.168.77.5:8096/x",
        "/home/fakeuser/a.mp4",
    ],
)
def test_mask_hides_local_details_and_restores_them(text: str) -> None:
    mask = PathMaskCapability(words=["fakeuser"])
    masked = mask.mask(text)
    assert not [s for s in _SECRETS if s in masked], masked
    assert mask.unmask(masked) == text


def test_mask_leaves_web_urls_alone() -> None:
    text = "https://example.com/home/page 与相对路径 a/b.mp4"
    assert PathMaskCapability(words=[]).mask(text) == text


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
    result = await agent.run("看看", deps=deps)

    assert received == [film]
    assert "films" in ModelMessagesTypeAdapter.dump_json(result.all_messages()).decode()  # 存下的历史保留真实值
    assert f"[lib:{library.id}]" in seen[-1]
    assert tmp_path.name not in "".join(seen)


def _deps(tmp_path: Path, repo: Repository) -> AgentDeps:
    db = tmp_path / "ops2.db"
    db.touch()
    return AgentDeps(
        repo=repo,
        executor=QueryExecutor(ReadonlySqlSandbox(db), ResultCache(ttl_s=60, max_entries=8)),
        session_id=None,
        sql_timeout_ms=2000,
    )


@pytest.mark.parametrize(
    ("text", "hidden"),
    [
        ("http://nasbox.local:8096/web", "nasbox"),
        ("100.101.102.103", "100.101"),
        ("169.254.3.4", "169.254"),
        ("fd12:3456:789a::5", "fd12"),
        ("fe80::1c2d:3e4f", "fe80"),
        ("substr 之后只剩 fakeuser 这一段", "fakeuser"),
    ],
)
def test_mask_hides_host_names_and_other_lan_ranges(text: str, hidden: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lan_hosts, "_hosts", frozenset({"nasbox.local"}))
    mask = PathMaskCapability(words=["fakeuser"])
    masked = mask.mask(text)
    assert hidden not in masked, masked
    assert mask.unmask(masked) == text


def test_two_paths_on_one_line_stay_two_placeholders() -> None:
    masked = PathMaskCapability(words=[]).mask(r"saved to D:\Data\a b\c.mp4, and E:\x\y.txt done")
    assert "c.mp4, and " in masked and masked.endswith("y.txt done"), masked


def test_placeholders_depend_on_a_secret_key(tmp_path: Path) -> None:
    address = "192.168.77.5"
    first = PathMaskCapability(tmp_path / "a.key", words=[]).mask(address)
    assert first == PathMaskCapability(tmp_path / "a.key", words=[]).mask(address)  # 重启后不变
    assert first != PathMaskCapability(tmp_path / "b.key", words=[]).mask(address)
    assert hashlib.sha256(address.encode()).hexdigest()[:8] not in first


@pytest.mark.parametrize("error", [ModelRetry, ToolFailed])
@pytest.mark.asyncio
async def test_tool_errors_are_masked_before_reaching_the_model(
    error: type[Exception], tmp_path: Path, repo: Repository
) -> None:
    seen: list[str] = []
    toolset: FunctionToolset[AgentDeps] = FunctionToolset()

    @toolset.tool
    def locate(ctx: RunContext[AgentDeps]) -> str:
        if len(seen) == 1:
            raise error(r"cannot open C:\Users\fakeuser\a.mp4")
        return "ok"

    def model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen.append(ModelMessagesTypeAdapter.dump_json(messages).decode())
        return ModelResponse(parts=[ToolCallPart("locate", {}) if len(seen) == 1 else TextPart("好了")])

    agent = Agent(
        FunctionModel(model), deps_type=AgentDeps, toolsets=[toolset], capabilities=[PathMaskCapability(words=[])]
    )
    await agent.run("看看", deps=_deps(tmp_path, repo))
    assert "cannot open" in seen[-1]
    assert "fakeuser" not in "".join(seen)


@pytest.mark.asyncio
async def test_a_new_instance_restores_library_roots_and_refuses_unknown_placeholders(
    tmp_path: Path, repo: Repository
) -> None:
    library = await repo.create_library(name="lib", path=str(tmp_path / "films"))
    received: list[str] = []
    toolset: FunctionToolset[AgentDeps] = FunctionToolset()

    @toolset.tool
    def open_file(ctx: RunContext[AgentDeps], path: str) -> str:
        received.append(path)
        return "ok"

    calls = iter([f"[lib:{library.id}]/a.mp4", "[dir:0123456789ab]/b.mp4"])

    def model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        path = next(calls, None)
        return ModelResponse(parts=[ToolCallPart("open_file", {"path": path}) if path else TextPart("好了")])

    agent = Agent(
        FunctionModel(model), deps_type=AgentDeps, toolsets=[toolset], capabilities=[PathMaskCapability(words=[])]
    )
    result = await agent.run("看看", deps=_deps(tmp_path, repo))
    assert received == [str(tmp_path / "films") + "/a.mp4"]
    assert "can no longer be resolved" in ModelMessagesTypeAdapter.dump_json(result.all_messages()).decode()


def test_every_kind_of_retry_is_masked() -> None:
    """不对应工具调用的反馈、重试的工具结果、内存里残留的旧类型实例都要遮蔽."""
    path = r"cannot open C:\Users\fakeuser\a.mp4"
    legacy = getattr(pydantic_messages, "RetryPromptPart")  # noqa: B009  已弃用, 不直接引用
    with pytest.warns(Warning, match="deprecated"):
        old = legacy(path)
    parts = [
        RetryFeedbackPart(path, retry=RetryInfo[RetryFeedbackCause](cause="model_retry")),
        ToolReturnPart("locate", path, "call-1", outcome="retried"),
        old,
    ]
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message=".*deprecated")  # replace 旧实例会再告警一次
        masked = PathMaskCapability(words=[]).mask_messages([ModelRequest(parts=parts)], [])
    assert [p.part_kind for p in masked[0].parts] == [p.part_kind for p in parts]
    assert all("fakeuser" not in str(getattr(p, "content")) for p in masked[0].parts)  # noqa: B009


def test_old_history_is_masked_without_touching_the_stored_messages() -> None:
    stored: list[ModelMessage] = [
        ModelRequest(parts=[ToolReturnPart("locate", {"path": r"C:\Users\fakeuser\a.mp4"}, tool_call_id="1")]),
        ModelResponse(parts=[TextPart(r"在 C:\Users\fakeuser"), ToolCallPart("open", {"path": r"D:\fakeuser\x"})]),
    ]
    before = ModelMessagesTypeAdapter.dump_json(stored)
    masked = PathMaskCapability(words=["fakeuser"]).mask_messages(stored, [])
    assert b"fakeuser" not in ModelMessagesTypeAdapter.dump_json(masked)
    assert ModelMessagesTypeAdapter.dump_json(stored) == before


@pytest.mark.parametrize(
    ("text", "hidden"),
    [
        ("connect to 192.168.1.20.", "192.168.1.20"),
        ("gateway fe80:: up", "fe80::"),
        ("http://nasbox:8096/web", "nasbox"),
    ],
)
def test_mask_hides_addresses_at_the_edge_and_unregistered_hosts(text: str, hidden: str) -> None:
    mask = PathMaskCapability(words=[])
    masked = mask.mask(text)
    assert hidden not in masked
    assert mask.unmask(masked) == text
