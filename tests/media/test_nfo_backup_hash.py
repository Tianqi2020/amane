"""覆盖 NFO 前的备份按内容哈希比对: 已有 ``.bak`` 时, 不是 Amane 写的又不同的现有 NFO 另存一份 ``X.nfo.<sha12>.bak``."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from pathlib import Path

import pytest

from amane.library.outputs import OutputQuery, OutputsStore, is_recorded_file, set_outputs
from amane.media.nfo_backup import (
    NfoBackupOutcome,
    NfoVersion,
    RestoreOutcome,
    backup_existing_nfo,
    restore_nfo_backup,
)
from amane.parsing.nfo_files import is_nfo_backup
from amane.sources.safeopen import DatabaseUnavailable


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _own(path: Path, sha: str) -> bool:
    return True


def _not_own(path: Path, sha: str) -> bool:
    return False


def _unavailable(path: Path, sha: str) -> bool:
    raise DatabaseUnavailable("outputs.db 打不开")


@pytest.fixture
def outputs_store(tmp_path: Path) -> Iterator[OutputsStore]:
    created = OutputsStore(tmp_path / "_data" / "outputs.db")
    created.version_source = lambda: "test-version"
    previous = set_outputs(created)
    yield created
    set_outputs(previous)
    created.close()


@pytest.mark.parametrize(
    ("has_bak", "bak_text", "check", "expected"),
    [
        (False, "", _not_own, NfoBackupOutcome.BACKED_UP),
        (False, "", _own, NfoBackupOutcome.SKIPPED_OWN),
        (False, "", _unavailable, NfoBackupOutcome.BACKED_UP),
        (True, "current", _not_own, NfoBackupOutcome.SAME_AS_BACKUP),  # 哈希相同: 不另存, 不问清单
        (True, "older", _own, NfoBackupOutcome.SKIPPED_OWN),
        (True, "older", _not_own, NfoBackupOutcome.EXTRA_BACKUP),
        (True, "older", _unavailable, NfoBackupOutcome.EXTRA_BACKUP),  # 清单打不开按「不是 Amane 写的」: 宁可多备
    ],
)
@pytest.mark.asyncio
async def test_backup_branches(tmp_path: Path, has_bak: bool, bak_text: str, check, expected: NfoBackupOutcome) -> None:
    nfo = tmp_path / "ABC-123.nfo"
    nfo.write_text("current", encoding="utf-8")
    bak = tmp_path / "ABC-123.nfo.bak"
    if has_bak:
        bak.write_text(bak_text, encoding="utf-8")
    assert await backup_existing_nfo(nfo, is_amane_output=check) is expected
    extra = tmp_path / f"ABC-123.nfo.{_sha('current')[:12]}.bak"
    assert extra.exists() is (expected is NfoBackupOutcome.EXTRA_BACKUP)
    assert nfo.exists() is (expected not in {NfoBackupOutcome.BACKED_UP, NfoBackupOutcome.EXTRA_BACKUP})
    if expected is NfoBackupOutcome.EXTRA_BACKUP:
        assert extra.read_text(encoding="utf-8") == "current"
        assert bak.read_text(encoding="utf-8") == "older"  # 「那一份」备份不动
        assert not is_nfo_backup(extra)  # 读取与还原认不出它


@pytest.mark.asyncio
async def test_missing_nfo_does_nothing(tmp_path: Path) -> None:
    assert await backup_existing_nfo(tmp_path / "ABC-123.nfo", is_amane_output=_not_own) is NfoBackupOutcome.NONE


@pytest.mark.asyncio
async def test_amane_mirror_marker_counts_as_own_without_asking(tmp_path: Path) -> None:
    nfo = tmp_path / "movie.nfo"
    nfo.write_text('<!-- amane-movie-nfo source="ABC-123.nfo" -->\n<movie/>', encoding="utf-8")
    (tmp_path / "movie.nfo.bak").write_text("old", encoding="utf-8")
    assert await backup_existing_nfo(nfo, is_amane_output=_not_own) is NfoBackupOutcome.SKIPPED_OWN


@pytest.mark.asyncio
async def test_extra_backup_is_idempotent_and_escalates_on_name_clash(tmp_path: Path) -> None:
    nfo = tmp_path / "ABC-123.nfo"
    (tmp_path / "ABC-123.nfo.bak").write_text("older", encoding="utf-8")
    sha = _sha("current")
    # 同名文件已存在且哈希相同: 不重复另存
    nfo.write_text("current", encoding="utf-8")
    (tmp_path / f"ABC-123.nfo.{sha[:12]}.bak").write_text("current", encoding="utf-8")
    assert await backup_existing_nfo(nfo, is_amane_output=_not_own) is NfoBackupOutcome.SAME_AS_BACKUP
    assert nfo.exists()
    # 同名文件已存在但内容不同 (12 位前缀撞了): 改用 16 位
    (tmp_path / f"ABC-123.nfo.{sha[:12]}.bak").write_text("someone else", encoding="utf-8")
    assert await backup_existing_nfo(nfo, is_amane_output=_not_own) is NfoBackupOutcome.EXTRA_BACKUP
    assert (tmp_path / f"ABC-123.nfo.{sha[:16]}.bak").read_text(encoding="utf-8") == "current"
    # 16 位也被占且内容不同: 用全哈希
    nfo.write_text("current", encoding="utf-8")
    (tmp_path / f"ABC-123.nfo.{sha[:16]}.bak").write_text("someone else", encoding="utf-8")
    assert await backup_existing_nfo(nfo, is_amane_output=_not_own) is NfoBackupOutcome.EXTRA_BACKUP
    assert (tmp_path / f"ABC-123.nfo.{sha}.bak").read_text(encoding="utf-8") == "current"


@pytest.mark.asyncio
async def test_restore_goes_back_one_version_or_to_the_first(tmp_path: Path) -> None:
    nfo = tmp_path / "ABC-123.nfo"
    (tmp_path / "ABC-123.nfo.bak").write_text("older", encoding="utf-8")
    nfo.write_text("current", encoding="utf-8")
    await backup_existing_nfo(nfo, is_amane_output=_not_own)
    nfo.write_text("amane output", encoding="utf-8")
    video = tmp_path / "ABC-123.mp4"
    assert await restore_nfo_backup(video) is RestoreOutcome.RESTORED
    assert nfo.read_text(encoding="utf-8") == "current"  # 默认回到上一版 (带哈希的那份)
    assert (tmp_path / "ABC-123.nfo.bak").read_text(encoding="utf-8") == "older"
    assert await restore_nfo_backup(video, version=NfoVersion.ORIGINAL) is RestoreOutcome.RESTORED
    assert nfo.read_text(encoding="utf-8") == "older"


@pytest.mark.asyncio(loop_scope="function")
async def test_extra_backup_move_is_recorded_in_the_outputs_ledger(outputs_store: OutputsStore, tmp_path: Path) -> None:
    nfo = tmp_path / "ABC-123.nfo"
    nfo.write_text("current", encoding="utf-8")
    (tmp_path / "ABC-123.nfo.bak").write_text("older", encoding="utf-8")
    assert (
        await backup_existing_nfo(nfo, library_root=tmp_path, is_amane_output=_not_own) is NfoBackupOutcome.EXTRA_BACKUP
    )
    rows, _ = outputs_store.list_rows(OutputQuery(include_history=True), limit=100)
    moves = {(r["action"], Path(r["path"]).name) for r in rows}
    assert ("move_in", f"ABC-123.nfo.{_sha('current')[:12]}.bak") in moves


@pytest.mark.asyncio(loop_scope="function")
async def test_is_recorded_file_matches_only_a_same_hash_file_row(outputs_store: OutputsStore, tmp_path: Path) -> None:
    from amane.library import outputs

    nfo = tmp_path / "ABC-123.nfo"
    nfo.write_text("amane wrote this", encoding="utf-8")
    assert is_recorded_file(nfo, _sha("amane wrote this")) is False  # 清单里没有
    outputs.record_write(nfo, kind=outputs.OutputKind.NFO, library_root=tmp_path, existed=False)
    assert is_recorded_file(nfo, _sha("amane wrote this")) is True
    assert is_recorded_file(nfo, _sha("someone replaced it")) is False  # 内容变了: 不再是 Amane 写的那份
    assert await backup_existing_nfo(nfo, is_amane_output=is_recorded_file) is NfoBackupOutcome.SKIPPED_OWN


@pytest.mark.asyncio(loop_scope="function")
async def test_restored_user_original_is_backed_up_again_not_treated_as_amane_output(
    outputs_store: OutputsStore, tmp_path: Path
) -> None:
    """备份 -> Amane 写入 -> 还原 -> 再整理: 还原回来的用户原文 (清单里是 move_in) 不是 Amane 写的, 覆盖前必须再备份."""
    from amane.library import outputs

    video = tmp_path / "ABC-123.mp4"
    nfo = tmp_path / "ABC-123.nfo"
    nfo.write_text("user original", encoding="utf-8")
    assert (
        await backup_existing_nfo(nfo, library_root=tmp_path, is_amane_output=is_recorded_file)
        is NfoBackupOutcome.BACKED_UP
    )
    nfo.write_text("amane output", encoding="utf-8")
    outputs.record_write(nfo, kind=outputs.OutputKind.NFO, library_root=tmp_path, existed=False)
    assert await restore_nfo_backup(video, library_root=tmp_path) is not None
    assert nfo.read_text(encoding="utf-8") == "user original"
    assert is_recorded_file(nfo, _sha("user original")) is False  # move_in 追不到 create / replace

    assert (
        await backup_existing_nfo(nfo, library_root=tmp_path, is_amane_output=is_recorded_file)
        is NfoBackupOutcome.BACKED_UP
    )
    assert (tmp_path / "ABC-123.nfo.bak").read_text(encoding="utf-8") == "user original"


@pytest.mark.asyncio(loop_scope="function")
async def test_amane_output_moved_by_amane_is_still_recognised(outputs_store: OutputsStore, tmp_path: Path) -> None:
    """Amane 写的 NFO 随目录整理被挪走 (清单里是 move_in, 来源那条同哈希是 create): 仍是 Amane 的."""
    from amane.library import outputs
    from amane.library.fsops import move, rename

    src = tmp_path / "old" / "ABC-123.nfo"
    src.parent.mkdir()
    src.write_text("amane output", encoding="utf-8")
    outputs.record_write(src, kind=outputs.OutputKind.NFO, library_root=tmp_path, existed=False)
    dst = tmp_path / "new" / "ABC-123.nfo"
    dst.parent.mkdir()
    move(src, dst, library_root=tmp_path, mover=rename)
    assert is_recorded_file(dst, _sha("amane output")) is True


@pytest.mark.asyncio(loop_scope="function")
async def test_repeated_backup_write_restore_round_trips_query_the_ledger_linearly(
    outputs_store: OutputsStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同一路径「备份 -> 写入 -> 还原」往返 30 次: 追来源的查询次数随往返线性增长 (每个路径键只查一次), 结果仍是用户原件."""
    from amane.library import outputs

    video = tmp_path / "ABC-123.mp4"
    nfo = tmp_path / "ABC-123.nfo"
    nfo.write_text("user original", encoding="utf-8")
    calls: list[str] = []
    real = outputs_store.rows_with_sha

    def counting(key: str, sha256: str) -> list[dict[str, object]]:
        calls.append(key)
        return real(key, sha256)

    monkeypatch.setattr(outputs_store, "rows_with_sha", counting)
    rounds = 30
    for _ in range(rounds):
        await backup_existing_nfo(nfo, library_root=tmp_path, is_amane_output=is_recorded_file)
        nfo.write_text("amane output", encoding="utf-8")
        outputs.record_write(nfo, kind=outputs.OutputKind.NFO, library_root=tmp_path, existed=False)
        assert await restore_nfo_backup(video, library_root=tmp_path) is not None
        assert is_recorded_file(nfo, _sha("user original")) is False
    assert len(calls) <= 4 * rounds  # 线性: 每轮常数次, 不随历史行数增长
    assert nfo.read_text(encoding="utf-8") == "user original"


@pytest.mark.asyncio(loop_scope="function")
async def test_amane_output_moved_many_times_is_still_recognised(outputs_store: OutputsStore, tmp_path: Path) -> None:
    """Amane 写的 NFO 连续被整理挪动 8 次 (超过原来的 4 层上限), 仍认得是 Amane 的."""
    from amane.library import outputs
    from amane.library.fsops import move, rename

    current = tmp_path / "d0" / "ABC-123.nfo"
    current.parent.mkdir()
    current.write_text("amane output", encoding="utf-8")
    outputs.record_write(current, kind=outputs.OutputKind.NFO, library_root=tmp_path, existed=False)
    for i in range(1, 9):
        nxt = tmp_path / f"d{i}" / "ABC-123.nfo"
        nxt.parent.mkdir()
        move(current, nxt, library_root=tmp_path, mover=rename)
        current = nxt
    assert is_recorded_file(current, _sha("amane output")) is True
    assert is_recorded_file(current, _sha("someone else")) is False
