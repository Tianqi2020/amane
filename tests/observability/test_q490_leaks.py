"""本机路径、用户目录与局域网地址不离开本机: 记录导出包与助理发给模型的工具结果 (Q490). 数据全是假的.

假值放在模块常量里, 断言只报类别名, 失败输出不带原值.
"""

from __future__ import annotations

import io
import json
import zipfile
from typing import TYPE_CHECKING

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from amane.agent.bridge import AgentRuntimeBridge
from amane.agent.cache import ResultCache
from amane.agent.executor import QueryExecutor
from amane.agent.runtime import build_agent
from amane.agent.sql import ReadonlySqlSandbox
from amane.agent.tools import AgentDeps
from amane.config.manager import AgentConfig
from amane.observability.export import build_record_zip
from amane.observability.recorder import task_dir_for

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository

_HOME = r"C:\Users\someone\Videos"
_DRIVE = r"Q:\shelf\a.mkv"
_LAN = "192.168.77.5"
_UNC = r"\\fakebox\films"
# 类别 -> 不该出现的片段 (JSON 转义与否都认得出)
_EXPORT_FRAGMENTS = {"用户目录": "someone", "盘符路径": "Q:", "局域网地址": _LAN, "UNC 主机": "fakebox"}
# 用例参数只带键名: 失败时 pytest 会打印参数值
_TARGETS = {"home": _HOME, "drive": _DRIVE}
_MODEL_FRAGMENTS = {"用户目录": "someone", "盘符路径": "Q:"}


def test_record_zip_carries_no_local_paths_or_lan_addresses(tmp_path: Path) -> None:
    root = task_dir_for(tmp_path, 7)
    root.mkdir(parents=True)
    (root / "manifest.json").write_text("{}", encoding="utf-8")
    settings = {"media_server": f"http://{_LAN}:8096", "share": _UNC}
    (root / "config.hot.json").write_text(json.dumps(settings), encoding="utf-8")
    (root / "task.log").write_text(json.dumps({"path": _HOME, "file": _DRIVE}) + "\n", encoding="utf-8")

    with zipfile.ZipFile(io.BytesIO(build_record_zip(tmp_path, 7))) as zf:
        packed = "".join(zf.read(name).decode("utf-8") for name in zf.namelist())

    assert "media_server" in packed
    leaked = [kind for kind, fragment in _EXPORT_FRAGMENTS.items() if fragment in packed]
    assert not leaked


@pytest.mark.parametrize("kind", list(_TARGETS))
@pytest.mark.asyncio
async def test_library_tool_result_reaches_the_model_without_local_paths(
    kind: str, tmp_path: Path, repo: Repository
) -> None:
    results: list[str] = []

    def model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        returned = [str(p.content) for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
        if not returned:
            return ModelResponse(parts=[ToolCallPart("create_library", {"path": _TARGETS[kind]})])
        results.extend(returned)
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
    agent = build_agent(AgentConfig(api_key="test-key"))
    assert agent is not None
    with agent.override(model=FunctionModel(model)):
        await agent.run("建一个媒体库", deps=deps)

    seen = "".join(results)
    assert "安全目录" in seen  # 工具确实跑了, 结果是带路径的拒绝说明
    leaked = [kind for kind, fragment in _MODEL_FRAGMENTS.items() if fragment in seen]
    assert not leaked
