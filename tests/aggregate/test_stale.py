"""aggregate/stale.py: 旧数据标记的原因优先级与 current_sources 过滤."""

from __future__ import annotations

import pytest

from amane.aggregate.stale import (
    IDENTITY_MARK,
    STALE_MARK,
    StalePlan,
    current_sources,
    identity_mark,
    merge_raw_keep_stale,
    retry_decision,
    stale_marks,
    stale_sites,
)


def test_marks_reason_priority() -> None:
    marks = stale_marks(
        ["javdb", "r18dev:jp"], [], skipped_by_prefix=["mgstage", "javdb"], clue_mismatch=["dmm", "r18dev:jp"]
    )
    assert marks["mgstage"]["reason"] == "skipped_by_prefix"
    assert marks["javdb"]["reason"] == "unknown"  # 失败压过前缀跳过 (没有 outcome 明细时原因未知)
    assert marks["dmm"]["reason"] == "clue_mismatch"
    assert marks["r18dev"]["reason"] == "clue_mismatch"  # 线索对不上压过失败


def test_current_sources_and_merge() -> None:
    plan = StalePlan(at="t", default_reason="ambiguous")
    merged = merge_raw_keep_stale({"a": {"x": 1}, "b:jp": {"x": 2}}, {}, plan)
    assert merged["a"][STALE_MARK] == {"at": "t", "reason": "ambiguous"}
    assert current_sources(merged) == {}
    assert stale_sites(merged, "t") == ["a", "b:jp"]
    # 已有标记的快照没有新理由时保持原因, 时间更新为本次 (stale_sites 要包含它们).
    again = merge_raw_keep_stale(merged, {}, StalePlan(at="t2"))
    assert again["a"][STALE_MARK] == {"at": "t2", "reason": "ambiguous"}
    assert stale_sites(again, "t2") == ["a", "b:jp"]


def test_cache_hit_overlay_keeps_internal_keys_and_takes_intentional_changes() -> None:
    old = {"minnano": {"name": "A", "identity_unchecked": True, "_restored_from": {"backup": "x"}}}
    new = {"minnano": {"name": "A", "identity_unchecked": False}}  # 本次有意修改, 且 model_dump 抹掉了内部键
    merged = merge_raw_keep_stale(old, new, StalePlan(at="t", untouched_sites={"minnano"}))
    assert merged["minnano"] == {"name": "A", "identity_unchecked": False, "_restored_from": {"backup": "x"}}


def test_retry_decision_by_reason() -> None:
    from datetime import UTC, datetime, timedelta

    from amane.aggregate.stale import retry_decision

    now = datetime(2026, 12, 10, tzinfo=UTC)

    def snap(reason: str, tried: timedelta | None) -> dict:
        mark = {"at": "x", "reason": reason}
        if tried is not None:
            mark["tried_at"] = (now - tried).isoformat()
        return {STALE_MARK: mark}

    assert retry_decision({"a": 1}, now) == "reuse"
    assert retry_decision(snap("clue_mismatch", None), now) == "refetch"
    assert retry_decision(snap("ambiguous", None), now) == "refetch"
    assert retry_decision(snap("not_in_route", None), now) == "retry"
    assert retry_decision(snap("login_required", timedelta(hours=23)), now) == "cooling"
    assert retry_decision(snap("login_required", timedelta(hours=25)), now) == "retry"
    assert retry_decision(snap("cloudflare_challenge", timedelta(hours=1)), now) == "cooling"
    assert retry_decision(snap("not_found", timedelta(days=6)), now) == "cooling"
    assert retry_decision(snap("no_usable_metadata", timedelta(days=8)), now) == "retry"
    assert retry_decision(snap("timeout", timedelta(minutes=59)), now) == "cooling"
    assert retry_decision(snap("network", timedelta(hours=2)), now) == "retry"
    assert retry_decision(snap("timeout", None), now) == "retry"


def test_persistent_failure_reasons_cool_down_a_day() -> None:
    """IP 被封、地区限制、年龄验证、解析错误都是持续性的: 冷却 24 小时, 不按默认 1 小时反复碰."""
    from datetime import UTC, datetime, timedelta

    from amane.aggregate.stale import STALE_MARK, retry_decision

    now = datetime.now(UTC)
    for reason in ("ip_banned", "geo_restricted", "age_verification", "parse_error"):
        tried = (now - timedelta(hours=2)).isoformat()
        snap = {"title": "x", STALE_MARK: {"at": tried, "tried_at": tried, "reason": reason}}
        assert retry_decision(snap, now) == "cooling", reason
        tried = (now - timedelta(hours=25)).isoformat()
        snap = {"title": "x", STALE_MARK: {"at": tried, "tried_at": tried, "reason": reason}}
        assert retry_decision(snap, now) == "retry", reason


def test_identity_marked_snapshot_is_not_current_and_is_always_refetched() -> None:
    marked = {"title": "另一部片", IDENTITY_MARK: identity_mark("excluded", "t", {"conflicts_with": ["dmm"]})}
    assert current_sources({"javbus": marked, "dmm": {"title": "ok"}}) == {"dmm": {"title": "ok"}}
    assert retry_decision(marked) == "refetch"
    # 同时带 _stale: 另一部片的快照永不当缓存复用; 失败冷却期内不发请求也不复用 (skip), 冷却已过照常重新请求.
    assert (
        retry_decision({**marked, STALE_MARK: {"at": "t", "reason": "timeout", "tried_at": "2999-01-01T00:00:00"}})
        == "skip"
    )
    assert (
        retry_decision({**marked, STALE_MARK: {"at": "t", "reason": "timeout", "tried_at": "2000-01-01T00:00:00"}})
        == "refetch"
    )
    assert retry_decision({"title": "ok"}) == "reuse"


def test_merge_keeps_identity_mark_of_snapshot_not_refetched() -> None:
    marked = {"title": "x", IDENTITY_MARK: {"state": "excluded", "at": "t"}}
    merged = merge_raw_keep_stale({"javbus": marked}, {}, StalePlan(at="t2"))
    assert merged["javbus"][IDENTITY_MARK] == {"state": "excluded", "at": "t"}
    # 本次重新取到: 整份被新快照取代, 标记随之消失.
    fresh = merge_raw_keep_stale({"javbus": marked}, {"javbus": {"title": "new"}}, StalePlan(at="t2"))
    assert fresh == {"javbus": {"title": "new"}}


@pytest.mark.parametrize(
    ("incoming", "frozen", "rejudged", "expected_mark"),
    [
        # 离线重判可用、聚合用了它 (副本没带标记): 旧的排除标记去掉
        ({"waap": {"title": "x"}}, set(), {"waap"}, None),
        ({"waap": {"title": "x"}}, {"waap"}, {"waap"}, None),  # 没发请求的站同样以这次判定为准
        # 重判后改判降级: 用这次的新标记
        (
            {"waap": {"title": "x", IDENTITY_MARK: {"state": "demoted", "at": "t2"}}},
            set(),
            {"waap"},
            {"state": "demoted", "at": "t2"},
        ),
        # 没重判 (存疑快照照常当证据用 / 大模型窄化的标记): 副本同样不带标记, 旧标记原样保留
        ({"waap": {"title": "x"}}, set(), set(), {"state": "excluded", "at": "t"}),
        ({"waap": {"title": "x"}}, {"waap"}, set(), {"state": "excluded", "at": "t"}),
        # 重判过但这次没进聚合 (副本里没有): 旧标记原样保留
        ({}, set(), {"waap"}, {"state": "excluded", "at": "t"}),
    ],
)
def test_cache_hit_identity_mark_follows_this_run(
    incoming: dict[str, dict[str, object]],
    frozen: set[str],
    rejudged: set[str],
    expected_mark: dict[str, str] | None,
) -> None:
    old = {"waap": {"title": "x", IDENTITY_MARK: {"state": "excluded", "at": "t"}}}
    plan = StalePlan(
        at="t2", untouched_sites={"waap"} if incoming else set(), frozen_sites=frozen, rejudged_sites=rejudged
    )
    merged = merge_raw_keep_stale(old, incoming, plan)
    assert merged["waap"].get(IDENTITY_MARK) == expected_mark


def test_released_identity_mark_is_a_record_not_a_filter() -> None:
    from amane.aggregate.stale import (
        IDENTITY_RELEASED,
        is_identity_marked,
        is_identity_released,
        release_identity_marks,
    )

    held = {"title": "x", IDENTITY_MARK: identity_mark("held", "t")}
    excluded = {"title": "y", IDENTITY_MARK: identity_mark("excluded", "t")}
    out = release_identity_marks(
        {"dmm": held, "r18dev:jp": {"title": "z"}, "javbus": excluded}, {"dmm", "r18dev", "javbus"}, "t2", "理由"
    )
    assert is_identity_released(out["dmm"]) and not is_identity_marked(out["dmm"])
    assert out["dmm"][IDENTITY_MARK]["state"] == IDENTITY_RELEASED
    assert is_identity_released(out["r18dev:jp"])
    assert is_identity_marked(out["javbus"]) and not is_identity_released(out["javbus"])  # 被排除的不动
    assert current_sources(out).keys() == {"dmm", "r18dev:jp"}
    assert retry_decision(out["dmm"]) == "reuse"


def test_clear_released_marks_keeps_the_data_and_other_marks() -> None:
    from amane.aggregate.stale import clear_released_marks, is_identity_released, release_identity_marks

    excluded = {"title": "y", IDENTITY_MARK: identity_mark("excluded", "t")}
    released = release_identity_marks(
        {"dmm": {"title": "x", IDENTITY_MARK: identity_mark("held", "t")}}, {"dmm"}, "t2", "r"
    )
    assert is_identity_released(released["dmm"])
    out, cleared = clear_released_marks({**released, "javbus": excluded})
    assert cleared == ["dmm"]
    assert out["dmm"] == {"title": "x"} and out["javbus"] == excluded


def test_browser_paused_failure_does_not_start_the_retry_cooldown() -> None:
    """Q229 复审: 浏览器暂停 = 没发请求, 标记不带 tried_at, 缓存模式不会因它冷却."""
    from amane.net.errors import BROWSER_PAUSED_DETAIL, FailureReason
    from amane.observability.models import SiteOutcomeKind, SiteOutcomeRecord

    paused = SiteOutcomeRecord(
        site="javlibrary",
        outcome=SiteOutcomeKind.FAILED,
        reason=FailureReason.CLOUDFLARE_CHALLENGE,
        detail=BROWSER_PAUSED_DETAIL,
    )
    real = SiteOutcomeRecord(site="dmm", outcome=SiteOutcomeKind.FAILED, reason=FailureReason.TIMEOUT, detail="x")
    marks = stale_marks(["javlibrary", "dmm"], [paused, real])
    assert "tried_at" not in marks["javlibrary"]
    assert marks["javlibrary"]["reason"] == "cloudflare_challenge"
    assert "tried_at" in marks["dmm"]
    assert retry_decision({"_stale": marks["javlibrary"]}) == "retry"
    assert retry_decision({"_stale": marks["dmm"]}) == "cooling"
