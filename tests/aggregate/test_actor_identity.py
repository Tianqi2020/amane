"""演员站点结果的身份核对与多来源取值 (台账 Q108); 全部用合成数据."""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from typing import Any, ClassVar, cast

import pytest

from amane.aggregate import actor_identity
from amane.aggregate.actor_identity import (
    CLAIM_HELD,
    DEFAULT_BIRTHDAY_TIERS,
    THIN_ZERO_OVERLAP,
    TIEBREAK_FIELDS,
    Assessment,
    Evidence,
    FilmRefs,
    LibraryValue,
    PageClaim,
    PriorVerdict,
    SiteStatus,
    assess_film_overlap,
    build_film_refs,
    cast_list_keys,
    drop_lone_stash_box,
    group_birthday_conflict,
    group_birthday_holds,
    identity_key,
    known_name_origins,
    listed_apart,
    merge_actor_checked,
    page_entity_names,
    prior_anchor_sites,
    resolve_site_results,
    vote_fields,
)
from amane.aggregate.actor_identity_rules import IdentityRules
from amane.aggregate.birthday_precision import PlaceholderTable
from amane.crawlers.actor import ActorMetadata
from amane.crawlers.parsing import fold_number

ORDER = ["minnano", "avbase", "wikipedia", "javdb", "sougouwiki"]


def _refs(numbers: list[str], *, titles: dict[str, str] | None = None, release: str = "2020-01-01") -> FilmRefs:
    titles = titles or {}
    return build_film_refs((n, [titles.get(n)] if n in titles else [], release) for n in numbers)


def _resolve(results: Mapping[str, ActorMetadata | None], refs: FilmRefs, name: str = "つぼみ", **kwargs: Any):
    return resolve_site_results(results, refs, display_name=name, order=ORDER, **kwargs)


def _merge(results: Mapping[str, ActorMetadata | None], resolution):
    return merge_actor_checked(results, resolution, profile_sites=ORDER, image_sites=["gfriends"])


LIBRARY = _refs(["AAA-001", "AAA-002", "AAA-003", "AAA-004"])


def _conflicting(refs: FilmRefs, checkable: int = 4, conflicts: int = 3) -> FilmRefs:
    """(用户 12-21 口径) 页面作品里库里有完整官方名单的片 ``checkable`` 部, 其中 ``conflicts`` 部官方列的是另一位演员."""
    return dataclasses.replace(
        refs, official_checkable=checkable, official_conflicts=tuple(f"CF-{i:03d}" for i in range(conflicts))
    )


class TestAssessFilmOverlap:
    def test_overlap_confirms(self):
        meta = ActorMetadata(name="X", film_numbers=["AAA-002", "ZZZ-999"])
        assert assess_film_overlap(meta, LIBRARY).evidence is Evidence.CONFIRMED

    def test_number_folding(self):
        meta = ActorMetadata(name="X", film_numbers=["aaa001"])
        assert assess_film_overlap(meta, LIBRARY).evidence is Evidence.CONFIRMED

    def test_title_hits_are_recorded(self):
        """(fork, Q530④) 按片名对上的作品写进判定记录."""
        title = "夫の目の前で…。NTR依存症夫婦の日常性活"
        refs = _refs(["AAA-001"], titles={"AAA-001": title})
        assessment = assess_film_overlap(ActorMetadata(name="X", film_titles=[title]), refs)
        assert assessment.detail["matched_titles"]

    def test_titles_match_when_page_has_no_numbers(self):
        refs = _refs(["AAA-001"], titles={"AAA-001": "夫の目の前で…。NTR依存症夫婦の日常性活"})
        meta = ActorMetadata(name="X", film_titles=["夫の目の前で...。ＮＴＲ依存症夫婦の日常性活"])
        assert assess_film_overlap(meta, refs).evidence is Evidence.CONFIRMED

    def test_zero_overlap_is_foreign(self):
        meta = ActorMetadata(name="X", film_numbers=["ZZZ-001", "ZZZ-002"], films_complete=True)
        assessment = assess_film_overlap(meta, _conflicting(LIBRARY))
        assert assessment.evidence is Evidence.FOREIGN
        assert assessment.detail["films_in_window"] == 4 and assessment.detail["films_complete"] is True
        assert assessment.detail["official_conflict_count"] == 3 and assessment.detail["official_checkable"] == 4
        # 零重合本身不算冲突: 没有可核对的官方名单时只是无证据, 不转待审
        plain = assess_film_overlap(meta, LIBRARY)
        assert plain.evidence is Evidence.NONE and not plain.detail.get(THIN_ZERO_OVERLAP)

    def test_page_not_known_to_be_complete_without_a_window_is_no_evidence(self):
        """films_complete 默认为假: 没认出分页、又没有最早日期时没有可比的窗口."""
        meta = ActorMetadata(name="X", film_numbers=["ZZZ-001", "ZZZ-002"])
        assert assess_film_overlap(meta, LIBRARY).evidence is Evidence.NONE

    def test_official_conflict_ratio_and_minimum_conflicts(self):
        """冲突占可核对片超过 25% 且不少于 2 部才判不是同一人; 只有 1 部冲突样本太小, 只记进 detail."""
        meta = ActorMetadata(name="X", film_numbers=["ZZZ-001"], films_complete=True)
        base = _refs(["AAA-001", "AAA-002"])
        assert assess_film_overlap(meta, _conflicting(base, 8, 2)).evidence is Evidence.NONE  # 2/8 = 25% 正好不超过
        assert assess_film_overlap(meta, _conflicting(base, 7, 2)).evidence is Evidence.FOREIGN  # 2/7 超过
        one = assess_film_overlap(meta, _conflicting(base, 1, 1))  # 100% 但只有 1 部冲突
        assert one.evidence is Evidence.NONE and one.detail["official_conflict_count"] == 1
        assert assess_film_overlap(meta, _conflicting(base, 0, 0)).evidence is Evidence.NONE

    def test_overlapping_page_with_many_official_conflicts_is_marked_mixed(self):
        meta = ActorMetadata(name="X", film_numbers=["AAA-001", "AAA-002", "ZZZ-1", "ZZZ-2"])
        assessment = assess_film_overlap(meta, _conflicting(LIBRARY, 4, 3))
        assert assessment.evidence is Evidence.CONFIRMED and assessment.detail["page_mixed"] is True
        assert not assess_film_overlap(meta, _conflicting(LIBRARY, 4, 1)).detail.get("page_mixed")

    def test_complete_page_with_only_new_name_works_ignores_older_library_films(self):
        """页面列全了但只有改名后的作品: 库里改名前的影片在页面窗口之外, 不算零重合."""
        meta = ActorMetadata(
            name="X", film_numbers=["NEW-001", "NEW-002"], films_complete=True, films_oldest="2023-01-01"
        )
        assert assess_film_overlap(meta, LIBRARY).evidence is Evidence.NONE

    def test_title_only_page_never_judges_foreign(self):
        meta = ActorMetadata(name="X", film_titles=["全然違う作品A", "全然違う作品B"], films_complete=True)
        assert assess_film_overlap(meta, LIBRARY).evidence is Evidence.NONE

    def test_shared_cast_list_is_foreign(self):
        meta = ActorMetadata(name="X", film_numbers=["ZZZ-001"])
        refs = FilmRefs(shared_only=True, excluded_ids=(7,))
        assessment = assess_film_overlap(meta, refs)
        assert assessment.evidence is Evidence.FOREIGN and assessment.detail["excluded_actor_ids"] == [7]

    def test_no_list_is_no_evidence(self):
        assert assess_film_overlap(ActorMetadata(name="X"), LIBRARY).evidence is Evidence.NONE

    def test_library_without_films_is_no_evidence(self):
        meta = ActorMetadata(name="X", film_numbers=["ZZZ-001"])
        assert assess_film_overlap(meta, FilmRefs()).evidence is Evidence.NONE

    def test_page_window_does_not_cover_library_films(self):
        """页面只列了最近一页, 库里的影片都更早: 零重合不能说明不是同一人."""
        meta = ActorMetadata(name="X", film_numbers=["ZZZ-001"], films_complete=False, films_oldest="2024-01-01")
        refs = _refs(["AAA-001", "AAA-002", "AAA-003"], release="2015-05-05")
        assert assess_film_overlap(meta, refs).evidence is Evidence.NONE

    def test_page_window_covers_library_films(self):
        meta = ActorMetadata(name="X", film_numbers=["ZZZ-001"], films_complete=False, films_oldest="2024-01-01")
        refs = _conflicting(_refs(["AAA-001", "AAA-002", "AAA-003"], release="2025-05-05"))
        assert assess_film_overlap(meta, refs).evidence is Evidence.FOREIGN

    @pytest.mark.parametrize(
        ("solo_dates", "in_window"),
        [
            pytest.param(None, 3, id="caller-gave-no-solo-dates-counts-all"),
            pytest.param((), 0, id="all-library-films-are-shared-casts"),
            pytest.param(("2019-01-01",), 0, id="only-solo-film-is-before-the-window"),
            pytest.param(("2025-05-05",), 1, id="one-solo-film-in-the-window"),
        ],
    )
    def test_window_is_only_recorded_not_a_threshold(self, solo_dates: tuple[str, ...] | None, in_window: int) -> None:
        """(用户 12-21) 窗口内影片数只记进 detail, 不再按它的部数判不是同一人 / 转待审 (零重合本身不算冲突)."""
        meta = ActorMetadata(name="X", film_numbers=["ZZZ-001"], films_complete=False, films_oldest="2024-01-01")
        refs = FilmRefs(
            frozenset({"AAA001", "AAA002", "AAA003"}),
            dates=("2025-05-05", "2025-05-05", "2025-05-05"),
            solo_dates=solo_dates,
        )
        assessment = assess_film_overlap(meta, refs)
        assert assessment.evidence is Evidence.NONE
        assert assessment.detail["films_in_window"] == in_window
        assert not assessment.detail.get(THIN_ZERO_OVERLAP)


class TestSameNameDifferentPerson:
    """つぼみ 型: minnano 匹配到了另一个人."""

    def test_foreign_result_is_dropped_entirely(self):
        results = {
            "minnano": ActorMetadata(
                name="真希瀬るな",
                aliases=["吉瀬晴美", "小林涼子"],
                birthday="1993-11-11",
                height=150,
                image_urls=["https://img/runa.jpg"],
                film_numbers=["ZZZ-001", "ZZZ-002"],
                films_complete=True,
            ),
            "wikipedia": ActorMetadata(name="つぼみ", aliases=["蕾"], birthday="1987-12-25", height=160),
        }
        resolution = _resolve(results, _conflicting(LIBRARY))
        assert resolution.status["minnano"] is SiteStatus.FOREIGN
        out = _merge(results, resolution)
        assert out.birthday == "1987-12-25" and out.height == 160
        assert out.aliases == ["つぼみ", "蕾"]
        assert out.image_urls == []
        assert out.raw["minnano"]["birthday"] == "1993-11-11"  # 原始结果原样保留

    def test_stored_snapshot_without_works_is_suspect(self):
        """存档里没有作品列表: 无证据, 但与别的来源冲突且页面名字没人提到, 按疑似错人整条不用."""
        results = {
            "minnano": ActorMetadata(name="真希瀬るな", aliases=["吉瀬晴美"], birthday="1993-11-11", height=150),
            "avbase": ActorMetadata(name="つぼみ", birthday="1987-12-25", height=160),
            "wikipedia": ActorMetadata(name="つぼみ", aliases=["蕾"], birthday="1987-12-25", height=160),
        }
        resolution = _resolve(results, LIBRARY)
        assert resolution.status["minnano"] is SiteStatus.SUSPECT
        out = _merge(results, resolution)
        assert out.birthday == "1987-12-25"
        assert "吉瀬晴美" not in out.aliases and "真希瀬るな" not in out.aliases
        assert out.field_sources["birthday"] in {"avbase", "wikipedia"}

    def test_conflicting_site_with_the_display_name_is_not_suspect(self):
        """页面名字就是库里的展示名: 只是取值不同, 不判错人."""
        results = {
            "minnano": ActorMetadata(name="つぼみ", birthday="1993-11-11"),
            "wikipedia": ActorMetadata(name="つぼみ", birthday="1987-12-25"),
        }
        resolution = _resolve(results, LIBRARY)
        assert set(resolution.status.values()) == {SiteStatus.ACCEPTED}


# 库里已核对正确的改名: (库里展示名, 来源页面上的名字).
RENAMES = [
    ("宇野みれい", "東雲みれい"),
    ("山岸あや花", "逢花"),
    ("百田光希", "稀"),
    ("大槻ゆりか", "神乃るな"),
    ("澤北杏南", "沢北あんな"),
    ("日菜々はのん", "白雪ひなの"),
    ("日向なつ", "ひなたなつ"),
]


class TestRenameKeepsContinuity:
    @pytest.mark.parametrize(("old", "new"), RENAMES)
    def test_renamed_actor_is_confirmed_by_works_not_split(self, old: str, new: str):
        """名字和公称生日都变了, 但作品连续: 来源结果被采信, 新旧名都进别名, 生日取有作品佐证的一边."""
        results = {
            "sougouwiki": ActorMetadata(name=new, aliases=[old, new], film_numbers=["AAA-002", "AAA-003", "QQQ-100"]),
            "minnano": ActorMetadata(
                name=new, aliases=[old], birthday="1999-05-05", film_numbers=["AAA-001", "QQQ-100"]
            ),
            "wikipedia": ActorMetadata(name=old, birthday="1998-04-04"),
        }
        resolution = _resolve(results, LIBRARY, name=old)
        assert resolution.status["minnano"] is SiteStatus.ACCEPTED
        assert resolution.assessments["minnano"].evidence is Evidence.CONFIRMED
        out = _merge(results, resolution)
        assert {old, new} <= set(out.aliases)
        assert out.birthday == "1999-05-05"
        assert resolution.conflicts == []


class TestIndependentVotes:
    def test_copying_sites_count_once(self):
        """avbase 抄 wikipedia: 两者一致不算两票, 与 minnano 打平 -> 冲突, 不按顺序挑."""
        results = {
            "minnano": ActorMetadata(name="X", birthday="1993-11-11"),
            "avbase": ActorMetadata(name="X", birthday="1987-12-25"),
            "wikipedia": ActorMetadata(name="X", birthday="1987-12-25"),
        }
        votes = vote_fields(
            {k: v for k, v in results.items() if v is not None},
            {"minnano": Evidence.NONE, "avbase": Evidence.NONE, "wikipedia": Evidence.NONE},
            order=ORDER,
        )
        assert votes["birthday"].conflict is True
        assert votes["birthday"].winner is None

    def test_two_independent_sources_outvote_one_group(self):
        results = {
            "minnano": ActorMetadata(name="X", birthday="1987-12-25"),
            "javdb": ActorMetadata(name="X", birthday="1987-12-25"),
            "avbase": ActorMetadata(name="X", birthday="1993-11-11"),
            "wikipedia": ActorMetadata(name="X", birthday="1993-11-11"),
        }
        evidence = dict.fromkeys(results, Evidence.NONE)
        vote = vote_fields(results, evidence, order=ORDER)["birthday"]  # type: ignore[arg-type]
        assert vote.winner == "1987-12-25" and not vote.conflict

    def test_disagreeing_group_members_split_their_vote(self):
        """同组两站取值不同说明不是照抄: 这一票平分, 与另一组一致的取值胜出."""
        results = {
            "minnano": ActorMetadata(name="X", birthday="1976-12-21"),
            "avbase": ActorMetadata(name="X", birthday="1976-12-21"),
            "wikipedia": ActorMetadata(name="X", birthday="1978-12-21"),
        }
        evidence = dict.fromkeys(results, Evidence.NONE)
        vote = vote_fields(results, evidence, order=ORDER)["birthday"]  # type: ignore[arg-type]
        assert vote.winner == "1976-12-21"

    def test_body_data_tie_takes_the_first_site_in_order(self):
        """身体数据与生日票数相同: 按资料来源顺序取优先站的值 (不算冲突; 生日从 Q207 起也如此)."""
        results = {
            "javdb": ActorMetadata(name="X", hip=88, birthday="1990-01-01"),
            "minnano": ActorMetadata(name="X", hip=92, birthday="1991-01-01"),
        }
        evidence = dict.fromkeys(results, Evidence.NONE)
        votes = vote_fields(results, evidence, order=ORDER, tiebreak_fields=TIEBREAK_FIELDS)  # type: ignore[arg-type]
        assert votes["hip"].conflict is False and votes["hip"].winner == 92
        assert votes["hip"].winner_site == "minnano" and votes["hip"].tiebreak == "priority"
        assert votes["hip"].candidates == {"88": ("javdb",), "92": ("minnano",)}  # 各方候选保留
        assert votes["birthday"].conflict is False and votes["birthday"].winner == "1991-01-01"
        assert votes["birthday"].tiebreak == "priority"

    def test_body_data_strict_majority_is_not_a_tiebreak(self):
        results = {
            "minnano": ActorMetadata(name="X", hip=99),
            "javdb": ActorMetadata(name="X", hip=88),
            "sougouwiki": ActorMetadata(name="X", hip=88),
        }
        evidence = dict.fromkeys(results, Evidence.NONE)
        vote = vote_fields(results, evidence, order=ORDER, tiebreak_fields=TIEBREAK_FIELDS)["hip"]  # type: ignore[arg-type]
        assert vote.winner == 88 and vote.tiebreak == ""

    def test_copying_group_tie_on_body_data_still_resolved_by_order(self):
        """avbase 与 wikipedia 一致只算一票, 与 minnano 打平: 身体数据取顺序靠前的 minnano."""
        results = {
            "minnano": ActorMetadata(name="X", waist=58),
            "avbase": ActorMetadata(name="X", waist=54),
            "wikipedia": ActorMetadata(name="X", waist=54),
        }
        evidence = dict.fromkeys(results, Evidence.NONE)
        vote = vote_fields(results, evidence, order=ORDER, tiebreak_fields=TIEBREAK_FIELDS)["waist"]  # type: ignore[arg-type]
        assert vote.winner == 58 and vote.tiebreak == "priority"

    def test_body_data_tie_keeps_the_value_already_filled(self):
        """(fork) 打平又分不出哪个错: 库里现值是其中一方就不换; 现值哪方都不是时照站点顺序."""
        results = {"minnano": ActorMetadata(name="X", waist=58), "avbase": ActorMetadata(name="X", waist=54)}
        for filled, winner in ((54, 54), (58, 58), (70, 58), (None, 58)):
            vote = _resolve(results, LIBRARY, name="X", filled={"waist": filled}).votes["waist"]
            assert vote.winner == winner and vote.kept_filled is (filled == 54)

    @pytest.mark.parametrize(("filled", "winner"), [(83, 83), (88, 88), (None, 88), (95, 88)])
    def test_body_figure_backed_by_as_many_groups_keeps_the_filled_value(self, filled: int | None, winner: int):
        """(fork) 两边独立来源组数相同: 靠档次等分出的胜者不顶掉库里现值; 现值哪边都不是时照现行规则."""
        sides = {"88": ("avbase", "xslist"), "83": ("minnano", "av_league")}
        votes = {"bust": actor_identity.FieldVote("bust", 88, False, sides, "avbase")}
        actor_identity._keep_filled_ties(votes, {"bust": filled})
        assert votes["bust"].winner == winner

    def test_body_figure_backed_by_more_groups_still_replaces_the_filled_value(self):
        sides = {"88": ("avbase", "xslist"), "83": ("minnano",)}
        votes = {"bust": actor_identity.FieldVote("bust", 88, False, sides, "avbase")}
        actor_identity._keep_filled_ties(votes, {"bust": 83})
        assert votes["bust"].winner == 88

    def test_far_apart_body_data_tie_keeps_the_set_already_filled(self):
        """(fork) 差得多的平票照样留现值, 不拼出两边各取一项的三围."""
        results = {
            "minnano": ActorMetadata(name="X", bust=80, waist=63, hip=89),
            "avbase": ActorMetadata(name="X", bust=87, waist=59, hip=89),
        }
        for filled, winner in (((87, 59), (87, 59)), ((80, 63), (80, 63)), ((None, None), (80, 63))):
            votes = _resolve(results, LIBRARY, name="X", filled=dict(zip(("bust", "waist"), filled, strict=True))).votes
            assert (votes["bust"].winner, votes["waist"].winner) == winner and not votes["bust"].conflict

    def test_tolerance_merges_close_numbers(self):
        results = {"minnano": ActorMetadata(name="X", height=160), "javdb": ActorMetadata(name="X", height=161)}
        evidence = dict.fromkeys(results, Evidence.NONE)
        vote = vote_fields(results, evidence, order=ORDER)["height"]  # type: ignore[arg-type]
        assert not vote.conflict and vote.winner == 160

    def test_work_evidence_breaks_a_tie(self):
        results = {
            "minnano": ActorMetadata(name="X", birthday="1993-11-11", film_numbers=["AAA-001"]),
            "wikipedia": ActorMetadata(name="X", birthday="1987-12-25"),
        }
        resolution = _resolve(results, LIBRARY, name="X")
        assert resolution.votes["birthday"].winner == "1993-11-11"

    def test_two_groups_in_tie_take_the_first_site_in_order_and_leave_a_closed_record(self):
        results = {
            "minnano": ActorMetadata(name="X", birthday="1993-11-11"),
            "wikipedia": ActorMetadata(name="X", birthday="1987-12-25"),
        }
        resolution = _resolve(results, LIBRARY, name="X")
        assert resolution.conflicts == []  # 生日平票也按来源顺序取 (Q207), 不再进待审
        assert [vote.field for vote in resolution.tiebreaks] == ["birthday"]
        out = _merge(results, resolution)
        assert out.birthday == "1993-11-11" and out.field_sources["birthday"] == "minnano"

    def test_pages_named_after_someone_else_are_held_and_give_no_alias(self):
        """没有作品证据、两个页面的主名都不是库里的名字: 谁也不采用, 别名一个不进库, 记待审."""
        results = {
            "minnano": ActorMetadata(name="甲", aliases=["a1", "共有"], birthday="1993-11-11"),
            "wikipedia": ActorMetadata(name="乙", aliases=["共有"], birthday="1987-12-25"),
        }
        resolution = _resolve(results, LIBRARY, name="X")
        assert resolution.held == ["minnano", "wikipedia"]
        assert resolution.unvouched_sites == {"minnano", "wikipedia"}
        assert _merge(results, resolution).aliases == []

    def test_adopted_site_is_accepted_even_without_work_evidence(self):
        """人工 / 建议批量确认过「页面就是这个演员」的站 (``adopted_sites``): 没有作品证据也按作品核对通过处理, 不再被判未采用."""
        results = {
            "minnano": ActorMetadata(name="甲", aliases=["a1"], birthday="1993-11-11"),
            "wikipedia": ActorMetadata(name="乙", aliases=["共有"], birthday="1987-12-25"),
        }
        resolution = resolve_site_results(results, LIBRARY, display_name="X", order=ORDER, adopted_sites={"minnano"})
        assert resolution.status["minnano"] is SiteStatus.ACCEPTED
        assert resolution.assessments["minnano"].detail.get("adopted") is True
        plain = resolve_site_results(results, LIBRARY, display_name="X", order=ORDER)
        assert plain.status["minnano"] is not SiteStatus.ACCEPTED  # 不确认就是未采用


class TestRenamedPageIsNotIsolated:
    """H1: 页面主名是新名, 别名里有库里的名字 (或反过来): 只是改名, 不是错人."""

    @staticmethod
    def _results(page: ActorMetadata, name: str = "つぼみ") -> dict[str, ActorMetadata | None]:
        """另外两个独立来源都叫库里的名字, 生日与身高与 ``page`` 冲突."""
        return {
            "minnano": page,
            "javdb": ActorMetadata(name=name, birthday="1987-12-25", height=160),
            "sougouwiki": ActorMetadata(name=name, birthday="1987-12-25", height=160),
        }

    def test_page_alias_equals_display_name(self):
        """優月心菜 / 桜坂恋: 库里叫 優月心菜, 页面主名 桜坂恋, 别名里有 優月心菜."""
        page = ActorMetadata(
            name="桜坂恋", aliases=["優月心菜"], birthday="1993-11-11", height=150, film_numbers=["AAA-001"]
        )
        resolution = _resolve(self._results(page, "優月心菜"), LIBRARY, name="優月心菜")
        assert resolution.status["minnano"] is SiteStatus.ACCEPTED

    def test_page_alias_equals_a_known_library_alias(self):
        """みおり舞 / 潤うるる: 页面别名对得上库里已有的别名 (手工或旧 NFO 带来的, 没有站点记录过)."""
        page = ActorMetadata(
            name="潤うるる", aliases=["みおり舞"], birthday="1993-11-11", height=150, film_numbers=["AAA-002"]
        )
        known = known_name_origins(["みおり舞"], {})
        resolution = resolve_site_results(
            self._results(page, "別の展示名"), LIBRARY, display_name="別の展示名", order=ORDER, known_names=known
        )
        assert resolution.status["minnano"] is SiteStatus.ACCEPTED

    @pytest.mark.parametrize(
        ("films", "accepted"),
        [
            pytest.param(["AAA-001"], True, id="works-confirmed"),
            pytest.param([], False, id="romanized-alias-alone-is-not-an-anchor"),
        ],
    )
    def test_romanized_name_in_another_word_order(self, films: list[str], accepted: bool):
        """設楽ゆうひ: 页面只有罗马字, 顺序与库里的别名相反. (fork) 罗马字是通用名 (不同汉字的名字罗马字相同),
        只凭它对上已有别名不当锚; 作品核对通过的照常采用."""
        page = ActorMetadata(name="Shitara Yuhi", birthday="1993-11-11", height=150, film_numbers=films)
        known = known_name_origins(["Yuhi Shitara"], {})
        resolution = resolve_site_results(
            self._results(page, "設楽ゆうひ"), LIBRARY, display_name="設楽ゆうひ", order=ORDER, known_names=known
        )
        assert (resolution.status["minnano"] is SiteStatus.ACCEPTED) is accepted
        assert identity_key("Yomogi Mochino") == identity_key("Mochino Yomogi")

    def test_mismatched_page_is_still_suspect(self):
        """つぼみ 的错配页 (真希瀬るな): 别名里没有库里的名字, 也没有别的来源提到."""
        page = ActorMetadata(name="真希瀬るな", aliases=["吉瀬晴美", "Makise Runa"], birthday="1993-11-11", height=150)
        resolution = _resolve(self._results(page), LIBRARY, name="つぼみ")
        assert resolution.status["minnano"] is SiteStatus.SUSPECT

    def test_alias_only_this_site_recorded_does_not_vouch_for_it(self):
        """库里的别名是上次错配时从同一个页面并进来的: 不能拿它证明这个页面是对的人."""
        page = ActorMetadata(name="真希瀬るな", aliases=["吉瀬晴美"], birthday="1993-11-11", height=150)
        known = known_name_origins(["吉瀬晴美"], {"minnano": page})
        assert known == {"吉瀬晴美": frozenset({"minnano"})}
        resolution = resolve_site_results(
            self._results(page), LIBRARY, display_name="つぼみ", order=ORDER, known_names=known
        )
        assert resolution.status["minnano"] is SiteStatus.SUSPECT


class TestTsubomiMismatchedPage:
    """Q108 原案例: 库里叫 つぼみ, minnano 错配页主名 真希瀬るな, 别名里有 つぼみ, 只给标题且与库里零重合."""

    LIB = _refs(
        [f"TTT-{i:03d}" for i in range(1, 8)],
        titles={f"TTT-{i:03d}": f"つぼみの作品その{i}" for i in range(1, 8)},
        release="2015-01-01",
    )

    @staticmethod
    def _page(**kw) -> ActorMetadata:
        base = {
            "name": "真希瀬るな",
            "aliases": ["まきせるな", "Makise Runa", "つぼみ", "Tsubomi"],
            "birthday": "1993-11-11",
            "height": 150,
            "waist": 54,
            "birthplace": "東京都",
            "cup": "C",
            "film_titles": ["別の人の作品A", "別の人の作品B", "別の人の作品C"],
            "films_oldest": "2010-01-01",
        }
        return ActorMetadata(**{**base, **kw})

    def _results(self, page: ActorMetadata) -> dict[str, ActorMetadata | None]:
        good = {"birthday": "1987-12-25", "height": 160, "waist": 58}
        return {
            "minnano": page,
            "avbase": ActorMetadata(name="つぼみ", **good),
            "wikipedia": ActorMetadata(name="つぼみ", **good),
        }

    def test_counter_evidence_recorded(self):
        a = assess_film_overlap(self._page(), self.LIB)
        assert a.evidence is Evidence.NONE
        assert a.counter

    def test_few_films_is_not_counter_evidence(self):
        a = assess_film_overlap(self._page(), _refs(["TTT-001", "TTT-002"], release="2015-01-01"))
        assert not a.counter

    def test_conflicting_page_is_dropped_and_gives_no_field(self):
        results = self._results(self._page())
        resolution = resolve_site_results(
            results, self.LIB, display_name="つぼみ", order=[*ORDER, "avbase", "wikipedia"]
        )
        assert resolution.status["minnano"] is SiteStatus.SUSPECT  # 与两个叫库里名字的独立来源冲突
        merged = merge_actor_checked(
            results, resolution, profile_sites=["minnano", "avbase", "wikipedia"], image_sites=[]
        )
        assert (merged.birthday, merged.height, merged.waist) == ("1987-12-25", 160, 58)
        assert merged.birthplace is None
        assert merged.cup is None
        assert "Makise Runa" not in merged.aliases
        assert "minnano" in merged.raw
        assert merged.raw["minnano"]["name"] == "真希瀬るな"

    def test_renamed_with_works_confirmed_is_accepted(self):
        page = self._page(film_numbers=["TTT-003"], film_titles=[])
        resolution = resolve_site_results(
            self._results(page), self.LIB, display_name="つぼみ", order=[*ORDER, "avbase", "wikipedia"]
        )
        assert resolution.status["minnano"] is SiteStatus.ACCEPTED

    def _held_status(self, page: ActorMetadata, other: dict[str, ActorMetadata]):
        results = {"minnano": page, **other}
        return resolve_site_results(
            results, LIBRARY, display_name="つぼみ", order=["minnano", "avbase", "wikipedia", "javdb"]
        )

    @pytest.mark.parametrize(
        ("page", "other"),
        [
            pytest.param(
                ActorMetadata(name="真希瀬るな", aliases=["つぼみ"], bust=95, waist=70, hip=99),
                {"avbase": ActorMetadata(name="つぼみ", bust=80, waist=58, hip=85)},
                id="three-sizes-differ",
            ),
            pytest.param(
                ActorMetadata(name="真希瀬るな", aliases=["つぼみ"], height=158),
                {"avbase": ActorMetadata(name="つぼみ", height=160)},
                id="height-within-tolerance",
            ),
            pytest.param(
                ActorMetadata(name="真希瀬るな", aliases=["つぼみ"], height=150),
                {"avbase": ActorMetadata(name="つぼみ", height=160)},
                id="height-beyond-tolerance",
            ),
            pytest.param(
                ActorMetadata(name="真希瀬るな", aliases=["つぼみ"], birthday="1987-12-25", height=150),
                {"avbase": ActorMetadata(name="つぼみ", birthday="1987-12-25", height=160)},
                id="same-birthday-as-trusted-source",
            ),
            pytest.param(
                ActorMetadata(
                    name="真希瀬るな",
                    aliases=["つぼみ"],
                    birthday="1987-12-25",
                    film_titles=["別の作品"],
                    films_complete=True,
                ),
                {"avbase": ActorMetadata(name="つぼみ", birthday="1987-12-25")},
                id="works-listed-zero-overlap",
            ),
            pytest.param(ActorMetadata(name="真希瀬るな", aliases=["つぼみ"]), {}, id="alone"),
        ],
    )
    def test_alias_only_page_without_works_is_held_whatever_its_fields(
        self, page: ActorMetadata, other: dict[str, ActorMetadata]
    ):
        """Q181: 展示名只在页面别名里、没有作品证据: 取值一致与否 (生日、身高、三围) 都不能替代作品证据, 整条不用、记待审."""
        res = self._held_status(page, other)
        if other and page.film_titles:
            # (用户 12-27) 只给标题、窗口内零重合: 不判不是同一人, 只进待审
            assert res.status["minnano"] is SiteStatus.HELD
            assert res.unvouched_sites == frozenset({"minnano"})
        elif other:
            # 新规则: 没有作品表可对照、另有别的信息来源: 不用, 也不进审核
            assert res.status["minnano"] is SiteStatus.UNUSED
            assert res.unvouched_sites == frozenset()
            assert "展示名只出现在页面别名里" in res.reasons["minnano"]
        else:
            # (fork, 用户 12-18 #9) 只有名字和别名、没有资料 / 头像 / 作品: 占位, 不用也不进审核 (有资料或头像的唯一来源见 test_actor_identity_rules)
            assert res.status["minnano"] is SiteStatus.UNUSED
            assert res.unvouched_sites == frozenset()
            assert "展示名只出现在页面别名里" in res.reasons["minnano"]
        assert all(res.status[s] is SiteStatus.ACCEPTED for s in other)

    def test_zero_overlap_is_named_in_the_reason(self):
        page = ActorMetadata(name="真希瀬るな", aliases=["つぼみ"], film_titles=["別の作品"], films_complete=True)
        res = resolve_site_results({"minnano": page}, LIBRARY, display_name="つぼみ", order=ORDER)
        assert res.status["minnano"] in (SiteStatus.HELD, SiteStatus.UNUSED, SiteStatus.FOREIGN)

    def test_two_isolated_pages_do_not_vouch_for_each_other(self):
        page = ActorMetadata(name="真希瀬るな", aliases=["つぼみ"], birthday="1993-11-11", height=150)
        other = {"javdb": ActorMetadata(name="花咲いろは", aliases=["つぼみ"], birthday="1993-11-11", height=150)}
        good = {"wikipedia": ActorMetadata(name="つぼみ", birthday="1987-12-25", height=160)}
        res = self._held_status(page, {**other, **good})
        assert res.status["minnano"] is SiteStatus.UNUSED
        assert res.status["javdb"] is SiteStatus.UNUSED

    def test_held_page_keeps_snapshot_marked_unchecked(self):
        page = ActorMetadata(name="真希瀬るな", aliases=["つぼみ"])
        results = {
            "minnano": page,
            "javdb": ActorMetadata(name="真希瀬るな"),
        }  # 两个没锚定的页面互相报同一个人: 不算佐证, 进审核
        res = resolve_site_results(results, LIBRARY, display_name="つぼみ", order=ORDER)
        merged = merge_actor_checked(results, res, profile_sites=ORDER, image_sites=[])
        assert merged.raw["minnano"]["identity_unchecked"] is True
        assert "真希瀬るな" not in merged.aliases

    def test_rename_listed_by_a_page_named_after_the_actor_is_accepted(self):
        """改名页没有作品证据, 但叫库里名字的独立来源页面上列着新名: 有佐证, 照常采用."""
        results = {
            "minnano": ActorMetadata(name="筧純", aliases=["鷲尾めい"], birthplace="東京都"),
            "wikipedia": ActorMetadata(name="鷲尾めい", aliases=["筧純"]),
        }
        resolution = resolve_site_results(results, LIBRARY, display_name="鷲尾めい", order=ORDER)
        assert resolution.status["minnano"] is SiteStatus.ACCEPTED
        assert resolution.unvouched_sites == frozenset()

    def test_rename_listed_only_by_the_same_source_group_is_held(self):
        """同组 (互相抄的站) 列着新名不算独立佐证."""
        results = {
            "avbase": ActorMetadata(name="筧純", aliases=["鷲尾めい"]),
            "wikipedia": ActorMetadata(name="鷲尾めい", aliases=["筧純"]),
        }
        resolution = resolve_site_results(results, LIBRARY, display_name="鷲尾めい", order=["avbase", "wikipedia"])
        assert resolution.status["avbase"] is SiteStatus.UNUSED
        assert resolution.status["wikipedia"] is SiteStatus.ACCEPTED

    def test_rename_with_confirmed_works_vouches_for_other_pages_of_that_name(self):
        """作品核对通过的页面上的名字算佐证: 别的站同一个新名的页面也采用."""
        results = {
            "minnano": ActorMetadata(name="筧純", aliases=["鷲尾めい"], film_numbers=["AAA-001", "AAA-002"]),
            "javdb": ActorMetadata(name="筧純", birthplace="東京都"),
        }
        resolution = resolve_site_results(results, LIBRARY, display_name="鷲尾めい", order=ORDER)
        assert resolution.status["minnano"] is SiteStatus.ACCEPTED
        assert resolution.status["javdb"] is SiteStatus.ACCEPTED

    @pytest.mark.parametrize(
        ("stored", "current_wikipedia", "prior", "held"),
        [
            pytest.param(
                {s: ActorMetadata(name="桃谷りり") for s in ("minnano", "javdb", "sougouwiki")},
                None,
                (),
                ["minnano", "javdb", "sougouwiki"],
                id="only-mismatched-pages",
            ),
            pytest.param(
                {"wikipedia": ActorMetadata(name="アンナ", aliases=["桃谷りり"])},
                ActorMetadata(name="アンナ", aliases=["桃谷りり"]),
                (),
                ["minnano", "javdb", "sougouwiki"],
                id="generic-name-anchor-still-lists-alias-does-not-vouch",
            ),
            pytest.param(
                {"wikipedia": ActorMetadata(name="アンナ", aliases=["桃谷りり"])},
                ActorMetadata(name="アンナ"),
                (),
                ["minnano", "javdb", "sougouwiki"],
                id="anchor-no-longer-lists-alias",
            ),
            pytest.param(
                {"wikipedia": ActorMetadata(name="アンナ", aliases=["桃谷りり"])},
                None,
                ("wikipedia",),
                [],
                id="absent-recorder-trusted-by-prior-anchor",
            ),
            pytest.param(
                {"wikipedia": ActorMetadata(name="アンナ", aliases=["桃谷りり"])},
                None,
                (),
                ["minnano", "javdb", "sougouwiki"],
                id="absent-recorder-without-prior-anchor",
            ),
            pytest.param({}, None, (), [], id="manual-alias"),
        ],
    )
    def test_alias_recorded_only_by_mismatched_pages_does_not_vouch(
        self,
        stored: dict[str, ActorMetadata],
        current_wikipedia: ActorMetadata | None,
        prior: tuple[str, ...],
        held: list[str],
    ):
        """Q181: 上次错配时几个站一起把 桃谷りり 并进了 アンナ 的别名; 只有这些站记录过的别名不能再替它们作证.

        记录站要本次仍列着这个别名才算锚; 本次不在场的记录站要在 ``prior_anchors`` 里才算.
        """
        results: dict[str, ActorMetadata | None] = {
            "minnano": ActorMetadata(name="桃谷りり", aliases=["アンナ"]),
            "javdb": ActorMetadata(name="桃谷りり"),
            "sougouwiki": ActorMetadata(name="桃谷りり"),
            "gfriends": ActorMetadata(name="アンナ"),
            "wikipedia": current_wikipedia,
        }
        resolution = resolve_site_results(
            results,
            LIBRARY,
            display_name="アンナ",
            order=["minnano", "javdb", "sougouwiki", "gfriends", "wikipedia"],
            known_names=known_name_origins(["桃谷りり"], stored),
            prior_anchors=prior,
        )
        assert sorted(resolution.held + resolution.unused) == sorted(held)
        assert resolution.status["gfriends"] is SiteStatus.ACCEPTED

    def test_one_mismatched_site_corrected_does_not_launder_the_others(self):
        """审核发现: 上次三站都错配, 这次 javdb 换成了正确页面 (主名是展示名, 不再列旧别名): 其余两站仍不采用."""
        stored = {s: ActorMetadata(name="桃谷りり", birthday="1995-07-29") for s in ("minnano", "javdb", "sougouwiki")}
        results: dict[str, ActorMetadata | None] = {
            "minnano": ActorMetadata(name="桃谷りり", birthday="1995-07-29"),
            "javdb": ActorMetadata(name="アンナ"),
            "sougouwiki": ActorMetadata(name="桃谷りり", birthday="1995-07-29"),
        }
        resolution = resolve_site_results(
            results,
            LIBRARY,
            display_name="アンナ",
            order=["minnano", "javdb", "sougouwiki"],
            known_names=known_name_origins(["桃谷りり"], stored),
        )
        assert sorted(resolution.held + resolution.unused) == ["minnano", "sougouwiki"]
        assert resolution.status["javdb"] is SiteStatus.ACCEPTED
        merged = merge_actor_checked(
            results, resolution, profile_sites=["minnano", "javdb", "sougouwiki"], image_sites=[]
        )
        assert merged.birthday is None

    def test_alias_recorded_by_a_page_named_after_a_full_display_name_still_vouches(self):
        """展示名是全名 (不是通用名) 的锚定页仍列着已有别名: 照常作证."""
        stored = {"wikipedia": ActorMetadata(name="鷲尾めい", aliases=["筧純"])}
        results: dict[str, ActorMetadata | None] = {
            "minnano": ActorMetadata(name="筧純", birthplace="東京都"),
            "wikipedia": ActorMetadata(name="鷲尾めい", aliases=["筧純"]),
        }
        resolution = resolve_site_results(
            results,
            LIBRARY,
            display_name="鷲尾めい",
            order=["minnano", "wikipedia"],
            known_names=known_name_origins(["筧純"], stored),
        )
        assert resolution.status["minnano"] is SiteStatus.ACCEPTED

    @pytest.mark.parametrize(
        ("display", "anchor", "other"),
        [
            pytest.param(
                "Alice",
                ActorMetadata(name="Alice", aliases=["鈴木ありす"]),
                ActorMetadata(name="鈴木ありす", birthday="1990-01-01"),
                id="latin-display-name-page-lists-a-full-name",
            ),
            pytest.param(
                "モカ",
                ActorMetadata(name="モカ", aliases=["別人もか"]),
                ActorMetadata(name="別人もか", birthday="1990-01-01"),
                id="short-kana-display-name-page-lists-a-full-name",
            ),
            pytest.param(
                "佐倉あやめ",
                ActorMetadata(name="佐倉あやめ", aliases=["Sakura Ayame"]),
                ActorMetadata(name="Ayame Sakura", birthday="1990-01-01"),
                id="romanized-page-name-in-another-pages-aliases",
            ),
        ],
    )
    def test_generic_names_do_not_vouch(self, display: str, anchor: ActorMetadata, other: ActorMetadata):
        """(fork) 通用名 (罗马字、短假名) 两头都不作证: 叫通用展示名的页面上的别名不替别的页面作证 (3130 Alice 并掉 鈴木ありす),
        罗马字主名出现在别的页面别名里也不算 (不同汉字的名字罗马字相同). 叫展示名的页面自己照常采用."""
        resolution = resolve_site_results(
            {"avbase": anchor, "minnano": other}, LIBRARY, display_name=display, order=["avbase", "minnano"]
        )
        assert resolution.status["avbase"] is SiteStatus.ACCEPTED
        assert resolution.status["minnano"] is not SiteStatus.ACCEPTED

    def test_anchor_in_same_group_does_not_vouch(self):
        """avbase 与 wikipedia 同组: 同组锚定页列着的名字不算佐证."""
        results: dict[str, ActorMetadata | None] = {
            "avbase": ActorMetadata(name="桃谷りり"),
            "wikipedia": ActorMetadata(name="アンナ", aliases=["桃谷りり"]),
        }
        resolution = resolve_site_results(results, LIBRARY, display_name="アンナ", order=["avbase", "wikipedia"])
        assert resolution.unused == ["avbase"]

    def test_unvouched_majority_does_not_win_votes(self):
        """两个没锚的站取值一致占多数, 锚定站是少数: 重算后取锚定站的值, 不报冲突."""
        results: dict[str, ActorMetadata | None] = {
            "minnano": ActorMetadata(name="桃谷りり", birthday="1995-07-29"),
            "javdb": ActorMetadata(name="桃谷りり", birthday="1995-07-29"),
            "gfriends": ActorMetadata(name="アンナ", birthday="1990-03-01"),
        }
        resolution = resolve_site_results(
            results, LIBRARY, display_name="アンナ", order=["minnano", "javdb", "gfriends"]
        )
        vote = resolution.votes["birthday"]
        assert not vote.conflict
        assert vote.winner == "1990-03-01"

    def test_unanchored_pages_agreeing_on_someone_else_are_all_held(self):
        """Q181 アンナ: 三个站都给了 桃谷りり 的页面 (互相一致), 都没有作品证据: 互相不能佐证, 都不用; 叫库里名字的站照常采用."""
        results = {
            "minnano": ActorMetadata(
                name="桃谷りり", aliases=["ももたにりり", "アンナ"], birthday="1995-07-29", height=150
            ),
            "javdb": ActorMetadata(name="桃谷りり"),
            "sougouwiki": ActorMetadata(name="桃谷りり", aliases=["桃谷りり"]),
            "gfriends": ActorMetadata(name="アンナ"),
        }
        resolution = resolve_site_results(
            results, LIBRARY, display_name="アンナ", order=["minnano", "javdb", "sougouwiki", "gfriends"]
        )
        assert resolution.held == ["minnano", "javdb", "sougouwiki"]
        assert resolution.status["gfriends"] is SiteStatus.ACCEPTED
        assert "页面名字里没有展示名" in resolution.reasons["javdb"]
        merged = merge_actor_checked(
            results, resolution, profile_sites=["minnano", "javdb", "sougouwiki"], image_sites=[]
        )
        assert (merged.birthday, merged.height) == (None, None)
        assert "桃谷りり" not in merged.aliases

    def test_tie_prefers_page_named_as_display_name(self):
        results = {
            "minnano": ActorMetadata(name="つぼみ", birthday="1987-12-25"),
            "javdb": ActorMetadata(name="別の人", birthday="1993-11-11"),
        }
        resolution = resolve_site_results(results, LIBRARY, display_name="つぼみ", order=["minnano", "javdb"])
        vote = resolution.votes["birthday"]
        assert not vote.conflict
        assert vote.winner == "1987-12-25"


_ACCEPTED = PriorVerdict("accepted", "none", None)


@pytest.mark.parametrize(
    ("meta", "verdict", "expect"),
    [
        pytest.param(ActorMetadata(name="杏野アンナ"), _ACCEPTED, True, id="accepted-named-as-display"),
        pytest.param(ActorMetadata(name="桃谷りり"), _ACCEPTED, False, id="accepted-other-name-no-works"),
        pytest.param(
            ActorMetadata(name="桃谷りり"), PriorVerdict("accepted", "confirmed", None), True, id="works-confirmed"
        ),
        pytest.param(ActorMetadata(name="杏野アンナ"), PriorVerdict("foreign", "foreign", None), False, id="foreign"),
        pytest.param(ActorMetadata(name="杏野アンナ"), PriorVerdict("held", "none", None), False, id="held"),
        pytest.param(ActorMetadata(name="杏野アンナ"), None, False, id="no-record"),
        pytest.param(
            ActorMetadata(name="杏野アンナ", fetched_at="2026-12-02"),
            PriorVerdict("accepted", "none", "2026-12-01"),
            False,
            id="record-is-about-another-snapshot",
        ),
        pytest.param(
            ActorMetadata(name="杏野アンナ", identity_unchecked=True), _ACCEPTED, False, id="marked-unchecked"
        ),
    ],
)
def test_prior_anchor_sites(meta: ActorMetadata, verdict: PriorVerdict | None, expect: bool) -> None:
    verdicts = {"wikipedia": verdict} if verdict else {}
    assert prior_anchor_sites({"wikipedia": meta}, "杏野アンナ", verdicts) == ({"wikipedia"} if expect else set())


def test_prior_anchor_named_after_a_generic_display_name_is_not_an_anchor() -> None:
    """(fork) 展示名是通用名 (短假名): 只凭主名对上的不在场站不当锚; 作品核对通过的照旧."""
    assert prior_anchor_sites({"wikipedia": ActorMetadata(name="アンナ")}, "アンナ", {"wikipedia": _ACCEPTED}) == set()
    confirmed = {"wikipedia": PriorVerdict("accepted", "confirmed", None)}
    assert prior_anchor_sites({"wikipedia": ActorMetadata(name="アンナ")}, "アンナ", confirmed) == {"wikipedia"}


def test_prior_anchor_recomputes_works_evidence_against_current_films() -> None:
    """Q198: 上次靠错挂的片判过「作品核对通过」的不在场站, 按当前库里影片重算, 不再单独作证."""
    meta = ActorMetadata(name="桃谷りり", film_numbers=["AAA-001", "AAA-002"])
    verdicts = {"wikipedia": PriorVerdict("accepted", "confirmed", None)}
    stored = {"wikipedia": meta}

    # 当前影片已与快照零重合: 过期判定不作数.
    assert prior_anchor_sites(stored, "杏野アンナ", verdicts, {"wikipedia": _refs(["ZZZ-001"])}) == frozenset()
    # 当前影片仍对得上: 照旧作证.
    assert prior_anchor_sites(stored, "杏野アンナ", verdicts, {"wikipedia": _refs(["AAA-001", "AAA-002"])}) == {
        "wikipedia"
    }
    # 没给这个站的比对依据 (快照没有作品列表): 沿用上次的判定.
    assert prior_anchor_sites(stored, "杏野アンナ", verdicts, {}) == {"wikipedia"}
    # 页面主名就是展示名仍可作锚, 与作品重算无关.
    named = {"wikipedia": ActorMetadata(name="杏野アンナ", film_numbers=["AAA-001"])}
    assert prior_anchor_sites(named, "杏野アンナ", verdicts, {"wikipedia": _refs(["ZZZ-001"])}) == {"wikipedia"}


class TestPageEntityNames:
    def test_short_alias_needs_two_sites(self):
        a = ActorMetadata(name="東雲みれい", aliases=["みれ", "宇野みれい"])
        b = ActorMetadata(name="他", aliases=["みれ"])
        assert page_entity_names(a) == ["東雲みれい", "宇野みれい"]
        assert page_entity_names(a, [a, b]) == ["東雲みれい", "みれ", "宇野みれい"]

    def test_latin_aliases_do_not_count(self):
        assert page_entity_names(ActorMetadata(name="東雲みれい", aliases=["Shinonome Mirei"])) == ["東雲みれい"]


class TestSameCastList:
    def test_cast_list_keys_skip_the_old_nfo(self):
        raw = {
            "dmm": {"actors": [{"name": "甲"}, {"name": "乙"}]},
            "local_nfo": {"actors": [{"name": "丙"}]},
            "javbus": {"actors": [{"name": "甲"}]},
        }
        lists = cast_list_keys(raw)
        assert len(lists) == 2

    def test_only_one_snapshot_listing_both_counts(self):
        a, b = {"甲"}, {"乙"}
        assert listed_apart([frozenset({"甲", "乙"})], a, b)
        # 两个名字分在不同来源的名单里 (或一方只在旧 NFO 里): 不算.
        assert not listed_apart([frozenset({"甲"}), frozenset({"乙"})], a, b)

    def test_a_shared_name_does_not_make_two_people(self):
        """别名撞名: 名单里只有那个共用的名字, 不能算两个人."""
        assert not listed_apart([frozenset({"共用"})], {"甲", "共用"}, {"乙", "共用"})


class TestBlindSites:
    """性别未知时放行的站: 没有作品佐证整条不用 (只在 raw 留快照待审), 作品核对通过的给出女性证据."""

    def test_no_evidence_is_unchecked_and_kept_only_in_raw(self):
        results = {"minnano": ActorMetadata(name="真希瀬るな", birthday="1993-11-11", image_urls=["https://i/a.jpg"])}
        resolution = resolve_site_results(results, LIBRARY, display_name="つぼみ", order=ORDER, blind_sites={"minnano"})
        assert resolution.status["minnano"] is SiteStatus.UNCHECKED and resolution.female_evidence is None
        out = _merge(results, resolution)
        assert out.birthday is None and out.image_urls == []
        assert out.raw["minnano"]["identity_unchecked"] is True

    def test_confirmed_site_gives_female_evidence(self):
        results = {"minnano": ActorMetadata(name="つぼみ", birthday="1987-12-25", film_numbers=["AAA-001"])}
        resolution = resolve_site_results(results, LIBRARY, display_name="つぼみ", order=ORDER, blind_sites={"minnano"})
        assert (
            resolution.status["minnano"] is SiteStatus.ACCEPTED
            and resolution.female_evidence == "minnano"
            and resolution.gender_basis == "female_only_site:minnano"
        )
        assert _merge(results, resolution).birthday == "1987-12-25"


class TestJavdatabaseBirthdayConflict:
    """javdatabase 按罗马字 / 别名命中的演员页生日与库里 (别的来源) 的生日不同 (2026-12-15 实测: 九野ひなの / 横宮七海 / 松岡美桜 三位
    日文名与站上完全一致, 生日差 1~2 年, 作品零重合). 全部用合成数据. 核对不另写 javdatabase 的规则, 走现有的计票与待审."""

    ORDER_JDB: ClassVar[list[str]] = ["minnano", "javdatabase"]

    @staticmethod
    def _results(library_birthday: str, page_birthday: str) -> dict[str, ActorMetadata | None]:
        return {
            "minnano": ActorMetadata(name="九野ひなの", birthday=library_birthday, film_numbers=["AAA-001"]),
            "javdatabase": ActorMetadata(
                name="九野ひなの", birthday=page_birthday, film_numbers=["ZZZ-900", "ZZZ-901"]
            ),
        }

    @pytest.mark.parametrize(
        ("library", "page"),
        [
            ("1999-04-10", "2001-05-25"),  # 差 2 年 (九野ひなの 实测)
            ("2002-06-27", "2001-04-09"),  # 差 1 年多 (横宮七海 实测约 324 天, 这里取 1 年以上)
        ],
    )
    def test_single_new_source_far_from_library_birthday_goes_to_review(self, library: str, page: str) -> None:
        """库内值 (来源是真实站点 / 手填、本次不在场) 与单一新来源差 1 年以上、没有作品佐证: 不覆盖库内值, 转字段冲突待审."""
        results: dict[str, ActorMetadata | None] = {
            "javdatabase": ActorMetadata(name="九野ひなの", birthday=page, film_numbers=["ZZZ-900", "ZZZ-901"])
        }
        res = resolve_site_results(
            results,
            FilmRefs(),
            display_name="九野ひなの",
            order=self.ORDER_JDB,
            library={"birthday": LibraryValue(library, "manual")},
        )
        vote = res.votes["birthday"]
        assert vote.conflict and vote.winner is None
        assert dict(vote.candidates) == {page: ("javdatabase",), library: ("库内",)}
        assert [v.field for v in res.conflicts] == ["birthday"]
        merged = merge_actor_checked(results, res, profile_sites=self.ORDER_JDB, image_sites=[])
        assert merged.birthday is None and "birthday" not in merged.field_sources

    def test_single_new_source_close_to_library_birthday_still_overwrites(self) -> None:
        """差不到 1 年 (松岡美桜 实测): 算小修正, 平票时来源改库内值 (与以前一致)."""
        results: dict[str, ActorMetadata | None] = {
            "javdatabase": ActorMetadata(name="松岡美桜", birthday="2001-05-30", film_numbers=["ZZZ-900"])
        }
        res = resolve_site_results(
            results,
            FilmRefs(),
            display_name="松岡美桜",
            order=self.ORDER_JDB,
            library={"birthday": LibraryValue("2001-02-08", "manual")},
        )
        vote = res.votes["birthday"]
        assert not vote.conflict and vote.winner == "2001-05-30" and vote.winner_site == "javdatabase"

    def test_library_birthday_breaks_tie_between_two_sources(self) -> None:
        results: dict[str, ActorMetadata | None] = {
            "minnano": ActorMetadata(name="X", birthday="1990-01-01"),
            "javdatabase": ActorMetadata(name="X", birthday="1992-02-02"),
        }
        res = resolve_site_results(
            results,
            FilmRefs(),
            display_name="X",
            order=self.ORDER_JDB,
            library={"birthday": LibraryValue("1992-02-02", "manual")},
        )
        assert res.votes["birthday"].winner == "1992-02-02" and not res.conflicts

    def test_library_wins_leaves_value_to_library(self) -> None:
        """库内值一方胜 (库内值与 minnano 一致, 两票胜): 不写生日, 库内值与来源都不动."""
        results: dict[str, ActorMetadata | None] = {
            "minnano": ActorMetadata(name="X", birthday="1990-03-01"),
            "javdatabase": ActorMetadata(name="X", birthday="1992-02-02"),
        }
        res = resolve_site_results(
            results,
            FilmRefs(),
            display_name="X",
            order=self.ORDER_JDB,
            library={"birthday": LibraryValue("1990-03-01", "manual")},
        )
        assert res.votes["birthday"].winner == "1990-03-01" and res.votes["birthday"].winner_site == "库内"
        merged = merge_actor_checked(results, res, profile_sites=self.ORDER_JDB, image_sites=[])
        assert merged.birthday is None and "birthday" not in merged.field_sources  # 库内值保留, 来源也不动

    def test_library_from_a_site_that_spoke_again_is_not_a_vote(self) -> None:
        """库内值的来源站本次又给出了这个字段的值 (同来源组也算): 库内值不多算一票; 该站没给这个字段时仍算."""
        again: dict[str, ActorMetadata | None] = {
            "avbase": ActorMetadata(name="X", birthday="1992-02-02"),
            "minnano": ActorMetadata(name="X", birthday="1990-03-01"),
        }
        lib = {"birthday": LibraryValue("1990-03-01", "avbase")}
        res = resolve_site_results(again, FilmRefs(), display_name="X", order=["minnano", "avbase"], library=lib)
        assert (
            res.votes["birthday"].tiebreak == "priority" and res.votes["birthday"].winner == "1990-03-01"
        )  # minnano 先
        silent: dict[str, ActorMetadata | None] = {
            "avbase": ActorMetadata(name="X", hip=90),
            "minnano": ActorMetadata(name="X", birthday="1990-03-01"),
        }
        res2 = resolve_site_results(silent, FilmRefs(), display_name="X", order=["minnano", "avbase"], library=lib)
        assert res2.votes["birthday"].candidates == {"1990-03-01": ("minnano", "库内")}

    def test_page_name_tiebreak_is_ignored_only_when_the_library_value_is_in_the_tie(self) -> None:
        res_in = resolve_site_results(
            {"javdatabase": ActorMetadata(name="X", birthday="1999-03-01")},
            FilmRefs(),
            display_name="X",
            order=self.ORDER_JDB,
            library={"birthday": LibraryValue("1980-03-01", "manual")},
        )
        assert res_in.votes["birthday"].conflict  # 库内值在平票里: 页面主名不让单一新来源胜
        res_out = resolve_site_results(
            {
                "minnano": ActorMetadata(name="X", birthday="1990-03-01"),
                "javdatabase": ActorMetadata(name="Z", birthday="1999-03-01"),
            },
            FilmRefs(),
            display_name="X",
            order=self.ORDER_JDB,
            library={"birthday": LibraryValue("1980-03-01", "manual"), "hip": LibraryValue(80, "manual")},
        )
        vote = res_out.votes["birthday"]  # 三方各一票 (库内也在顶上): 冲突
        assert vote.conflict
        agreed = resolve_site_results(
            {
                "minnano": ActorMetadata(name="X", birthday="1990-03-01"),
                "javdatabase": ActorMetadata(name="X", birthday="1999-03-01"),
            },
            FilmRefs(),
            display_name="X",
            order=self.ORDER_JDB,
            library={"birthday": LibraryValue("1990-03-01", "manual")},
        )
        assert agreed.votes["birthday"].winner == "1990-03-01"  # 库内值与 minnano 一致, 两票胜

    def test_two_sources_tie_without_library_uses_source_order(self) -> None:
        results = self._results("1999-04-10", "2001-05-25")
        res = resolve_site_results(results, FilmRefs(), display_name="九野ひなの", order=self.ORDER_JDB)
        vote = res.votes["birthday"]
        assert not vote.conflict and vote.winner == "1999-04-10" and vote.tiebreak == "priority"

    def test_body_data_library_tie_beyond_tolerance_goes_to_review(self) -> None:
        results: dict[str, ActorMetadata | None] = {"javdatabase": ActorMetadata(name="X", hip=95)}
        res = resolve_site_results(
            results, FilmRefs(), display_name="X", order=self.ORDER_JDB, library={"hip": LibraryValue(88, "manual")}
        )
        assert res.votes["hip"].conflict
        near = resolve_site_results(
            results, FilmRefs(), display_name="X", order=self.ORDER_JDB, library={"hip": LibraryValue(93, "manual")}
        )  # 容差内算同一个值
        assert not near.votes["hip"].conflict and near.votes["hip"].winner == 95

    def test_other_source_with_film_overlap_outvotes_javdatabase_birthday(self) -> None:
        """别的来源有作品重合 (CONFIRMED) 而 javdatabase 零重合: 平票时有佐证的一边胜, javdatabase 的生日不被采用."""
        results = self._results("1999-04-10", "2001-05-25")
        res = resolve_site_results(results, LIBRARY, display_name="九野ひなの", order=self.ORDER_JDB)
        assert res.assessments["minnano"].evidence is Evidence.CONFIRMED
        assert res.assessments["javdatabase"].evidence is Evidence.NONE
        vote = res.votes["birthday"]
        assert not vote.conflict and vote.winner == "1999-04-10" and vote.winner_site == "minnano"
        merged = merge_actor_checked(results, res, profile_sites=self.ORDER_JDB, image_sites=[])
        assert merged.birthday == "1999-04-10" and merged.field_sources["birthday"] == "minnano"

    def test_same_birthday_is_adopted(self) -> None:
        res = resolve_site_results(
            self._results("2001-05-25", "2001-05-25"), LIBRARY, display_name="九野ひなの", order=self.ORDER_JDB
        )
        assert res.votes["birthday"].winner == "2001-05-25" and not res.conflicts


class TestCrossSiteNumberRelease:
    """跨站作品号重合放行: 没有库内佐证的站, 与另一站点组已核对通过的站作品号重合 >= 3 部, 放行."""

    LIB = _refs(["AAA-001", "AAA-002"])

    def _pages(self, held_numbers: list[str]) -> dict[str, ActorMetadata | None]:
        ok = ActorMetadata(
            name="別名義", film_numbers=["AAA-001", "AAA-002", "BBB-001", "BBB-002", "BBB-003", "BBB-004"]
        )
        held = ActorMetadata(name="別の名前", film_numbers=held_numbers)
        return {"avbase": ok, "javdb": held}

    def test_three_shared_numbers_release_the_held_site(self):
        resolution = _resolve(self._pages(["BBB-001", "BBB-002", "BBB-003", "ZZZ-001"]), self.LIB, name="展示名")
        assert resolution.status["javdb"] is SiteStatus.ACCEPTED
        assert resolution.assessments["javdb"].detail["cross_site_with"] == "avbase"

    def test_two_shared_numbers_are_not_enough(self):
        resolution = _resolve(self._pages(["BBB-001", "BBB-002", "ZZZ-001", "ZZZ-002"]), self.LIB, name="展示名")
        assert resolution.status["javdb"] is not SiteStatus.ACCEPTED

    def test_a_foreign_site_is_not_an_anchor(self):
        # avbase 与库里零重合且页面列全 (FOREIGN) 时, 不拿它放行别的站
        foreign = ActorMetadata(name="X", film_numbers=["QQQ-1", "QQQ-2", "QQQ-3"], films_complete=True)
        held = ActorMetadata(name="Y", film_numbers=["QQQ-1", "QQQ-2", "QQQ-3"])
        resolution = _resolve({"avbase": foreign, "javdb": held}, self.LIB, name="展示名")
        assert resolution.status.get("javdb") is not SiteStatus.ACCEPTED

    LIB3 = _refs(["AAA-001", "AAA-002", "AAA-003"])

    @pytest.mark.parametrize(
        ("site", "numbers", "lib", "evidence", "status"),
        [
            pytest.param(
                "javdb",
                ["BBB-001", "BBB-002", "BBB-003"],
                LIB3,
                Evidence.CONFIRMED,
                SiteStatus.ACCEPTED,
                id="three-shared-confirm",
            ),
            pytest.param(
                "sougouwiki",
                ["BBB-001", "BBB-002", "BBB-003"],
                LIB3,
                Evidence.CONFIRMED,
                SiteStatus.ACCEPTED,
                id="same-group-counts-too",
            ),
            pytest.param(
                "javdb",
                ["BBB-001", "ZZZ-001"],
                LIB3,
                Evidence.NONE,
                SiteStatus.ACCEPTED,
                id="one-shared-only-not-foreign",
            ),
            pytest.param(
                "javdb",
                ["ZZZ-001", "ZZZ-002"],
                _conflicting(LIB3),
                Evidence.FOREIGN,
                SiteStatus.FOREIGN,
                id="no-shared-stays-foreign",
            ),
            pytest.param(
                "javdb",
                ["ZZZ-001", "ZZZ-002"],
                LIB,
                Evidence.NONE,
                SiteStatus.ACCEPTED,
                id="zero-overlap-no-conflict-not-held",
            ),
            pytest.param(
                "javdb",
                ["BBB-001", "ZZZ-001"],
                LIB,
                Evidence.NONE,
                SiteStatus.ACCEPTED,
                id="thin-window-one-shared-used",
            ),
            pytest.param(
                "sougouwiki",
                ["BBB-001", "BBB-002", "BBB-003"],
                LIB,
                Evidence.CONFIRMED,
                SiteStatus.ACCEPTED,
                id="thin-window-same-group-three-shared",
            ),
        ],
    )
    def test_zero_overlap_page_shared_with_a_confirmed_page(
        self, site: str, numbers: list[str], lib: FilmRefs, evidence: Evidence, status: SiteStatus
    ) -> None:
        """(fork) 列全了、与库里零重合的页面 (人工作品表漏了库里的片), 与同一演员已核对通过的页面作品号重合:
        够 3 部放行 (不限站点组), 1~2 部至少不判不是同一人、不转待核对, 一部不重合照旧: 窗口内够 3 部不是同一人, 不够转待核对."""
        ok = ActorMetadata(name="展示名", film_numbers=["AAA-001", "BBB-001", "BBB-002", "BBB-003", "BBB-004"])
        page = ActorMetadata(name="展示名", film_numbers=numbers, films_complete=True)
        resolution = _resolve({"minnano": ok, site: page}, lib, name="展示名")
        assert resolution.assessments["minnano"].evidence is Evidence.CONFIRMED
        assessment = resolution.assessments[site]
        assert assessment.evidence is evidence
        assert resolution.status[site] is status
        assert (site in resolution.unvouched_sites) is (status is SiteStatus.HELD)
        if numbers[0].startswith("BBB"):
            assert assessment.detail["cross_site_with"] == "minnano"
            assert THIN_ZERO_OVERLAP not in assessment.detail  # 放行的不留待核对标记

    @pytest.mark.parametrize(
        ("numbers", "evidence"),
        [
            (["ZZZ-001", "BBB-001"], Evidence.FOREIGN),
            (["ZZZ-001", "BBB-001", "BBB-002"], Evidence.FOREIGN),
            (["BBB-001", "BBB-002", "BBB-003"], Evidence.CONFIRMED),
        ],
    )
    def test_q319_one_shared_number_does_not_undo_an_official_cast_conflict(
        self, numbers: list[str], evidence: Evidence
    ) -> None:
        """(fork, Q319⑤, 清单 B-12) 官方名单冲突超过比例判的「不是同一人」, 不因与别的页面重合一两个作品号翻掉; 够 3 部照旧放行."""
        ok = ActorMetadata(name="展示名", film_numbers=["AAA-001", "BBB-001", "BBB-002", "BBB-003", "BBB-004"])
        page = ActorMetadata(name="展示名", film_numbers=numbers, films_complete=True)
        resolution = _resolve({"minnano": ok, "javdb": page}, _conflicting(LIBRARY), name="展示名")
        assert resolution.assessments["javdb"].evidence is evidence

    def test_page_of_the_costar_in_the_same_cast_list_is_not_released(self) -> None:
        """库里的影片都与页面那位同在一份出演名单 (``shared_only``): 必是另一个人, 作品表与本人页面重合也不放行."""
        ok = ActorMetadata(name="展示名", film_numbers=["AAA-001", "BBB-001", "BBB-002", "BBB-003"])
        costar = ActorMetadata(name="共演者", film_numbers=["BBB-001", "BBB-002", "BBB-003"], films_complete=True)
        refs = FilmRefs(shared_only=True, excluded_ids=(9,))
        resolution = resolve_site_results(
            {"minnano": ok, "javdb": costar},
            {"minnano": LIBRARY, "javdb": refs},
            display_name="展示名",
            order=ORDER,
        )
        assert resolution.assessments["javdb"].evidence is Evidence.FOREIGN
        assert "cross_site_with" not in resolution.assessments["javdb"].detail


class TestPageClaims:
    """(fork) 同一外部页库里另一位也采用着: 本演员没有身份证据就不用, 进待审."""

    PAGE = ActorMetadata(name="Ayame Sakura", birthday="1990-01-01", provider_ids={"javdb": "Sa01"})

    @pytest.mark.parametrize(
        ("page", "display", "claims", "accepted"),
        [
            pytest.param(PAGE, "佐倉あやめ", [PageClaim(7, "桜あやめ", True)], False, id="other-has-evidence"),
            pytest.param(PAGE, "佐倉あやめ", [PageClaim(7, "桜あやめ", False)], False, id="neither-has-evidence"),
            pytest.param(
                PAGE.model_copy(update={"film_numbers": ["AAA-001"]}),
                "佐倉あやめ",
                [PageClaim(7, "桜あやめ", True)],
                True,
                id="works-confirmed-keeps-it",
            ),
            pytest.param(
                PAGE.model_copy(update={"name": "佐倉あやめ"}),
                "佐倉あやめ",
                [PageClaim(7, "桜あやめ", True)],
                True,
                id="page-named-after-the-full-display-name-keeps-it",
            ),
            pytest.param(
                PAGE, "Ayame Sakura", [PageClaim(7, "桜あやめ", False)], False, id="generic-name-is-not-enough"
            ),
            pytest.param(PAGE, "Ayame Sakura", [], True, id="no-claim"),
            pytest.param(
                PAGE.model_copy(update={"name": "桜あやめ", "film_numbers": ["AAA-001"]}),
                "佐倉あやめ",
                [PageClaim(7, "桜あやめ", True)],
                False,
                id="both-confirmed-page-named-after-the-other",
            ),
            pytest.param(
                PAGE.model_copy(update={"name": "桜あやめ", "film_numbers": ["AAA-001"]}),
                "佐倉あやめ",
                [PageClaim(7, "桜あやめ", False)],
                True,
                id="named-after-the-other-who-has-no-evidence",
            ),
            pytest.param(
                PAGE.model_copy(update={"film_numbers": ["AAA-001"]}),
                "佐倉あやめ",
                [PageClaim(7, "Ayame Sakura", True)],
                True,
                id="both-confirmed-generic-page-name-keeps-both",
            ),
        ],
    )
    def test_claimed_page(self, page: ActorMetadata, display: str, claims: list[PageClaim], accepted: bool) -> None:
        resolution = resolve_site_results(
            {"javdb": page},
            LIBRARY,
            display_name=display,
            order=["javdb"],
            page_claims={"javdb": claims},
            page_ids={"javdb": {"javdb": "Sa01"}},
        )
        assert (resolution.status["javdb"] is SiteStatus.ACCEPTED) is accepted
        detail = resolution.assessments["javdb"].detail
        assert detail["page_ids"] == {"javdb": "Sa01"}
        if not accepted and claims:
            assert detail[CLAIM_HELD] is True and "javdb" in resolution.unvouched_sites
            assert "桜あやめ" in resolution.reasons["javdb"]
            if "没有作品证据" in resolution.reasons["javdb"]:
                assert ("主名就是她的展示名" in resolution.reasons["javdb"]) is (page.name == display)


class TestClaimAfterRename:
    """(fork) 改了展示名: 仍写着旧艺名、而旧艺名经直接作品核对的页面, 不因同名搜到它的另一位而丢."""

    @pytest.mark.parametrize(("other", "accepted"), [("柚木别人", True), ("旧艺名子", False)])
    def test_former_name_page(self, other: str, accepted: bool) -> None:
        films = ["AAA-001", "AAA-002", "AAA-003"]
        resolution = resolve_site_results(
            {
                "minnano": ActorMetadata(name="旧艺名子", film_numbers=films),
                "xslist": ActorMetadata(name="旧艺名子", film_numbers=["ZZZ-009"]),
            },
            LIBRARY,
            display_name="新艺名子",
            order=["minnano", "xslist"],
            page_claims={"xslist": [PageClaim(7, other, False)]},
        )
        assert (resolution.status["xslist"] is SiteStatus.ACCEPTED) is accepted


class TestMixedPage:
    """(用户 12-21) 作品有重合, 但官方名单冲突超过比例: 页面混了别人的作品, 按页面主名归属处置."""

    def test_mixed_page_with_foreign_main_name_is_held_and_with_own_name_is_accepted(self):
        mixed = _conflicting(LIBRARY, 4, 3)
        pages = {"avbase": ActorMetadata(name="別人の名前", film_numbers=["AAA-001", "AAA-002", "AAA-003", "ZZZ-1"])}
        held = _resolve(pages, mixed, name="展示名")
        assert held.status["avbase"] is SiteStatus.HELD and "avbase" in held.unvouched_sites
        own = {"avbase": ActorMetadata(name="展示名", film_numbers=["AAA-001", "AAA-002", "AAA-003", "ZZZ-1"])}
        assert _resolve(own, mixed, name="展示名").status["avbase"] is SiteStatus.ACCEPTED
        # 冲突不够多: 照常采用
        assert _resolve(pages, _conflicting(LIBRARY, 4, 1), name="展示名").status["avbase"] is SiteStatus.ACCEPTED


class TestAliasMixing:
    """(用户 12-21 第 8 项) 别名混人: 弱页面不写生日 / 外部编号、生日反证. (第 2 轮) 弱页面的别名照写: 读音与旧名多半只有它有."""

    def test_name_rule_only_page_writes_aliases_but_not_birthday_or_ids(self):
        results = {
            "javdb": ActorMetadata(name="つぼみ", aliases=["蕾"], film_numbers=["AAA-001", "AAA-002"], height=160),
            "minnano": ActorMetadata(
                name="つぼみ",
                aliases=["混进来的人", "另一个人"],
                birthday="1967-01-28",
                provider_ids={"imdb": "nm1"},
                height=160,
            ),
        }
        resolution = _resolve(results, LIBRARY)
        assert resolution.assessments["javdb"].evidence is Evidence.CONFIRMED
        assert resolution.assessments["minnano"].evidence is Evidence.NONE
        merged = _merge(results, resolution)
        assert sorted(merged.aliases) == sorted(["つぼみ", "蕾", "混进来的人", "另一个人"])
        assert merged.birthday is None and merged.provider_ids == {}

    def test_page_name_with_an_editor_mark_is_written_clean(self):
        results = {"minnano": ActorMetadata(name="つぼみ【登録重複】", aliases=["つぼみ", "蕾花、花蕾"])}
        assert _merge(results, _resolve(results, LIBRARY)).aliases == ["つぼみ", "蕾花", "花蕾"]

    def test_sole_name_rule_page_is_still_adopted(self):
        results = {"minnano": ActorMetadata(name="つぼみ", aliases=["蕾"], birthday="1987-12-25")}
        merged = _merge(results, _resolve(results, LIBRARY))
        assert merged.aliases == ["つぼみ", "蕾"] and merged.birthday == "1987-12-25"

    def test_birthday_far_from_two_confirmed_independent_sources_is_not_her(self):
        numbers = ["AAA-001", "AAA-002"]
        results = {
            "avbase": ActorMetadata(name="つぼみ", birthday="1990-05-05", film_numbers=numbers),
            "javdb": ActorMetadata(name="つぼみ", birthday="1990-05-05", film_numbers=numbers),
            "minnano": ActorMetadata(name="つぼみ", birthday="1967-01-28"),  # 没有作品重合, 主名又短
        }
        resolution = _resolve(results, LIBRARY)
        assert resolution.status["minnano"] is SiteStatus.FOREIGN
        assert resolution.assessments["minnano"].detail["birthday_contradiction"] == 1990
        near = {**results, "minnano": results["minnano"].model_copy(update={"birthday": "1988-01-28"})}
        assert _resolve(near, LIBRARY).status.get("minnano") is not SiteStatus.FOREIGN

    @pytest.mark.parametrize(
        ("page", "foreign"),
        [
            pytest.param(
                ActorMetadata(name="可憐", aliases=["Karen"], birthday="1981-06-21"), True, id="页面没有她的全名"
            ),
            pytest.param(
                ActorMetadata(name="可憐", aliases=["西條カレン"], birthday="1981-06-21"), False, id="别名里有全名"
            ),
            pytest.param(ActorMetadata(name="西條カレン", birthday="1981-06-21"), False, id="主名就是全名"),
            pytest.param(ActorMetadata(name="可憐", birthday="1983-06-21"), False, id="只差几年"),
            pytest.param(ActorMetadata(name="可憐"), False, id="页面没有生日"),
        ],
    )
    def test_page_found_by_a_short_alias_yields_to_a_single_confirmed_source(
        self, page: ActorMetadata, foreign: bool
    ) -> None:
        """作品核对通过的只有一个来源组: 年份差得多时, 只反证「只靠太短的别名连到她」的页面."""
        results = {
            "avbase": ActorMetadata(
                name="西條カレン", aliases=["可憐"], birthday="1986", film_numbers=["AAA-001", "AAA-002"]
            ),
            "minnano": ActorMetadata(name="西條カレン", aliases=["可憐"]),
            "wikipedia": page,
        }
        resolution = _resolve(results, LIBRARY, name="西條カレン")
        assert (resolution.status["wikipedia"] is SiteStatus.FOREIGN) is foreign
        assert resolution.status["avbase"] is SiteStatus.ACCEPTED

    @pytest.mark.parametrize(
        ("weak_birthday", "expected", "site"),
        [
            pytest.param("1992-12-21", "1992-12-21", "minnano", id="差一天: 同一个人, 弱页面计票, 按档次取原站的"),
            pytest.param("1992-12-20", "1992-12-20", "minnano", id="同一天: 两边都算票"),
            pytest.param("1992-12-22", "1992-12-20", "javdatabase", id="差两天: 弱页面照旧不计票"),
            pytest.param("1992", "1992-12-20", "javdatabase", id="只有年份: 看不出是不是同一天"),
            pytest.param(None, "1992-12-20", "javdatabase", id="弱页面没有生日"),
        ],
    )
    def test_weak_birthday_counts_when_it_matches_a_confirmed_page(
        self, weak_birthday: str | None, expected: str, site: str
    ) -> None:
        """作品核对通过的只有抄录站 javdatabase; minnano (它抄的原站) 与 javstash 只凭名字采用."""
        weak = ActorMetadata(name="つぼみ", birthday=weak_birthday, provider_ids={"imdb": "nm1"})
        results = {
            "javdatabase": ActorMetadata(
                name="つぼみ", birthday="1992-12-20", film_numbers=["AAA-001", "AAA-002"], height=160
            ),
            "minnano": weak,
            "javstash": weak.model_copy(),
        }
        resolution = resolve_site_results(
            results,
            LIBRARY,
            display_name="つぼみ",
            order=["minnano", "javstash", "javdatabase"],
            tiers=DEFAULT_BIRTHDAY_TIERS,
        )
        assert resolution.assessments["minnano"].evidence is Evidence.NONE
        vote = resolution.votes["birthday"]
        assert (vote.winner, vote.winner_site) == (expected, site)
        assert _merge(results, resolution).provider_ids == {}

    def test_weak_page_alias_kept_without_a_second_group(self):
        results = {
            "javdb": ActorMetadata(name="つぼみ", film_numbers=["AAA-001", "AAA-002"], height=160),
            "minnano": ActorMetadata(name="つぼみ", aliases=["蕾", "独有"], height=160),
            "avbase": ActorMetadata(name="つぼみ", aliases=["蕾"], height=160),
        }
        resolution = _resolve(results, LIBRARY)
        merged = _merge(results, resolution)
        assert "蕾" in merged.aliases and "独有" in merged.aliases

    def test_weak_page_snapshot_keeps_its_original_birthday_and_ids(self):
        results = {
            "javdb": ActorMetadata(name="つぼみ", film_numbers=["AAA-001", "AAA-002"], height=160),
            "minnano": ActorMetadata(name="つぼみ", birthday="1967-01-28", provider_ids={"imdb": "nm1"}, height=160),
        }
        merged = _merge(results, _resolve(results, LIBRARY))
        assert merged.birthday is None and merged.provider_ids == {}
        assert merged.raw["minnano"]["birthday"] == "1967-01-28"
        assert merged.raw["minnano"]["provider_ids"] == {"imdb": "nm1"}


def test_alias_only_credit_does_not_vouch_for_a_page_of_someone_else() -> None:
    """只靠页面别名对上署名, 主名没人提到, 生日又与主名就是这个署名的页面差很多: 是另一个人. 主名就是署名的页面不受影响."""
    refs = dataclasses.replace(LIBRARY, cast_hits=((identity_key("真野千春"), ("AAA-001", "AAA-002")),))
    pages = {
        "minnano": ActorMetadata(
            name="和泉みなこ", aliases=["真野千春"], birthday="1998-03-30", film_titles=["別の作品"]
        ),
        "wikipedia": ActorMetadata(name="真野千春", birthday="1989-06-06"),
        "sougouwiki": ActorMetadata(name="真野千春", film_numbers=["AAA-003"]),
    }
    res = _resolve(pages, refs, name="真野千春")
    assert res.status["minnano"] is SiteStatus.FOREIGN
    assert res.status["wikipedia"] is SiteStatus.ACCEPTED
    near = {**pages, "minnano": pages["minnano"].model_copy(update={"birthday": "1990-03-30"})}
    assert _resolve(near, refs, name="真野千春").status["minnano"] is SiteStatus.ACCEPTED


@pytest.mark.parametrize(
    ("change", "foreign"),
    [
        ({}, True),
        ({"films_complete": False}, False),
        ({"films_oldest": "2018-01-01"}, False),
    ],
)
def test_complete_page_of_a_namesake_is_foreign(change: dict[str, object], foreign: bool) -> None:
    """短展示名: 作品表完整、都晚于她的影片, 而另一个同名页列着她的影片, 这一页是同名的另一个人."""
    page = ActorMetadata(
        name="美空", birthday="1993-03-09", film_titles=["別の作品"], films_complete=True, films_oldest="2023-08-01"
    )
    pages = {
        "minnano": page.model_copy(update=change),
        "sougouwiki": ActorMetadata(name="美空", film_numbers=["AAA-001"]),
    }
    status = _resolve(pages, LIBRARY, name="美空").status["minnano"]
    assert (status is SiteStatus.FOREIGN) is foreign


@pytest.mark.parametrize(
    ("display", "page_name", "text", "foreign"),
    [
        ("RIN", "RIN", "Japanese idol", True),
        ("川田日菜乃", "川田ひなの", "日本のアイドル、歌手。", True),
        ("RIN", "RIN", "日本のAV女優、歌手。", False),
        ("RIN", "RIN", "", False),
        ("川田日菜乃", "川田日菜乃", "Japanese idol", False),
    ],
)
def test_wiki_page_of_a_singer_is_someone_else(display: str, page_name: str, text: str, foreign: bool) -> None:
    ids = {"wikidata": "Q1"}
    pages = {
        "wikipedia": ActorMetadata(name=page_name, birthday="1990-01-01", overview=text, provider_ids=ids),
        "wikidata": ActorMetadata(name=page_name, birthday="1990-01-01", provider_ids=ids),
    }
    status = _resolve(pages, LIBRARY, name=display).status
    assert [status[s] is SiteStatus.FOREIGN for s in pages] == [foreign, foreign]


@pytest.mark.parametrize(
    ("oldest", "elsewhere", "status"),
    [
        ("2015-01-01", False, SiteStatus.HELD),
        ("2015-01-01", True, SiteStatus.ACCEPTED),
        ("2022-06-01", False, SiteStatus.ACCEPTED),
    ],
)
def test_page_with_works_long_before_her_debut_is_mixed(oldest: str, elsewhere: bool, status: SiteStatus) -> None:
    """页面作品早于她出道好几年、主名又没有别的来源提到: 混了另一个人, 它独家列的别名不算她的."""
    pages = {
        "wikipedia": ActorMetadata(name="川野舞", overview="2023年3月にAVデビュー。"),
        "javdb": ActorMetadata(
            name="田宮美里", aliases=["川野舞", "田宮みどり"], film_numbers=["AAA-001"], films_oldest=oldest
        ),
        "sougouwiki": ActorMetadata(name="川野舞", aliases=["田宮美里"] if elsewhere else [], film_numbers=["AAA-002"]),
    }
    res = _resolve(pages, LIBRARY, name="川野舞")
    assert res.status["javdb"] is status
    assert res.predebut_names == (("田宮美里", "田宮みどり") if status is SiteStatus.HELD else ())


@pytest.mark.parametrize(
    ("page", "status"),
    [
        (ActorMetadata(name="川野舞", birthday="1990-06-30"), SiteStatus.ACCEPTED),  # 主名就是她的全名
        (ActorMetadata(name="川野まい子", birthday="1990-06-30"), SiteStatus.ACCEPTED),  # 核对通过的页面列着这个名字
        (ActorMetadata(name="別人花子", birthday="1990-06-30", film_numbers=["AAA-003"]), SiteStatus.ACCEPTED),
        (ActorMetadata(name="別人花子", birthday="1990-06-30", aliases=["川野舞"]), SiteStatus.FOREIGN),
    ],
)
def test_birth_year_gap_alone_does_not_reject_a_corroborated_page(page: ActorMetadata, status: SiteStatus) -> None:
    """生日普遍不真实: 有作品重合或全名互证的页面不因年份差很多被否定, 只是它的生日不参与计票."""
    pages = {
        "minnano": ActorMetadata(name="川野舞", birthday="1999-01-02", film_titles=["作品"], film_numbers=["AAA-001"]),
        "avbase": ActorMetadata(name="川野舞", birthday="1999-01-02", film_numbers=["AAA-002"], aliases=["川野まい子"]),
        "javdb": page,
    }
    res = _resolve(pages, LIBRARY, name="川野舞")
    assert res.status["javdb"] is status
    assert res.votes["birthday"].winner == "1999-01-02"
    assert set(res.votes["birthday"].candidates) == {"1999-01-02"}


class TestAliasOnlyContradiction:
    """页面只靠别名对上影片署名: 混了两个人的页面互相把两个名字列成别名, 不能算主名有别的来源支持."""

    CREDIT = dataclasses.replace(FilmRefs(), cast_hits=((identity_key("旧名花子"), ("AAA-001", "AAA-002")),))

    def _run(self, pages: Mapping[str, ActorMetadata]):
        base = {
            "javstash": ActorMetadata(name="旧名花子", birthday="1988-06-06"),
            "wikipedia": ActorMetadata(name="旧名花子", birthday="1989-06-06"),
        }
        return resolve_site_results(
            {**base, **pages}, self.CREDIT, display_name="新名花子", order=[*ORDER, "javstash", "stashdb"]
        )

    def test_other_person_listed_only_as_alias_is_foreign(self):
        res = self._run(
            {
                "minnano": ActorMetadata(name="他人良子", aliases=["旧名花子"], birthday="1998-03-30"),
                "stashdb": ActorMetadata(name="Ryoko Tanin", aliases=["他人良子", "旧名花子"], birthday="1998-03-30"),
            }
        )
        assert res.status["minnano"] is SiteStatus.FOREIGN
        assert res.status["stashdb"] is SiteStatus.FOREIGN

    def test_renamed_page_with_a_matching_birthday_is_kept(self):
        res = self._run({"minnano": ActorMetadata(name="別名良子", aliases=["旧名花子"], birthday="1988-06-06")})
        assert res.status["minnano"] is SiteStatus.ACCEPTED

    def test_main_name_carried_by_another_source_is_kept(self):
        res = self._run(
            {
                "minnano": ActorMetadata(name="改名良子", aliases=["旧名花子"], birthday="1998-03-30"),
                "avbase": ActorMetadata(name="改名良子", aliases=["旧名花子"]),
            }
        )
        assert res.status["minnano"] is SiteStatus.ACCEPTED


_DAY = "1994-06-19"


@pytest.mark.parametrize(
    ("day", "backer", "placeholder", "listed", "known", "filled"),
    [
        pytest.param(_DAY, "av_league", False, "天月叶菜", "なごみ", True, id="other-group-same-day"),
        pytest.param(_DAY, "av_league", False, "和美", "なごみ", True, id="new-name-not-listed"),
        pytest.param("1994-06-20", "av_league", False, "和美", "なごみ", False, id="one-day-off"),
        pytest.param(_DAY, "av_league", False, "和美", "别的名字", False, id="main-name-not-an-alias"),
        pytest.param("1994", "av_league", False, "天月叶菜", "なごみ", False, id="year-only"),
        pytest.param(None, "av_league", False, "天月叶菜", "なごみ", False, id="no-birthday"),
        pytest.param(_DAY, "avbase", False, "天月叶菜", "なごみ", False, id="same-group"),
        pytest.param(_DAY, "av_league", True, "天月叶菜", "なごみ", False, id="placeholder"),
    ],
)
def test_old_name_page_is_taken_to_fill_gaps_when_the_birthday_is_backed(
    day: str | None, backer: str, placeholder: bool, listed: str, known: str, filled: bool
) -> None:
    """页面主名是已知别名 (通用名也算): 生日与别的独立来源组核对通过的页面同一天才认, 页面不必列展示名; 只填空, 不计票."""
    results = {
        backer: ActorMetadata(name="天月叶菜", birthday=_DAY, overview="别站简介", film_numbers=["AAA-001", "AAA-002"]),
        "wikipedia": ActorMetadata(name="なごみ", aliases=[listed], birthday=day, overview="简介", height=170),
    }
    res = resolve_site_results(
        results,
        LIBRARY,
        display_name="天月叶菜",
        order=["wikipedia", backer],
        known_names={known: frozenset({"javdb"})},
        placeholders=PlaceholderTable(month_days={"wikipedia": frozenset({"06-19"})}) if placeholder else None,
    )

    assert res.fill_only_sites == (frozenset({"wikipedia"}) if filled else frozenset())
    assert (res.status["wikipedia"] is SiteStatus.ACCEPTED) is filled
    if filled:
        assert "只填空" in res.reasons["wikipedia"] and backer in res.reasons["wikipedia"]
        assert "height" not in res.votes or res.votes["height"].winner_site != "wikipedia"
        assert _merge(results, res).overview == "简介"
        both = merge_actor_checked(results, res, profile_sites=["wikipedia", backer], image_sites=[])
        assert both.overview == "别站简介"  # 只填空的页排在前面也不挤掉别站的值


@pytest.mark.parametrize(
    ("origin", "ids", "filled"),
    [
        ({"wikipedia"}, {"fanza": "1"}, False),
        ({"wikipedia", "javdb"}, {"fanza": "1"}, True),
        ({"wikipedia"}, {}, True),  # 没有编号可认的页照旧只填空, 不能变成不采用
    ],
)
def test_a_name_only_this_site_recorded_does_not_demote_its_own_page(
    origin: set[str], ids: dict[str, str], filled: bool
) -> None:
    """(fork, Q327) 别名只由本站记过时, 带 DMM 编号的本站页不走只填空: 否则页面主名第一次被记成别名, 下一次这页就降级."""
    results = {
        "av_league": ActorMetadata(name="天月叶菜", birthday=_DAY, film_numbers=["AAA-001", "AAA-002"]),
        "wikipedia": ActorMetadata(name="なごみ", aliases=["和美"], birthday=_DAY, overview="简介", provider_ids=ids),
    }
    res = resolve_site_results(
        results,
        LIBRARY,
        display_name="天月叶菜",
        order=["wikipedia", "av_league"],
        known_names={"なごみ": frozenset(origin)},
    )
    assert res.fill_only_sites == (frozenset({"wikipedia"}) if filled else frozenset())
    if filled:
        assert res.status["wikipedia"] is SiteStatus.ACCEPTED  # 只填空的页照原样采用


@pytest.mark.parametrize(
    ("aliases", "day", "backer", "headline", "shared"),
    [
        pytest.param(["天月叶菜", "舞園花"], _DAY, "av_league", "架空なごみ", True, id="shared-alias"),
        pytest.param(["天月叶菜", "別野花"], _DAY, "av_league", "架空なごみ", False, id="nothing-shared"),
        pytest.param(["舞園花"], _DAY, "av_league", "架空なごみ", False, id="own-name-not-listed"),
        pytest.param(["天月叶菜", "舞園花"], "1994-06-20", "av_league", "架空なごみ", False, id="other-birthday"),
        pytest.param(["天月叶菜", "舞園花"], _DAY, "avbase", "架空なごみ", False, id="same-group"),
        pytest.param(["天月叶菜", "舞園花"], _DAY, "av_league", "Kakuu Nagomi", False, id="latin-headline"),
    ],
)
def test_page_with_another_spelling_as_headline_votes_when_an_alias_is_shared(
    aliases: list[str], day: str, backer: str, headline: str, shared: bool
) -> None:
    """(fork) 主名别的页面没这么写: 别名里有本人名、另有别名与核对通过的页面相同、生日一致的页照常采用并参加计票."""
    results = {
        backer: ActorMetadata(name="天月叶菜", aliases=["舞園花"], birthday=_DAY, film_numbers=["AAA-001", "AAA-002"]),
        "wikipedia": ActorMetadata(name=headline, aliases=aliases, birthday=day, height=170),
    }
    res = resolve_site_results(results, LIBRARY, display_name="天月叶菜", order=["wikipedia", backer])

    assert ("共同名字「舞園花」" in res.reasons.get("wikipedia", "")) is shared
    if shared:
        assert res.status["wikipedia"] is SiteStatus.ACCEPTED and not res.fill_only_sites
        assert res.votes["height"].winner_site == "wikipedia"


_NAMESAKE_ORDER = ["minnano", "wikipedia", "javstash"]


def _namesake_pages(**other: object) -> dict[str, ActorMetadata | None]:
    """(fork) 两页作品核对通过、生日身材一致, 把「虚叶」列成别名; javstash 上是另一位叫「虚叶」的人."""
    hers: dict[str, object] = {"birthday": "1990-08-19", "height": 160, "bust": 95, "waist": 63, "hip": 86}
    namesake: dict[str, object] = {
        "name": "虚叶",
        "aliases": ["虚偽ゆめ"],
        "birthday": "1988-12-24",
        "height": 154,
        "bust": 83,
        "waist": 54,
        "hip": 82,
    }
    confirmed = {"name": "虚構ゆりな", "aliases": ["虚叶"], "film_numbers": ["AAA-001"], **hers}
    return {
        "minnano": ActorMetadata.model_validate(confirmed),
        "wikipedia": ActorMetadata.model_validate(confirmed),
        "javstash": ActorMetadata.model_validate({**namesake, **other}),
    }


def _resolve_namesake(results: Mapping[str, ActorMetadata | None], adopted: tuple[str, ...] = ()):
    return resolve_site_results(
        results, LIBRARY, display_name="虚構ゆりな", order=_NAMESAKE_ORDER, adopted_sites=adopted
    )


def test_page_of_another_person_with_the_same_stage_name_is_not_used() -> None:
    results = _namesake_pages()
    resolution = _resolve_namesake(results)
    assert resolution.status["javstash"] is SiteStatus.FOREIGN
    found = cast("dict[str, object]", resolution.assessments["javstash"].detail["body_contradiction"])
    assert found["birthday"] == ["1988-12-24", ["1990-08-19"]] and found["bust"] == [83, [95]]
    merged = merge_actor_checked(results, resolution, profile_sites=_NAMESAKE_ORDER, image_sites=[])
    assert "虚叶" in merged.aliases and "虚偽ゆめ" not in merged.aliases
    assert merged.raw["javstash"]["birthday"] == "1988-12-24"


@pytest.mark.parametrize(
    "change",
    [
        pytest.param({"aliases": ["虚構ゆりな"]}, id="页面别名里有展示名"),
        pytest.param({"name": "虚構ゆりな"}, id="主名就是展示名"),
        pytest.param({"height": 160, "bust": 95}, id="身材只有两项对不上"),
        pytest.param({"height": None, "bust": None}, id="能比的身材不足三项"),
        pytest.param({"height": 160, "bust": 95, "waist": 63, "hip": 86}, id="身材一样"),
        pytest.param({"birthday": "1988-08-19"}, id="月日相同只差年份"),
        pytest.param({"birthday": "1990-02-01"}, id="相差不到一年"),
        pytest.param({"birthday": "1988-00-00"}, id="只有年份"),
    ],
)
def test_namesake_rule_needs_every_condition(change: dict[str, object]) -> None:
    resolution = _resolve_namesake(_namesake_pages(**change))
    assert "body_contradiction" not in resolution.assessments["javstash"].detail


def test_namesake_rule_leaves_confirmed_by_hand_pages_alone() -> None:
    resolution = _resolve_namesake(_namesake_pages(), adopted=("javstash",))
    assert resolution.status["javstash"] is SiteStatus.ACCEPTED


@pytest.mark.parametrize("second", [None, "1990-03-03"], ids=["只有一个来源组写", "两个来源组写得不一样"])
def test_namesake_rule_needs_two_groups_on_one_birthday(second: str | None) -> None:
    results = _namesake_pages()
    page = results["wikipedia"]
    assert page is not None
    results["wikipedia"] = page.model_copy(update={"birthday": second})
    resolution = _resolve_namesake(results)
    assert "body_contradiction" not in resolution.assessments["javstash"].detail


def test_namesake_rule_spares_a_page_sharing_works() -> None:
    shared = ["ZZ-001", "ZZ-002", "ZZ-003"]
    results = _namesake_pages(film_numbers=shared)
    for site in ("minnano", "wikipedia"):
        page = results[site]
        assert page is not None
        results[site] = page.model_copy(update={"film_numbers": ["AAA-001", *shared]})
    resolution = _resolve_namesake(results)
    assert "body_contradiction" not in resolution.assessments["javstash"].detail


def test_namesake_rule_skips_a_placeholder_birthday() -> None:
    resolution = resolve_site_results(
        _namesake_pages(),
        LIBRARY,
        display_name="虚構ゆりな",
        order=_NAMESAKE_ORDER,
        placeholders=PlaceholderTable(month_days={"javstash": frozenset({"12-24"})}),
    )
    assert "body_contradiction" not in resolution.assessments["javstash"].detail


@pytest.mark.parametrize(
    ("body", "judged"),
    [
        pytest.param({"bust": 37, "waist": 25, "hip": 34}, False, id="换算后和她一样"),
        pytest.param({"bust": 33, "waist": 21, "hip": 32}, True, id="换算后仍对不上"),
    ],
)
def test_namesake_rule_compares_inches_as_centimetres(body: dict[str, int], judged: bool) -> None:
    resolution = _resolve_namesake(_namesake_pages(**body))
    assert ("body_contradiction" in resolution.assessments["javstash"].detail) is judged


@pytest.mark.parametrize("mark", ["cross_site_with", "chain_weak"])
def test_namesake_rule_leaves_pages_vouched_through_works(monkeypatch: pytest.MonkeyPatch, mark: str) -> None:
    assess = actor_identity.assess_film_overlap

    def marked(meta: ActorMetadata, refs: FilmRefs, rules: IdentityRules | None = None) -> Assessment:
        found = assess(meta, refs, rules)
        if meta.name != "虚叶":
            return found
        return dataclasses.replace(found, detail={**found.detail, mark: True})

    monkeypatch.setattr(actor_identity, "assess_film_overlap", marked)
    resolution = _resolve_namesake(_namesake_pages())
    assert "body_contradiction" not in resolution.assessments["javstash"].detail


def test_birthday_that_is_a_placeholder_elsewhere_backs_nothing() -> None:
    """(fork) 占位月-日只在别的站认出来时, 照抄它的站也不能给另一页作证."""
    results = {
        "av_league": ActorMetadata(name="天月叶菜", birthday=_DAY, film_numbers=["AAA-001", "AAA-002"]),
        "wikipedia": ActorMetadata(name="なごみ", aliases=["天月叶菜"], birthday=_DAY, height=170),
    }
    res = resolve_site_results(
        results,
        LIBRARY,
        display_name="天月叶菜",
        order=["wikipedia", "av_league"],
        known_names={"なごみ": frozenset({"wikipedia"})},
        placeholders=PlaceholderTable(month_days={"javstash": frozenset({_DAY[5:]})}),
    )

    assert res.fill_only_sites == frozenset()


def test_measurements_are_taken_as_one_set_that_some_source_writes() -> None:
    """(fork) 逐项投票会拼出谁都没写过的一套: 改用两个以上来源组写的整套, 罩杯在写这一套的站里取."""
    films = ["AAA-001", "AAA-002"]
    sets = {
        "minnano": (90, 55, 85, "G"),
        "av_league": (90, 55, 85, "G"),
        "wikipedia": (98, 60, 85, "H"),
        "javstash": (98, 60, 95, "H"),
        "avbase": (98, 65, 85, "H"),
    }
    results = {
        site: ActorMetadata(name="天月叶菜", bust=b, waist=w, hip=h, cup=cup, film_numbers=films)
        for site, (b, w, h, cup) in sets.items()
    }
    res = resolve_site_results(results, LIBRARY, display_name="天月叶菜", order=list(sets))
    merged = merge_actor_checked(results, res, profile_sites=list(sets), image_sites=[])

    assert (merged.bust, merged.waist, merged.hip, merged.cup) == (90, 55, 85, "G")


def test_a_set_only_one_source_writes_is_not_taken() -> None:
    """(fork) 没有两个来源组写同一整套时照逐项结果."""
    films = ["AAA-001", "AAA-002"]
    sets = {"minnano": (90, 55, 85), "wikipedia": (98, 60, 85), "javstash": (98, 62, 95)}
    results = {
        site: ActorMetadata(name="天月叶菜", bust=b, waist=w, hip=h, film_numbers=films)
        for site, (b, w, h) in sets.items()
    }
    res = resolve_site_results(results, LIBRARY, display_name="天月叶菜", order=list(sets))

    assert not any(vote.whole_set for vote in res.votes.values())


def test_zero_overlap_page_does_not_vote_on_a_shared_alias() -> None:
    """(fork) 另有已采用页面时作品对不上不采用: 别名与核对通过的页面相同、生日一致也一样."""
    library = FilmRefs(frozenset(fold_number(f"AAA-00{i}") for i in range(1, 7)))
    results = {
        "minnano": ActorMetadata(name="天月叶菜", aliases=["舞園花"], birthday=_DAY, film_numbers=["AAA-001"]),
        "javdb": ActorMetadata(
            name="架空なごみ",
            aliases=["天月叶菜", "舞園花"],
            birthday=_DAY,
            film_numbers=["ZZZ-001", "ZZZ-002", "ZZZ-003", "ZZZ-004"],
        ),
    }
    res = resolve_site_results(results, library, display_name="天月叶菜", order=["minnano", "javdb"])

    assert res.status["javdb"] is not SiteStatus.ACCEPTED


def test_title_only_page_outside_its_window_still_votes_on_a_shared_alias() -> None:
    """(fork) 只给标题、没有可对照番号的页 (3097 那种: minnano 主名另一种写法) 不算零重合."""
    library = FilmRefs(frozenset({"hunta158"}), dates=("2016-06-07",))
    results = {
        "avbase": ActorMetadata(name="天月叶菜", aliases=["舞園花"], birthday=_DAY, film_numbers=["HUNTA-158"]),
        "minnano": ActorMetadata(
            name="架空なごみ",
            aliases=["天月叶菜", "舞園花"],
            birthday=_DAY,
            film_titles=["別の片名甲", "別の片名乙"],
            films_oldest="2016-06-19",
        ),
    }
    res = resolve_site_results(results, library, display_name="天月叶菜", order=["avbase", "minnano"])

    assert res.status["minnano"] is SiteStatus.ACCEPTED


def test_group_birthday_conflict_needs_no_outside_support() -> None:
    pages = {
        "wikipedia": ActorMetadata(
            name="甲", birthday="1994-03-13", birthday_from="wikidata", overview="甲（こう、1994年11月17日- ）は"
        ),
        "tmdb": ActorMetadata(name="甲", birthday="1994-11-17"),
    }
    found = group_birthday_conflict(pages)
    assert found is not None
    assert found[0] == {"1994-03-13": ("wikipedia",), "1994-11-17": ("wikipedia", "tmdb")}
    assert "1994-03-13 (Wikidata P569)" in found[1] and "维基正文首句" in found[1]
    wiki = ("wikipedia", None)
    assert group_birthday_holds(found[0], "1994-03-13", wiki[0], wiki[1])
    assert not group_birthday_holds(found[0], "1994-03-13", "minnano", None)
    assert not group_birthday_holds(found[0], "1990-01-01", "wikipedia", None)
    consistent = ActorMetadata(name="甲", birthday="1988-09-15", overview="甲（こう、1988年9月15日- ）は")
    passive = ActorMetadata(name="乙", birthday="1988-03-22")
    assert group_birthday_conflict({"wikipedia": consistent, "tmdb": passive}) is None
    assert group_birthday_conflict({**pages, "minnano": ActorMetadata(name="甲", birthday="1994-11-17")}) is None


def test_stash_box_cup_and_bust_do_not_fill_alone() -> None:
    stash = {"stashdb": ActorMetadata(name="甲", cup="C", bust=33), "javstash": ActorMetadata(name="甲", bust=84)}
    alone = drop_lone_stash_box(stash)
    assert alone["stashdb"].cup is None and alone["stashdb"].bust is None and alone["javstash"].bust is None
    assert stash["stashdb"].cup == "C"
    backed = drop_lone_stash_box({**stash, "minnano": ActorMetadata(name="甲", cup="E")})
    assert backed["stashdb"].cup == "C" and backed["javstash"].bust is None
    res = resolve_site_results(
        {"javdb": ActorMetadata(name="甲"), "stashdb": ActorMetadata(name="甲", cup="C")},
        FilmRefs(),
        display_name="甲",
        order=["javdb", "stashdb"],
    )
    assert "cup" not in res.votes


def test_lone_stash_box_cup_is_not_merged() -> None:
    for cup, extra in ((None, {}), ("C", {"minnano": ActorMetadata(name="甲", cup="E")})):
        results: dict[str, ActorMetadata | None] = {
            "javdb": ActorMetadata(name="甲"),
            "stashdb": ActorMetadata(name="甲", cup="C"),
            **extra,
        }
        order = ["javdb", "stashdb", *extra]
        res = resolve_site_results(results, FilmRefs(), display_name="甲", order=order)
        merged = merge_actor_checked(results, res, profile_sites=order, image_sites=[])
        assert "stashdb" in merged.raw and merged.cup == cup


@pytest.mark.parametrize(("witness", "excused"), [("stashdb", False), ("avbase", True)])
def test_the_same_stash_box_data_does_not_vouch_for_a_number(witness: str, excused: bool) -> None:
    """(fork) javstash 与 stashdb 是同一套数据, 同一个编号不能互相作证."""
    page = ActorMetadata(name="甲野花子", provider_ids={"minnano": "2"})
    present = {"javstash": page, witness: page}
    anchored = {"wikipedia": ActorMetadata(name="甲野花子", provider_ids={"minnano": "1"})}
    res = actor_identity.Resolution(
        assessments={s: actor_identity.Assessment(actor_identity.Evidence.NONE) for s in present}
    )
    assert actor_identity._id_gap_excused("javstash", page, res, present, anchored) is excused


@pytest.mark.parametrize(
    ("backer_day", "filled"),
    [
        pytest.param(_DAY, True, id="页面原值同一天"),
        pytest.param("1994-06-18", False, id="它的原值早一天-挪后才对上不算"),
    ],
)
@pytest.mark.parametrize("page_site", ["stashdb", "minnano"])
def test_q538_identity_checks_compare_xslist_page_values_not_the_shifted_day(
    backer_day: str, filled: bool, page_site: str
) -> None:
    """(fork, Q538 第四轮) xslist 先挪一天只用在生日计票: 拿生日认人 (「主名是已知别名, 生日与 xslist 一致」) 仍比页面原值, 不因挪了一天判成不一致."""
    results = {
        "xslist": ActorMetadata(name="天月叶菜", birthday=backer_day, film_numbers=["AAA-001", "AAA-002"]),
        page_site: ActorMetadata(name="なごみ", aliases=["天月叶菜"], birthday=_DAY, height=170),
    }
    res = resolve_site_results(
        results,
        LIBRARY,
        display_name="天月叶菜",
        order=[page_site, "xslist"],
        known_names={"なごみ": frozenset({"javdb"})},
    )
    assert res.status["xslist"] is SiteStatus.ACCEPTED
    assert (res.status[page_site] is SiteStatus.ACCEPTED) is filled
    if filled:
        assert "生日与 xslist 一致" in res.reasons[page_site] and page_site in res.fill_only_sites
