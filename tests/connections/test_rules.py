"""登录与连接状态页的判定规则: 绿 / 黄 / 红 / 灰各条件."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from amane.config import R18Config
from amane.connections.collector import _r18_notices
from amane.connections.rules import (
    DAY,
    KeyFacts,
    LoginFacts,
    judge_forum,
    judge_key_source,
    judge_llm,
    judge_login_site,
    judge_media_server,
    judge_r18,
    judge_upstream,
    r18_other_instance,
)
from amane.crawlers.r18dev_version import R18Version, import_key, update_state
from tests.helpers import write_text

NOW = 1_800_000_000.0


def _facts(**kw: object) -> LoginFacts:
    base = LoginFacts(
        now=NOW,
        in_use=True,
        has_cookie=True,
        had_cookie_before=True,
        cookie_expires_at=NOW + 60 * DAY,
        cookie_all_expired=False,
        circuit_open=False,
        circuit_detail=None,
        suspended_until=None,
        anon_paused_until=None,
        last_state="logged_in",
        last_state_detail=None,
        last_ok_at=NOW - 600,
        budget_day=10,
        budget_day_limit=2000,
    )
    return replace(base, **kw)  # type: ignore[arg-type]


def test_login_ok() -> None:
    v = judge_login_site(_facts())
    assert (v.level, v.code, v.paused) == ("ok", "logged_in", False)


def test_login_unused_site_is_off() -> None:
    assert judge_login_site(_facts(in_use=False, has_cookie=False)).level == "off"


def test_login_circuit_is_red_and_paused() -> None:
    v = judge_login_site(_facts(circuit_open=True, circuit_detail="logged_out"))
    assert (v.level, v.code, v.paused) == ("error", "logged_out", True)
    v = judge_login_site(_facts(circuit_open=True, circuit_detail="login_required"))
    assert (v.level, v.code) == ("error", "login_required")


def test_login_page_marker_logged_out_is_red() -> None:
    v = judge_login_site(_facts(last_state="logged_out", last_ok_at=NOW - 3600))
    assert (v.level, v.code) == ("error", "logged_out")


def test_cookie_lost_vs_never_configured() -> None:
    lost = judge_login_site(_facts(has_cookie=False, cookie_expires_at=None))
    assert (lost.level, lost.code, lost.paused) == ("error", "cookie_missing", True)
    guest = judge_login_site(_facts(has_cookie=False, had_cookie_before=False, cookie_expires_at=None))
    assert (guest.level, guest.code) == ("warn", "guest_mode")


def test_anonymous_wall_cooldown_is_yellow_with_until() -> None:
    v = judge_login_site(
        _facts(has_cookie=False, had_cookie_before=False, cookie_expires_at=None, anon_paused_until=NOW + 900)
    )
    assert (v.level, v.code, v.until) == ("warn", "anon_wall_cooldown", NOW + 900)


def test_cookie_expired_is_red() -> None:
    v = judge_login_site(_facts(has_cookie=False, cookie_all_expired=True))
    assert (v.level, v.code) == ("error", "cookie_expired")


def test_suspended_is_yellow() -> None:
    v = judge_login_site(_facts(suspended_until=NOW + 3600))
    assert (v.level, v.code, v.until) == ("warn", "account_suspended", NOW + 3600)
    assert judge_login_site(_facts(suspended_until=NOW - 1)).level == "ok"  # 到期后不再算


def test_cookie_expiring_within_seven_days() -> None:
    v = judge_login_site(_facts(cookie_expires_at=NOW + 5 * DAY + 100))
    assert (v.level, v.code, v.params) == ("warn", "cookie_expiring", {"days": "5"})
    assert judge_login_site(_facts(cookie_expires_at=NOW + 8 * DAY)).level == "ok"


def test_budget_ninety_percent_and_stale_check() -> None:
    assert judge_login_site(_facts(budget_day=1800, budget_day_limit=2000)).code == "budget_high"
    assert judge_login_site(_facts(budget_day=1799, budget_day_limit=2000)).level == "ok"
    assert judge_login_site(_facts(last_ok_at=NOW - DAY - 1)).code == "stale_check"
    assert judge_login_site(_facts(last_ok_at=None, last_state=None)).code == "not_verified"
    inconclusive = judge_login_site(_facts(last_ok_at=NOW - 2 * DAY, last_state="unknown", last_state_detail="network"))
    assert (inconclusive.code, inconclusive.params) == ("check_inconclusive", {"reason": "network"})


def test_keys() -> None:
    assert judge_key_source(KeyFacts(False, "api_token", None)).level == "off"
    v = judge_key_source(KeyFacts(True, "api_user", None))
    assert (v.level, v.code, v.params) == ("warn", "key_missing", {"missing": "api_user"})
    assert judge_key_source(KeyFacts(True, None, "key_invalid")).level == "error"
    assert judge_key_source(KeyFacts(True, None, "key_ok")).code == "key_valid"
    assert judge_key_source(KeyFacts(True, None, None)).code == "key_set"


def test_forum_states() -> None:
    kw = {"enabled": True, "has_credentials": True, "tracking": 112}
    assert judge_forum(status="logged_in", **kw).level == "ok"  # type: ignore[arg-type]
    v = judge_forum(status="needs_verify", **kw)  # type: ignore[arg-type]
    assert (v.level, v.code, v.paused, v.params) == ("error", "needs_verify", True, {"tracking": "112"})
    assert judge_forum(status="logged_out", **kw).level == "error"  # type: ignore[arg-type]
    assert judge_forum(status="unknown", **kw).level == "warn"  # type: ignore[arg-type]
    assert judge_forum(status="logged_in", enabled=False, has_credentials=True, tracking=0).level == "off"


def test_llm_states() -> None:
    kw = {"llm_enabled": True, "running": True, "model_listed": True, "models_dir_set": True, "pause": None}
    assert judge_llm(**kw).level == "ok"  # type: ignore[arg-type]
    assert judge_llm(**{**kw, "llm_enabled": False}).level == "off"  # type: ignore[arg-type]
    v = judge_llm(**{**kw, "model_listed": False, "pause": "model_missing"})  # type: ignore[arg-type]
    assert (v.level, v.code, v.paused) == ("error", "model_missing", True)
    assert judge_llm(**{**kw, "model_listed": False, "models_dir_set": False}).code == "model_missing_no_dir"  # type: ignore[arg-type]
    assert judge_llm(**{**kw, "running": False, "model_listed": None}).code == "service_down"  # type: ignore[arg-type]


def test_r18_and_media_server() -> None:
    assert judge_r18(enabled=False, reachable=False, imported=False).level == "off"
    assert judge_r18(enabled=True, reachable=False, imported=False).code == "unreachable"
    unrecorded = judge_r18(enabled=True, reachable=True, imported=False)
    assert (unrecorded.level, unrecorded.code) == ("ok", "no_import_record")
    assert judge_r18(enabled=True, reachable=True, imported=True).level == "ok"


def test_r18_weekly_notices_in_priority_order() -> None:  # (fork)
    base: dict[str, Any] = {"enabled": True, "reachable": True, "imported": True}
    affected = {"file": "f", "changed": "1", "newly": "2", "lost": "0"}
    assert judge_r18(**base, data_age_days=14, stale_days=14).code == "connected"
    stale = judge_r18(**base, data_age_days=15, stale_days=14, no_url=True)
    assert (stale.level, stale.code, stale.params) == ("error", "data_stale", {"days": "15"})
    assert judge_r18(**base, other_instance=True, no_url=True).code == "other_instance"
    assert judge_r18(**base, no_url=True, available="2026-01-06").code == "no_url"
    waiting = judge_r18(**base, available="2026-01-06", remote_late="2025-12-30")
    assert (waiting.level, waiting.code, waiting.params) == ("warn", "update_available", {"date": "2026-01-06"})
    assert judge_r18(**base, remote_late="2025-12-30", affected=affected).code == "remote_late"
    done = judge_r18(**base, affected=affected)
    assert (done.level, done.code, done.params) == ("ok", "affected_pending", affected)


@pytest.mark.parametrize(  # (fork) C10: 本实例开着定时导入, 这版是别的实例 30 天内导入的
    ("scheduled", "importer_id", "own_id", "days", "expected"),
    [
        (True, "other", "mine", 1, True),
        (True, "other", None, 29, True),
        (False, "other", "mine", 1, False),
        (True, "mine", "mine", 1, False),
        (True, None, "mine", 1, False),
        (True, "other", "mine", 31, False),
    ],
)
def test_r18_other_instance(
    scheduled: bool, importer_id: str | None, own_id: str | None, days: int, expected: bool
) -> None:
    found = r18_other_instance(
        scheduled=scheduled, importer_id=importer_id, own_id=own_id, imported_ago_s=days * 86400.0, within_days=30
    )
    assert found is expected
    assert judge_media_server(enabled=False, outcome=None).level == "off"
    assert judge_media_server(enabled=True, outcome="auth").code == "auth_failed"
    assert judge_media_server(enabled=True, outcome="unreachable").code == "unreachable"
    assert judge_media_server(enabled=True, outcome="ok").level == "ok"


@pytest.mark.parametrize(
    ("latest", "expected"),
    [
        ("v0.33.3", ("warn", "upstream_newer", "0.33.3")),
        ("v0.33.2", ("ok", "upstream_latest", "0.33.2")),
        # 我们先并入了还没发布的版本
        ("v0.33.1", ("ok", "upstream_latest", "0.33.1")),
        ("v0.100.0", ("warn", "upstream_newer", "0.100.0")),
        (None, ("warn", "upstream_unknown", None)),
    ],
)
def test_upstream(latest: str | None, expected: tuple[str, str, str | None]) -> None:
    v = judge_upstream(current="0.33.2", latest=latest)
    assert (v.level, v.code, v.params.get("latest")) == expected
    assert v.params["current"] == "0.33.2" and not v.paused


def test_r18_notices_are_assembled_from_state_and_database(tmp_path: Path) -> None:  # (fork)
    now = datetime(2026, 1, 20, tzinfo=UTC)

    def notices(version: R18Version | None, **config: Any) -> dict[str, Any]:
        cfg = R18Config(**config)
        manager: Any = SimpleNamespace(hot=SimpleNamespace(r18=cfg), cold=SimpleNamespace(data_dir=tmp_path))
        return _r18_notices(manager, version, scheduled=True, now=now.timestamp())

    assert notices(None) == {"no_url": True, "stale_days": 14}
    update_state(
        tmp_path,
        dump_date="2026-01-01",
        available={"etag": "new", "dump_date": "2026-01-13"},
        last_status="remote_late",
        remote_latest="2026-01-13",
        affected={"file": "r18_affected/a.json", "changed": 1, "newly": 0, "lost": 0},
    )
    version = R18Version(
        fingerprint=1,
        imported_at=now - timedelta(days=5),
        basis="db_meta",
        etag="old",
        last_modified=None,
        dump_date="2026-01-06",
        instance_id="someone-else",
    )
    facts = notices(version, download_url="https://x.test/latest")
    assert (facts["no_url"], facts["data_age_days"], facts["available"]) == (False, 14, "2026-01-13")
    assert facts["remote_late"] == "2026-01-13" and facts["other_instance"] is True
    assert facts["affected"] == {"file": "r18_affected/a.json", "changed": "1", "newly": "0", "lost": "0"}
    assert notices(version, other_instance_days=4, download_url="https://x.test/latest")["other_instance"] is False
    same = R18Version(1, None, None, "new", None)
    assert "available" not in notices(same) and notices(same)["data_age_days"] == 19  # 库里读不到日期用状态文件


@pytest.mark.parametrize(  # (fork) 库由外部程序导入
    ("checked", "expected"),
    [
        (None, ("ok", "external_pending")),
        ({"seen": "older"}, ("ok", "external_pending")),
        ({"seen": "older", "last_status": "failed"}, ("warn", "external_failed")),
        ({"lost": 0}, ("ok", "external_checked")),
        ({"lost": 0, "checked": True, "changed": 2}, ("ok", "external_checked_changes")),
        ({"lost": 0, "checked": False, "changed": 2}, ("ok", "external_checked")),
        (
            {"lost": 1, "limit": 5, "lost_numbers": ["ABC-001"], "checked": True, "changed": 2},
            ("warn", "external_lost_changes"),
        ),
        (
            {"lost": 7, "over_limit": True, "limit": 0, "lost_numbers": [], "checked": True, "changed": 2},
            ("error", "external_over_limit_changes"),
        ),
        ({"lost": 1, "over_limit": False, "limit": 5, "lost_numbers": ["ABC-001"]}, ("warn", "external_lost")),
        ({"lost": 7, "over_limit": True, "limit": 0, "lost_numbers": ["ABC-001"]}, ("error", "external_over_limit")),
    ],
)
def test_r18_externally_imported_database(
    tmp_path: Path, checked: dict[str, Any] | None, expected: tuple[str, str]
) -> None:
    now = datetime(2026, 1, 8, tzinfo=UTC)
    version = R18Version(
        fingerprint=1,
        imported_at=now - timedelta(days=1),
        basis="db_meta",
        etag="new",
        last_modified=None,
        dump_date="2026-01-06",
        filename="dump.sql.gz",
        instance_id="external-importer",
    )
    if checked is not None:
        extra = dict(checked)
        last_status = extra.pop("last_status", "remote_late")
        changed = extra.pop("changed", 0)
        seen = import_key(version.etag, version.imported_at, version.filename)
        update_state(
            tmp_path,
            external={"seen": seen, **extra},
            affected={"file": "r18_affected/a.json", "changed": changed, "newly": 0, "lost": 0},
            available={"etag": "x"},
            last_status=last_status,
        )
    manager: Any = SimpleNamespace(hot=SimpleNamespace(r18=R18Config()), cold=SimpleNamespace(data_dir=tmp_path))

    facts = _r18_notices(manager, version, scheduled=True, now=now.timestamp())
    verdict = judge_r18(enabled=True, reachable=True, imported=True, **facts)

    assert (verdict.level, verdict.code) == expected
    assert verdict.params["date"] == "2026-01-06"
    if verdict.code.endswith("_changes"):
        assert (verdict.params["changed"], verdict.params["newly"], verdict.params["file"]) == (
            "2",
            "0",
            "r18_affected/a.json",
        )
    if verdict.code == "external_over_limit":
        assert verdict.params == {
            "date": "2026-01-06",
            "lost": "7",
            "limit": "0",
            "numbers": "ABC-001",
            "db": "r18dev",
            "etag": "new",
        }


def test_r18_own_import_without_a_url_is_still_no_url(tmp_path: Path) -> None:  # (fork)
    write_text(tmp_path / "r18_instance_id", "mine")
    version = R18Version(1, datetime(2026, 1, 7, tzinfo=UTC), "db_meta", "e", None, instance_id="mine")
    manager: Any = SimpleNamespace(hot=SimpleNamespace(r18=R18Config()), cold=SimpleNamespace(data_dir=tmp_path))
    facts = _r18_notices(manager, version, scheduled=False, now=datetime(2026, 1, 8, tzinfo=UTC).timestamp())
    assert facts["no_url"] is True and "external" not in facts
