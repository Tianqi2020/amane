"""(fork) 身份比对的演员比较键 (A2): 括号里的别名与平假名 / 片假名不应让同一个人变成「演员冲突」.

取值取自开发库 SHKD-485 / PPPD-422 的 dmm 与片商官网快照 (2026-12-17). 以前比较键只用去括号后的名字,
DMM 的「AIKA（三浦あいか）」对官网的「三浦あいか」被判演员冲突, 第二段的 ``unverified_authorities`` 把官网判成存疑并降级.
"""

from amane.aggregate.identity import (
    Dimension,
    Relation,
    build_views,
    compare_views,
    norm_person_name,
    person_name_keys,
    unverified_authorities,
)
from amane.crawlers.models import MediaMetadata


def _meta(**kw: object) -> MediaMetadata:
    return MediaMetadata(number="SHKD-485", **kw)  # type: ignore[arg-type]


def test_keys_cover_bracket_aliases_and_fold_kana() -> None:
    assert person_name_keys("AIKA（三浦あいか）") == {"aika", "三浦あいか"}
    assert person_name_keys("彩奈リナ（七原あかり）") >= {"七原あかり"}
    assert norm_person_name("長谷川ミク") == norm_person_name("長谷川みく")
    assert person_name_keys("") == frozenset()


def test_shkd485_dmm_alias_and_official_name_are_the_same_actor() -> None:
    dmm, official = build_views(
        [
            (
                "dmm",
                _meta(
                    title="夫の目の前で犯●れて- 訪問強●魔7 三浦あいか",
                    release="2012-11-07",
                    runtime=107,
                    studio="アタッカーズ",
                    actors=["AIKA（三浦あいか）"],
                ),
            ),
            (
                "official",
                _meta(
                    title="夫の目の前で犯されて―",  # 官网快照的标题只有系列名, 比不出
                    release="2012-11-07",
                    runtime=110,
                    studio="ATTACKERS（アタッカーズ）",
                    actors=["三浦あいか"],
                ),
            ),
        ]
    )
    pair = compare_views(dmm, official)
    assert Dimension.ACTORS in pair.agree and Dimension.ACTORS not in pair.conflict
    assert pair.relation is Relation.SAME
    # 第二段的官网与第一段主群 (dmm) 互相印证, 不再记「unverified」存疑.
    assert unverified_authorities([official], [dmm]) == {}


def test_shkd534_kana_variants_agree() -> None:
    dmm, official = build_views(
        [
            (
                "dmm",
                _meta(
                    title="夫の目の前で犯●れて- 義兄の欲望II 長谷川みく",
                    release="2014-02-07",
                    runtime=101,
                    actors=["長谷川ミク"],
                ),
            ),
            (
                "official",
                _meta(title="夫の目の前で犯されて―", release="2014-02-07", runtime=100, actors=["長谷川みく"]),
            ),
        ]
    )
    assert Dimension.ACTORS in compare_views(dmm, official).agree
    assert unverified_authorities([official], [dmm]) == {}


def test_different_people_still_conflict() -> None:
    a, b = build_views(
        [
            ("dmm", _meta(release="2016-01-19", actors=["AIKA（三浦あいか）"])),
            ("javdb", _meta(release="2016-01-19", actors=["七原あかり"])),
        ]
    )
    assert Dimension.ACTORS in compare_views(a, b).conflict


def test_actor_names_are_not_duplicated_by_alias_keys() -> None:
    (view,) = build_views([("dmm", _meta(actors=["AIKA（三浦あいか）", "長谷川ミク"]))])
    assert view.actor_names == ("AIKA（三浦あいか）", "長谷川ミク")
