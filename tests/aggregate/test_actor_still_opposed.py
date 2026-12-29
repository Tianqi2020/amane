"""(fork) 待审行算不出冲突时, 保留值仍被别的独立来源组反对就不结案."""

from __future__ import annotations

import pytest

from amane.aggregate.actor_identity import Resolution, SiteStatus
from amane.aggregate.actor_vote import holds_level_figure, still_opposed

ROW = {"1982-09-11": ["minnano", "avbase"], "1974-06-13": ["javdatabase", "javstash", "库内"]}


def _resolution(*accepted: str) -> Resolution:
    res = Resolution()
    res.status = dict.fromkeys(accepted, SiteStatus.ACCEPTED)
    return res


def _raw(**days: str) -> dict[str, object]:
    return {site: {"birthday": day} for site, day in days.items()}


RAW = _raw(minnano="1982-09-11", avbase="1982-09-11", javdatabase="1974-06-13", javstash="1974-06-13")


def test_another_independent_group_still_opposes_the_kept_value() -> None:
    found = still_opposed(
        "birthday", "1974-06-13", ROW, RAW, _resolution("minnano", "avbase", "javdatabase", "javstash")
    )
    assert found["1982-09-11"] == ["minnano", "avbase"]
    assert "javstash" in found["1974-06-13"]


@pytest.mark.parametrize(
    ("accepted", "raw", "kept"),
    [
        pytest.param(("javdatabase", "javstash"), RAW, "1974-06-13", id="反对的站没被采用"),
        pytest.param(("minnano", "javdatabase"), RAW, "1974-06-13", id="反对方与支持方同一来源组"),
        pytest.param(("avbase",), RAW, "1982-00-00", id="只到年份不算反对"),
        pytest.param(("avbase",), RAW, None, id="没有保留值"),
    ],
)
def test_no_independent_opposition(accepted: tuple[str, ...], raw: dict[str, object], kept: str | None) -> None:
    assert still_opposed("birthday", kept, ROW, raw, _resolution(*accepted)) == {}


@pytest.mark.parametrize(("current", "level"), [(83, True), (88, True), (90, False), (None, False)])
def test_holds_level_figure(current: int | None, level: bool) -> None:
    raw = {"avbase": {"bust": 88}, "xslist": {"bust": 88}, "minnano": {"bust": 83}, "av_league": {"bust": 83}}
    assert holds_level_figure({"bust": current}, raw) is level
