"""RatingConfig 取值范围校验."""

import pytest
from pydantic import ValidationError

from amane.config import HotSettings, RatingConfig, RatingMode


@pytest.mark.parametrize(
    "kwargs",
    [
        {"mode": "average"},
        {"prior_mean": -0.1},
        {"prior_mean": 10.1},
        {"min_votes": -1},
        {"assumed_votes": 0},
        {"max_votes_per_site": -1},
        {"min_votes": 1.5},
    ],
)
def test_invalid_rating_config_is_rejected(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        HotSettings.model_validate({"rating": kwargs})


@pytest.mark.parametrize(
    ("kwargs", "field", "expected"),
    [
        ({"mode": "priority"}, "mode", RatingMode.PRIORITY),
        ({"prior_mean": 0}, "prior_mean", 0),
        ({"prior_mean": 10}, "prior_mean", 10),
        ({"min_votes": 0}, "min_votes", 0),
        ({"assumed_votes": 1}, "assumed_votes", 1),
        ({"max_votes_per_site": 0}, "max_votes_per_site", 0),
    ],
)
def test_boundary_rating_config_is_accepted(kwargs: dict[str, object], field: str, expected: object) -> None:
    cfg = HotSettings.model_validate({"rating": kwargs}).rating
    assert cfg.model_dump()[field] == expected


def test_prior_mean_default_is_five() -> None:
    assert RatingConfig().prior_mean == 5.0
