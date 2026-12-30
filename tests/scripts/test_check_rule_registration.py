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
        assert check.REGISTRY in message and "rule-change(movie): none" in message


def test_failure_message_lists_only_rule_files() -> None:
    _, message = check.check(
        ["src/amane/aggregate/a.py", "web/x.ts", "src/amane/crawlers/sites/b_series.py"], "", PREFIXES, EXCLUDES
    )
    assert "src/amane/aggregate/a.py" in message and "web/x.ts" not in message and "b_series" not in message


def test_paths_load_from_the_registry_file_without_importing_the_package() -> None:
    root = Path(check.__file__).resolve().parent.parent
    prefixes, excludes = check.load_paths(root)
    assert "src/amane/handlers/" in prefixes and excludes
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


def test_actor_rule_files_need_an_actor_registration() -> None:
    root = Path(check.__file__).resolve().parent.parent
    prefixes, excludes = check.load_actor_paths(root)
    changed = ["src/amane/handlers/actor_scrape.py"]
    assert check.rule_files(changed, prefixes, excludes) == changed
    assert not check.rule_files(["src/amane/handlers/actor_push.py"], prefixes, excludes)
    ok, message = check.check(changed, "", prefixes, excludes, check.ACTOR_REGISTRY)
    assert not ok and "rule-change(actor): none" in message
    assert check.check([*changed, check.ACTOR_REGISTRY], "", prefixes, excludes, check.ACTOR_REGISTRY)[0]
    assert check.registers_actor_rule('+        subject="actor",\n')
    assert not check.registers_actor_rule(' subject="actor",\n+    paused: int = 0\n')


@pytest.mark.parametrize(
    ("body", "ok"),
    [
        ("rule-change(movie): none 只改日志", True),
        ("rule-change: none 只改日志", True),  # 旧写法对每一类都算
        ("rule-change(facet): none 只改日志", False),  # 别的类别的豁免不算
        ("rule-change(facet): none 甲\nrule-change(Movie): none 乙", True),
    ],
)
def test_waivers_are_per_kind(body: str, ok: bool) -> None:
    assert check.check(["src/amane/aggregate/engine.py"], body, PREFIXES, EXCLUDES)[0] is ok


@pytest.mark.parametrize(
    ("changed", "body", "expected"),
    [
        (["src/amane/crawlers/sites/nagae.py"], "", ["nagae"]),  # 没存原文又没登记补取: 旧快照改不到
        (["src/amane/crawlers/sites/mgstage.py"], "", []),  # 能用存着的原文重新解析
        (["src/amane/crawlers/sites/stashbox.py"], "", []),  # javstash 的解析在这个文件
        (["src/amane/crawlers/sites/dmm.py"], "", []),  # 这次登记了补取
        (["src/amane/crawlers/sites/__init__.py", "src/amane/crawlers/actor/sites/x.py"], "", []),
        (["src/amane/crawlers/sites/nagae.py"], "rule-change(site): none 只改了请求方式", []),
        (["src/amane/crawlers/sites/nagae.py"], "rule-change(movie): none 只改日志", []),
        (["src/amane/crawlers/sites/nagae.py"], "rule-change(actor): none 只改日志", ["nagae"]),
    ],
)
def test_parser_changes_that_old_snapshots_never_see_are_reported(
    changed: list[str], body: str, expected: list[str]
) -> None:
    assert check.unreachable_sites(changed, body, reparsable={"mgstage", "javstash"}, refetched={"dmm"}) == expected


def test_reparsable_sites_load_without_importing_the_package() -> None:
    root = Path(check.__file__).resolve().parent.parent
    sites = check.load_reparsable(root)
    assert {"mgstage", "javstash", "sougouwiki_film"} <= sites and "nagae" not in sites


def test_only_refetches_added_by_this_change_count() -> None:
    base = 'MOVIE_RULES_REFETCH = {"a": ("sougouwiki_film",)}'
    head = 'MOVIE_RULES_REFETCH = {"a": ("sougouwiki_film",), "b": ("nagae",)}'
    assert check.added_refetch(base, head) == {"nagae"}
    assert check.added_refetch("", head) == {"sougouwiki_film", "nagae"}


@pytest.mark.parametrize(
    "path",
    [
        "src/amane/aggregate/latest_stage_name.py",  # 展示名取最新艺名
        "src/amane/aggregate/film_name_credits.py",
        "src/amane/aggregate/official_cast.py",  # 展示名取官方现名
        "src/amane/aggregate/given_name.py",
        "src/amane/aggregate/alias_hygiene.py",
        "src/amane/aggregate/birthday_slip.py",
        "src/amane/aggregate/birthday_precision.py",
        "src/amane/aggregate/name_keyed_pages.py",
        "src/amane/aggregate/name_strength.py",
        "src/amane/aggregate/page_claims.py",
        "src/amane/parsing/actor_name.py",
        "src/amane/parsing/actor_scrub.py",
        "src/amane/parsing/alias_clean.py",
        "src/amane/parsing/bio_age.py",
        "src/amane/parsing/bio_template.py",
        "src/amane/parsing/bio_text.py",
        "src/amane/utils/name_key.py",
        "src/amane/utils/name_variants.py",
        "src/amane/utils/jp_variants.py",
        "src/amane/sources/reparse_actor.py",
        "src/amane/db/repos/actor_identity_evidence.py",
        "src/amane/db/repos/actor_page_claims.py",
    ],
)
def test_files_that_decide_actor_values_are_actor_rule_files(path: str) -> None:
    root = Path(check.__file__).resolve().parent.parent
    assert (root / path).is_file()
    assert check.rule_files([path], *check.load_actor_paths(root)) == [path]


def test_table_registry_counts_only_when_an_entry_is_added() -> None:
    before = 'MOVIE_RULES = (("a", "2026-01-01T00:00:00Z", "", "旧说明"),)\nMOVIE_RULES_REFETCH = {"a": ("dmm",)}\n'
    for unchanged in (
        before,
        before + "# 只加了注释\n",
        before.replace("旧说明", "新说明"),
        before + 'MOVIE_RULE_PATHS = ("src/x/",)\n',
        before.replace('{"a": ("dmm",)}', "{}"),
    ):
        assert not check.registers_table_rule(before, unchanged)
    for registered in (
        before.replace("),)", '), ("b", "2026-02-01T00:00:00Z", "", "新规则"))', 1),
        before.replace("2026-01-01", "2026-03-01"),
        before.replace('("dmm",)', '("dmm", "javdb")'),
    ):
        assert check.registers_table_rule(before, registered)
    assert check.registers_table_rule("", 'FACET_RULES = (("f", "2026-01-01T00:00:00Z", "", "x", ()),)\n')
    assert not check.registers_table_rule("", "")
