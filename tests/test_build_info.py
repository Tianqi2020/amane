"""代码版本: git 提交号、+dirty、环境变量、生成文件与包版本的回退顺序."""

from __future__ import annotations

import subprocess
import sys
from types import ModuleType
from typing import TYPE_CHECKING

import pytest

from amane import build_info
from amane.version import get_version

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv(build_info.COMMIT_ENV, raising=False)
    build_info.code_version.cache_clear()
    yield
    build_info.code_version.cache_clear()


def _fake_git(outputs: Mapping[tuple[str, ...], str | None]) -> Callable[..., subprocess.CompletedProcess[str]]:
    def run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        out = outputs[tuple(cmd[1:])]
        if out is None:
            return subprocess.CompletedProcess(cmd, 128, "", "fatal")
        return subprocess.CompletedProcess(cmd, 0, out + "\n", "")

    return run


REV = ("rev-parse", "--short=12", "HEAD")
STATUS = ("status", "--porcelain")


def test_real_git_returns_commit() -> None:
    """本仓库 (或其 worktree) 是 git 检出: 取到 12 位十六进制提交号, 可带 +dirty."""
    version = build_info.code_version()
    head = version.removesuffix("+dirty")
    assert len(head) == 12
    int(head, 16)


@pytest.mark.parametrize(
    ("outputs", "expected"),
    [
        ({REV: "abc123def456", STATUS: ""}, "abc123def456"),
        ({REV: "abc123def456", STATUS: " M src/a.py"}, "abc123def456+dirty"),
        ({REV: None, STATUS: ""}, None),
    ],
    ids=["clean", "dirty", "no-repo"],
)
def test_git_commit_id(
    monkeypatch: pytest.MonkeyPatch, outputs: Mapping[tuple[str, ...], str | None], expected: str | None
) -> None:
    monkeypatch.setattr(build_info.subprocess, "run", _fake_git(outputs))
    assert build_info.git_commit_id() == expected


def test_falls_back_to_package_version_without_git(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_: object, **__: object) -> None:
        raise FileNotFoundError("git")

    monkeypatch.setattr(build_info.subprocess, "run", boom)
    monkeypatch.setitem(sys.modules, build_info.GENERATED_MODULE, None)
    assert build_info.code_version() == get_version()


def test_result_is_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, ...]] = []
    outputs: dict[tuple[str, ...], str | None] = {REV: "aaaaaaaaaaaa", STATUS: ""}

    def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(tuple(cmd))
        return _fake_git(outputs)(cmd, **kwargs)

    monkeypatch.setattr(build_info.subprocess, "run", run)
    assert build_info.code_version() == "aaaaaaaaaaaa"
    assert build_info.code_version() == "aaaaaaaaaaaa"
    assert len(calls) == 2  # rev-parse + status, 只算一次


def test_env_variable_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(build_info.COMMIT_ENV, " deadbeefcafe ")
    assert build_info.code_version() == "deadbeefcafe"


@pytest.mark.parametrize(
    ("frozen", "git", "expected"), [(True, "gitgitgitgit", "packed123456"), (False, "gitgitgitgit", "gitgitgitgit")]
)
def test_frozen_reads_generated_module_and_skips_git(
    monkeypatch: pytest.MonkeyPatch, frozen: bool, git: str, expected: str
) -> None:
    module = ModuleType(build_info.GENERATED_MODULE)
    module.__dict__["COMMIT"] = "packed123456"
    monkeypatch.setitem(sys.modules, build_info.GENERATED_MODULE, module)
    monkeypatch.setattr(sys, "frozen", frozen, raising=False)
    monkeypatch.setattr(build_info.subprocess, "run", _fake_git({REV: git, STATUS: ""}))
    assert build_info.code_version() == expected


def test_frozen_without_generated_module_uses_package_version(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, build_info.GENERATED_MODULE, None)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert build_info.code_version() == get_version()


def test_version_is_read_once_and_falls_back(monkeypatch) -> None:
    """(fork) 依赖更新中读不到包信息时不抛错; 运行中不再现查."""
    from amane import version as module

    def gone(_: str) -> str:
        raise LookupError("gone")

    before = module.get_version()
    monkeypatch.setattr(module, "version", gone)
    assert module.get_version() == before
    assert module._read_version() == "unknown"
