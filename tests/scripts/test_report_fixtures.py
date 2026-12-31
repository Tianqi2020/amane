"""(fork) scripts/report_fixtures.py: 从 junit 里数因为没有爬虫夹具而跳过的用例; scripts/fetch_fixtures.py 的退出码."""

from pathlib import Path

import pytest

from scripts import fetch_fixtures, report_fixtures

_JUNIT = """<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite>
<testcase classname="" name="tests.crawlers.test_crawlers">
  <skipped message="collection skipped">('x.py', 1, 'Skipped: 没有私有爬虫夹具 (amane-testdata)')</skipped>
</testcase>
<testcase name="a"><skipped type="pytest.skip" message="没有私有爬虫夹具 (amane-testdata)">x</skipped></testcase>
<testcase name="b"><skipped type="pytest.skip" message="没有 rar">x</skipped></testcase>
<testcase name="c"/>
</testsuite></testsuites>
"""


def test_counts_only_the_fixture_skips(tmp_path: Path) -> None:
    junit = tmp_path / "junit.xml"
    junit.write_text(_JUNIT, encoding="utf-8")

    modules, cases = report_fixtures.count_skips(junit)

    assert (modules, cases) == (["tests.crawlers.test_crawlers"], 1)
    assert "1 条因没有 fixtures 跳过" in report_fixtures.describe(modules, cases)
    assert report_fixtures.describe([], 0) == ""


def test_writes_the_job_summary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    junit, summary = tmp_path / "junit.xml", tmp_path / "summary.md"
    junit.write_text(_JUNIT, encoding="utf-8")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))

    assert report_fixtures.main(["report_fixtures.py", str(junit)]) == 0

    assert "爬虫数据驱动用例 1 条" in summary.read_text(encoding="utf-8")


@pytest.mark.parametrize(("key", "expected"), [("", 0), ("not-a-real-key", 1)])
def test_fetch_fails_only_when_a_key_was_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str, expected: int
) -> None:
    monkeypatch.setattr(fetch_fixtures, "TARGET", tmp_path / "cases")
    monkeypatch.setattr(fetch_fixtures, "_run", lambda cmd, env: False)
    monkeypatch.setenv("FIXTURES_DEPLOY_KEY", key)

    assert fetch_fixtures.main() == expected
