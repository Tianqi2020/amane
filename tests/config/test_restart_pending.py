"""(fork) 改了但要重启才生效的设置 (用户 2026-12-17: 要有提醒, 问是否重启)."""

from amane.config.manager import HotSettings
from amane.config.restart_pending import pending_restart, restart_paths


def test_restart_paths_cover_marked_fields() -> None:
    paths = restart_paths(HotSettings)
    assert "watcher.use_polling" in paths
    assert "watcher.poll_interval_seconds" in paths
    assert "worker.concurrency" not in paths


def test_same_object_is_empty() -> None:
    hot = HotSettings()
    assert pending_restart(hot, hot) == []


def test_only_restart_fields_reported() -> None:
    boot = HotSettings()
    now = boot.model_copy(
        update={
            "watcher": boot.watcher.model_copy(update={"poll_interval_seconds": 30.0}),
            "worker": boot.worker.model_copy(update={"concurrency": boot.worker.concurrency + 1}),
        }
    )
    assert pending_restart(boot, now) == ["watcher.poll_interval_seconds"]


def test_changed_back_is_not_pending() -> None:
    boot = HotSettings()
    changed = boot.model_copy(update={"watcher": boot.watcher.model_copy(update={"use_polling": True})})
    back = changed.model_copy(update={"watcher": changed.watcher.model_copy(update={"use_polling": False})})
    assert pending_restart(boot, changed) == ["watcher.use_polling"]
    assert pending_restart(boot, back) == []
