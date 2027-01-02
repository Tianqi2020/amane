"""(fork, Q619) 磁盘快满的提醒要按自动清理开没开来说."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.app import backup_janitor
from amane.app.alerts import AlertBoard
from amane.config import ConfigManager, HotSettings
from amane.config.manager import ColdSettings

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup", [True, False], ids=["开着", "关着"])
async def test_disk_alert_says_whether_cleanup_is_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cleanup: bool
) -> None:
    monkeypatch.setattr(backup_janitor.backup_trash, "free_bytes", lambda _path: 1)
    config = ConfigManager(cold=ColdSettings(data_dir=tmp_path), hot=HotSettings())
    config.hot.backup.auto_cleanup = cleanup
    alerts = AlertBoard()

    await backup_janitor.report_backup_disk(config, alerts)

    [alert] = alerts.items()
    assert alert.params.get("cleanup") == ("on" if cleanup else "off")
