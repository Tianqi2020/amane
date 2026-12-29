"""(fork) 记录丢了就封存在场的备份, 钉住的改名后认得, 回收文件夹与残件."""

from __future__ import annotations

import errno
import json
import os
import shutil
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from amane.db import backup_check, backup_judge, backup_sealed, backup_state
from amane.db import backup_retention as br
from amane.db.backup_check import check_backup
from amane.db.backup_entries import Removals, lost_pins, read_entries
from amane.db.backup_retention import RetentionPolicy, apply_retention, plan_retention
from amane.db.models import Actor, FacetKind, MediaFile
from amane.db.raw_archive import set_archive_dir
from amane.db.removal_log import recorded_removals
from amane.db.repository import Repository
from amane.db.sqlite_migrate import backup_sqlite_database

FIRST = datetime(2026, 6, 1, 10, tzinfo=UTC)
POLICY = RetentionPolicy(max_total_gb=0)


@pytest.fixture(autouse=True)
def _old_files(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(br, "_birth_seconds", lambda _st: None)
    monkeypatch.setattr(br.backup_trash, "free_bytes", lambda _folder: None)


def _rows(day: int) -> dict[str, int]:
    """第 4 天那份是唯一完整的: ``reviews`` 1000, 次日掉到 500, 之后补回 970."""
    return {"reviews": 1000 if day < 5 else 500 if day == 5 else 970, "wob": 1000 + day % 3}


class Folder:
    """一天一份备份; ``top`` 时放在数据目录顶层."""

    def __init__(self, data: Path, *, top: bool = False) -> None:
        self.data = data
        self.root = data / "backups"
        self.top = top
        self.made: dict[int, Path] = {}
        data.mkdir(parents=True, exist_ok=True)
        set_archive_dir(data / "archive")

    def build(self, path: Path, rows: dict[str, int]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.unlink(missing_ok=True)
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("PRAGMA journal_mode=MEMORY")  # (fork) 造测试库不落盘: Windows CI 上每次提交刷盘几十毫秒
            conn.execute("PRAGMA synchronous=OFF")
            for table, count in {"metadata": 50, "actors": 50, "media_files": 50, **rows}.items():
                conn.execute(f"CREATE TABLE {table} (id INTEGER, number TEXT, name TEXT, path TEXT)")
                conn.executemany(f"INSERT INTO {table} (id, number, name, path) VALUES (?, ?, ?, ?)",
                                 [(i, f"N-{i}", f"a{i}", f"p{i}") for i in range(count)])  # fmt: skip
            conn.commit()

    def add(self, day: int, rows: dict[str, int] | None = None) -> Path:
        when = FIRST + timedelta(days=day)
        folder = self.data if self.top else self.root
        path = folder / f"amane.db.pre-x-{when:%Y%m%dT%H%M%SZ}.bak"
        self.build(path, rows or _rows(day))
        os.utime(path, (when.timestamp(), when.timestamp()))
        self.build(self.data / "amane.db", rows or _rows(day))
        self.made[day] = path
        return path

    def clean(self, day: int, policy: RetentionPolicy = POLICY) -> br.RetentionResult:
        return apply_retention(self.data, policy, now=FIRST + timedelta(days=day, hours=1), tz=UTC)

    def plan(self, day: int, policy: RetentionPolicy = POLICY) -> br.RetentionPlan:
        return plan_retention(self.data, policy, now=FIRST + timedelta(days=day, hours=1), tz=UTC)

    def run(self, first: int, last: int, rows: dict[str, int] | None = None) -> list[br.RetentionResult]:
        results = []
        for day in range(first, last):
            self.add(day, rows)
            results.append(self.clean(day))
        return results


@pytest.fixture
def folder(tmp_path: Path):
    yield Folder(tmp_path / "data")
    set_archive_dir(None)


def _codes(result: br.RetentionResult | br.RetentionPlan) -> set[br.WarningCode]:
    return {w.code for w in result.warnings}


# ==================== 严重 2: 整个 backups 文件夹没了 ====================


@pytest.mark.parametrize("sidecars", [True, False])
def test_removing_the_whole_backups_folder_is_not_a_first_run(folder: Folder, sidecars: bool) -> None:
    folder.top = True
    folder.run(0, 30)
    full = folder.made[4]
    assert full.is_file()
    if not sidecars:  # 只剩 .bak 本身: 靠数据目录顶层的记号
        for side in folder.data.glob("*.bak.*"):
            side.unlink()
    shutil.rmtree(folder.root)

    results = folder.run(30, 50)

    assert full.is_file()
    assert br.WarningCode.RECORDS_DAMAGED in _codes(results[0])


def test_old_backups_without_any_trace_are_a_first_run(folder: Folder) -> None:
    folder.top = True
    for day in range(20):
        folder.add(day, {})

    result = folder.clean(19)

    assert result.deleted and br.WarningCode.RECORDS_DAMAGED not in _codes(result)


def test_first_startup_backup_of_another_database_is_still_a_first_run(folder: Folder) -> None:
    folder.top = True
    for day in range(20):
        folder.add(day, {})
    with closing(sqlite3.connect(folder.data / "sources.db")) as conn:
        conn.execute("CREATE TABLE snapshots (x)")
        conn.commit()

    assert backup_sqlite_database(folder.data / "sources.db", label="abc") is not None
    result = folder.clean(19)

    assert result.deleted and br.WarningCode.RECORDS_DAMAGED not in _codes(result)


# ==================== 记录丢了: 封存 ====================

BOTH = ("pins.json", "pins-copy.json")
ALL = (*BOTH, "cleanup-log.jsonl", "verified.json")


def _markers(folder: Folder) -> set[str]:
    found = [*folder.data.glob("*.sealed"), *folder.root.rglob("*.sealed")]
    return {p.name.removesuffix(".sealed") for p in found}


@pytest.mark.parametrize("kill", [BOTH, (*BOTH, "verified.json"), ALL])
def test_lost_records_seal_what_is_there_and_new_ones_follow_the_rules(folder: Folder, kill: tuple[str, ...]) -> None:
    folder.run(0, 30)
    there = [p for p in folder.made.values() if p.is_file()]
    for name in kill:
        (folder.root / name).unlink()

    results = folder.run(30, 75)

    assert all(p.is_file() for p in there)
    assert {p.name for p in there} <= _markers(folder)
    assert {br.WarningCode.RECORDS_DAMAGED, br.WarningCode.SEALED} <= _codes(results[0])
    later = [p for day, p in folder.made.items() if day >= 31]
    assert any(not p.is_file() for p in later), "新做的照平时规则清"
    entries = {e.name: e for e in folder.plan(74).entries}
    for path in there:
        assert br.KeepReason.SEALED in entries[path.relative_to(folder.data).as_posix()].reasons


def test_one_intact_record_is_used_and_nothing_is_sealed(folder: Folder) -> None:
    folder.run(0, 30)
    (folder.root / "pins.json").unlink()

    results = folder.run(30, 33)

    assert not results[0].deleted and results[1].deleted
    assert not _markers(folder)


def test_trash_present_when_records_are_lost_is_never_erased(folder: Folder) -> None:
    folder.run(0, 30)
    for name in BOTH:
        (folder.root / name).unlink()
    before = {item.path for item in br.backup_trash.listing(folder.root)}

    results = folder.run(30, 60)

    assert before and all(path.is_file() for path in before)
    assert any(r.purged for r in results), "之后移走的照常满 7 天删"


def test_sealed_backups_do_not_count_toward_the_total_cap(folder: Folder) -> None:
    folder.run(0, 12)
    for name in BOTH:
        (folder.root / name).unlink()
    folder.run(12, 13)
    size = folder.made[12].stat().st_size
    cap = RetentionPolicy(max_total_gb=size * 3.5 / 1024**3)

    folder.add(13)
    plan = folder.plan(13, cap)

    assert br.WarningCode.OVER_LIMIT not in _codes(plan) and not plan.main_over


@pytest.mark.parametrize("survivor", ["state", "marker"])
def test_either_the_state_or_the_marker_is_enough(folder: Folder, survivor: str) -> None:
    folder.run(0, 30)
    for name in BOTH:
        (folder.root / name).unlink()
    folder.run(30, 31)
    full = folder.made[4]
    if survivor == "state":
        for marker in folder.root.rglob("*.sealed"):
            marker.unlink()
    else:
        (folder.root / "pins-copy.json").unlink()
        (folder.root / "pins.json").unlink()
        (folder.root / "cleanup-log.jsonl").unlink()

    folder.run(31, 60)

    assert full.is_file()
    assert br.KeepReason.SEALED in next(e for e in folder.plan(59).entries if e.item.path == full).reasons


def test_killed_before_the_state_was_saved_still_seals(folder: Folder, monkeypatch: pytest.MonkeyPatch) -> None:
    folder.run(0, 30)
    for name in BOTH:
        (folder.root / name).unlink()
    there = [p for p in folder.made.values() if p.is_file()]

    def die(*_: object, **__: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patched:
        patched.setattr(br, "_checked", die)
        folder.add(30)
        with pytest.raises(KeyboardInterrupt):
            folder.clean(30)
    folder.run(31, 50)

    assert all(p.is_file() for p in there)


# ==================== 一般 2、3: 弃置后加回, 同番号的另一个版本 ====================


def test_a_discard_pack_from_before_the_film_came_back_explains_nothing() -> None:
    packed = FIRST + timedelta(days=7)
    removals = Removals(discarded={"N-1": packed})

    assert removals.explains("metadata", "N-1", FIRST + timedelta(days=6))
    assert not removals.explains("metadata", "N-1", FIRST + timedelta(days=11))


def test_another_version_of_the_same_number_is_its_own_film(tmp_path: Path) -> None:
    backups = []
    for day, variants in enumerate((("", "VR"), ("",))):
        path = tmp_path / f"{day}.bak"
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("CREATE TABLE metadata (id INTEGER, number TEXT, variant TEXT)")
            conn.executemany("INSERT INTO metadata VALUES (1, 'N-1', ?)", [(v,) for v in variants])
            conn.commit()
        backups.append((path.name, FIRST + timedelta(days=day), read_entries(path)))

    pins = lost_pins(backups, Removals(), {})

    assert "metadata~lost" in pins["0.bak"].tables


# ==================== 一般 4、6 ====================


def test_every_backup_in_a_trash_folder_is_checked_before_erasing(folder: Folder) -> None:
    folder.run(0, 12, {})
    (first, second) = br.backup_trash.listing(folder.root)[:2]
    extra = first.folder / "backups" / "amane.db.z-only-copy-20260301T100000Z.bak"
    folder.build(extra, {"metadata": 60})

    results = folder.run(12, 25, {})

    assert extra.is_file()
    assert br.WarningCode.TRASH_UNIQUE in _codes(results[-1])
    assert not second.folder.exists()


def test_two_cleanups_never_share_a_trash_folder(tmp_path: Path) -> None:
    root = tmp_path / "backups"
    first = br.backup_trash.new_folder(root, FIRST)
    second = br.backup_trash.new_folder(root, FIRST)

    assert first != second and first.is_dir() and second.is_dir()


@pytest.mark.parametrize("change", ["counts-one-more-column", "column-renamed"])
def test_a_changed_column_set_is_not_damage_or_loss(
    folder: Folder, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    def make(day: int, column: str) -> Path:
        path = folder.add(day, {"reviews": 10})
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("DROP TABLE actors")
            conn.execute(f"CREATE TABLE actors (id INTEGER, name TEXT, {column} TEXT)")
            conn.executemany("INSERT INTO actors VALUES (?, ?, 'x')", [(i, f"a{i}") for i in range(50)])
            conn.commit()
        when = (FIRST + timedelta(days=day)).timestamp()
        os.utime(path, (when, when))
        br.write_manifest(path, check_backup(path))
        return path

    br.ensure_records(folder.data)  # 同真实顺序: 做备份先留记录, 再写旁文件
    for day in range(6):
        make(day, "overview")
        folder.clean(day)
    if change == "counts-one-more-column":
        columns = backup_judge.FILLED_COLUMNS
        monkeypatch.setitem(columns, "actors", (*columns["actors"], "name"))
        (folder.root / "verified.json").write_text("{}", encoding="utf-8")
        last = make(6, "overview")
    else:
        last = make(6, "bio")

    result = folder.clean(6)

    assert not _codes(result) & {br.WarningCode.FAILED_CHECK, br.WarningCode.DROPPED, br.WarningCode.REDUCED}
    assert result.deleted and last.is_file()


# ==================== 严重 4: 正常删除都登记 ====================


def _recorded(repo: Repository, table: str) -> set[str]:
    return set(recorded_removals(repo_dir(repo), {}).removed.get(table, {}))


def repo_dir(repo: Repository) -> Path:
    return Path(str(repo._engine.url.database)).parent


@pytest.fixture
def archived(repo: Repository):
    set_archive_dir(repo_dir(repo) / "archive")
    yield repo
    set_archive_dir(None)


@pytest.mark.asyncio
async def test_clearing_empty_entries_is_on_record(archived: Repository) -> None:
    async with archived._session() as session:
        session.add(Actor(name="示例演员甲"))
        await session.commit()

    await archived.delete_orphan_facets()

    assert len(_recorded(archived, "actors")) == 1


@pytest.mark.asyncio
async def test_deleting_an_actor_is_on_record(archived: Repository) -> None:
    async with archived._session() as session:
        actor = Actor(name="示例演员乙")
        session.add(actor)
        await session.commit()
        await session.refresh(actor)
    assert actor.id is not None

    await archived.batch_delete_facets(FacetKind.ACTOR, [actor.id])

    assert len(_recorded(archived, "actors")) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["missing-on-disk", "library-removed"])
async def test_removing_media_rows_is_on_record(archived: Repository, tmp_path: Path, how: str) -> None:
    library = await archived.create_library("示例库", str(tmp_path / "lib"))
    assert library.id is not None
    async with archived._session() as session:
        path = str(tmp_path / "lib" / "a.mp4")
        media = MediaFile(path=path, path_key=path, library_id=library.id)
        session.add(media)
        await session.commit()
        await session.refresh(media)
    assert media.id is not None

    if how == "missing-on-disk":
        assert await archived.delete_missing_media_file(media.id, media.path)
    else:
        assert await archived.delete_library(library.id) == 1

    assert len(_recorded(archived, "media_files")) == 1


# ==================== 移到一半断电留下的 -wal, 同一秒的两份 ====================


@pytest.mark.parametrize("main_in_trash", [True, False])
def test_a_wal_left_behind_is_never_moved_away_on_its_own(folder: Folder, main_in_trash: bool) -> None:
    folder.run(0, 12, {})
    moved = br.backup_trash.listing(folder.root)[0]
    name = next((moved.folder / "backups").glob("*.bak")).name
    wal = folder.root / f"{name}-wal"
    wal.write_bytes(b"\x37\x7f\x06\x82" + b"x" * 60)
    old = (FIRST - timedelta(days=30)).timestamp()
    os.utime(wal, (old, old))
    if not main_in_trash:
        (moved.folder / "backups" / name).rename(folder.data / "elsewhere")

    folder.clean(11)

    assert wal.is_file() is not main_in_trash
    assert (moved.folder / "backups" / f"{name}-wal").is_file() is main_in_trash


def test_two_backups_made_in_the_same_second(folder: Folder) -> None:
    for day in range(12):
        first = folder.add(day, {})
        twin = first.with_name(first.name.replace("pre-", "manual-"))
        assert twin != first
        shutil.copy2(first, twin)
        folder.clean(day)

    trashed = br.backup_trash.listing(folder.root)
    assert trashed and len({t.folder for t in trashed}) == len(trashed)
    assert list(folder.root.glob("*.bak"))


# ==================== 严重 3: 改名、挪位置后认得回来 ====================


@pytest.mark.parametrize("change", ["renamed", "moved-to-top", "gone"])
def test_a_sealed_backup_that_changes_place_is_followed_or_reported(folder: Folder, change: str) -> None:
    folder.run(0, 6, {})
    for name in ("pins.json", "pins-copy.json"):
        (folder.root / name).unlink()
    folder.run(6, 7, {})
    target = min(folder.root.glob("*.bak"))
    target.with_name(f"{target.name}.sealed").unlink()
    if change == "gone":
        target.unlink()
        place = target
    else:
        where = folder.root if change == "renamed" else folder.data
        place = where / target.name.replace("pre-x", "pre-renamed")
        target.rename(place)

    results = folder.run(7, 20, {})

    if change == "gone":
        assert br.WarningCode.SEALED_MISSING in _codes(results[-1])
        assert not results[-1].deleted
    else:
        assert place.is_file()
        assert br.WarningCode.SEALED_MISSING not in _codes(results[-1])
        assert results[-1].deleted or any(r.deleted for r in results)


# ==================== 封存之后: 看独有内容、移走、不用再找、不再越积越多 ====================


def _sealed_at_day_6(folder: Folder) -> dict[int, str]:
    """第 3 天那份多 10 部影片; 第 6 天两份记录丢了, 在场的全部封存. 返回每天那份的相对路径."""
    for day in range(6):
        folder.add(day, {"metadata": 60 if day == 3 else 50, "wob": 100 + day})
        folder.clean(day)
    for name in ("pins.json", "pins-copy.json"):
        (folder.root / name).unlink()
    folder.add(6, {"wob": 106})
    folder.clean(6)
    return {day: path.relative_to(folder.data).as_posix() for day, path in folder.made.items()}


def _all_sealed(folder: Folder) -> set[Path]:
    """封存的那些现在的位置 (封存前已移进回收文件夹的在回收文件夹里)."""
    return {
        folder.data / item.name
        for item in backup_sealed.list_sealed(folder.data, now=FIRST + timedelta(days=6, hours=2))
    }


def _remove(folder: Folder, seen: list[tuple[str, int]], now: datetime) -> None:
    """和页面一样: 先看独有内容, 带回每份的值移走."""
    basis = {u.name: u.basis for u in backup_sealed.unique_contents(folder.data, seen, now=now)}
    backup_sealed.remove_sealed(folder.data, seen, basis, now=now)


def _sealed_item(folder: Folder, name: str, day: int) -> backup_sealed.SealedItem:
    items = backup_sealed.list_sealed(folder.data, now=FIRST + timedelta(days=day, hours=2))
    return next(item for item in items if item.name == name)


def test_a_sealed_backup_shows_what_only_it_has_and_leaves_only_when_the_user_says(folder: Folder) -> None:
    names = _sealed_at_day_6(folder)
    later = FIRST + timedelta(days=6, hours=2)
    others = _all_sealed(folder) - {folder.data / names[3]}
    item = _sealed_item(folder, names[3], 6)

    (unique,) = backup_sealed.unique_contents(folder.data, [(item.name, item.size)], now=later)

    assert unique.checked
    assert [(e.table, e.count) for e in unique.entries if e.table == "metadata"] == [("metadata", 10)]
    with pytest.raises(br.ConfirmError):
        backup_sealed.remove_sealed(folder.data, [(item.name, item.size + 1)], {item.name: unique.basis}, now=later)

    backup_sealed.remove_sealed(folder.data, [(item.name, item.size)], {item.name: unique.basis}, now=later)

    path = folder.data / item.name
    assert not path.exists() and not path.with_name(f"{path.name}.sealed").exists()
    moved = [t for t in br.backup_trash.listing(folder.root) if any(m.name == path.name for m in t.mains)]
    assert len(moved) == 1
    folder.run(7, 12, {"wob": 7})
    assert any(m.is_file() for m in moved[0].mains), "不满 7 天不删"
    folder.run(12, 18, {"wob": 7})
    assert not any(m.is_file() for m in moved[0].mains)
    assert len(others) == 6 and all(path.is_file() for path in others), "别的封存备份一份不动"


def test_a_missing_backup_can_be_given_up_and_cleaning_resumes(folder: Folder) -> None:
    names = _sealed_at_day_6(folder)
    (folder.data / names[3]).unlink()
    missing = {br.WarningCode.SEALED_MISSING, br.WarningCode.PIN_MISSING}  # 这一份还钉着时报钉子找不到
    stuck = folder.run(7, 14, {"wob": 7})
    assert _codes(stuck[-1]) & missing
    assert not any(r.deleted for r in stuck)

    backup_sealed.dismiss(folder.data, names[3], now=FIRST + timedelta(days=13, hours=2))
    after = folder.run(14, 16, {"wob": 7})

    assert not _codes(after[-1]) & missing
    assert any(r.deleted for r in after)


def test_backups_made_after_sealing_do_not_pile_up(folder: Folder) -> None:
    _sealed_at_day_6(folder)
    sealed = _all_sealed(folder)

    folder.run(7, 45, {"wob": 7})

    assert all(path.is_file() for path in sealed)
    assert len([p for p in folder.root.glob("*.bak") if p not in sealed]) <= 12


# ==================== 装机: 旧版本只留下 .bak ====================


@pytest.mark.parametrize("old_log", [False, True])
def test_first_run_with_only_old_backups_unless_an_old_log_is_left(folder: Folder, old_log: bool) -> None:
    for day in range(12):
        folder.add(day, {"wob": 100 + day})
    if old_log:  # 装机时没把手工清理留下的记录改名: 按记录丢了处理, 一份不清
        (folder.root / "cleanup-log.jsonl").write_text('{"file": "x"}\n', encoding="utf-8")

    result = folder.clean(12)

    assert (br.WarningCode.SEALED in _codes(result)) is old_log
    assert bool(result.deleted) is not old_log


# ==================== 用以前拷的目录覆盖回来 ====================


@pytest.mark.parametrize("day", [12, 25])
@pytest.mark.parametrize("what", ["data", "backups"])
def test_copying_an_old_copy_back_keeps_the_only_complete_backup(
    folder: Folder, tmp_path: Path, what: str, day: int
) -> None:
    """拷贝时还没钉住; 覆盖后状态、记录、检查结果彼此对得上, 只有备份旁的标记知道它钉过."""
    source = folder.data if what == "data" else folder.root
    folder.run(0, 5)
    shutil.copytree(source, tmp_path / "copy")
    folder.run(5, day)
    full = folder.made[4]
    assert full.is_file()

    shutil.copytree(tmp_path / "copy", source, dirs_exist_ok=True)
    folder.clean(day - 1)
    folder.run(day, day + 40)

    assert full.is_file()
    assert full.relative_to(folder.data).as_posix() in folder.plan(day + 39).pins


# ==================== 钉子的标记 ====================


def _pin_marker(path: Path) -> Path:
    return path.with_name(f"{path.name}.pinned")


def _confirm(folder: Folder, path: Path, day: int) -> None:
    rel = path.relative_to(folder.data).as_posix()
    pin = folder.plan(day).pins[rel]
    br.confirm_pin(folder.data, br.SeenPin(rel, pin.at, pin.tables), POLICY, now=FIRST + timedelta(days=day, hours=2))


@pytest.mark.parametrize("renamed", [False, True])
def test_the_pin_marker_stays_until_the_user_confirms(folder: Folder, renamed: bool) -> None:
    folder.run(0, 10)
    full = folder.made[4]
    assert _pin_marker(full).is_file()
    if renamed:  # 改名后还没清理过就确认: 原处的标记也得去掉, 不然下次又钉回来
        place = full.with_name(full.name.replace("pre-x", "pre-renamed"))
        full.rename(place)
        full = place

    _confirm(folder, full, 9)
    assert not _pin_marker(folder.made[4]).exists() and not _pin_marker(full).exists()
    folder.run(10, 40)

    assert not full.is_file(), "确认过的照平时规则清"


def test_an_unreadable_pin_marker_still_pins(folder: Folder) -> None:
    for day in range(3):
        folder.add(day, {})
        folder.clean(day)
    _pin_marker(folder.made[1]).write_text("{", encoding="utf-8")

    folder.run(3, 30, {})

    assert folder.made[1].is_file()


def test_nothing_is_removed_when_a_pin_marker_cannot_be_written(
    folder: Folder, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder.run(0, 5)
    real = backup_state.write_json

    def full_disk(path: Path, value: object) -> None:
        if path.name.endswith(".pinned"):
            raise OSError(errno.ENOSPC, "full")
        real(path, value)

    monkeypatch.setattr(backup_state, "write_json", full_disk)

    results = folder.run(5, 20)

    assert not any(r.deleted for r in results)
    named = {w.target for r in results for w in r.warnings if w.code is br.WarningCode.RECORDS_DAMAGED}
    assert named == {br.PINS_FILE}, "系统没说是哪个文件时按状态文件报"


def test_the_warning_names_the_file_that_cannot_be_written(folder: Folder, monkeypatch: pytest.MonkeyPatch) -> None:
    folder.run(0, 5)
    real = backup_state.write_json

    def full_disk(path: Path, value: object) -> None:
        if path.name.endswith(".pinned"):
            raise OSError(errno.ENOSPC, "full", f"{path}.tmp")
        real(path, value)

    monkeypatch.setattr(backup_state, "write_json", full_disk)

    results = folder.run(5, 20)

    named = {w.target for r in results for w in r.warnings if w.code is br.WarningCode.RECORDS_DAMAGED}
    assert named and all(name.startswith("backups/") and name.endswith(".pinned") for name in named), named


# ==================== 不用再找之后又出现 ====================


@pytest.mark.parametrize("back_as", ["same-name", "renamed", "after-records-lost"])
def test_a_given_up_pinned_backup_is_pinned_again_when_it_returns(folder: Folder, tmp_path: Path, back_as: str) -> None:
    folder.run(0, 10)
    full = folder.made[4]
    aside = tmp_path / "aside"
    full.rename(aside)
    assert br.WarningCode.PIN_MISSING in _codes(folder.run(10, 11)[0])
    backup_sealed.dismiss(
        folder.data, full.relative_to(folder.data).as_posix(), now=FIRST + timedelta(days=10, hours=2)
    )
    after = folder.run(11, 14)
    assert br.WarningCode.PIN_MISSING not in _codes(after[-1]) and any(r.deleted for r in after)
    if back_as == "after-records-lost":  # 状态没了: 靠标记记得
        for name in BOTH:
            (folder.root / name).unlink()
        folder.run(14, 15)

    place = full if back_as != "renamed" else folder.data / full.name.replace("pre-x", "pre-back")
    aside.rename(place)
    folder.run(15, 50)

    assert place.is_file()
    if back_as != "after-records-lost":
        assert place.relative_to(folder.data).as_posix() in folder.plan(49).pins


@pytest.mark.parametrize("back_as", ["same-name", "renamed"])
def test_a_given_up_sealed_backup_is_sealed_again_after_an_old_copy_comes_back(
    folder: Folder, tmp_path: Path, back_as: str
) -> None:
    """拷贝是封存之前拷的, 覆盖后状态里没有封存这回事, 只有「不用再找」留下的标记记得."""
    for day in range(6):
        folder.add(day, {"metadata": 60 if day == 3 else 50, "wob": 100 + day})
        folder.clean(day)
    shutil.copytree(folder.data, tmp_path / "copy")
    for name in BOTH:
        (folder.root / name).unlink()
    folder.add(6, {"wob": 106})
    folder.clean(6)
    full = folder.made[2]  # 没钉过: 只靠封存保着
    rel = full.relative_to(folder.data).as_posix()
    full.unlink()
    folder.run(7, 8, {"wob": 7})
    backup_sealed.dismiss(folder.data, rel, now=FIRST + timedelta(days=7, hours=2))

    shutil.copytree(tmp_path / "copy", folder.data, dirs_exist_ok=True)
    if back_as == "renamed":
        place = full.with_name(full.name.replace("pre-x", "pre-back"))
        full.rename(place)
        full = place
    assert full.is_file()
    folder.run(8, 45, {"wob": 7})

    assert full.is_file()
    assert full.relative_to(folder.data).as_posix() in _sealed_names(folder)
    full.unlink()  # 重新封存了: 再不见照样报
    assert br.WarningCode.SEALED_MISSING in _codes(folder.run(45, 46, {"wob": 7})[0])


def test_confirm_waits_for_the_check_results(folder: Folder) -> None:
    folder.run(0, 10)
    full = folder.made[4]
    rel = full.relative_to(folder.data).as_posix()
    pin = folder.plan(9).pins[rel]
    (folder.root / "verified.json").unlink()
    seen = br.SeenPin(rel, pin.at, pin.tables)

    with pytest.raises(br.ConfirmError) as refused:
        br.confirm_pin(folder.data, seen, POLICY, now=FIRST + timedelta(days=9, hours=2))

    assert refused.value.code == "busy"
    folder.clean(9)  # 重查完就能确认
    br.confirm_pin(folder.data, seen, POLICY, now=FIRST + timedelta(days=9, hours=3))


@pytest.mark.parametrize("day", [10, 20])
def test_a_pinned_backup_whose_name_and_time_both_changed_survives_giving_up(folder: Folder, day: int) -> None:
    folder.run(0, day)
    full = folder.made[4]
    place = full.with_name(full.name.replace("pre-x", "pre-cloud"))
    full.rename(place)
    os.utime(place, (place.stat().st_atime, place.stat().st_mtime + 3600))

    assert br.WarningCode.PIN_MISSING in _codes(folder.run(day, day + 1)[0])
    backup_sealed.dismiss(
        folder.data, folder.made[4].relative_to(folder.data).as_posix(), now=FIRST + timedelta(days=day, hours=2)
    )
    results = folder.run(day + 1, day + 40)

    assert place.is_file()
    assert br.WarningCode.PIN_MISSING not in _codes(results[-1]) and any(r.deleted for r in results)
    assert place.relative_to(folder.data).as_posix() in folder.plan(day + 39).pins


@pytest.mark.parametrize(
    ("suffix", "released"), [("pinned", False), ("pinned", True), ("sealed", False), ("sealed", True)]
)
def test_a_marker_that_cannot_be_read_for_a_moment_stops_that_round_only(
    folder: Folder, monkeypatch: pytest.MonkeyPatch, suffix: str, released: bool
) -> None:
    names = _sealed_at_day_6(folder)
    folder.run(7, 8, {"wob": 7})
    if released:
        (folder.data / names[3]).unlink()
        folder.run(8, 9, {"wob": 7})
        backup_sealed.dismiss(folder.data, names[3], now=FIRST + timedelta(days=8, hours=2))
    marker = folder.data / f"{names[3]}.{suffix}"
    before = marker.read_bytes()
    real_bytes, real_text = Path.read_bytes, Path.read_text

    def busy_bytes(path: Path) -> bytes:
        if path == marker:
            raise PermissionError(errno.EACCES, "busy")
        return real_bytes(path)

    def busy_text(path: Path, *args: Any, **kwargs: Any) -> str:
        if path == marker:
            raise PermissionError(errno.EACCES, "busy")
        return real_text(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", busy_bytes)
        patch.setattr(Path, "read_text", busy_text)
        (result,) = folder.run(9, 10, {"wob": 7})

    assert not result.deleted and br.WarningCode.RECORDS_DAMAGED in _codes(result)
    assert marker.read_bytes() == before, "读不了的标记不覆盖"
    after = folder.run(10, 30, {"wob": 7})
    assert br.WarningCode.RECORDS_DAMAGED not in _codes(after[-1])
    assert any(r.deleted for r in after)
    assert all("marker~unreadable" not in pin.tables for pin in folder.plan(29).pins.values())


# ==================== 只丢检查结果 ====================


def test_losing_only_the_check_results_seals_nothing(folder: Folder) -> None:
    folder.run(0, 30)
    (folder.root / "verified.json").unlink()

    results = folder.run(30, 33)

    assert not _markers(folder)
    assert not _codes(results[0]) & {br.WarningCode.RECORDS_DAMAGED, br.WarningCode.SEALED}
    assert results[0].deleted and (folder.root / "verified.json").is_file()


# ==================== 批量 ====================


def _sealed_names(folder: Folder) -> set[str]:
    return {item.name for item in backup_sealed.list_sealed(folder.data, now=FIRST + timedelta(days=13, hours=2))}


def test_all_missing_sealed_backups_can_be_given_up_at_once(folder: Folder) -> None:
    names = _sealed_at_day_6(folder)
    gone = [names[1], names[2]]
    for name in gone:
        (folder.data / name).unlink()
    stuck = folder.run(7, 14, {"wob": 7})
    assert br.WarningCode.SEALED_MISSING in _codes(stuck[-1]) and not any(r.deleted for r in stuck)
    now = FIRST + timedelta(days=13, hours=2)

    with pytest.raises(br.ConfirmError):  # 有一份对不上就整批不做
        backup_sealed.dismiss_missing(folder.data, [*gone, names[0]], now=now)
    backup_sealed.dismiss_missing(folder.data, gone, now=now)
    after = folder.run(14, 16, {"wob": 7})

    assert br.WarningCode.SEALED_MISSING not in _codes(after[-1])
    assert any(r.deleted for r in after)


def test_contents_held_only_by_the_selected_ones_are_listed(folder: Folder) -> None:
    for day in range(6):
        folder.add(day, {"metadata": 60 if day in (2, 3) else 50, "wob": 100 + day})
        folder.clean(day)
    for name in BOTH:
        (folder.root / name).unlink()
    folder.add(6, {"wob": 106})
    folder.clean(6)
    now = FIRST + timedelta(days=6, hours=2)
    two = [_sealed_item(folder, folder.made[d].relative_to(folder.data).as_posix(), 6) for d in (2, 3)]
    seen = [(item.name, item.size) for item in two]

    (alone,) = backup_sealed.unique_contents(folder.data, seen[:1], now=now)
    both = backup_sealed.unique_contents(folder.data, seen, now=now)

    assert not [e for e in alone.entries if e.table == "metadata"], "另一份还留着"
    assert [[e.count for e in u.entries if e.table == "metadata"] for u in both] == [[10], [10]]

    with pytest.raises(br.ConfirmError):
        _remove(folder, [seen[0], (seen[1][0], seen[1][1] + 1)], now)
    assert all(folder.made[d].is_file() for d in (2, 3))
    _remove(folder, seen, now)
    assert not any(folder.made[d].exists() for d in (2, 3))


def _two_copies(folder: Folder) -> list[tuple[str, int]]:
    """第 2、3 天两份都多 10 部影片, 互相作证; 之后全部封存."""
    for day in range(6):
        folder.add(day, {"metadata": 60 if day in (2, 3) else 50, "wob": 100 + day})
        folder.clean(day)
    for name in BOTH:
        (folder.root / name).unlink()
    folder.add(6, {"wob": 106})
    folder.clean(6)
    items = [_sealed_item(folder, folder.made[d].relative_to(folder.data).as_posix(), 6) for d in (2, 3)]
    return [(item.name, item.size) for item in items]


def test_two_pages_cannot_both_remove_copies_that_vouch_for_each_other(folder: Folder) -> None:
    first, second = _two_copies(folder)
    now = FIRST + timedelta(days=6, hours=2)
    (a,) = backup_sealed.unique_contents(folder.data, [first], now=now)
    (b,) = backup_sealed.unique_contents(folder.data, [second], now=now)

    backup_sealed.remove_sealed(folder.data, [first], {first[0]: a.basis}, now=now)
    with pytest.raises(br.ConfirmError) as refused:
        backup_sealed.remove_sealed(folder.data, [second], {second[0]: b.basis}, now=now)

    assert refused.value.code == "changed"
    assert (folder.data / second[0]).is_file()
    (again,) = backup_sealed.unique_contents(folder.data, [second], now=now)
    assert [e.count for e in again.entries if e.table == "metadata"] == [10]


def test_a_batch_that_fails_half_way_says_how_many_left(folder: Folder, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _two_copies(folder)
    now = FIRST + timedelta(days=6, hours=2)
    basis = {u.name: u.basis for u in backup_sealed.unique_contents(folder.data, seen, now=now)}
    real = backup_sealed._append_log
    calls: list[int] = []

    def full_second_time(*args: Any, **kwargs: Any) -> None:
        calls.append(1)
        if len(calls) == 2:
            raise OSError(errno.ENOSPC, "full")
        real(*args, **kwargs)

    monkeypatch.setattr(backup_sealed, "_append_log", full_second_time)

    with pytest.raises(br.ConfirmError) as refused:
        backup_sealed.remove_sealed(folder.data, seen, basis, now=now)

    assert (refused.value.code, refused.value.moved) == ("disk_full", 1)
    assert [(folder.data / name).is_file() for name, _ in seen] == [False, True]


@pytest.mark.parametrize("failing", ["write_atomic", "_append_log", "save_state"])
def test_a_full_disk_is_named_and_the_backup_stays(
    folder: Folder, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    names = _sealed_at_day_6(folder)
    item = _sealed_item(folder, names[3], 6)

    def full(*_: object, **__: object) -> None:
        raise OSError(errno.ENOSPC, "full")

    now = FIRST + timedelta(days=6, hours=2)
    (unique,) = backup_sealed.unique_contents(folder.data, [(item.name, item.size)], now=now)
    monkeypatch.setattr(backup_sealed, failing, full)

    with pytest.raises(br.ConfirmError) as refused:
        backup_sealed.remove_sealed(folder.data, [(item.name, item.size)], {item.name: unique.basis}, now=now)

    assert refused.value.code == "disk_full"
    assert (folder.data / item.name).is_file()
    assert item.name in _sealed_names(folder)


# ==================== 第 1 轮修补复看 ====================


def test_a_print_missed_while_the_file_was_busy_is_filled_later(
    folder: Folder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """复看新 1: 钉住时文件被占没算出指纹, 之后要补上, 否则改名又改时间后「不用再找」就认不出它."""
    real = br.digest_of

    def busy(path: Path) -> str | None:
        return None if "20260605" in path.name else real(path)

    with monkeypatch.context() as patch:
        patch.setattr(br, "digest_of", busy)
        patch.setattr(backup_check, "digest_of", busy)
        folder.run(0, 10)
    folder.run(10, 20)
    full = folder.made[4]
    rel = full.relative_to(folder.data).as_posix()
    place = full.with_name(full.name.replace("pre-x", "pre-cloud"))
    full.rename(place)
    os.utime(place, (place.stat().st_atime, place.stat().st_mtime + 3600))
    folder.run(20, 21)
    backup_sealed.dismiss(folder.data, rel, now=FIRST + timedelta(days=20, hours=2))

    folder.run(21, 60)

    assert place.is_file()


@pytest.mark.parametrize("how", ["deleted", "given-up"])
def test_unchanged_contents_do_not_get_every_new_backup_sealed(folder: Folder, how: str) -> None:
    """复看新 2: 内容没变过的库, 封存的一份没了之后, 已有同内容的保着就不再加."""
    same = {"wob": 7}
    folder.run(0, 6, same)
    for name in BOTH:
        (folder.root / name).unlink()
    folder.run(6, 7, same)
    before = _sealed_names(folder)
    name = min(before)
    (folder.data / name).unlink()
    folder.run(7, 8, same)
    if how == "given-up":
        backup_sealed.dismiss(folder.data, name, now=FIRST + timedelta(days=7, hours=2))

    folder.run(8, 30, same)

    assert _sealed_names(folder) <= before


def test_opening_the_page_again_does_not_reread_the_backups(folder: Folder, monkeypatch: pytest.MonkeyPatch) -> None:
    """复看新 3: 算过的指纹记着, 第二次打开不重读."""
    names = _sealed_at_day_6(folder)
    (folder.data / names[1]).unlink()
    folder.run(7, 8, {"wob": 7})
    backup_sealed.dismiss(folder.data, names[1], now=FIRST + timedelta(days=7, hours=2))
    for day in range(8, 12):
        folder.add(day, {"wob": 101})  # 和移走的那份内容一样, 还没检查过
    real = br.digest_of
    read: list[Path] = []
    monkeypatch.setattr(br, "digest_of", lambda path: read.append(path) or real(path))

    folder.plan(11)
    first = len(read)
    folder.plan(11)

    assert first and len(read) == first == len(set(read))


@pytest.mark.parametrize("twin_comes", ["before", "after-giving-up"])
def test_the_tables_of_a_missing_pin_move_onto_the_copy_that_is_kept(
    folder: Folder, tmp_path: Path, twin_comes: str
) -> None:
    """复看新 5: 原件因两张表钉着, 同内容的那份只因一张钉着; 放弃原件后另一张的记录不能丢."""
    folder.run(0, 10)
    full = folder.made[4]
    rel = full.relative_to(folder.data).as_posix()
    marker = json.loads(_pin_marker(full).read_bytes())
    twin = full.with_name(full.name.replace("pre-x", "pre-twin"))
    aside = tmp_path / "twin"
    shutil.copy2(full, aside)
    os.utime(aside, (aside.stat().st_atime, aside.stat().st_mtime + 3600))
    one_table = {key: value for key, value in marker.items() if key != "print"}
    marker["tables"]["wob"] = [2000, 1]
    _pin_marker(full).write_text(json.dumps(marker), encoding="utf-8")

    def bring_twin() -> None:
        shutil.copy2(aside, twin)
        _pin_marker(twin).write_text(json.dumps(one_table), encoding="utf-8")

    if twin_comes == "before":
        bring_twin()
    full.unlink()
    folder.run(10, 11)
    backup_sealed.dismiss(folder.data, rel, now=FIRST + timedelta(days=10, hours=2))
    if twin_comes == "after-giving-up":
        bring_twin()

    folder.run(11, 14)

    pins = folder.plan(13).pins
    assert set(pins[twin.relative_to(folder.data).as_posix()].tables) >= {"reviews", "wob"}
