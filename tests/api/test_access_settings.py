"""(fork, Q501 / Q505) 设置 ``access.*`` 里界面凭据与无人模式的各项: 改值后行为跟着变."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from amane.api.access_generation import AccessGeneration
from amane.api.host_check import host_allowed
from amane.api.routes.unattended import enable_unattended
from amane.api.ui_session import PairingError, UiSessionService
from amane.config.manager import AccessConfig

if TYPE_CHECKING:
    from amane.db.repository import Repository

_START = datetime(2026, 1, 1, tzinfo=UTC)


class _Clock:
    def __init__(self) -> None:
        self.seconds = 0.0

    def now(self) -> datetime:
        return _START + timedelta(seconds=self.seconds)

    def monotonic(self) -> float:
        return self.seconds


def _service(repo: Repository, tmp_path: Path, **values: int) -> tuple[UiSessionService, _Clock]:
    clock = _Clock()
    settings = AccessConfig.model_validate(values)
    generation = AccessGeneration(repo, tmp_path)
    service = UiSessionService(
        repo, lambda: settings, tmp_path, generation=generation, now=clock.now, monotonic=clock.monotonic
    )
    return service, clock


def test_allowed_hosts() -> None:
    def allowed(hosts: list[str]) -> bool:
        hot = SimpleNamespace(access=AccessConfig(allowed_hosts=hosts))
        cold = SimpleNamespace(allowed_hosts=[], trusted_origins=[], cors_origins=[])
        return host_allowed("media.example.test:8000", SimpleNamespace(hot=hot, cold=cold))  # type: ignore[arg-type]

    assert not allowed([])
    assert allowed(["media.example.test"])


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("days", [1, 90])
async def test_session_lifetime(repo: Repository, tmp_path: Path, days: int) -> None:
    service, _ = _service(repo, tmp_path, ui_session_days=days)
    _, row = await service.issue(label="a", via="test")
    assert row.expires_at - row.issued_at == timedelta(days=days)


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("limit", [1, 3])
async def test_session_count(repo: Repository, tmp_path: Path, limit: int) -> None:
    service, clock = _service(repo, tmp_path, ui_session_max=limit)
    for index in range(4):
        clock.seconds = index * 1000
        await service.issue(label=str(index), via="test")
    assert len(service.list_sessions()) == limit


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(("seconds", "works"), [(30, False), (900, True)])
async def test_launch_nonce_lifetime(repo: Repository, tmp_path: Path, seconds: int, works: bool) -> None:
    service, clock = _service(repo, tmp_path, ui_launch_nonce_seconds=seconds)
    nonce = service.new_nonce()
    clock.seconds = 60
    if works:
        await service.redeem(nonce, label="a", client=None)
    else:
        with pytest.raises(PairingError):
            await service.redeem(nonce, label="a", client=None)


@pytest.mark.parametrize(("interval", "works"), [(1, True), (600, False)])
def test_launch_interval(repo: Repository, tmp_path: Path, interval: int, works: bool) -> None:
    service, clock = _service(repo, tmp_path, ui_launch_interval_seconds=interval)
    service.new_nonce()
    clock.seconds = 5
    if works:
        service.new_nonce()
    else:
        with pytest.raises(PairingError):
            service.new_nonce()


@pytest.mark.parametrize(("minutes", "left"), [(1, 60), (30, 1800)])
def test_pair_request_lifetime(repo: Repository, tmp_path: Path, minutes: int, left: int) -> None:
    service, _ = _service(repo, tmp_path, ui_pair_request_minutes=minutes)
    _, request = service.create_request(label="a", client=None)
    assert service.request_seconds_left(request) == left


@pytest.mark.parametrize("limit", [1, 4])
def test_pending_limit(repo: Repository, tmp_path: Path, limit: int) -> None:
    service, _ = _service(repo, tmp_path, ui_pending_limit=limit)
    for _ in range(limit):
        service.create_request(label="a", client=None)
    with pytest.raises(PairingError):
        service.create_request(label="a", client=None)


def _wrong_codes(service: UiSessionService, count: int) -> list[int]:
    statuses = []
    for _ in range(count):
        with pytest.raises(PairingError) as error:
            service.approve("abcdef", 1)
        statuses.append(error.value.status)
    return statuses


@pytest.mark.parametrize("limit", [3, 5])
def test_approve_failure_limit(repo: Repository, tmp_path: Path, limit: int) -> None:
    service, _ = _service(repo, tmp_path, ui_approve_max_failures=limit)
    assert _wrong_codes(service, limit + 1) == [404] * limit + [429]


@pytest.mark.parametrize(("minutes", "status"), [(1, 404), (30, 429)])
def test_approve_lock_time(repo: Repository, tmp_path: Path, minutes: int, status: int) -> None:
    service, clock = _service(repo, tmp_path, ui_approve_max_failures=3, ui_approve_lock_minutes=minutes)
    _wrong_codes(service, 3)
    clock.seconds = 120
    assert _wrong_codes(service, 1) == [status]


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("hours", [2, 48])
async def test_unattended_default_hours(monkeypatch: pytest.MonkeyPatch, hours: int) -> None:
    asked: list[int | None] = []

    async def enable(value: int | None, **_: object) -> None:
        asked.append(value)

    monkeypatch.setattr("amane.api.routes.unattended.ui_verdict", lambda _: SimpleNamespace(session_id=None))

    async def settle(_: int | None) -> None:
        return

    runtime = SimpleNamespace(
        unattended=SimpleNamespace(enable=enable, current=lambda: None), ui_sessions=SimpleNamespace(settle=settle)
    )
    config = SimpleNamespace(hot=SimpleNamespace(access=AccessConfig(unattended_default_hours=hours)))
    request = SimpleNamespace(duration_hours=None)
    state = await enable_unattended(None, runtime, config, request)  # type: ignore[arg-type]
    assert (asked, state.default_hours) == ([hours], hours)
