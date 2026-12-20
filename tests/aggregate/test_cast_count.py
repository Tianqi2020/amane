"""片名里写的出演人数与名单人数的核对 (用户 12-20): 纯函数 + 引擎里单一来源补入与官方名单两条规则."""

from __future__ import annotations

import pytest
from structlog.testing import capture_logs

from amane.aggregate.cast_count import count_matches, official_list_is_complete, stated_cast_size
from amane.crawlers.models import FilmActor
from amane.enums import ActorGender
from tests.aggregate.test_costar_supplement import AVB, DB, DMM, SGW, A, B, C, D, _costars, _dmm, _f, _names, _run
from tests.aggregate.test_engine import MockCrawler
from tests.aggregate.test_rescue import BUS, _film


class TestStatedCastSize:
    @pytest.mark.parametrize(
        ("title", "expected"),
        [
            ("美人上司2人が", 2),
            ("※4名収録※", 4),
            ("JD４名の性活", 4),
            ("四人の姉妹", 4),
            ("朝の散歩と夏の約束", None),
            ("10年に1人の逸材", None),
            ("2人きりの温泉旅行", None),
            ("3人目の女", None),
            ("人間観察", None),
            ("100人斬り", None),
            ("1人の女", None),  # 1 人没有可核对的共演
            ("新入社員4名の洗礼", 4),
            ("3人のいいなり性処理メイド", 3),
            # 数的是男人 / 一部分人 / 成语: 不当片名人数
            ("人妻が夫の上司3人のいいなりに", None),
            ("男3人に輪姦され", None),
            ("男優5名と", None),
            ("3人がかりで責められ", None),
            ("5人の痴漢に囲まれ", None),
            ("おじさん3人に", None),
            ("3人組の男に", None),
            ("小悪魔美少女3人組", 3),
            ("美少女二人を監禁して", 2),
            ("義母と娘2人を", None),
            ("大切な妻と娘二人", None),
            ("お姉ちゃんと妹の3人で過ごす我々姉妹弟", None),
            ("十人十色の", None),
            ("二人の時間", None),
        ],
    )
    def test_patterns(self, title: str, expected: int | None) -> None:
        assert stated_cast_size([title]) == expected

    def test_conflicting_titles_give_nothing_and_agreeing_ones_give_the_count(self) -> None:
        assert stated_cast_size(["甲 3人", "乙 4名"]) is None
        assert stated_cast_size(["甲 3人", "乙 3名", ""]) == 3


class TestMatches:
    def test_no_stated_count_never_blocks(self) -> None:
        assert count_matches(None, non_male=5)

    def test_non_male_or_total_may_equal_the_count(self) -> None:
        assert count_matches(3, non_male=3)
        assert not count_matches(3, non_male=2)
        assert count_matches(3, non_male=2, total=3)

    def test_official_list_complete_by_headcount(self) -> None:
        cast = [*_f(A, B), FilmActor(name="男優", gender=ActorGender.MALE)]
        assert official_list_is_complete(2, cast)
        assert not official_list_is_complete(3, cast)
        assert not official_list_is_complete(None, cast)


async def _profiled(ids_by_name):
    return {n: ("profiled", frozenset()) for n in ids_by_name}


def _confirm(names: set[str]):
    async def check(ids_by_name):
        return {
            n: (("confirmed", frozenset({"minnano"})) if n in names else ("profiled", frozenset())) for n in ids_by_name
        }

    return check


def _two_sources(title: str) -> dict:
    """没有官方名单 (DMM 空): javdb 列 A B, avbase 多列 C."""
    return {
        DMM: MockCrawler(None),
        DB: MockCrawler(_film(actors=_f(A, B), title=title)),
        BUS: MockCrawler(None),
        AVB: MockCrawler(_film(actors=_f(A, B, C), title=title)),
    }


def _crawlers(title: str) -> dict:
    return {
        DMM: MockCrawler(_dmm(A, B).model_copy(update={"title": title})),
        DB: MockCrawler(None),
        BUS: MockCrawler(None),
        AVB: MockCrawler(_film(actors=_f(A, B, C), title=title)),
    }


class TestEngine:
    @pytest.mark.asyncio
    async def test_single_source_costar_is_added_when_the_headcount_fits(self) -> None:
        result = await _run(_crawlers("花の宴 3名"), [AVB], check_costar_identity=_profiled)
        assert _names(result) == [A, B, C]
        assert _costars(result) == {C: ("adopted", "profile_backed")}

    @pytest.mark.asyncio
    async def test_unconfirmed_costar_is_held_when_the_final_count_would_not_equal_the_headcount(self) -> None:
        """片名写 4 名、名单 2 人, 加一个资料撑着的单源补入也才 3 人: 最终人数对不上就不写入, 转待审 (用户 12-20: 人数要对上)."""
        result = await _run(_crawlers("花の宴 4名"), [AVB], check_costar_identity=_profiled)
        assert _names(result) == [A, B]
        assert _costars(result) == {C: ("pending", "count_mismatch")}

    @pytest.mark.asyncio
    async def test_unconfirmed_costar_is_kept_when_the_list_already_exceeds_the_headcount(self) -> None:
        """名单本来就多于片名人数 (多站名单对得上, 片名数的可能只是一部分人): 片名人数不可靠, 不拿它拦单源补入, 但留一条日志."""
        crawlers = {
            DMM: MockCrawler(_dmm(A, B, D).model_copy(update={"title": "花の宴 2名"})),
            DB: MockCrawler(None),
            BUS: MockCrawler(None),
            AVB: MockCrawler(_film(actors=_f(A, B, D, C), title="花の宴 2名")),
        }
        with capture_logs() as logs:
            result = await _run(crawlers, [AVB], check_costar_identity=_profiled)
        assert _names(result) == [A, B, D, C]
        assert any(entry["event"] == "costar headcount mismatch kept" for entry in logs)

    @pytest.mark.asyncio
    async def test_profile_backed_costar_is_held_only_when_dropping_her_makes_the_count_fit(self) -> None:
        """片名写 2 名、官方名单 2 人、再加一个人变 3 人: 删掉资料撑着的她正好对上, 才进待审 (官方名单规则同样要求删后相符)."""
        result = await _run(_crawlers("花の宴 2名"), [AVB], check_costar_identity=_profiled)
        assert _names(result) == [A, B]

    @pytest.mark.asyncio
    async def test_unconfirmed_single_source_costar_is_held_when_dropping_her_fits_the_headcount(self) -> None:
        """没有官方名单: 名单 2 人、片名写 2 名, 多出一个只有资料撑着的单源补入 -> 删了正好对上, 进待审 (count_mismatch)."""
        crawlers = {
            DMM: MockCrawler(None),
            DB: MockCrawler(_film(actors=_f(A, B), title="花の宴 2名")),
            BUS: MockCrawler(None),
            AVB: MockCrawler(_film(actors=_f(A, B, C), title="花の宴 2名")),
        }
        result = await _run(crawlers, [AVB], check_costar_identity=_profiled)
        assert _names(result) == [A, B]
        assert _costars(result) == {C: ("pending", "count_mismatch")}

    @pytest.mark.asyncio
    async def test_identity_confirmed_costar_is_kept_when_there_is_no_complete_official_list(self) -> None:
        """没有完整的官方名单: 身份确认的单源补入照补 (即使超过片名人数)."""
        result = await _run(_two_sources("花の宴 2名"), [AVB], check_costar_identity=_confirm({C}))
        assert _names(result) == [A, B, C]
        assert _costars(result) == {C: ("adopted", "identity_confirmed")}

    @pytest.mark.asyncio
    async def test_official_list_matching_the_headcount_holds_extra_names_for_review(self) -> None:
        result = await _run(_crawlers("花の宴 2名"), [AVB], check_costar_identity=_profiled)
        assert _names(result) == [A, B]
        assert _costars(result) == {C: ("pending", "official_count_matched")}

    @pytest.mark.asyncio
    async def test_official_list_wins_over_an_identity_confirmed_costar_and_does_not_let_others_in(self) -> None:
        """片名 2 名、官方名单正好 2 人: 官方没列的 C (身份确认) 与 D (资料撑着) 都不写入, 转待审 (不能因为有一个确认的就把另一个带进来)."""
        crawlers = {
            DMM: MockCrawler(_dmm(A, B).model_copy(update={"title": "花の宴 2名"})),
            DB: MockCrawler(None),
            BUS: MockCrawler(None),
            AVB: MockCrawler(_film(actors=_f(A, B, C), title="花の宴 2名")),
            SGW: MockCrawler(_film(actors=_f(A, B, D), title="花の宴 2名")),
        }
        result = await _run(crawlers, [AVB, SGW], check_costar_identity=_confirm({C}))
        assert _names(result) == [A, B]
        assert _costars(result) == {
            C: ("pending", "official_count_matched"),
            D: ("pending", "official_count_matched"),
        }

    @pytest.mark.asyncio
    async def test_without_an_official_list_a_confirmed_costar_does_not_carry_an_unconfirmed_one_in(self) -> None:
        """没有官方名单、片名 2 名、名单 A B: 身份确认的 C 保留, 资料撑着的 D 会让人数更不对, 转待审."""
        crawlers = _two_sources("花の宴 2名") | {SGW: MockCrawler(_film(actors=_f(A, B, D), title="花の宴 2名"))}
        result = await _run(crawlers, [AVB, SGW], check_costar_identity=_confirm({C}))
        assert _names(result) == [A, B, C]
        assert _costars(result) == {C: ("adopted", "identity_confirmed"), D: ("pending", "count_mismatch")}

    @pytest.mark.asyncio
    async def test_single_source_costar_keeps_its_place_among_the_supplemented_names(self) -> None:
        """单源补入要等整批判完才落名单, 但落名单时按候选原来的顺序, 不排到多源补入的后面 (集合相同顺序不变, 不触发重写)."""
        crawlers = {
            DMM: MockCrawler(_dmm(A, B).model_copy(update={"title": "花の宴 4名"})),
            DB: MockCrawler(None),
            BUS: MockCrawler(None),
            AVB: MockCrawler(_film(actors=_f(A, B, C, D), title="花の宴 4名")),
            SGW: MockCrawler(_film(actors=_f(A, B, D), title="花の宴 4名")),
        }
        result = await _run(crawlers, [AVB, SGW], check_costar_identity=_profiled)
        assert _names(result) == [A, B, C, D]

    @pytest.mark.asyncio
    async def test_no_headcount_in_the_title_keeps_the_old_behavior(self) -> None:
        result = await _run(_crawlers("花の宴"), [AVB], check_costar_identity=_profiled)
        assert _names(result) == [A, B, C]
