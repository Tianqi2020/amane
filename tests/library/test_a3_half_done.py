"""(fork) 放回 / 撤回 / 还原只做了一半: 要说清哪几步没做成、文件现在在哪, 能续做的下次续做."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest

from amane import failures
from amane.api.routes.duplicate_reviews import _Split
from amane.app.alerts import AlertBoard
from amane.db.repo_types import _utcnow
from amane.library import fsops, undo_trash
from amane.library.discard import DiscardError, place_back

if TYPE_CHECKING:
    from amane.library.journal import ChangeJournal


@pytest.fixture
def board():
    board = AlertBoard()
    failures.bind(board)
    yield board
    failures.bind(None)


def _fail_moves(monkeypatch: pytest.MonkeyPatch, fail: set[int]) -> None:
    """第 N 次 (从 1 起) 挪动报错."""
    real = fsops.move
    calls = {"n": 0}

    def move(*args: object, **kwargs: object) -> None:
        calls["n"] += 1
        if calls["n"] in fail:
            raise PermissionError("offline")
        real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(fsops, "move", move)


def _pair(tmp_path: Path) -> list[tuple[Path, Path]]:
    (tmp_path / "temp").mkdir(exist_ok=True)
    (tmp_path / "lib").mkdir(exist_ok=True)
    moves = []
    for name in ("a.mp4", "a.srt"):
        source = tmp_path / "temp" / name
        source.write_text(name, encoding="utf-8")
        moves.append((source, tmp_path / "lib" / name))
    return moves


def test_place_back_names_files_it_could_not_take_back_and_resumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, board: AlertBoard
) -> None:
    moves = _pair(tmp_path)
    _fail_moves(monkeypatch, {2, 3})  # 第二个放不回, 第一个也退不回去

    with pytest.raises(DiscardError) as caught:
        place_back(moves, [tmp_path / "lib"])
    assert str(moves[0][1]) in str(caught.value)
    assert "已退回" not in str(caught.value)
    assert len(board.items()) == 1

    monkeypatch.undo()
    again = _pair(tmp_path)  # 重新解压出的同样内容
    place_back(again, [tmp_path / "lib"])
    assert sorted(p.name for p in (tmp_path / "lib").iterdir()) == ["a.mp4", "a.srt"]
    assert board.items() == []


def test_place_back_says_rolled_back_only_when_it_was(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    moves = _pair(tmp_path)
    _fail_moves(monkeypatch, {2})

    with pytest.raises(DiscardError, match="已退回"):
        place_back(moves, [tmp_path / "lib"])
    assert list((tmp_path / "lib").iterdir()) == []


def test_place_back_never_takes_a_different_file_as_placed(tmp_path: Path) -> None:
    moves = _pair(tmp_path)
    moves[0][1].write_text("another", encoding="utf-8")

    with pytest.raises(DiscardError, match="原位置已被占用"):
        place_back(moves, [tmp_path / "lib"])


def test_undo_trash_reports_where_the_file_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, board: AlertBoard
) -> None:
    trashed, original = tmp_path / "trash.mp4", tmp_path / "a.mp4"
    trashed.write_text("v", encoding="utf-8")
    _fail_moves(monkeypatch, {1})

    message = undo_trash(trashed, original)

    assert message is not None
    assert str(trashed) in message
    assert len(board.items()) == 1
    monkeypatch.undo()
    assert undo_trash(trashed, original) is None
    assert original.exists()


def test_failed_write_says_where_the_original_went(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, test_mode_journal: ChangeJournal, board: AlertBoard
) -> None:
    target = tmp_path / "a.nfo"
    target.write_text("old", encoding="utf-8")

    def make() -> None:
        monkeypatch.setattr(fsops, "raw_move", _offline)
        raise OSError("disk full")

    def _offline(*_args: object) -> None:
        raise PermissionError("offline")

    with pytest.raises(OSError, match="原件没能放回原位, 现在在"):
        fsops.create(target, make)
    assert len(board.items()) == 1


@pytest.mark.asyncio
async def test_split_undo_lists_the_steps_that_failed(board: AlertBoard) -> None:
    class Repo:
        async def update_media_file(self, *_args: object, **_kwargs: object) -> None:
            raise RuntimeError("database is locked")

        async def reopen_duplicate(self, *_args: object, **_kwargs: object) -> None:
            return None

    split = _Split(cast("object", Repo()), 7, _utcnow(), 1, 2, 3, rebind_started=True)  # type: ignore[arg-type]

    assert await split.undo() == ["把文件绑回原来的影片"]
    assert "把文件绑回原来的影片" in board.items()[0].params["details"]  # 同类合成一条, 明细里写步骤
