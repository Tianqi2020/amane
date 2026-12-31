"""改数据或外部操作的接口, 事后在日志里要查得到改了什么 (Q491)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from structlog.testing import capture_logs

from amane.cloud115.transfer.check import TransferCheck
from amane.db.online_check_models import OnlineCheck
from amane.handlers import backfill_run
from amane.handlers.online_check import MAX_ATTEMPTS, retry_stopped_checks
from amane.media.placeholder_auto import undo_rule
from amane.media.resource_store import META_PLACEHOLDER


def test_starting_and_stopping_backfill_is_logged(tmp_path: Path) -> None:
    backfill_run.configure(tmp_path)
    try:
        with capture_logs() as logs:
            backfill_run.start(50)
            backfill_run.stop()
    finally:
        backfill_run.configure(None)
    assert [(r["event"], r["daily_share"], r["was_running"]) for r in logs] == [
        ("online backfill started", 50, False),
        ("online backfill stopped", 50, True),
    ]


@dataclass
class _Checks:
    rows: dict[int, OnlineCheck]

    async def online_checks(self) -> dict[int, OnlineCheck]:
        return self.rows

    async def save_online_checks(self, _rows: list[OnlineCheck]) -> None:
        return None


@pytest.mark.asyncio
async def test_clearing_attempts_logs_the_old_counts() -> None:
    checks = _Checks({7: OnlineCheck(metadata_id=7, attempts=MAX_ATTEMPTS, checked_at=None)})
    with capture_logs() as logs:
        assert await retry_stopped_checks(checks) == 1  # type: ignore[arg-type]
    [line] = [r for r in logs if r["event"] == "online check attempts cleared"]
    assert line["previous"] == [f"7:{MAX_ATTEMPTS}"]


@dataclass
class _Row:
    url: str
    meta: dict[str, Any]


@dataclass
class _Ledger:
    def revert_auto(self, _rule: str, _only: set[str] | None = None) -> list[str]:
        return ["ab" * 32]


@dataclass
class _Resources:
    rows: list[_Row]
    ledger: _Ledger = field(default_factory=_Ledger)

    async def list_all(self) -> list[_Row]:
        return self.rows

    async def patch_meta(self, _url: str, *, remove: list[str]) -> bool:
        return bool(remove)


@pytest.mark.asyncio
async def test_undoing_an_auto_rule_logs_what_changed() -> None:
    rows = [_Row("https://example.invalid/a.jpg", {META_PLACEHOLDER: {"by": "auto:shared_url"}})]
    with capture_logs() as logs:
        assert await undo_rule(_Resources(rows), "shared_url") == (1, 1)  # type: ignore[arg-type]
    marks = next(r for r in logs if r["event"] == "placeholder marks removed")
    undone = next(r for r in logs if r["event"] == "placeholder auto rule undone")
    assert marks["urls"] == ["https://example.invalid/a.jpg"]
    assert (undone["rule"], undone["sha256"], undone["unmarked_rows"]) == ("shared_url", ["ab" * 32], 1)


def test_each_transfer_check_step_is_logged(tmp_path: Path) -> None:
    check = TransferCheck(None, None, None, root="r", workdir=tmp_path, oss=object())  # type: ignore[arg-type]
    with capture_logs() as logs:
        check._record("准备", True)
        check._record("清理", False, "115 报错")
    assert [(r["step"], r["ok"], r["log_level"], r["detail"]) for r in logs] == [
        ("准备", True, "info", ""),
        ("清理", False, "warning", "115 报错"),
    ]
