"""片名里写的出演人数与名单人数的核对 (用户 12-20): 纯函数 + 引擎里单一来源补入与官方名单两条规则."""

from __future__ import annotations

import pytest
from structlog.testing import capture_logs

from amane.aggregate.actor_merge import ActorEntity
from amane.aggregate.cast_count import (
    Seat,
    SeatKind,
    SeatVerdict,
    count_matches,
    headcount_verdicts,
    official_list_is_complete,
    stated_cast_size,
)
from amane.crawlers.models import FilmActor
from amane.enums import ActorGender
from tests.aggregate.test_costar_supplement import AVB, DB, DMM, SGW, A, B, C, D, _costars, _dmm, _f, _names, _run
from tests.aggregate.test_engine import MockCrawler
from tests.aggregate.test_rescue import BUS, _film

E = "女優戊"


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
            # 审核第 3 轮 S4: 还漏掉的数男人的写法
            ("上司3人に囲まれ", None),
            ("黒人3人と", None),
            ("見知らぬ3人に輪姦され", None),
            ("3人の暴漢に", None),
            ("痴漢師3人", None),
            ("男たち3人に", None),
            ("3人の教師に", None),
            # 前面是女性的写法仍取
            ("女上司3人に", 3),
            ("3人の女教師", 3),
            ("痴女3人に犯される", 3),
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


L, F, CF, LO, P = SeatKind.LISTED, SeatKind.FIRM, SeatKind.CONFIRMED, SeatKind.LOOSE, SeatKind.PENDING
K, OFF, MIS = SeatVerdict.KEEP, SeatVerdict.OFFICIAL_COUNT_MATCHED, SeatVerdict.COUNT_MISMATCH


def _on(*kinds: SeatKind) -> list[Seat]:
    """官方名单列了的人."""
    return [Seat(kind, official=True) for kind in kinds]


def _off(*kinds: SeatKind) -> list[Seat]:
    """官方名单没列的人."""
    return [Seat(kind) for kind in kinds]


class TestHeadcountVerdicts:
    """``headcount_verdicts`` 的全部组合 (片名人数 x 官方名单完整与否 x 名单上的人 / 各类候选 x 用户采纳 / 同一人另一写法)."""

    @pytest.mark.parametrize(
        ("stated", "official_complete", "seats", "males", "expected"),
        [
            # --- 第 3 条: 片名没写人数, 谁都不拦 ---
            pytest.param(None, False, [*_off(L, L), *_off(F, CF, LO, P)], 0, [K] * 6, id="no-count"),
            pytest.param(None, True, [*_on(L, L), *_off(F, CF, LO, P)], 0, [K] * 6, id="no-count-with-official"),
            # --- 第 1 条: 官方名单完整 (官方非男人数 == N), 官方没列的一律转待审 ---
            pytest.param(2, True, [*_on(L, L), *_off(LO)], 0, [K, K, OFF], id="official:loose"),
            pytest.param(2, True, [*_on(L, L), *_off(CF)], 0, [K, K, OFF], id="official:confirmed"),
            pytest.param(2, True, [*_on(L, L), *_off(F)], 0, [K, K, OFF], id="official:multi-source"),
            pytest.param(2, True, [*_on(L, L), *_off(P)], 0, [K, K, OFF], id="official:already-pending"),
            pytest.param(
                2, True, [*_on(L, L), *_off(CF, LO)], 0, [K, K, OFF, OFF], id="official:confirmed-does-not-carry-loose"
            ),
            # 审核第 3 轮 R1: 主名单已多出一个官方没列的人 (主合并补进的 E), 片名人数仍可信 -> E 与没确认 / 确认的 C 都转待审
            pytest.param(
                2, True, [*_on(L, L), *_off(L), *_off(LO)], 0, [K, K, OFF, OFF], id="official:R1-listed-extra+loose"
            ),
            pytest.param(
                2, True, [*_on(L, L), *_off(L), *_off(CF)], 0, [K, K, OFF, OFF], id="official:R1-listed-extra+confirmed"
            ),
            pytest.param(2, True, [*_on(L, L), *_off(L, L)], 0, [K, K, OFF, OFF], id="official:two-listed-extras"),
            # 用户采纳过的、只是名单里已有的人的另一种写法的: 不算多出来的人
            pytest.param(2, True, [*_on(L, L), Seat(F, approved=True)], 0, [K, K, K], id="official:approved-kept"),
            pytest.param(
                2, True, [*_on(L, L), Seat(L, approved=True)], 0, [K, K, K], id="official:approved-listed-kept"
            ),
            pytest.param(
                2, True, [*_on(L, L), Seat(LO, same_person=True)], 0, [K, K, K], id="official:same-person-kept"
            ),
            # 官方列了、名单里漏了的人从候选补进来: 照常 (也算进「拿掉后的人数」)
            pytest.param(
                2, True, [*_on(L), *_on(LO), *_off(LO)], 0, [K, K, OFF], id="official:official-listed-candidate"
            ),
            # 前提不成立: 拿掉官方没列的人后少于 N (官方列的人在名单里换了写法没认出来) -> 不按官方删人, 退到第 2 条
            pytest.param(2, True, [*_on(L), *_off(L)], 0, [K, K], id="official-guard:unrecognized-writing"),
            pytest.param(2, True, [*_on(L), *_off(L), *_off(LO)], 0, [K, K, MIS], id="official-guard:then-rule-2"),
            pytest.param(
                2, True, [*_on(L), *_off(L), *_off(CF)], 0, [K, K, K], id="official-guard:then-confirmed-kept"
            ),
            pytest.param(3, True, [*_on(L), *_off(L), *_off(LO)], 0, [K, K, K], id="official-guard:then-fits"),
            # 官方列了的人以候选补进来后够 N: 前提成立, 名单里官方没列的写法转待审
            pytest.param(
                2, True, [*_on(L), *_off(L), *_on(F)], 0, [K, OFF, K], id="official-guard:satisfied-by-candidate"
            ),
            # 候选本来就不补 (PENDING), 不算进「拿掉后的人数」
            pytest.param(
                2, True, [*_on(L), *_off(L), *_on(P)], 0, [K, K, K], id="official-guard:pending-does-not-count"
            ),
            # --- 第 2 条: 官方名单不完整或没有 ---
            pytest.param(3, False, [*_off(L, L), *_off(LO)], 0, [K, K, K], id="no-official:loose-fits"),
            # 用户 12-21: 不重复的人数少于片名人数 (有人没认出来) 不拦
            pytest.param(4, False, [*_off(L, L), *_off(LO)], 0, [K, K, K], id="no-official:loose-short-kept"),
            pytest.param(
                11, False, [*_off(L) * 6, *_off(CF), *_off(LO) * 3], 0, [K] * 10, id="no-official:loose-under-kept"
            ),
            pytest.param(
                11,
                False,
                [*_off(L) * 6, *_off(CF), *_off(LO) * 5],
                0,
                [K] * 7 + [MIS] * 5,
                id="no-official:loose-over-by-one",
            ),
            pytest.param(2, False, [*_off(L, L), *_off(LO)], 0, [K, K, MIS], id="no-official:loose-over"),
            # 以前的例外 (名单本来就多于 N 就不拦) 已删: 没确认的单源补入照样转待审
            pytest.param(2, False, [*_off(L, L, L), *_off(LO)], 0, [K, K, K, MIS], id="no-official:list-already-over"),
            pytest.param(
                2, False, [*_off(L, L, L), *_off(CF)], 0, [K, K, K, K], id="no-official:list-over-confirmed-kept"
            ),
            # 身份确认的保留 (超过也保留), 不带没确认的进来
            pytest.param(2, False, [*_off(L, L), *_off(CF)], 0, [K, K, K], id="no-official:confirmed-over-kept"),
            pytest.param(
                2, False, [*_off(L, L), *_off(CF, LO)], 0, [K, K, K, MIS], id="no-official:confirmed+loose-over"
            ),
            pytest.param(
                4, False, [*_off(L, L), *_off(CF, LO)], 0, [K, K, K, K], id="no-official:confirmed+loose-fits"
            ),
            pytest.param(4, False, [*_off(L, L), *_off(LO, LO)], 0, [K, K, K, K], id="no-official:two-loose-fit"),
            pytest.param(3, False, [*_off(L, L), *_off(LO, LO)], 0, [K, K, MIS, MIS], id="no-official:two-loose-over"),
            # 第 4 条: 两个以上独立来源一致的补入不受单源限制 (人数对不上也补), 但它算进人数
            pytest.param(2, False, [*_off(L, L), *_off(F)], 0, [K, K, K], id="no-official:multi-source-over-kept"),
            pytest.param(
                3, False, [*_off(L, L), *_off(F, LO)], 0, [K, K, K, MIS], id="no-official:multi-source+loose-over"
            ),
            pytest.param(
                4, False, [*_off(L, L), *_off(F, LO)], 0, [K, K, K, K], id="no-official:multi-source+loose-fits"
            ),
            # 名单上的男优算进总人数 (片名人数也可能把男优数进去)
            pytest.param(3, False, [*_off(L), *_off(LO)], 1, [K, K], id="no-official:total-with-male-fits"),
            # 同一人的另一种写法不多一个人; 本来就不补的候选不算人数
            pytest.param(
                2, False, [*_off(L, L), Seat(LO, same_person=True)], 0, [K, K, K], id="no-official:same-person"
            ),
            pytest.param(3, False, [*_off(L, L), *_off(P, LO)], 0, [K, K, K, K], id="no-official:pending-not-counted"),
            # 官方名单完整但前提不成立时, 官方列了的没确认候选不当「没确认」拦
            pytest.param(
                3,
                True,
                [*_on(L), *_off(L), *_on(LO), *_off(LO)],
                0,
                [K, K, K, MIS],
                id="official-guard:official-loose-not-held",
            ),
        ],
    )
    def test_table(
        self,
        stated: int | None,
        official_complete: bool,
        seats: list[Seat],
        males: int,
        expected: list[SeatVerdict],
    ) -> None:
        assert headcount_verdicts(stated, seats, official_complete=official_complete, males=males) == expected

    def test_verdict_values_are_the_costar_reasons(self) -> None:
        from amane.aggregate.rescue import CostarReason

        assert CostarReason(SeatVerdict.OFFICIAL_COUNT_MATCHED.value) is CostarReason.OFFICIAL_COUNT_MATCHED
        assert CostarReason(SeatVerdict.COUNT_MISMATCH.value) is CostarReason.COUNT_MISMATCH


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
    async def test_unconfirmed_costar_is_written_when_the_count_stays_under_the_headcount(self) -> None:
        """片名写 4 名、名单 2 人, 加一个资料撑着的单源补入也才 3 人: 少于片名人数多半是有人没认出来, 照常写入 (用户 12-21)."""
        result = await _run(_crawlers("花の宴 4名"), [AVB], check_costar_identity=_profiled)
        assert _names(result) == [A, B, C]
        assert _costars(result)[C][0] != "pending"

    @pytest.mark.asyncio
    async def test_unconfirmed_costar_is_held_even_when_the_list_already_exceeds_the_headcount(self) -> None:
        """名单本来就多于片名人数 (DMM 列 3 人、片名写 2 名, 官方名单不完整): 以前的例外会放进没确认的单源补入, 现在照样转待审;
        名单人数对不上仍留一条日志, 便于按番号找出来复核 (没有补入也记)."""
        crawlers = {
            DMM: MockCrawler(_dmm(A, B, D).model_copy(update={"title": "花の宴 2名"})),
            DB: MockCrawler(None),
            BUS: MockCrawler(None),
            AVB: MockCrawler(_film(actors=_f(A, B, D, C), title="花の宴 2名")),
        }
        with capture_logs() as logs:
            result = await _run(crawlers, [AVB], check_costar_identity=_profiled)
        assert _names(result) == [A, B, D]
        assert _costars(result) == {C: ("pending", "count_mismatch")}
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
        assert _costars(result) == {C: ("withdrawn", "official_complete")}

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
            C: ("withdrawn", "official_complete"),
            D: ("withdrawn", "official_complete"),
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("confirmed", [False, True], ids=["profile-backed", "identity-confirmed"])
    async def test_official_list_holds_names_even_when_the_merged_list_already_has_an_extra(
        self, confirmed: bool
    ) -> None:
        """审核第 3 轮 R1: 片名 2 名、DMM 官方名单 A B (完整). javdb、javbus 两组都多列 E (主合并按两组补进 E), javdb 还多列 C.
        以前主名单多一人时「按官方」整条不生效, 例外又把 C 放进来; 现在 E 与 C (资料撑着 / 身份确认都一样) 都不写入, 转待审."""
        title = "花の宴 2名"
        crawlers = {
            DMM: MockCrawler(_dmm(A, B).model_copy(update={"title": title})),
            DB: MockCrawler(_film(actors=_f(A, B, E, C), title=title)),
            BUS: MockCrawler(_film(actors=_f(A, B, E), title=title)),
            AVB: MockCrawler(_film(actors=_f(A, B), title=title)),
        }
        check = _confirm({C}) if confirmed else _profiled
        with capture_logs() as logs:
            result = await _run(crawlers, [AVB], check_costar_identity=check, official_cast_min_groups=2)
        assert _names(result) == [A, B]
        assert _costars(result) == {
            E: ("withdrawn", "official_complete"),
            C: ("withdrawn", "official_complete"),
        }
        assert f"official_count_held:{E}" in result.warnings
        assert any(entry["event"] == "costar held: official cast is complete by the stated headcount" for entry in logs)

    @pytest.mark.asyncio
    async def test_official_list_holds_a_merged_extra_without_requesting_the_third_segment(self) -> None:
        """官方名单完整、主合并按两组补进的 E 是唯一多出来的人: 主合并后就转待审, 不因为她再去请求兜底站 (结果不会变)."""
        title = "花の宴 2名"
        avbase = MockCrawler(_film(actors=_f(A, B), title=title))
        crawlers = {
            DMM: MockCrawler(_dmm(A, B).model_copy(update={"title": title})),
            DB: MockCrawler(_film(actors=_f(A, B, E), title=title)),
            BUS: MockCrawler(_film(actors=_f(A, B, E), title=title)),
            AVB: avbase,
        }
        result = await _run(crawlers, [AVB], check_costar_identity=_profiled, official_cast_min_groups=2)
        assert _names(result) == [A, B]
        assert _costars(result) == {E: ("withdrawn", "official_complete")}
        assert avbase.fetch_calls == []

    @pytest.mark.asyncio
    async def test_another_writing_of_an_official_name_is_not_held(self) -> None:
        """副本核对 (MIRD-163 型): 片名 2 名、官方名单 A B (完整); javbus 把 B 的两种写法 B 与 B2 都列了 (同一份名单里的两个写法,
        比对时不连成一人), 兜底站也写 B2. 演员库里 B2 是 B 的别名 (同一个实体): 写进去不多一个人, 不是「官方没列的人」,
        照旧补入并记兜底来源, 不转 official_count_matched."""
        title = "花の宴 2名"
        b2 = "女優乙乙"

        async def lookup(names):
            return {n: ActorEntity(ids=frozenset({7})) for n in names if n in {B, b2}}

        crawlers = {
            DMM: MockCrawler(_dmm(A, B).model_copy(update={"title": title})),
            DB: MockCrawler(None),
            BUS: MockCrawler(_film(actors=_f(A, B, b2), title=title)),
            AVB: MockCrawler(_film(actors=_f(A, b2), title=title)),
        }
        with capture_logs() as logs:
            result = await _run(crawlers, [AVB], check_costar_identity=_profiled, load_actor_identity=lookup)
        assert _costars(result).get(b2) == ("adopted", None)
        assert not [c for c in result.costars if "没有她" in str(c.get("basis", ""))]  # 她就在官方名单里
        assert AVB in result.rescue_accepted  # 兜底来源记进来源 (不因转待审而丢)
        # 同一实体的两种写法算一人: 名单人数与片名相符, 不记「人数对不上」
        assert not any(entry["event"] == "costar headcount mismatch kept" for entry in logs)

    @pytest.mark.asyncio
    async def test_user_approved_costar_is_kept_against_a_complete_official_list(self) -> None:
        """用户采纳过的人, 官方名单完整也照补 (采纳就是用户的判断)."""
        result = await _run(_crawlers("花の宴 2名"), [AVB], check_costar_identity=_profiled, approved_costars=[C])
        assert _names(result) == [A, B, C]
        assert _costars(result) == {C: ("adopted", "approved")}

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
