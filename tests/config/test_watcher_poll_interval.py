"""(fork) 片库目录轮询间隔设置 (用户 2026-12-17 定默认 60 秒)."""


def test_poll_interval_setting_defaults_and_bounds() -> None:
    """(fork) 轮询间隔默认 60 秒, 限 1~3600 秒."""
    import pytest
    from pydantic import ValidationError

    from amane.config.manager import WatcherConfig

    assert WatcherConfig().poll_interval_seconds == 60.0
    assert WatcherConfig(poll_interval_seconds=5).poll_interval_seconds == 5.0
    for bad in (0.5, 3601):
        with pytest.raises(ValidationError):
            WatcherConfig(poll_interval_seconds=bad)


def test_poll_interval_reaches_observer_only_in_polling_mode() -> None:
    """(fork) 轮询模式下观察器 timeout 取 ``poll_interval_seconds``; 原生模式保持默认 1 秒."""
    from amane.config.manager import WatcherConfig
    from amane.scheduler.watcher import watcher_observer_timeout

    assert watcher_observer_timeout(WatcherConfig(use_polling=True, poll_interval_seconds=60)) == 60.0
    assert watcher_observer_timeout(WatcherConfig(use_polling=True, poll_interval_seconds=7)) == 7.0
    assert watcher_observer_timeout(WatcherConfig(use_polling=False, poll_interval_seconds=60)) == 1.0
