"""(fork, 用户 12-27) 作品表核对过的 xslist 页算「另有页面」: 作品对不上的单一页面不再直接采用, 进人工审."""

import pytest

from amane.aggregate.actor_identity import Assessment, Evidence, _silent_sites, _unsettled_verdict
from amane.aggregate.actor_identity_rules import IdentityRules, SourceVerdict
from amane.crawlers.actor import ActorMetadata


@pytest.mark.parametrize(
    ("xslist", "verdict"),
    [
        pytest.param(
            Assessment(Evidence.CONFIRMED, common=1, listed=1, detail={"matched_numbers": ["AAA-001"]}),
            SourceVerdict.REVIEW,
            id="作品表核对过: 另有页面",
        ),
        pytest.param(Assessment(Evidence.CONFIRMED), SourceVerdict.USE, id="只靠名字: 不算另有页面"),
    ],
)
def test_works_confirmed_xslist_counts_as_another_page(xslist: Assessment, verdict: SourceVerdict) -> None:
    # xslist 页只有作品表, 没有资料项
    anchored = {"xslist": ActorMetadata(name="つぼみ", film_numbers=["AAA-001"])}
    page = ActorMetadata(name="真希瀬るな", aliases=["つぼみ"], birthday="1993-11-11", film_numbers=["ZZZ-001"])
    found, _ = _unsettled_verdict(
        "javdb",
        page,
        Assessment(Evidence.NONE, listed=1),
        anchored,
        IdentityRules(),
        others_with_profile={"xslist": anchored["xslist"], "javdb": page},
        silent=_silent_sites({"xslist": xslist}),
    )
    assert found is verdict
