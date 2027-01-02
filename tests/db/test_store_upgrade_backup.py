"""(fork) Q482: 主库以外的库改结构前备份、备份不成不改、库比程序新时任务记失败、每日备份; Q484: 降级保住 AUTOINCREMENT."""

import asyncio
import json
import sqlite3
import sys
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from alembic import command
from pydantic import BaseModel

from amane import store_backup, task_issues
from amane.aggregate.models import FetchAttempt
from amane.app import backup_janitor
from amane.app.alerts import AlertBoard
from amane.config import ConfigManager
from amane.config.manager import BackupConfig, ColdSettings, HotSettings
from amane.db import backup_daily, sqlite_migrate
from amane.db.backup_daily import daily_backup_others
from amane.db.backup_seal import PIN_SUFFIX, SEAL_SUFFIX
from amane.handlers.protocol import TaskHandler, TaskResult
from amane.library.outputs import OutputsStore
from amane.llm.cache import TranslationCache
from amane.llm.rulings import RulingStore
from amane.sources import safeopen, store
from tests.helpers import alembic_config, make_junction


@pytest.fixture(autouse=True)
def _forget_failed_backups() -> Iterator[None]:
    store_backup._failed.clear()
    yield
    store_backup._failed.clear()


def _make(path: Path, script: str) -> None:
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(script)


def _scalar(path: Path, sql: str) -> Any:
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(sql).fetchone()[0]


def _backups(data_dir: Path, name: str) -> list[Path]:
    return sorted((data_dir / "backups").glob(f"{name}.pre-migrate-*.bak"))


async def _old_sources(tmp_path: Path) -> Path:
    """建一个现行结构的来源库, 版本号改回旧一版 (迁移步骤可重复执行)."""
    path = tmp_path / store.SOURCES_DB_NAME
    made = store.SourcesStore(path)
    await made.connection()
    await made.close()
    _make(path, f"PRAGMA user_version = {store.SCHEMA_VERSION - 1}")
    return path


@pytest.mark.asyncio
async def test_sources_db_is_backed_up_before_upgrade(tmp_path: Path) -> None:
    """Q482."""
    path = await _old_sources(tmp_path)
    opened = store.SourcesStore(path)
    await opened.connection()
    await opened.close()
    [backup] = _backups(tmp_path, path.name)
    assert _scalar(backup, "PRAGMA user_version") == store.SCHEMA_VERSION - 1
    assert _scalar(path, "PRAGMA user_version") == store.SCHEMA_VERSION


@pytest.mark.asyncio
async def test_no_upgrade_when_backup_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Q482."""
    path = await _old_sources(tmp_path)

    def full(*_args: object, **_kwargs: object) -> None:
        raise sqlite_migrate.BackupSpaceError("硬盘剩余空间不够做数据库备份")

    monkeypatch.setattr(sqlite_migrate, "backup_sqlite_database", full)
    opened = store.SourcesStore(path)
    with pytest.raises(safeopen.DatabaseUnavailable, match="没有升级"):
        await opened.connection()
    await opened.close()
    assert _scalar(path, "PRAGMA user_version") == store.SCHEMA_VERSION - 1


@pytest.mark.asyncio
async def test_outputs_and_translations_are_backed_up(tmp_path: Path) -> None:
    """Q482."""
    translations = tmp_path / "translations.db"
    _make(
        translations,
        "CREATE TABLE translations (text_hash TEXT, target TEXT, field TEXT, prompt_hash TEXT, translation TEXT);"
        "PRAGMA user_version = 1",
    )
    cache = TranslationCache(translations)
    await cache._ensure()
    await cache.close()
    [backup] = _backups(tmp_path, translations.name)
    assert _scalar(backup, "PRAGMA user_version") == 1

    outputs = tmp_path / "outputs.db"
    first = OutputsStore(outputs)
    first._connect(create=True)
    first.close()
    assert _backups(tmp_path, outputs.name) == []  # 新建的库没什么可备份
    _make(outputs, "PRAGMA user_version = 1")
    second = OutputsStore(outputs)
    second._connect(create=True)
    second.close()
    assert len(_backups(tmp_path, outputs.name)) == 1


def test_missing_columns_are_backed_up_once(tmp_path: Path) -> None:
    """Q482."""
    path = tmp_path / "compilations.db"
    _make(path, "CREATE TABLE avbase_works (id INTEGER)")
    assert store_backup.backup_if_columns_missing(path, {"avbase_works": ("covers",)}) is not None
    _make(path, "ALTER TABLE avbase_works ADD COLUMN covers TEXT")
    assert store_backup.backup_if_columns_missing(path, {"avbase_works": ("covers",)}) is None
    assert store_backup.backup_if_columns_missing(path, {"not_there": ("x",)}) is None


@pytest.mark.asyncio
async def test_rulings_are_backed_up_before_new_columns(tmp_path: Path) -> None:
    """Q482."""
    path = tmp_path / "llm_rulings.db"
    opened = RulingStore(path)
    await opened._ensure()
    await opened.close()
    assert _backups(tmp_path, path.name) == []
    _make(path, "ALTER TABLE rulings DROP COLUMN fallback_from")
    again = RulingStore(path)
    await again._ensure()
    await again.close()
    [backup] = _backups(tmp_path, path.name)
    assert _scalar(backup, "SELECT count(*) FROM pragma_table_info('rulings') WHERE name = 'fallback_from'") == 0


class _Empty(BaseModel):
    pass


class _Writes(TaskHandler[_Empty, _Empty]):
    """照常跑完、途中写一次来源库的处理器."""

    def __init__(self, sources: store.SourcesStore) -> None:
        super().__init__(_Empty, _Empty)
        self.sources = sources

    async def handle(self, payload: _Empty) -> TaskResult[_Empty]:
        attempt = FetchAttempt(key="x", outcome="miss", fetched_at=datetime.now(UTC))
        await self.sources.record_observations(
            subject_kind="movie", subject_key="ABC-001", observations=[], attempts=[attempt]
        )
        return TaskResult(success=True)


@pytest.mark.asyncio
async def test_newer_database_fails_the_task(tmp_path: Path) -> None:
    """Q482."""
    path = await _old_sources(tmp_path)
    _make(path, f"PRAGMA user_version = {store.SCHEMA_VERSION + 1}")
    opened = store.SourcesStore(path)
    handler = _Writes(opened)
    for _ in range(2):  # 第二次在打开失败的冷却期内, 照样记失败
        result = await task_issues.run_collecting(handler, _Empty())
        assert not result.success
        assert result.no_retry
        assert result.error is not None and str(store.SCHEMA_VERSION + 1) in result.error
    await opened.close()
    assert _scalar(path, "PRAGMA user_version") == store.SCHEMA_VERSION + 1
    assert _backups(tmp_path, path.name) == []


def test_daily_backup_of_other_databases(tmp_path: Path) -> None:
    small, big = tmp_path / "sources.db", tmp_path / "lineage.db"
    _make(small, "CREATE TABLE snapshots (v INTEGER); INSERT INTO snapshots VALUES (1)")
    _make(big, "CREATE TABLE t (v BLOB); INSERT INTO t VALUES (zeroblob(200000))")
    _make(tmp_path / "amane.db", "CREATE TABLE metadata (id INTEGER)")
    first = datetime.now(UTC)
    for day in range(4):
        _make(small, "INSERT INTO snapshots VALUES (2)")
        now = first + timedelta(days=day, minutes=1)
        done = daily_backup_others(tmp_path, busy=False, max_bytes=100_000, keep=2, now=now)
        assert done == {"lineage.db": "too_large", "sources.db": "made"}
    assert len(_backups(tmp_path, "sources.db")) == 2
    assert _backups(tmp_path, "lineage.db") == []
    assert _backups(tmp_path, "amane.db") == []
    assert daily_backup_others(tmp_path, busy=False, max_bytes=0, keep=2) == {}


class _Idle:
    async def list_tasks(self, **_kwargs: object) -> list[object]:
        return []


@pytest.mark.parametrize(
    ("max_gb", "keep", "auto", "left"),
    [(0, 1, False, 0), (2, 1, False, 1), (2, 0, False, 3), (2, 1, True, 3)],  # 自动清理开着时旧的归保留规则
)
def test_daily_other_settings(tmp_path: Path, max_gb: float, keep: int, auto: bool, left: int) -> None:
    path = tmp_path / "sources.db"
    _make(path, "CREATE TABLE snapshots (v INTEGER); INSERT INTO snapshots VALUES (1)")
    # 前两天的备份直接调函数做 (run_daily_backup 只认当前时刻), 第三份经执行器按设置做
    for day in (2, 1) if max_gb else ():
        _make(path, "INSERT INTO snapshots VALUES (2)")
        daily_backup_others(tmp_path, busy=False, max_bytes=10**9, keep=0)
        made = max(_backups(tmp_path, "sources.db"), key=lambda p: p.name)
        stamp = (datetime.now(UTC) - timedelta(days=day)).strftime("%Y%m%dT%H%M%S%fZ")
        for suffix in (".json", ""):
            old = made.with_name(made.name + suffix)
            old.rename(old.with_name(f"sources.db.pre-migrate-daily-{stamp}.bak{suffix}"))
    _make(path, "INSERT INTO snapshots VALUES (3)")
    hot = HotSettings.model_validate(
        {"backup": {"daily_other_max_gb": max_gb, "daily_other_keep": keep, "auto_cleanup": auto}}
    )
    config = ConfigManager(cold=ColdSettings(data_dir=tmp_path), hot=hot)

    asyncio.run(backup_janitor.run_daily_backup(config, _Idle(), AlertBoard()))  # pyright: ignore[reportArgumentType]

    assert len(_backups(tmp_path, "sources.db")) == left


def test_daily_other_backups_are_off_and_never_deleted_by_default() -> None:
    """会删备份的默认不开 (备份自动清理开不开由用户定)."""
    assert BackupConfig().daily_other_max_gb == 0
    assert BackupConfig().daily_other_keep == 0


def test_task_group_downgrade_keeps_autoincrement(tmp_path: Path) -> None:
    path = tmp_path / "migrate.db"
    config = alembic_config(path)
    command.upgrade(config, "63ffca581517")
    command.upgrade(config, "a7d3e91c4b58")
    command.downgrade(config, "63ffca581517")
    assert "AUTOINCREMENT" in _scalar(path, "SELECT sql FROM sqlite_master WHERE name = 'task_groups'")


def _fake_daily(tmp_path: Path, days_ago: int, rows: int | None) -> Path:
    """(fork) 造一份每日备份; ``rows``: 清单里记的行数, ``None`` 是没有清单."""
    stamp = (datetime.now(UTC) - timedelta(days=days_ago)).strftime("%Y%m%dT%H%M%S%fZ")
    path = tmp_path / "backups" / f"sources.db.pre-migrate-daily-{stamp}.bak"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    if rows is not None:
        path.with_name(path.name + ".json").write_text(json.dumps({"rows": {"snapshots": rows}}), encoding="utf-8")
    return path


@pytest.mark.parametrize("newest_rows", [None, 10], ids=["unverified", "shrunk"])
def test_prune_keeps_everything_when_the_newest_is_suspect(tmp_path: Path, newest_rows: int | None) -> None:
    old = [_fake_daily(tmp_path, day, 100) for day in (3, 2)]
    newest = _fake_daily(tmp_path, 1, newest_rows)
    backup_daily._prune(tmp_path / "backups", "sources.db", 1)
    assert all(path.exists() for path in (*old, newest))


def test_prune_spares_pinned_sealed_upgrade_and_future_backups(tmp_path: Path) -> None:
    pinned, sealed, plain, newest = (_fake_daily(tmp_path, day, 100) for day in (5, 4, 3, 2))
    future = _fake_daily(tmp_path, -30, 100)  # 时钟往回调过
    upgrade = tmp_path / "backups" / "sources.db.pre-migrate-v1-20200101T000000000000Z.bak"
    upgrade.write_bytes(b"x")
    for path, suffix in ((pinned, PIN_SUFFIX), (sealed, SEAL_SUFFIX)):
        path.with_name(path.name + suffix).write_bytes(b"")
    backup_daily._prune(tmp_path / "backups", "sources.db", 1)
    assert all(path.exists() for path in (pinned, sealed, newest, future, upgrade))
    assert not plain.exists()
    assert not list((tmp_path / "backups").rglob(plain.name))  # 直接删, 不进回收文件夹 (自动清理关着时没人清它)


@pytest.mark.skipif(sys.platform != "win32", reason="junction 只在 Windows 上有")
def test_prune_leaves_a_linked_backups_folder_alone(tmp_path: Path) -> None:
    real = tmp_path / "elsewhere"
    old = [_fake_daily(real, day, 100) for day in (3, 2, 1)]
    make_junction(tmp_path / "backups", real / "backups")
    backup_daily._prune(tmp_path / "backups", "sources.db", 1)
    assert all(path.exists() for path in old)


def test_the_daily_alert_stays_while_another_database_is_still_waiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(backup_janitor, "daily_backup", lambda *_args, **_kwargs: "made")
    monkeypatch.setattr(backup_janitor, "daily_backup_others", lambda *_args, **_kwargs: {"sources.db": "busy"})
    config = ConfigManager(cold=ColdSettings(data_dir=tmp_path), hot=HotSettings())
    alerts = Mock()
    asyncio.run(backup_janitor.run_daily_backup(config, _Idle(), alerts))  # pyright: ignore[reportArgumentType]
    assert not any(call.args[0] == "daily_backup" for call in alerts.clear.call_args_list)


class _Upgrades:
    def __init__(self, path: Path) -> None:
        self.path = path

    async def handle(self, payload: object) -> TaskResult:
        with pytest.raises(store_backup.StoreUpgradeError):
            store_backup.backup_if_outdated(self.path, 2)
        return TaskResult(success=True)


@pytest.mark.asyncio
async def test_a_blocked_upgrade_fails_the_running_task(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "sources.db"
    _make(path, "CREATE TABLE t (v INTEGER)")
    monkeypatch.setattr("amane.db.sqlite_migrate.backup_sqlite_database", Mock(side_effect=OSError("盘满")))
    for _ in range(2):  # 第二次在冷却期内
        result = await task_issues.run_collecting(_Upgrades(path), _Empty())  # pyright: ignore[reportArgumentType]
        assert not result.success and result.no_retry


@pytest.mark.parametrize(
    ("cap_gb", "kept"),
    [
        pytest.param(20.0, [8, 14, 15, 16, 17], id="最近3份+前4天+前3周"),
        pytest.param(1e-9, [15, 16, 17], id="超总量上限只留最近3份"),
    ],
)
def test_small_stores_are_backed_up_daily_by_default_with_the_main_tiers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cap_gb: float, kept: list[int]
) -> None:
    """Q482: 默认设置下译文、合集、声纹每天备份, 按主库同一套分层保留; 别的库照旧不做."""
    first_day = datetime(2026, 3, 2, 12, tzinfo=UTC)  # 周一

    class Clock(datetime):
        current = first_day

        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Clock:
            return cls.fromtimestamp(cls.current.timestamp(), tz)

    monkeypatch.setattr(backup_daily, "datetime", Clock)
    monkeypatch.setattr(sqlite_migrate, "datetime", Clock)
    settings = BackupConfig(max_total_gb=cap_gb)
    names = ("translations.db", "compilations.db", "sound_prints.db", "lineage.db")
    for name in names:
        _make(tmp_path / name, "CREATE TABLE t (v INTEGER)")
    for day in range(16):
        Clock.current = first_day + timedelta(days=day)
        for name in names:
            _make(tmp_path / name, f"INSERT INTO t VALUES ({day})")
        daily_backup_others(
            tmp_path,
            busy=False,
            max_bytes=int(settings.daily_other_max_gb * 1024**3),
            keep=settings.daily_other_keep,
            policy=backup_janitor.backup_policy(settings),
        )
    for name in names[:3]:
        days = sorted(int(p.name.split("-daily-")[1][6:8]) for p in _backups(tmp_path, name))
        assert days == kept, name  # 2026 年 3 月的日子
    assert _backups(tmp_path, "lineage.db") == []


def test_small_stores_keep_only_the_latest_when_other_backups_push_the_total_over(tmp_path: Path) -> None:
    """Q482: 三个小库自己没超上限、别的备份顶超时, 每个库只留最近 3 份."""
    root = tmp_path / "backups"
    root.mkdir()
    first = datetime(2026, 3, 2, 12, tzinfo=UTC)
    for day in range(6):
        stamp = (first + timedelta(days=day)).strftime("%Y%m%dT%H%M%S")
        (root / f"translations.db.pre-migrate-daily-{stamp}000000Z.bak").write_bytes(b"x" * 100)
    (root / "amane.db.before-x-20260101T000000Z.bak").write_bytes(b"x" * 5000)
    policy = backup_janitor.backup_policy(BackupConfig(max_total_gb=2000 / 1024**3))

    kept = backup_daily._tiered_keepers(root, policy)

    assert sorted(p.name.split("-daily-")[1][6:8] for p in kept) == ["05", "06", "07"]
