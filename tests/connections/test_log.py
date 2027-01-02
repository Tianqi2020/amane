"""连接观察记录: 页面观察的去抖、最近几次、落盘与读回."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest

from amane.connections.log import (
    HISTORY_GAP_S,
    HISTORY_LEN,
    KEY_INVALID,
    LOGGED_IN,
    LOGGED_OUT,
    TRIGGER_MANUAL,
    TRIGGER_PAGE,
    TRIGGER_REQUEST,
    UNKNOWN,
    ConnectionLog,
    note_key_failure,
)


def test_page_observations_are_debounced_but_changes_are_recorded() -> None:
    log = ConnectionLog()
    for i in range(20):
        log.observe("s", TRIGGER_PAGE, LOGGED_IN, "m", at=1000.0 + i)
    assert len(log.history("s")) == 1
    log.observe("s", TRIGGER_PAGE, LOGGED_OUT, "x", at=1100.0)
    assert [o.state for o in log.history("s")] == [LOGGED_OUT, LOGGED_IN]
    log.observe("s", TRIGGER_PAGE, LOGGED_OUT, "x", at=1100.0 + HISTORY_GAP_S)
    assert len(log.history("s")) == 3
    assert log.latest("s") is not None and log.latest("s").state == LOGGED_OUT  # type: ignore[union-attr]
    assert log.last_ok_at("s") == 1019.0


def test_manual_checks_always_recorded_and_capped() -> None:
    log = ConnectionLog()
    for i in range(HISTORY_LEN + 3):
        log.observe("s", TRIGGER_MANUAL, LOGGED_IN, at=2000.0 + i)
    assert len(log.history("s")) == HISTORY_LEN
    assert log.history("s")[0].at == 2000.0 + HISTORY_LEN + 2


def test_persist_and_reload(tmp_path: Path) -> None:
    log = ConnectionLog()
    log.bind(tmp_path)
    log.observe("s", TRIGGER_MANUAL, LOGGED_IN, "marker", at=3000.0)
    log.note_cookie_present("s")
    again = ConnectionLog()
    again.bind(tmp_path)
    assert again.had_cookie("s")
    assert again.last_ok_at("s") == 3000.0
    assert [o.detail for o in again.history("s")] == ["marker"]
    assert "cookie" not in (tmp_path / "connection-status.json").read_text(encoding="utf-8").lower().replace(
        "had_cookie", ""
    )


def test_bad_state_file_is_ignored(tmp_path: Path) -> None:
    (tmp_path / "connection-status.json").write_text("{not json", encoding="utf-8")
    log = ConnectionLog()
    log.bind(tmp_path)
    assert log.latest("s") is None


if TYPE_CHECKING:
    from amane.net.errors import SourceError


class _Exc:
    def __init__(self, status: int | None) -> None:
        self.http_status = status


def test_key_failure_only_counts_auth_rejections() -> None:
    from amane.connections.log import connection_log

    log = connection_log()
    log.reset()
    try:
        note_key_failure("stashdb", cast("SourceError", _Exc(500)))
        note_key_failure("stashdb", cast("SourceError", _Exc(None)))
        assert log.latest("stashdb") is None
        note_key_failure("stashdb", cast("SourceError", _Exc(401)))
        latest = log.latest("stashdb")
        assert latest is not None and (latest.state, latest.trigger) == (KEY_INVALID, TRIGGER_REQUEST)
    finally:
        log.reset()


@pytest.mark.parametrize(("state", "kept"), [(LOGGED_OUT, False), (UNKNOWN, True), (KEY_INVALID, True)])
def test_new_cookie_only_forgets_a_logged_out_observation(state: str, kept: bool) -> None:
    """(fork) Q509 复核建议."""
    log = ConnectionLog()
    log.observe("s", TRIGGER_PAGE, state, "x", at=1000.0)
    log.forget_failure("s")
    assert (log.latest("s") is not None) is kept
