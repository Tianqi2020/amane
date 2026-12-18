"""生日占位日期 (B15): 按站数据驱动识别、降精度、年份 / 完整日期分开表决、18 岁规则按精度."""

import random
from typing import TYPE_CHECKING, Any

import pytest

from amane.aggregate.actor_identity import (
    DEFAULT_BIRTHDAY_TIERS,
    Evidence,
    FieldVote,
    LibraryValue,
    apply_year_only_rule,
    resolve_site_results,
    vote_fields,
)
from amane.aggregate.birthday_precision import (
    PlaceholderConfig,
    PlaceholderTable,
    detect_placeholders,
    earliest_birth_date,
    table_from_entries,
)
from amane.crawlers.actor.models import ActorMetadata
from amane.utils.dates import date_precision, normalize_partial_date


def _m(birthday: str | None, name: str = "某人") -> ActorMetadata:
    return ActorMetadata(name=name, birthday=birthday)


def _synthetic(site_n: int, *, md: str | None, day: str | None, seed: int = 1) -> list[str]:
    """均匀分布的生日 + 一批固定月-日 (只知道年份) + 一批固定日 (只知道年月)."""
    rng = random.Random(seed)
    out: list[str] = []
    for _ in range(site_n):
        year, month, d = rng.randint(1970, 2005), rng.randint(1, 12), rng.randint(1, 28)
        out.append(f"{year}-{month:02d}-{d:02d}")
    if md:
        out += [f"{rng.randint(1970, 2005)}-{md}" for _ in range(site_n // 10)]
    if day:
        out += [f"{rng.randint(1970, 2005)}-{rng.randint(1, 12):02d}-{day}" for _ in range(site_n // 4)]
    return out


def test_detect_placeholders_is_data_driven_per_site() -> None:
    samples = {
        "siteA": _synthetic(1000, md="11-30", day="30"),
        "siteB": _synthetic(1000, md="01-01", day=None, seed=2),
        "clean": _synthetic(1000, md=None, day=None, seed=3),
        "tiny": _synthetic(20, md="11-30", day="30", seed=4),
    }
    found = {(e.site, e.kind, e.value) for e in detect_placeholders(samples)}
    assert ("siteA", "month_day", "11-30") in found
    assert ("siteA", "day", "30") in found
    assert ("siteB", "month_day", "01-01") in found
    assert not any(site in ("clean", "tiny") for site, _, _ in found)  # 样本太少 / 没有扎堆的站不判
    assert not any(site == "siteB" and kind == "day" for site, kind, _ in found)
    # 站点之间互不影响: siteB 没有 11-30 的占位
    assert ("siteB", "month_day", "11-30") not in found


def test_detection_thresholds_are_configurable() -> None:
    samples = {"s": _synthetic(1000, md="11-30", day=None)}
    assert detect_placeholders(samples, PlaceholderConfig(md_factor=1000.0)) == []
    assert detect_placeholders(samples, PlaceholderConfig(min_sample=5000)) == []
    assert detect_placeholders(samples, PlaceholderConfig(min_count=10_000)) == []
    assert detect_placeholders(samples)


def test_demote_by_precision_and_manual_additions() -> None:
    table = table_from_entries(
        detect_placeholders({"siteA": _synthetic(1000, md="11-30", day="30")}), manual=["other:05-05", "other:7"]
    )
    assert table.demote("siteA", "1993-11-30") == "1993-00-00"  # 整个月-日是占位 -> 只知道年份
    assert table.demote("siteA", "1993-03-30") == "1993-03-00"  # 只有日是占位 -> 只知道年月
    assert table.demote("siteA", "1993-03-05") == "1993-03-05"  # 不命中
    assert table.demote("siteB", "1993-11-30") == "1993-11-30"  # 别的站不受影响
    assert table.demote("other", "1990-05-05") == "1990-00-00"  # 手工补充
    assert table.demote("other", "1990-06-07") == "1990-06-00"
    assert table.demote("siteA", "1993-00-00") == "1993-00-00"


def test_partial_date_helpers() -> None:
    assert date_precision("1993-11-30") == "day"
    assert date_precision("1993-11") == "month"
    assert date_precision("1993-00-00") == "year"
    assert date_precision("1993-13") is None and date_precision("") is None and date_precision(None) is None
    assert normalize_partial_date("1993") == "1993-00-00"
    assert normalize_partial_date("1993-11") == "1993-11-00"
    assert normalize_partial_date("1993/05/06") == "1993-05-06"
    assert normalize_partial_date("abc") is None
    assert ActorMetadata(name="x", birthday="1993").birthday == "1993-00-00"  # 站点模型接受降精度的值
    assert earliest_birth_date("1993-00-00").isoformat() == "1993-01-01"  # type: ignore[union-attr]
    assert earliest_birth_date("1993-04-00").isoformat() == "1993-04-01"  # type: ignore[union-attr]


if TYPE_CHECKING:
    from amane.db.repository import Repository

TABLE = PlaceholderTable(
    month_days={
        "minnano": frozenset({"11-30"}),
        "avbase": frozenset({"11-30"}),
        "javdatabase": frozenset({"11-30"}),
        "wikipedia": frozenset({"01-01"}),
    }
)


def _vote(
    results: dict[str, ActorMetadata], *, library: LibraryValue | None = None, table: PlaceholderTable = TABLE
) -> FieldVote | None:
    """走 resolve_site_results 同一个降精度步骤 + 表决."""
    from amane.aggregate.actor_identity import Resolution, _demote_birthdays  # pyright: ignore[reportPrivateUsage]

    res = Resolution()
    voting, lib = _demote_birthdays(results, {"birthday": library} if library else None, res, table)
    order = list(results)
    votes = vote_fields(
        voting,
        dict.fromkeys(results, Evidence.NONE),
        order=order,
        fields=["birthday"],
        tiebreak_fields=("birthday",),
        library=lib,
        tiers={"minnano": "high", "avbase": "high", "wikipedia": "high", "javdatabase": "high", "av_league": "high"},
    )
    return votes.get("birthday")


def test_copycat_sites_agreeing_on_placeholder_date_give_year_only() -> None:
    # minnano 的 11-30 是占位; avbase (抄 minnano) 与 javdatabase 带着同样的假日期 -> 只存年份
    vote = _vote({"minnano": _m("1993-11-30"), "avbase": _m("1993-11-30"), "javdatabase": _m("1993-11-30")})
    assert vote is not None and vote.winner == "1993-00-00" and not vote.conflict
    assert vote.winner_site == "minnano"


def test_exact_date_from_a_non_placeholder_source_with_same_year_wins() -> None:
    # avbase 的 11-30 不在 avbase 自己的占位表里, 但年份与 minnano 一致; 另一个站给出确切日期
    results = {"minnano": _m("1993-11-30"), "wikipedia": _m("1993-03-05")}
    vote = _vote(results)
    assert vote is not None and vote.winner == "1993-03-05" and not vote.conflict


def test_exact_date_with_different_year_does_not_become_full_date() -> None:
    # 年份投票: minnano 降精度的 1993 与 wikipedia 的 1994 各一票 (同档) -> 平票按来源顺序取 minnano 的年份, 只存年份, 不用年份对不上的确切日期
    vote = _vote({"minnano": _m("1993-11-30"), "wikipedia": _m("1994-03-05")})
    assert vote is not None and vote.winner == "1993-00-00"
    assert "1994-03-05" in vote.candidates  # 对不上的完整日期留在候选里


def test_year_majority_decides_year_then_matching_full_date() -> None:
    results = {"minnano": _m("1993-11-30"), "avbase": _m("1994-03-05"), "av_league": _m("1994-03-05")}
    vote = _vote(results)
    assert vote is not None and vote.winner == "1994-03-05"


def test_full_dates_still_vote_normally_when_no_placeholder_hits() -> None:
    vote = _vote({"minnano": _m("1993-05-06"), "av_league": _m("1993-05-07"), "avbase": _m("1993-05-07")})
    assert vote is not None and vote.winner == "1993-05-07"


def test_month_level_value_is_kept_when_months_agree() -> None:
    table = PlaceholderTable(days={"minnano": frozenset({"30"})})
    vote = _vote({"minnano": _m("1993-03-30")}, table=table)
    assert vote is not None and vote.winner == "1993-03-00"
    vote = _vote({"minnano": _m("1993-03-30"), "av_league": _m("1993-05-12")}, table=table)
    assert vote is not None and vote.winner == "1993-05-12"  # 确切日期年份一致 -> 完整日期


def test_library_value_backed_only_by_placeholder_sites_is_demoted() -> None:
    lib = LibraryValue("1993-11-30", "minnano")
    vote = _vote({"minnano": _m("1993-11-30"), "avbase": _m("1993-11-30")}, library=lib)
    assert vote is not None and vote.winner == "1993-00-00"
    # 库内值不是占位值: 照旧参与
    lib2 = LibraryValue("1993-05-06", "av_league")
    vote2 = _vote({"minnano": _m("1993-11-30"), "av_league": _m("1993-05-06")}, library=lib2)
    assert vote2 is not None and vote2.winner == "1993-05-06"


def test_resolve_site_results_keeps_raw_untouched_and_records_demotion() -> None:
    results: dict[str, ActorMetadata | None] = {"minnano": _m("1993-11-30", "木下ひまり")}
    res = resolve_site_results(
        results,
        {},
        display_name="木下ひまり",
        order=["minnano"],
        tiers=DEFAULT_BIRTHDAY_TIERS,
        placeholders=TABLE,
    )
    assert res.votes["birthday"].winner == "1993-00-00"
    assert res.birthday_demoted == {"minnano": ("1993-11-30", "1993-00-00")}
    assert res.kept["minnano"].birthday == "1993-11-30"  # 站点原始结果 (raw 用) 不改


@pytest.mark.parametrize(
    ("birthday", "release", "expected_adult"),
    [
        ("2000-06-15", "2018-06-14", False),
        ("2000-06-15", "2018-06-15", True),
        # 只知道年份: 按最早可能的一天 (1 月 1 日) 算, 只在最年长的可能下仍不满 18 岁才算不满
        ("2000-00-00", "2018-01-01", True),
        ("2000-00-00", "2017-12-31", False),
        ("2000-06-00", "2018-06-01", True),
        ("2000-06-00", "2018-05-31", False),
    ],
)
def test_age18_rule_follows_precision(birthday: str, release: str, expected_adult: bool) -> None:
    from amane.aggregate.actor_identity import _adult_on  # pyright: ignore[reportPrivateUsage]

    assert _adult_on(birthday, release) is expected_adult


def test_year_only_winner_does_not_break_year_only_rule() -> None:
    votes: dict[str, Any] = {
        "birthday": FieldVote("birthday", "1993-00-00", False, {"1993-00-00": ("minnano",)}, "minnano")
    }
    apply_year_only_rule(votes, earliest_release="2012-01-01", order=["minnano"])
    assert votes["birthday"].winner == "1993-00-00"


def test_height_within_gap_uses_tier_then_order_and_not_review() -> None:
    from amane.aggregate.actor_identity import Resolution
    from amane.aggregate.actor_vote import minority_conflicts

    def heights(h: dict[str, int]) -> dict[str, FieldVote]:
        results = {s: ActorMetadata(name="某人", height=v) for s, v in h.items()}
        return vote_fields(
            results,
            dict.fromkeys(results, Evidence.NONE),
            order=list(results),
            fields=["height"],
            tiebreak_fields=("height",),
            tiers={"minnano": "high", "av_league": "high", "avbase": "low"},
        )

    # 相差 8 cm (< 10): 高可信两站平票按来源顺序取 minnano, 低可信的 avbase 不参与; 不进待审
    votes = heights({"minnano": 160, "av_league": 168, "avbase": 168})
    assert votes["height"].winner == 160 and not votes["height"].conflict
    res = Resolution()
    res.votes = votes
    assert minority_conflicts(res, {"minnano": "high"}) == []
    # 相差 10 cm 以上: 仍是冲突 / 进待审
    far = heights({"minnano": 160, "av_league": 175})
    assert far["height"].conflict
    res.votes = {"height": FieldVote("height", 160, False, {"160": ("minnano", "a"), "175": ("av_league",)}, "minnano")}
    assert minority_conflicts(res, None, 10) != [] and minority_conflicts(res, None, 20) == []


def _samples(site: str = "s") -> dict[str, list[str]]:
    base = [f"19{80 + i % 20}-{1 + i % 12:02d}-{1 + (i * 7) % 28:02d}" for i in range(300)]
    return {site: base + ["1990-11-30"] * 40}


def test_detection_parameters_change_the_result() -> None:
    from amane.aggregate.birthday_precision import PlaceholderConfig, detect_placeholders

    samples = _samples()
    assert detect_placeholders(samples, PlaceholderConfig())  # 默认: 11-30 被判占位
    assert not detect_placeholders(samples, PlaceholderConfig(md_factor=1000, day_factor=1000))  # 因子调高
    assert not detect_placeholders(samples, PlaceholderConfig(min_sample=10_000))  # 样本门槛调高
    assert not detect_placeholders(samples, PlaceholderConfig(min_count=1000))  # 次数门槛调高


@pytest.mark.asyncio(loop_scope="function")
async def test_load_table_respects_detect_switch_manual_and_refresh(repo: Repository) -> None:
    from datetime import UTC, datetime, timedelta

    from amane.config.manager import ActorScrapingConfig
    from amane.handlers.birthday_placeholders import load_placeholder_table

    off = ActorScrapingConfig(birthday_placeholder_detect=False, birthday_placeholder_manual=["x:05-05"])
    assert (await load_placeholder_table(repo, off)).demote("x", "1990-05-05") == "1990-00-00"
    on = ActorScrapingConfig(
        birthday_placeholder_detect=True, birthday_placeholder_manual=[], birthday_placeholder_refresh_days=7
    )
    assert (await load_placeholder_table(repo, on)).demote("x", "1990-05-05") == "1990-05-05"  # 手工项没配 -> 不降
    assert (await load_placeholder_table(repo, on, now=datetime.now(UTC) + timedelta(days=30))).demote(
        "x", "1990-05-05"
    ) == "1990-05-05"
