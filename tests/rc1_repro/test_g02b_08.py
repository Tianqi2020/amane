"""G02b-08: 规则重跑挑片用出厂设置, 不应漏掉按用户当前设置重跑时会动到的演员.

``StageNameUpdater`` 只从设置里读 ``facet_dedup`` 的三项: ``auto_merge``、``actor_single_source_min`` (经 ``merge_min_films`` /
``profile_backs``)、``sync_nfo`` (不影响判定). 这里对全部可取值核对: 出厂设置在前两项上是最宽的, 挑出的只会多不会少."""

from __future__ import annotations

from typing import Any, cast

import pytest

from amane.config import HotSettings
from amane.crawlers.actor import ActorMetadata
from amane.handlers.actor_stage_name import StageNameUpdater

PAGE = ActorMetadata(name="甲野一子", birthday="1990-01-01", film_numbers=["AAA-001"])


@pytest.mark.parametrize("auto_merge", [False, True])
@pytest.mark.parametrize("single_source", range(6))
def test_picking_with_default_settings_never_misses(auto_merge: bool, single_source: int) -> None:
    hot = HotSettings()
    default = StageNameUpdater(cast("Any", None), HotSettings())
    hot.facet_dedup.auto_merge = auto_merge
    hot.facet_dedup.actor_single_source_min = single_source
    current = StageNameUpdater(cast("Any", None), hot)
    assert default.auto_merge >= current.auto_merge
    assert default.merge_min_films <= current.merge_min_films
    for evidence in range(1, 4):
        assert default.profile_backs(PAGE, evidence) >= current.profile_backs(PAGE, evidence)
