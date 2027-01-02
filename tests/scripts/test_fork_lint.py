"""scripts/fork_lint.py: 只查 fork 加的行."""

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import fork_lint

UPSTREAM = """def first(value: int) -> int:
    return value


def second(value: int) -> int:
    total = value
    total += 1
    total += 2
    total += 3
    total += 4
    return total
"""


def _git(root: Path, *args: str) -> str:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
    return subprocess.run(
        ["git", "-C", str(root), *identity, *args], capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, str]:
    """上游提交里一个模块; 返回 (仓库, 基线提交)."""
    package = tmp_path / "src" / "amane"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "up.py").write_text(UPSTREAM, encoding="utf-8")
    _git(tmp_path, "init", "--quiet")
    _git(tmp_path, "config", "core.autocrlf", "false")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "--quiet", "-m", "upstream")
    return tmp_path, _git(tmp_path, "rev-parse", "HEAD")


@pytest.mark.parametrize(
    ("old", "new", "rules"),
    [
        ("    return value\n", "    return value + 1\n", ["FORK001"]),
        ("    return value\n", "    return value + 1  # (fork) 加一\n", []),
        ("    return value\n", "    # 只加了注释\n    return value\n", []),
        ("    return value\n", "    import os  # (fork)\n\n    return value + len(os.sep)\n", ["FORK002"]),
        ("    return value\n", "    import os  # noqa: PLC0415\n\n    return len(os.sep)  # (fork)\n", ["FORK004"]),
        (
            "def first(value: int) -> int:",
            "def first(\n    value: int,\n) -> int:",
            ["FORK007"],
        ),
    ],
)
def test_only_fork_lines_are_checked(repo: tuple[Path, str], old: str, new: str, rules: list[str]) -> None:
    root, base = repo
    (root / "src" / "amane" / "up.py").write_text(UPSTREAM.replace(old, new), encoding="utf-8")
    assert [item.rule for item in fork_lint.check(root, base, ("py",))] == rules


def test_fix_marks_hoists_and_keeps_cycles(repo: tuple[Path, str]) -> None:
    root, base = repo
    package = root / "src" / "amane"
    (package / "up.py").write_text(UPSTREAM.replace("total += 4", "total += 40"), encoding="utf-8")
    (package / "one.py").write_text("def use() -> int:\n    from . import two\n\n    return two.N\n", encoding="utf-8")
    (package / "two.py").write_text("from . import one\n\nN = one.__name__\n", encoding="utf-8")
    (package / "three.py").write_text("def sep() -> str:\n    import os\n\n    return os.sep\n", encoding="utf-8")

    assert fork_lint.main(["--fix", "--only", "py", "--base", base, "--root", str(root)]) == 0
    assert "    # (fork)\n    total += 40\n" in (package / "up.py").read_text(encoding="utf-8")
    assert "from . import two  # noqa: PLC0415 避免循环导入" in (package / "one.py").read_text(encoding="utf-8")
    assert (package / "three.py").read_text(encoding="utf-8").startswith("import os\n")
