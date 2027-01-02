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


def _commit(author: str = "amane-fork", committer: str = "amane-fork", zone: str = "+0000", message: str = "x") -> str:
    date = f"2026-01-02T03:04:05 {zone}"
    env = {
        "GIT_AUTHOR_NAME": author,
        "GIT_AUTHOR_EMAIL": "a@example.invalid",
        "GIT_AUTHOR_DATE": date,
        "GIT_COMMITTER_NAME": committer,
        "GIT_COMMITTER_EMAIL": "a@example.invalid",
        "GIT_COMMITTER_DATE": date,
    }
    _git("-c", "commit.gpgsign=false", "commit", "--allow-empty", "--no-verify", "-qm", message, env=env)
    return _git("rev-parse", "HEAD")


@pytest.fixture
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.chdir(tmp_path)
    _git("init", "-q")
    return _commit()


@pytest.mark.parametrize(
    ("kwargs", "word"),
    [({"author": "Claude"}, "作者名"), ({"committer": "Someone"}, "提交者名"), ({"zone": "+0700"}, "提交时区")],
)
def test_bad_commit_is_reported(
    base: str, capsys: pytest.CaptureFixture[str], kwargs: dict[str, str], word: str
) -> None:
    _commit(**kwargs)
    assert check_commit_meta.main([f"{base}..HEAD"]) == 1
    err = capsys.readouterr().err
    assert word in err and "Claude" not in err and "Someone" not in err and "+0700" not in err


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


@pytest.mark.parametrize(
    ("message", "word"),
    [
        ("x\n\nClaude-Session: https://example.invalid/s", "会话链接行"),
        ("x\n\nCo-Authored-By: Claude <noreply@example.invalid>", "署名行"),
        ("x\n\nco-authored-by: Someone <a@anthropic.com>", "署名行"),
        ("x\n\n\U0001f916 Generated with [Claude Code](https://example.invalid)", "署名行"),
    ],
)
def test_session_link_and_signature_are_reported(
    base: str, capsys: pytest.CaptureFixture[str], message: str, word: str
) -> None:
    _commit(message=message)
    assert check_commit_meta.main([f"{base}..HEAD"]) == 1
    assert word in capsys.readouterr().err


def test_mentioning_claude_in_text_passes(base: str) -> None:
    _commit(message="docs: Claude 相关说明\n\nCo-Authored-By: Claudette <c@example.invalid>")
    assert check_commit_meta.main([f"{base}..HEAD"]) == 0


def test_only_listed_commits_are_excepted(base: str, monkeypatch: pytest.MonkeyPatch) -> None:
    listed = _commit(zone="+0700")
    monkeypatch.setitem(check_commit_meta.KNOWN_EXCEPTIONS, listed, "test")
    assert check_commit_meta.main([f"{base}..HEAD"]) == 0
    _commit(zone="+0700")
    assert check_commit_meta.main([f"{base}..HEAD"]) == 1


def test_known_exceptions_are_exactly_the_listed_full_shas() -> None:
    listed = check_commit_meta.KNOWN_EXCEPTIONS
    assert sorted(sha[:9] for sha in listed) == ["046714320", "1a621561b", "74e2c02d2", "8a7057bf3", "ce1f07110"]
    assert all(len(sha) == 40 and "Q575" in why for sha, why in listed.items())


def test_ci_range_skips_upstream(base: str) -> None:
    theirs = _commit(author="someone", committer="someone", zone="+0800")
    _git("update-ref", "refs/remotes/upstream/main", theirs)
    head = _commit()
    assert check_commit_meta.main([head, "--not", base, "--remotes=upstream"]) == 0
    assert check_commit_meta.main([f"{base}..{head}"]) == 1


def test_push_to_main_ignores_other_remote_branches(base: str, monkeypatch: pytest.MonkeyPatch) -> None:
    bad = _commit(zone="+0700")
    _git("update-ref", "refs/remotes/origin/integ", bad)

    def push(target: str) -> int:
        monkeypatch.setattr("sys.stdin", io.StringIO(f"refs/heads/x {bad} {target} {base}\n"))
        return check_commit_meta.main(["--pre-push", "origin"])

    assert push("refs/heads/x") == 0
    assert push("refs/heads/main") == 1


def _tag(name: str, tagger: str, zone: str) -> str:
    env = {
        "GIT_COMMITTER_NAME": tagger,
        "GIT_COMMITTER_EMAIL": "a@example.invalid",
        "GIT_COMMITTER_DATE": f"2026-01-02T03:04:05 {zone}",
    }
    _git("-c", "tag.gpgsign=false", "tag", "-a", "-m", "release", name, env=env)
    return _git("rev-parse", f"refs/tags/{name}")


def _push_tag(monkeypatch: pytest.MonkeyPatch, sha: str) -> int:
    monkeypatch.setattr("sys.stdin", io.StringIO(f"refs/tags/t {sha} refs/tags/t {'0' * 40}\n"))
    return check_commit_meta.main(["--pre-push", "origin"])


def test_pre_push_checks_annotated_tagger(
    base: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """(Q575) 注释标签的标签者名与时区也在推送前查."""
    assert _push_tag(monkeypatch, _tag("good", "amane-fork", "+0000")) == 0
    assert _push_tag(monkeypatch, _tag("bad", "Someone", "+0700")) == 1
    err = capsys.readouterr().err
    assert "标签者名" in err and "标签时区" in err and "Someone" not in err and "+0700" not in err


def test_pre_push_skips_upstream_tag(base: str, monkeypatch: pytest.MonkeyPatch) -> None:
    theirs = _commit(author="someone", committer="someone", zone="+0800")
    _git("update-ref", "refs/remotes/upstream/main", theirs)
    assert _push_tag(monkeypatch, _tag("up", "someone", "+0800")) == 0


def test_web_merge_commit_is_reported(base: str) -> None:
    main = _git("symbolic-ref", "--short", "HEAD")
    _git("checkout", "-qb", "side")
    _commit(message="side")
    _git("checkout", "-q", main)
    _commit(message="mine")
    env = {
        "GIT_AUTHOR_NAME": "amane-fork",
        "GIT_AUTHOR_EMAIL": "a@example.invalid",
        "GIT_AUTHOR_DATE": "2026-01-02T03:04:05 +0700",
        "GIT_COMMITTER_NAME": "GitHub",
        "GIT_COMMITTER_EMAIL": "a@example.invalid",
        "GIT_COMMITTER_DATE": "2026-01-02T03:04:05 +0700",
    }
    _git("-c", "commit.gpgsign=false", "merge", "--no-ff", "--no-verify", "-qm", "Merge pull request", "side", env=env)
    assert check_commit_meta.violations([f"{base}..HEAD"]) == [
        f"{_git('rev-parse', 'HEAD')[:9]}: 提交者名、作者时区、提交时区"
    ]
