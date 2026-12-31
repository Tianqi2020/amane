"""app.log / request.log 的轮转 (Q489): 按天数保留、删掉的历史记一行、当前文件改不了名时不动历史."""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import TYPE_CHECKING

from structlog.testing import capture_logs

from amane.config.manager import LoggingConfig
from amane.observability.log_queue import LogQueue
from amane.observability.rotation import KeepingRotatingFileHandler, log_inventory

if TYPE_CHECKING:
    import pytest

_DAY = 86400.0


def _old_backups(path: Path, ages_days: list[float]) -> None:
    """``path.1``、``path.2``...: 第 n 个的最后写入时间是 ``ages_days[n-1]`` 天前."""
    for index, age in enumerate(ages_days, start=1):
        backup = path.with_name(f"{path.name}.{index}")
        backup.write_text(f"backup {index}\n", encoding="utf-8")
        stamp = time.time() - age * _DAY
        os.utime(backup, (stamp, stamp))


def _rotate_once(path: Path, *, backups: int, keep_days: int) -> None:
    path.write_text("current\n", encoding="utf-8")
    handler = KeepingRotatingFileHandler(path, max_bytes=1024, backups=backups, keep_days=lambda: keep_days)
    handler.doRollover()
    handler.close()


def _names(tmp_path: Path) -> list[str]:
    return sorted(p.name for p in tmp_path.iterdir())


def test_without_keep_days_only_the_count_is_kept_and_the_drop_is_logged(tmp_path: Path) -> None:
    log = tmp_path / "app.log"
    _old_backups(log, [0.1, 0.2])
    with capture_logs() as logs:
        _rotate_once(log, backups=2, keep_days=0)
    assert _names(tmp_path) == ["app.log", "app.log.1", "app.log.2"]
    assert (tmp_path / "app.log.2").read_text(encoding="utf-8") == "backup 1\n"
    [line] = [r for r in logs if r["event"] == "rotated logs removed"]
    assert line["files"] == [f"app.log.2 {len('backup 2') + len(os.linesep)}B over_count"]


def test_keeping_days_holds_more_files_than_the_count(tmp_path: Path) -> None:
    """个数只有 2, 但 7 天以内的历史一个不丢; 超出个数又过期的删掉."""
    log = tmp_path / "app.log"
    _old_backups(log, [1, 2, 3, 30])
    with capture_logs() as logs:
        _rotate_once(log, backups=2, keep_days=7)
    assert _names(tmp_path) == ["app.log", "app.log.1", "app.log.2", "app.log.3", "app.log.4"]
    assert (tmp_path / "app.log.4").read_text(encoding="utf-8") == "backup 3\n"
    assert [r["event"] for r in logs] == ["rotated logs removed"]  # 30 天前的那份


def test_a_locked_current_file_leaves_the_history_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """别的进程开着 app.log (Windows 上改不了名) 时, 连写多行也不能把历史文件挤掉."""
    log = tmp_path / "app.log"
    _old_backups(log, [1, 2, 3])
    real = Path.replace

    def locked(source: Path, target: str | Path) -> Path:
        if str(source) == str(log):
            raise PermissionError("in use")
        return real(source, target)

    monkeypatch.setattr(Path, "replace", locked)
    handler = KeepingRotatingFileHandler(log, max_bytes=10, backups=3)
    with capture_logs() as logs:
        for index in range(10):
            handler.handle(logging.makeLogRecord({"msg": f"line number {index}"}))
    handler.close()
    assert [(tmp_path / f"app.log.{i}").read_text(encoding="utf-8") for i in (1, 2, 3)] == [
        "backup 1\n",
        "backup 2\n",
        "backup 3\n",
    ]
    assert len(log.read_text(encoding="utf-8").splitlines()) == 10
    assert [r["event"] for r in logs] == ["log rotation skipped, file in use"]


def test_the_log_queue_still_takes_over_this_handler(tmp_path: Path) -> None:
    """写日志放单独线程那一层按类型认处理器, 换了子类不能漏掉."""
    logger = logging.getLogger("amane.test_rotation_queue")
    handler = KeepingRotatingFileHandler(tmp_path / "app.log", max_bytes=1024, backups=1)
    logger.handlers = [handler]
    owner = LogQueue()
    try:
        owner.install(logger)
        assert logger.handlers != [handler]
    finally:
        owner.stop()
        logger.handlers = []
        handler.close()


def test_startup_notes_the_existing_log_files(tmp_path: Path) -> None:
    (tmp_path / "app.log").write_text("x", encoding="utf-8")
    _old_backups(tmp_path / "app.log", [3])
    with capture_logs() as logs:
        log_inventory(tmp_path)
    [line] = logs
    assert (line["file"], line["files"]) == ("app.log", 2)


def test_a_week_of_history_is_kept_by_default() -> None:
    """正式版默认个数只有 5 份、几个小时就能写满: 默认按 7 天留."""
    assert LoggingConfig().app_log_keep_days == 7
