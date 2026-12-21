"""scripts/check_rule_registration.py: 改了影片规则文件的 PR 要登记, 或在正文写明理由豁免; 排除的路径与别处的改动不算."""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts import check_rule_registration as check

PREFIXES = ("src/amane/aggregate/", "src/amane/handlers/scrape.py", "src/amane/crawlers/sites/")
EXCLUDES = (r"_series\.py$", r"/actor/")


@pytest.mark.parametrize(
    ("changed", "body", "ok"),
    [
        (["web/src/App.tsx", "docs/dev/recompute.md"], "", True),  # 没碰规则文件
        (["tests/aggregate/test_engine.py"], "", True),  # 测试不是规则
        (["src/amane/aggregate/engine.py"], "", False),
        (["src/amane/aggregate/engine.py", check.REGISTRY], "", True),
        (["src/amane/handlers/scrape.py"], "rule-change: none 只改日志", True),
        (["src/amane/handlers/scrape.py"], "Summary\n\n  Rule-Change: None — 纯重构\n", True),  # 大小写与破折号
        (["src/amane/handlers/scrape.py"], "rule-change: none", False),  # 没写理由
        (["src/amane/handlers/scrape.py"], "rule-change: none\n下一行的字不算理由", False),
        (["src/amane/handlers/scrape.py"], "说明里提到 rule-change: none 不算", False),  # 要独占一行
        (["src/amane/handlers/scrape_sandbox.py"], "", True),  # 前缀是完整文件名时不误伤同名前缀的文件
        (["src/amane/crawlers/sites/dmm_mono_series.py"], "", True),  # 系列清单另有入口
        (["src/amane/crawlers/sites/actor/x.py"], "", True),
        (["src/amane/crawlers/sites/dmm.py", "src/amane/crawlers/sites/dmm_mono_series.py"], "", False),
    ],
)
def test_check_requires_registration_or_a_reasoned_waiver(changed: list[str], body: str, ok: bool) -> None:
    passed, message = check.check(changed, body, PREFIXES, EXCLUDES)
    assert passed is ok
    if not ok:
        assert check.REGISTRY in message and "rule-change: none" in message


def test_failure_message_lists_only_rule_files() -> None:
    _, message = check.check(
        ["src/amane/aggregate/a.py", "web/x.ts", "src/amane/crawlers/sites/b_series.py"], "", PREFIXES, EXCLUDES
    )
    assert "src/amane/aggregate/a.py" in message and "web/x.ts" not in message and "b_series" not in message


def test_paths_load_from_the_registry_file_without_importing_the_package() -> None:
    root = Path(check.__file__).resolve().parent.parent
    prefixes, excludes = check.load_paths(root)
    assert "src/amane/handlers/scrape.py" in prefixes and excludes
    assert not check.rule_files([check.REGISTRY], prefixes, excludes)  # 登记表自己不是规则文件


def test_main_rejects_wrong_arguments() -> None:
    assert check.main(["check_rule_registration.py"]) == 2


def test_facet_rule_files_need_the_facet_registry() -> None:
    root = Path(check.__file__).resolve().parent.parent
    prefixes, excludes = check.load_facet_paths(root)
    assert "src/amane/handlers/facet_dedup.py" in prefixes
    changed = ["src/amane/handlers/facet_dedup.py"]
    ok, message = check.check(changed, "", prefixes, excludes, check.FACET_REGISTRY)
    assert not ok and check.FACET_REGISTRY in message and "FACET_RULES" in message
    assert check.check([*changed, check.FACET_REGISTRY], "", prefixes, excludes, check.FACET_REGISTRY)[0]
    assert check.check(changed, "rule-change: none 只改日志", prefixes, excludes, check.FACET_REGISTRY)[0]
    assert not check.rule_files([check.FACET_REGISTRY], prefixes, excludes)
