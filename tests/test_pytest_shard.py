"""CI 分片插件 (tests/pytest_shard.py): N 份合起来正好是整套, 不重不漏; 权重大的文件分散开."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests import pytest_shard as ps

REPO = Path(__file__).resolve().parent.parent


def test_parse_shard_accepts_i_of_n_and_rejects_the_rest() -> None:
    assert ps.parse_shard("1/1") == (1, 1)
    assert ps.parse_shard("3/8") == (3, 8)
    for bad in ("3", "0/4", "5/4", "1/0", "a/b", "-1/2", ""):
        with pytest.raises(ValueError):
            ps.parse_shard(bad)


def test_assign_puts_every_file_in_exactly_one_shard_and_balances_the_heavy_ones() -> None:
    files = {f"tests/test_{i:03}.py": float(i % 17 + 1) for i in range(200)}
    files |= {"tests/test_big_a.py": 300.0, "tests/test_big_b.py": 290.0, "tests/test_big_c.py": 280.0}
    for total in (1, 2, 3, 6, 8):
        plan = ps.assign(files, total)
        assert plan.keys() == files.keys()
        assert set(plan.values()) == set(range(1, total + 1))
        loads = [sum(w for p, w in files.items() if plan[p] == shard) for shard in range(1, total + 1)]
        # LPT: 最重的一份不超过平均值加上最重的单个文件
        assert max(loads) <= sum(loads) / total + max(files.values())
    plan = ps.assign(files, 3)
    assert len({plan["tests/test_big_a.py"], plan["tests/test_big_b.py"], plan["tests/test_big_c.py"]}) == 3


def test_assign_is_deterministic_regardless_of_input_order() -> None:
    files = {f"tests/t{i}.py": float(i % 5) for i in range(50)}
    reversed_files = dict(reversed(list(files.items())))
    assert ps.assign(files, 4) == ps.assign(reversed_files, 4)


def test_unmeasured_files_are_weighted_by_size_at_the_measured_rate() -> None:
    sizes = {"tests/test_a.py": 1000, "tests/test_b.py": 3000, "tests/test_new.py": 2000}
    known = {"tests/test_a.py": 10.0, "tests/test_b.py": 30.0, "tests/test_gone.py": 99.0}
    assert ps.estimate_weights(sizes, known) == {
        "tests/test_a.py": 10.0,
        "tests/test_b.py": 30.0,
        "tests/test_new.py": 20.0,
    }
    assert ps.estimate_weights({"tests/test_x.py": 500}, {}) == {"tests/test_x.py": 500.0}


def test_repo_weights_file_names_only_existing_test_files() -> None:
    """表里的文件被删或改名后要重新生成, 否则新文件只能按大小估."""
    data = json.loads(ps.WEIGHTS_FILE.read_text(encoding="utf-8"))
    for platform, weights in data["platforms"].items():
        missing = [path for path in weights if not (REPO / path).is_file()]
        assert len(missing) <= len(weights) // 10, (
            f"{platform}: {len(missing)} 个文件已不存在, 请重新生成: {missing[:10]}"
        )


def test_junit_classnames_map_back_to_files(tmp_path: Path) -> None:
    (tmp_path / "tests" / "api").mkdir(parents=True)
    (tmp_path / "tests" / "api" / "test_x.py").write_text("", encoding="utf-8")
    junit = tmp_path / "junit.xml"
    junit.write_text(
        '<testsuites><testsuite name="pytest">'
        '<testcase classname="tests.api.test_x" name="test_a" time="1.5"/>'
        '<testcase classname="tests.api.test_x.TestY" name="test_b" time="2.0"/>'
        '<testcase classname="tests.api.test_gone" name="test_c" time="9.0"/>'
        '<testcase classname="" name="collect_error" time="4.0"/>'
        "</testsuite></testsuites>",
        encoding="utf-8",
    )
    assert ps.durations_from_junit([junit], tmp_path) == {"tests/api/test_x.py": 3.5}


def test_origin_repo_reads_github_remotes() -> None:
    assert ps.origin_repo("https://github.com/owner/repo.git\n") == "owner/repo"
    assert ps.origin_repo("git@github.com:owner/repo.git") == "owner/repo"
    assert ps.origin_repo("https://github.com/owner/repo") == "owner/repo"
    assert ps.origin_repo("https://example.com/owner/repo.git") is None


def _collect(project: Path, *args: str) -> set[str]:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            "-p",
            "tests.pytest_shard",
            "-p",
            "no:cacheprovider",
            *args,
        ],
        cwd=project,
        env={**os.environ, "PYTHONPATH": str(REPO)},
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode in (0, 5), result.stdout + result.stderr
    return {line for line in result.stdout.splitlines() if "::" in line}


def test_real_collection_splits_without_gaps_or_overlaps(tmp_path: Path) -> None:
    tests = tmp_path / "tests"
    (tests / "sub").mkdir(parents=True)
    for i in range(7):
        folder = tests / "sub" if i % 2 else tests
        body = "".join(f"def test_{i}_{k}():\n    pass\n" for k in range(i + 1))
        (folder / f"test_m{i}.py").write_text(body, encoding="utf-8")
    (tmp_path / "pytest.ini").write_text("[pytest]\ntestpaths = tests\n", encoding="utf-8")

    everything = _collect(tmp_path)
    assert len(everything) == sum(range(1, 8))
    parts = [_collect(tmp_path, f"--shard={i}/3") for i in (1, 2, 3)]
    assert all(parts)
    assert set().union(*parts) == everything
    assert sum(len(part) for part in parts) == len(everything)


def test_bad_shard_option_is_a_usage_error(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a.py").write_text("def test_a():\n    pass\n", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "tests.pytest_shard", "-p", "no:cacheprovider", "--shard=4/3"],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(REPO)},
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 4, result.stdout + result.stderr
    assert "--shard" in result.stderr
