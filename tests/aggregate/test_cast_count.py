"""片名里写的出演人数与名单人数的核对 (用户 12-20): 纯函数 + 引擎里单一来源补入与官方名单两条规则."""

from __future__ import annotations

import pytest

from amane.aggregate.cast_count import count_matches, official_list_is_complete, stated_cast_size
from amane.crawlers.models import FilmActor
from amane.enums import ActorGender
from tests.aggregate.test_costar_supplement import AVB, DB, DMM, A, B, C, _costars, _dmm, _f, _names, _run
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
    async def test_headcount_that_neither_fits_nor_is_reached_by_dropping_keeps_the_costar(self) -> None:
        """片名写 4 名、名单 2 人加一个单源补入也才 3 人: 删掉她只会离 4 更远, 无从判断多出来的是谁, 不删已有依据的人."""
        result = await _run(_crawlers("花の宴 4名"), [AVB], check_costar_identity=_profiled)
        assert _names(result) == [A, B, C]
        assert _costars(result) == {C: ("adopted", "profile_backed")}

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
    async def test_identity_confirmed_costar_is_never_dropped_by_the_headcount(self) -> None:
        async def confirmed(ids_by_name):
            return {n: ("confirmed", frozenset({"minnano"})) for n in ids_by_name}

        result = await _run(_crawlers("花の宴 2名"), [AVB], check_costar_identity=confirmed)
        assert _names(result) == [A, B, C]
        assert _costars(result) == {C: ("adopted", "identity_confirmed")}

    @pytest.mark.asyncio
    async def test_official_list_matching_the_headcount_drops_extra_names(self) -> None:
        result = await _run(_crawlers("花の宴 2名"), [AVB], check_costar_identity=_profiled)
        assert _names(result) == [A, B]
        assert _costars(result) == {}

    @pytest.mark.asyncio
    async def test_no_headcount_in_the_title_keeps_the_old_behavior(self) -> None:
        result = await _run(_crawlers("花の宴"), [AVB], check_costar_identity=_profiled)
        assert _names(result) == [A, B, C]
