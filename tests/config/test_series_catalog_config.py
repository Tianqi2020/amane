"""(fork) 系列补全下图节奏的设置: 默认只有 DMM / MGSTAGE 多线程, 缺键补齐、未知键丢弃, 取值范围与随机上下限校验."""

import pytest
from pydantic import ValidationError

from amane.config import HotSettings
from amane.config.manager import SeriesCatalogConfig, SeriesImageInterval


def test_defaults_only_dmm_and_mgstage_parallel() -> None:
    config = HotSettings().series_catalog
    assert set(config.image_download) == {"dmm", "mgstage"}
    assert all(p.parallel and p.workers == 4 and p.interval_s == 0 for p in config.image_download.values())
    # 没列出的网站一部一部下, 不等.
    other = config.pace("javbus")
    assert (other.parallel, other.interval, other.interval_s) == (False, SeriesImageInterval.FIXED, 0)


@pytest.mark.parametrize(
    ("payload", "dmm_parallel", "mgstage_parallel"),
    [
        ({}, True, True),
        ({"mgstage": {"parallel": False}}, True, False),
        # 未知网站丢弃, 缺的网站按默认补上.
        ({"gone": {"parallel": True}, "dmm": {"parallel": False}}, False, True),
    ],
)
def test_partial_or_unknown_sites_complete(payload: dict, dmm_parallel: bool, mgstage_parallel: bool) -> None:
    config = SeriesCatalogConfig.model_validate({"image_download": payload})
    assert set(config.image_download) == {"dmm", "mgstage"}
    assert (config.pace("dmm").parallel, config.pace("mgstage").parallel) == (dmm_parallel, mgstage_parallel)


@pytest.mark.parametrize(
    ("pace", "message"),
    [
        ({"workers": 1}, "greater than or equal to 2"),
        ({"workers": 17}, "less than or equal to 16"),
        ({"interval_s": -0.1}, "greater than or equal to 0"),
        ({"interval_max_s": 60.5}, "less than or equal to 60"),
        ({"interval": "sometimes"}, "'fixed' or 'random'"),
        ({"interval": "random", "interval_s": 3, "interval_max_s": 1}, "随机等待的上限不能小于下限"),
    ],
)
def test_invalid_pace_is_rejected(pace: dict, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        HotSettings.model_validate({"series_catalog": {"image_download": {"dmm": pace}}})


@pytest.mark.parametrize(
    "pace",
    [
        {"workers": 2},
        {"workers": 16},
        {"interval_s": 60, "interval_max_s": 60},
        {"interval": "random", "interval_s": 1, "interval_max_s": 1},
        # 固定等待不看上限, 上限小于下限也不报错.
        {"interval": "fixed", "interval_s": 3, "interval_max_s": 1},
    ],
)
def test_boundary_pace_is_accepted(pace: dict) -> None:
    config = HotSettings.model_validate({"series_catalog": {"image_download": {"dmm": pace}}}).series_catalog
    dumped = config.pace("dmm").model_dump(mode="json")
    assert all(dumped[k] == v for k, v in pace.items())
