"""助理会话存储的内存逐出: ``history_ttl_s`` 超时清除, ``history_max_sessions`` 按最久未用逐出, 重建后新值生效."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from amane.agent import AgentService, ResultCache
from amane.config import AgentConfig


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _service(tmp_path: Path, clock: _Clock, **config: int) -> AgentService:
    return AgentService(
        db_path=tmp_path / "amane.db",
        data_dir=tmp_path,
        repo=MagicMock(),
        cache=ResultCache(),
        config=AgentConfig.model_validate(config),
        clock=clock,
    )


def _cached(service: AgentService) -> list[int]:
    return list(service._stores)


def test_lru_evicts_least_recently_used_beyond_limit(tmp_path: Path) -> None:
    clock = _Clock()
    service = _service(tmp_path, clock, history_max_sessions=2)
    for session_id in (1, 2):
        service.store_for(session_id)
    service.store_for(1)  # 使 2 成为最久未用
    service.store_for(3)
    assert _cached(service) == [1, 3]


def test_ttl_evicts_idle_sessions_only_after_expiry(tmp_path: Path) -> None:
    clock = _Clock()
    service = _service(tmp_path, clock, history_ttl_s=60)
    service.store_for(1)
    clock.now += 61
    service.store_for(2)
    assert _cached(service) == [2]

    clock.now += 60  # 恰好到期不算超时
    service.store_for(3)
    assert _cached(service) == [2, 3]


def test_evicted_store_reloads_from_disk(tmp_path: Path) -> None:
    clock = _Clock()
    service = _service(tmp_path, clock, history_max_sessions=1)
    service.store_for(1).write_meta({"title": "kept"})
    service.store_for(2)
    assert _cached(service) == [2]
    assert service.store_for(1).read_meta() == {"title": "kept"}


@pytest.mark.parametrize("busy", ["running", "reserved"])
def test_busy_sessions_are_never_evicted(tmp_path: Path, busy: str) -> None:
    clock = _Clock()
    service = _service(tmp_path, clock, history_max_sessions=1, history_ttl_s=60)
    store = service.store_for(1)
    if busy == "running":
        store.set_turn_running(True)
    else:
        assert service.try_begin_turn(1)
    clock.now += 3600
    service.store_for(2)
    service.store_for(3)
    assert service.store_for(1) is store
    assert 1 in _cached(service)


def test_rebuild_applies_new_limits_immediately(tmp_path: Path) -> None:
    clock = _Clock()
    service = _service(tmp_path, clock, history_max_sessions=5, history_ttl_s=3600)
    for session_id in (1, 2, 3):
        service.store_for(session_id)
    assert _cached(service) == [1, 2, 3]

    service.rebuild(AgentConfig(history_max_sessions=1))
    assert _cached(service) == [3]

    clock.now += 100
    service.rebuild(AgentConfig(history_max_sessions=1, history_ttl_s=60))
    assert _cached(service) == []

    service.store_for(4)
    assert service.config.history_ttl_s == 60
