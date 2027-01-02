"""(fork) B 批 0102 的系列清单重算登记: 改了系列清单判定的规则, 已有数据要靠登记重跑."""

from __future__ import annotations

from amane.crawlers import series_kinds
from amane.lineage.rule_changes import RULE_CHANGES


def _changes() -> dict[str, object]:
    return {c.id: c for c in RULE_CHANGES}


def test_q476_rental_dash_rule_reruns_series_listing() -> None:
    """(Q476) 租赁版番号只差短横线位置归到正片: 改的是系列清单的种类, 已有系列要重排."""
    change = _changes().get("Q476-rental-dash")
    assert change is not None, "Q476 没登记, 已有系列清单不会重跑"
    assert "series_reclassify" in change.plans  # type: ignore[attr-defined]


def test_every_series_kind_rule_version_is_registered() -> None:
    """系列种类规则版本 (``RULE_VERSION``) 每升一次都有对应的重算登记, 否则旧判定不会重问."""
    change = _changes().get(f"b0102-series-kind-v{series_kinds.RULE_VERSION}")
    assert change is not None, f"RULE_VERSION={series_kinds.RULE_VERSION} 没登记"
    assert "series_reclassify" in change.plans  # type: ignore[attr-defined]
