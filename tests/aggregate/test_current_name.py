"""展示名统一成人物资料站的现艺名 (用户 12-20 第 16 条): 判定规则与存量改名 (真库)."""

from __future__ import annotations

import pytest

from amane.aggregate.current_name import PageNames, decide_current_name

OLD, NEW = "旧艺名", "新艺名"
PAGES = {
    "minnano": PageNames(NEW, ("かな", "別名")),
    "avbase": PageNames(NEW, (OLD, "別名")),
    "sougouwiki": PageNames(OLD, (OLD, NEW)),  # 按旧名建页的站: 不算反证
}
BOTH = {"minnano", "avbase"}


def test_two_sites_agree_and_old_name_is_an_alias() -> None:
    decision = decide_current_name(OLD, PAGES, BOTH)
    assert decision is not None and decision.name == NEW
    assert decision.sites == ("minnano", "avbase") and decision.alias_sites == ("avbase",)


@pytest.mark.parametrize(
    "case",
    ["one_site", "not_accepted", "disagree", "no_alias", "already_current", "official_uses_old_name"],
)
def test_no_change_without_the_full_evidence(case: str) -> None:
    pages, accepted, display, official = dict(PAGES), set(BOTH), OLD, ()
    if case == "one_site":
        del pages["avbase"]
    elif case == "not_accepted":
        accepted = {"minnano"}
    elif case == "disagree":
        pages["avbase"] = PageNames("第三の名", (OLD,))
    elif case == "no_alias":
        pages["minnano"] = PageNames(NEW, ())
        pages["avbase"] = PageNames(NEW, ("別名",))
    elif case == "already_current":
        display = NEW
    else:
        official = (OLD,)
    assert decide_current_name(display, pages, accepted, official) is None


def test_spelling_variants_of_the_page_names_still_agree() -> None:
    pages = {"minnano": PageNames("新 艺名", (OLD,)), "avbase": PageNames("新艺名", ())}
    decision = decide_current_name(OLD, pages, BOTH)
    assert decision is not None and decision.alias_sites == ("minnano",)
