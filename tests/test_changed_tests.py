"""``scripts/changed_tests.py`` (``just test-changed``) 按改动挑测试的规则 (fork)."""

from __future__ import annotations

import pytest

from scripts import changed_tests
from scripts.changed_tests import select

TEXTS = {
    "tests/db/test_a.py": "from .helpers import x\n",
    "tests/db/test_b.py": "from . import helpers, other\n",
    "tests/api/test_c.py": "from .helpers import y\n",  # 别的目录的 helpers, 不算
    "tests/db/test_d.py": "from tests.db.test_a import z\n",
    "tests/scrape/test_parse.py": "from amane.scrape import parse\n",
    "tests/scrape/test_other.py": "import amane.scrape.other\n",
}


def test_helper_module_picks_same_folder_relative_imports() -> None:
    picked, notes = select(["tests/db/helpers.py"], TEXTS)
    assert sorted(picked) == ["tests/db/test_a.py", "tests/db/test_b.py"]
    assert notes == []


def test_changed_test_also_picks_tests_importing_it() -> None:
    picked, _ = select(["tests/db/test_a.py"], TEXTS)
    assert picked == {"tests/db/test_a.py": "改了这个测试", "tests/db/test_d.py": "引用了 tests/db/test_a.py"}


def test_source_module_picks_importers_and_whole_suite_files_only_note() -> None:
    picked, notes = select(["src/amane/scrape/parse.py", "pyproject.toml"], TEXTS)
    assert list(picked) == ["tests/scrape/test_parse.py"]
    assert notes == ["pyproject.toml 影响整套测试: 本机不跑整套, 交给 GitHub CI"]


def test_too_many_picked_lists_without_running(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(changed_tests, "changed_files", lambda base: [])
    monkeypatch.setattr(
        changed_tests, "select", lambda changed, texts: ({"tests/x/test_1.py": "r", "tests/x/test_2.py": "r"}, [])
    )
    monkeypatch.setattr(changed_tests.subprocess, "run", lambda *a, **k: pytest.fail("不该跑 pytest"))
    assert changed_tests.main(["--max", "1"]) == 0
    assert "超过 1 个: 本机不跑" in capsys.readouterr().out
