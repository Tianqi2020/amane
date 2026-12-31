"""(fork, Q575) 提交元数据检查: 名字或时区不对的提交不让过."""

from __future__ import annotations

import io
import os
import subprocess
from typing import TYPE_CHECKING

import pytest

from scripts import check_commit_meta

if TYPE_CHECKING:
    from pathlib import Path


def _git(*args: str, env: dict[str, str] | None = None) -> str:
    return subprocess.run(
        ["git", *args], check=True, capture_output=True, text=True, env={**os.environ, **(env or {})}
    ).stdout.strip()


def _commit(author: str = "amane-fork", committer: str = "amane-fork", zone: str = "+0000") -> str:
    date = f"2026-01-02T03:04:05 {zone}"
    env = {
        "GIT_AUTHOR_NAME": author,
        "GIT_AUTHOR_EMAIL": "a@example.invalid",
        "GIT_AUTHOR_DATE": date,
        "GIT_COMMITTER_NAME": committer,
        "GIT_COMMITTER_EMAIL": "a@example.invalid",
        "GIT_COMMITTER_DATE": date,
    }
    _git("-c", "commit.gpgsign=false", "commit", "--allow-empty", "--no-verify", "-qm", "x", env=env)
    return _git("rev-parse", "HEAD")


@pytest.fixture
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.chdir(tmp_path)
    _git("init", "-q")
    return _commit()


@pytest.mark.parametrize(
    ("kwargs", "word"),
    [({"author": "Claude"}, "作者名"), ({"committer": "Someone"}, "提交者名"), ({"zone": "-0400"}, "提交时区")],
)
def test_bad_commit_is_reported(
    base: str, capsys: pytest.CaptureFixture[str], kwargs: dict[str, str], word: str
) -> None:
    _commit(**kwargs)
    assert check_commit_meta.main([f"{base}..HEAD"]) == 1
    err = capsys.readouterr().err
    assert word in err and "Claude" not in err and "Someone" not in err and "-0400" not in err


def test_good_commit_passes(base: str) -> None:
    _commit()
    assert check_commit_meta.main([f"{base}..HEAD"]) == 0


def test_pre_push_skips_upstream_and_already_pushed(base: str, monkeypatch: pytest.MonkeyPatch) -> None:
    theirs = _commit(author="someone", committer="someone", zone="+0800")
    _git("update-ref", "refs/remotes/upstream/main", theirs)
    mine = _commit()

    def push(head: str) -> int:
        monkeypatch.setattr("sys.stdin", io.StringIO(f"refs/heads/x {head} refs/heads/x {'0' * 40}\n"))
        return check_commit_meta.main(["--pre-push", "origin"])

    assert push(mine) == 0
    bad = _commit(zone="+0800")
    assert push(bad) == 1
    _git("update-ref", "refs/remotes/origin/x", bad)
    assert push(bad) == 0
