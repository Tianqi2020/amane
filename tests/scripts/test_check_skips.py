"""(fork, Q348, Q472) scripts/check_skips.py: 两个平台都没跑到的用例, 只许是登记过的原因, 且不超过登记的条数."""

import json
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]


def _junit(folder: Path, cases: dict[str, str | None]) -> None:
    body = "".join(
        f'<testcase classname="m" name="{name}">'
        + ("" if reason is None else f'<skipped message="{reason}">x</skipped>')
        + "</testcase>"
        for name, reason in cases.items()
    )
    folder.mkdir(parents=True)
    (folder / "junit.xml").write_text(f"<testsuites><testsuite>{body}</testsuite></testsuites>", encoding="utf-8")


def _run(tmp_path: Path, linux: dict[str, str | None], windows: dict[str, str | None], limit: int = 1) -> int:
    from scripts import check_skips

    _junit(tmp_path / "junit" / "junit-linux-1", linux)
    _junit(tmp_path / "junit" / "junit-windows-1", windows)
    limits = tmp_path / "limits.json"
    limits.write_text(json.dumps([{"match": "没有 rar", "max": limit, "why": "收费"}]), encoding="utf-8")
    return check_skips.main([str(tmp_path / "junit"), "--limits", str(limits)])


def test_skipped_on_one_platform_but_run_on_the_other_is_fine(tmp_path: Path) -> None:
    assert _run(tmp_path, {"a": "只在 Windows 上有"}, {"a": None}, limit=0) == 0


def test_within_the_registered_count(tmp_path: Path) -> None:
    assert _run(tmp_path, {"a": "没有 rar"}, {"a": "没有 rar"}) == 0


def test_more_than_registered_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    both: dict[str, str | None] = {"a": "没有 rar", "b": "没有 rar"}

    assert _run(tmp_path, both, both) == 1
    assert "2 条, 登记上限 1" in capsys.readouterr().out


def test_unregistered_reason_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert _run(tmp_path, {"a": "没有某程序"}, {"a": "没有某程序"}) == 1
    assert "m::a" in capsys.readouterr().out


def test_a_missing_platform_fails(tmp_path: Path) -> None:
    from scripts import check_skips

    _junit(tmp_path / "junit" / "junit-linux-1", {"a": None})

    assert check_skips.main([str(tmp_path / "junit")]) == 1


def test_the_registry_says_why() -> None:
    entries = json.loads((_ROOT / "tests" / "ci_skip_limits.json").read_text(encoding="utf-8"))

    assert entries
    assert all(entry["match"] and entry["why"] and entry["max"] > 0 for entry in entries)
