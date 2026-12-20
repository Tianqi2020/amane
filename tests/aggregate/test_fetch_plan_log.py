"""每部片一行 INFO 汇总 (``fetch plan``): 取代原来的 ``fetch graph built`` / ``fetch phases`` / ``source skipped by number routing`` 三种 DEBUG 记录.

同一张抓取图只完整写一次 (``fetch graph defined``), 之后每部片只带指纹; 被番号路由剔除的站、兜底站与它们要补的字段都在汇总里.
"""

from __future__ import annotations

from collections import defaultdict

from structlog.testing import capture_logs

from amane.aggregate import build_graph
from amane.aggregate import engine as engine_module
from amane.aggregate.engine import ExecutionState, _log_fetch_plan
from amane.enums import MetadataField, SiteName


def _graph():
    return build_graph(defaultdict(lambda: [SiteName.DMM, SiteName.JAVBUS]), {})


def test_plan_is_one_info_line_per_film_and_graph_is_defined_once() -> None:
    engine_module._SEEN_GRAPHS.clear()
    graph = _graph()
    plan = {"first": ["dmm"], "second": ["javbus"]}
    with capture_logs() as logs:
        for number in ("AAA-001", "BBB-002"):
            state = ExecutionState(number=number)
            state.routed_out.extend(["mgstage", "mgstage", "fc2"])
            _log_fetch_plan(graph, state, plan, ["surugaya"], {"surugaya": [MetadataField.PLOT]})
    assert [r["event"] for r in logs] == ["fetch graph defined", "fetch plan", "fetch plan"]
    assert all(r["log_level"] == "info" for r in logs)
    defined, *plans = logs
    assert defined["graph"] == str(graph)
    for line in plans:
        assert line["graph_id"] == defined["graph_id"]
        assert (line["first"], line["second"]) == (["dmm"], ["javbus"])
        assert line["routed_out"] == ["fc2", "mgstage"]  # 去重
        assert line["rescue_sites"] == ["surugaya"] and line["rescue_fields"] == {"surugaya": ["plot"]}


def test_different_graph_is_defined_again() -> None:
    engine_module._SEEN_GRAPHS.clear()
    other = build_graph(defaultdict(lambda: [SiteName.DMM]), {})
    with capture_logs() as logs:
        for graph in (_graph(), other, _graph()):
            _log_fetch_plan(graph, ExecutionState(number="X"), {"first": [], "second": []}, [], None)
    assert [r["event"] for r in logs].count("fetch graph defined") == 2
