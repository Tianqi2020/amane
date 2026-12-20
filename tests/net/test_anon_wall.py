"""匿名登录墙暂停: 没配登录 Cookie 的站在搜索页连续撞墙到阈值就暂停整站, 冷却后探测恢复."""

from __future__ import annotations

import pytest
from structlog.testing import capture_logs

from amane.crawlers.base import anon_site, guard_site_access, login_wall_error, note_login_failure, note_search_page_ok
from amane.net.anon_wall import ANON_WALL_DETAIL, SKIP_DETAILS_ALL, AnonWallRegistry, anon_walls
from amane.net.errors import FailureReason, SourceError


class _Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


def _registry(threshold: int = 3, cooldown: int = 30) -> tuple[AnonWallRegistry, _Clock]:
    clock = _Clock()
    return AnonWallRegistry(threshold=threshold, cooldown_minutes=cooldown, clock=clock), clock


def test_pauses_after_consecutive_walls_and_reports_status() -> None:
    reg, clock = _registry()
    assert [reg.note_wall("javdb") for _ in range(3)] == [False, False, True]
    assert reg.gate("javdb") == ANON_WALL_DETAIL
    (status,) = reg.status()
    assert status.paused and status.reason == "anonymous_login_wall"
    assert status.since == clock.now and status.until == clock.now + 30 * 60 and status.pauses == 1


def test_a_normal_search_page_resets_the_streak() -> None:
    reg, _ = _registry()
    reg.note_wall("javdb")
    reg.note_wall("javdb")
    reg.note_clear("javdb")
    assert reg.note_wall("javdb") is False
    assert reg.gate("javdb") is None


def test_cooldown_expiry_lets_one_probe_through_and_a_wall_repauses_at_once() -> None:
    reg, clock = _registry()
    for _ in range(3):
        reg.note_wall("javdb")
    clock.now += 31 * 60
    assert reg.gate("javdb") is None  # 探测
    assert reg.gate("javdb") == ANON_WALL_DETAIL  # 探测在途, 其余继续拦
    assert reg.note_wall("javdb") is True  # 探测撞墙: 马上重新暂停
    assert reg.gate("javdb") == ANON_WALL_DETAIL
    clock.now += 31 * 60
    assert reg.gate("javdb") is None
    reg.note_clear("javdb")
    assert reg.gate("javdb") is None and not reg.status()[0].paused


def test_probe_without_verdict_frees_the_probe_slot() -> None:
    reg, clock = _registry()
    for _ in range(3):
        reg.note_wall("javdb")
    clock.now += 31 * 60
    assert reg.gate("javdb") is None
    reg.end_probe("javdb")
    assert reg.gate("javdb") is None


def test_threshold_and_cooldown_are_configurable() -> None:
    reg, clock = _registry()
    reg.configure(2, 5)
    assert [reg.note_wall("s") for _ in range(2)] == [False, True]
    assert reg.status()[0].until == clock.now + 5 * 60 and reg.status()[0].threshold == 2


def test_skip_details_include_the_wall_pause() -> None:
    assert ANON_WALL_DETAIL in SKIP_DETAILS_ALL and "circuit_open" in SKIP_DETAILS_ALL


class _Client:
    def __init__(self, name: str | None, anonymous: bool) -> None:
        self.source_name = name
        self._anonymous = anonymous
        self.tripped = 0

    def is_anonymous(self) -> bool:
        return self._anonymous

    def access_gate(self) -> tuple[str | None, bool]:
        return None, False

    def trip_login_circuit(self, *a: object, **k: object) -> None:
        self.tripped += 1


@pytest.fixture(autouse=True)
def _fresh_registry():
    anon_walls().reset()
    anon_walls().configure(3, 30)
    yield
    anon_walls().reset()


def test_search_walls_pause_an_anonymous_site_and_gate_blocks_requests() -> None:
    client = _Client("javdb", True)
    with capture_logs() as logs:
        for _ in range(3):
            note_login_failure(client, login_wall_error(url="u", detail="d", page="search"))  # type: ignore[arg-type]
    assert [r for r in logs if r["event"] == "site paused: anonymous login wall"]
    with pytest.raises(SourceError) as info:
        guard_site_access(client, "https://x/")  # type: ignore[arg-type]
    assert info.value.reason is FailureReason.LOGIN_REQUIRED and info.value.detail == ANON_WALL_DETAIL


def test_detail_page_walls_are_not_counted() -> None:
    client = _Client("javdb", True)
    for _ in range(10):
        note_login_failure(client, login_wall_error(url="u", detail="d", page="detail"))  # type: ignore[arg-type]
    assert guard_site_access(client, "https://x/") is False  # type: ignore[arg-type]
    assert anon_walls().status() == []


def test_sites_with_login_cookies_are_left_to_the_login_circuit() -> None:
    client = _Client("javdb", False)
    assert anon_site(client) is None  # type: ignore[arg-type]
    note_login_failure(client, login_wall_error(url="u", detail="d", page="search"))  # type: ignore[arg-type]
    assert client.tripped == 1 and anon_walls().status() == []


def test_note_search_page_ok_clears_the_streak() -> None:
    client = _Client("javdb", True)
    for _ in range(2):
        note_login_failure(client, login_wall_error(url="u", detail="d", page="search"))  # type: ignore[arg-type]
    note_search_page_ok(client)  # type: ignore[arg-type]
    note_login_failure(client, login_wall_error(url="u", detail="d", page="search"))  # type: ignore[arg-type]
    assert guard_site_access(client, "https://x/") is False  # type: ignore[arg-type]
