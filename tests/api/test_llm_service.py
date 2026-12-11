"""/llm/service: 状态、启停、日志、影响面; 命令只来自配置, 请求体里的命令一律拒绝. 服务用 ``tests/fake_ollama.py`` 模拟."""

import asyncio
import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.db.models import TaskStatus, TaskType
from amane.llm.service_detect import Candidate, DetectResult, DetectSource
from amane.llm.service_process import listener_pid, terminate_tree

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

FAKE = Path(__file__).resolve().parents[1] / "fake_ollama.py"
# 虚拟环境里的 python.exe 只是启动器, 真正监听的是它背后的基础解释器: 配置里要写后者, 中止时才按完整路径核对得上.
PYTHON = os.path.realpath(getattr(sys, "_base_executable", sys.executable))


@pytest.fixture
def port() -> Iterator[int]:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        chosen = int(s.getsockname()[1])
    yield chosen
    pid = listener_pid(chosen)
    if pid is not None:
        terminate_tree(pid, force=True)
        deadline = time.monotonic() + 10
        while listener_pid(chosen) is not None and time.monotonic() < deadline:
            time.sleep(0.2)


def llm_patch(port: int, **service: object) -> dict[str, object]:
    return {
        "llm": {
            "enabled": True,
            "api_key": "k",
            "base_url": f"http://127.0.0.1:{port}/v1",
            "local_service": {
                "enabled": True,
                "command": PYTHON,
                "args": [str(FAKE), str(port)],
                "start_timeout": 30,
                **service,
            },
        }
    }


@pytest.mark.asyncio(loop_scope="function")
async def test_everything_is_refused_when_management_is_off(client: AsyncClient) -> None:
    status = (await client.get("llm/service")).json()
    assert status["enabled"] is False and status["warn_not_running"] is False
    for path in ("start", "stop", "restart"):
        resp = await client.post(f"llm/service/{path}")
        assert resp.status_code == 403, path
    assert (await client.get("llm/service/log")).status_code == 403  # 日志接口也不在关着时开放


@pytest.mark.asyncio(loop_scope="function")
async def test_remote_base_url_is_refused_with_clear_reason(client: AsyncClient) -> None:
    body = llm_patch(1)
    body["llm"]["base_url"] = "http://192.168.5.51:11434/v1"  # pyright: ignore[reportIndexIssue]
    assert (await client.patch("config", json=body)).status_code == 200
    status = (await client.get("llm/service")).json()
    assert status["local"] is False and status["running"] is False and status["warn_not_running"] is False
    resp = await client.post("llm/service/start")
    assert resp.status_code == 422 and "不在本机" in resp.json()["detail"]


@pytest.mark.asyncio(loop_scope="function")
async def test_enabling_without_command_is_a_config_error(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("amane.api.routes.config.detect_local_service", lambda _port: DetectResult())
    body = {"llm": {"base_url": "http://127.0.0.1:11434/v1", "local_service": {"enabled": True}}}
    resp = await client.patch("config", json=body)
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert detail == [{"field_path": "llm.local_service.command", "message": detail[0]["message"]}]
    assert "自动检测" in detail[0]["message"] and "Value error" not in detail[0]["message"]


@pytest.mark.asyncio(loop_scope="function")
async def test_enabling_without_command_fills_detected_executable(
    client: AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exe = tmp_path / "ollama.exe"
    exe.write_bytes(b"")
    found = DetectResult(candidates=[Candidate(path=str(exe), source=DetectSource.PATH, confirmed=True)])
    ports: list[int] = []

    def fake(port: int) -> DetectResult:
        ports.append(port)
        return found

    monkeypatch.setattr("amane.api.routes.config.detect_local_service", fake)
    body = {"llm": {"base_url": "http://127.0.0.1:11434/v1", "local_service": {"enabled": True}}}
    resp = await client.patch("config", json=body)
    assert resp.status_code == 200, resp.text
    assert resp.json()["llm"]["local_service"]["command"] == str(exe)
    assert ports == [11434]


@pytest.mark.asyncio(loop_scope="function")
async def test_unconfirmed_listener_is_never_auto_filled(
    client: AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = tmp_path / "nginx.exe"  # 11434 被别的程序占着
    other.write_bytes(b"")
    found = DetectResult(
        kind="ollama", candidates=[Candidate(path=str(other), source=DetectSource.LISTENING, running=True)]
    )
    monkeypatch.setattr("amane.api.routes.config.detect_local_service", lambda _port: found)
    body = {"llm": {"base_url": "http://127.0.0.1:11434/v1", "local_service": {"enabled": True}}}
    resp = await client.patch("config", json=body)
    assert resp.status_code == 422
    assert resp.json()["detail"][0]["field_path"] == "llm.local_service.command"
    assert (await client.get("config")).json()["llm"]["local_service"]["command"] == ""


@pytest.mark.asyncio(loop_scope="function")
async def test_detect_endpoint_is_read_only_and_handles_remote(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    exe = Path(sys.executable)
    result = DetectResult(
        kind="ollama", candidates=[Candidate(path=str(exe), source=DetectSource.PATH, confirmed=True)]
    )
    monkeypatch.setattr("amane.llm.local_service.detect_local_service", lambda _port: result)
    assert (await client.patch("config", json={"llm": {"base_url": "http://127.0.0.1:11434/v1"}})).status_code == 200
    body = (await client.get("llm/service/detect")).json()
    assert body["kind"] == "ollama" and body["candidates"][0]["source"] == "path"
    assert (await client.get("llm/service")).json()["enabled"] is False  # 探测不改配置
    assert (await client.patch("config", json={"llm": {"base_url": "http://192.168.5.51:11434/v1"}})).status_code == 200
    remote = (await client.get("llm/service/detect")).json()
    assert remote["candidates"] == [] and "不在本机" in remote["notes"][0]


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    "body",
    [{"command": "calc.exe"}, {"args": ["--evil"]}, {"env": {"A": "b"}}, {"anything": 1}],
)
async def test_request_body_cannot_carry_a_command(client: AsyncClient, port: int, body: dict[str, object]) -> None:
    assert (await client.patch("config", json=llm_patch(port))).status_code == 200
    for path in ("start", "stop", "restart"):
        resp = await client.post(f"llm/service/{path}", json=body)
        assert resp.status_code == 422, path
    assert listener_pid(port) is None  # 什么都没起


@pytest.mark.asyncio(loop_scope="function")
async def test_start_status_log_stop_roundtrip(client: AsyncClient, port: int) -> None:
    assert (await client.patch("config", json=llm_patch(port))).status_code == 200
    down = (await client.get("llm/service")).json()
    assert down["running"] is False and down["warn_not_running"] is True and down["process"] is None

    started = await client.post("llm/service/start", json={})
    assert started.status_code == 200
    body = started.json()
    assert body["ok"] is True and body["already_running"] is False
    assert body["status"]["running"] and body["status"]["version"] == "0.0.0-fake"
    assert body["status"]["warn_not_running"] is False
    assert body["status"]["process"]["pid"] == listener_pid(port)
    assert body["status"]["models"][0] == {
        "name": "fake-model:latest",
        "size_vram": 8_600_000_000,
        "expires_at": "2026-12-10T12:00:00+00:00",
    }

    again = (await client.post("llm/service/start")).json()
    assert again["ok"] and again["already_running"]

    log = (await client.get("llm/service/log", params={"lines": 10})).json()
    assert log["exists"] and log["lines"][0].startswith("=== amane 于 ")
    assert log["size"] > 0 and log["modified_at"]
    assert (await client.get("llm/service/log", params={"lines": 0})).status_code == 422

    stopped = (await client.post("llm/service/stop")).json()
    assert stopped["ok"] and stopped["status"]["running"] is False
    assert stopped["status"]["last_action"]["action"] == "stop"
    assert listener_pid(port) is None


@pytest.mark.asyncio(loop_scope="function")
async def test_stop_mismatch_is_409_and_leaves_process(client: AsyncClient, port: int, tmp_path: Path) -> None:
    proc = subprocess.Popen(
        [sys.executable, str(FAKE), str(port)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    try:
        deadline = time.monotonic() + 20
        while listener_pid(port) is None and time.monotonic() < deadline:
            await asyncio.sleep(0.2)
        patch = llm_patch(port, command=str(tmp_path / "ollama-not-python.exe"))
        assert (await client.patch("config", json=patch)).status_code == 200
        resp = await client.post("llm/service/stop")
        assert resp.status_code == 409 and "已拒绝中止" in resp.json()["detail"]
        assert listener_pid(port) is not None
    finally:
        terminate_tree(proc.pid, force=True)
        proc.wait(timeout=10)


@pytest.mark.asyncio(loop_scope="function")
async def test_impact_counts_only_llm_tasks(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    assert (await client.get("llm/service/impact")).json() == {"queued": 0, "running": 0}
    await repo.create_task(task_type=TaskType.SCRAPE, payload={"number": "ABC-001"})
    await repo.create_task(task_type=TaskType.SCRAPE, payload={"number": "ABC-002"})
    claimed = await repo.claim_next_task()
    assert claimed is not None and claimed.status is TaskStatus.RUNNING
    # 不会用 LLM 的类型不计.
    await repo.create_task(task_type=TaskType.UPSCALE, payload={})
    await repo.create_task(task_type=TaskType.CLEANUP, payload={})
    assert (await client.get("llm/service/impact")).json() == {"queued": 1, "running": 1}
