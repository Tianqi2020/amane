"""R18ImportHandler / R18RollbackHandler 测试: 结局判定与状态持久化.

真实导入 (psql/PG) 不在单测覆盖: 这里换掉 R18Importer 的联网与库操作, 验证 handler 的编排与状态管理.
"""

import json
import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from amane.config import R18Config
from amane.crawlers.r18dev import RemoteMeta
from amane.crawlers.r18dev import external as r18_external
from amane.crawlers.r18dev.affected import AffectedReport
from amane.crawlers.r18dev.importer import RollbackOutcome
from amane.crawlers.r18dev_version import import_key, imported_at, load_state, update_state
from amane.db.models import Metadata
from amane.handlers import R18ImportHandler, R18ImportPayload, R18RollbackHandler, R18RollbackPayload
from amane.handlers import r18_import as handler_module
from amane.transient import network_reason
from tests.helpers import read_text, write_text

_NOW = datetime(2026, 1, 8, 12, tzinfo=UTC)
_DSN = "postgresql://u@h/postgres"
_URL = "https://x.test/dumps/latest"

pytestmark = pytest.mark.asyncio


def _meta(etag: str = "abc", dump_date: str = "2026-01-06") -> RemoteMeta:
    return RemoteMeta(
        filename=f"r18dotdev_dump_{dump_date}.sql.gz",
        size=100,
        etag=etag,
        file_url="https://x.test/dump.sql.gz",
        dump_date=dump_date,
    )


class _Fake:
    """换掉导入器里联网与碰库的方法."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.remote: RemoteMeta | None = _meta()
        self.live: dict[str, Any] | None = None
        self.result: tuple[bool, str] = (True, "")
        self.runs: list[dict[str, Any]] = []
        self.ensured = 0
        self.granted = 0
        self.rejected: str | None = None
        self.rejected_kind = "lost"
        fake = self

        async def fetch(_self: Any) -> RemoteMeta | None:
            return fake.remote

        async def read_meta(_self: Any, db_name: str | None = None) -> dict[str, Any] | None:
            return fake.live

        async def ensure(_self: Any) -> list[str]:
            fake.ensured += 1
            return []

        async def grant(_self: Any) -> None:
            fake.granted += 1

        async def run(_self: Any, current_meta: Any = None, **kwargs: Any) -> tuple[bool, str, RemoteMeta | None]:
            fake.runs.append(kwargs)
            if kwargs["compare"] is not None:
                await kwargs["compare"]("r18dev", "r18dev_import_1")
            ok, error = fake.result
            _self.rejected, _self.rejected_kind = fake.rejected, fake.rejected_kind
            return ok, error, kwargs["meta"] if ok else None

        for name, method in (
            ("fetch_remote_meta", fetch),
            ("read_meta", read_meta),
            ("ensure_indexes", ensure),
            ("ensure_readonly", grant),
            ("run", run),
        ):
            monkeypatch.setattr(f"amane.handlers.r18_import.R18Importer.{name}", method)

        async def read_record(_config: R18Config, _database: str) -> dict[str, Any] | None:
            return fake.live

        monkeypatch.setattr("amane.crawlers.r18dev.external.read_record", read_record)


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> _Fake:
    return _Fake(monkeypatch)


@pytest.fixture
def make(tmp_path: Path) -> Callable[..., R18ImportHandler]:
    def _make(**config: Any) -> R18ImportHandler:
        cfg = R18Config(**{"dsn": _DSN, "download_url": _URL, **config})
        handler = R18ImportHandler(cfg, AsyncMock(), tmp_path)
        handler.now = lambda: _NOW
        return handler

    return _make


class TestR18ImportHandler:
    async def test_disabled_when_no_dsn(self, tmp_path):
        handler = R18ImportHandler(R18Config(), AsyncMock(), tmp_path)
        result = await handler.handle(R18ImportPayload())
        assert result.success is False
        assert result.error is not None

    @pytest.mark.parametrize("download_url", [None, ""])
    async def test_empty_download_url_is_skipped_not_updated(self, tmp_path, fake, make, download_url):
        """未配置下载地址: 不算失败, 但结果标「已跳过」, 不记成功时刻; 缺的索引照补."""
        result = await make(download_url=download_url).handle(R18ImportPayload())

        assert result.success and result.result is not None
        assert (result.result.status, result.result.imported) == ("no_url", False)
        assert [(w.step, w.reason) for w in result.warnings] == [("已跳过", "没配数据包地址")]
        state = load_state(tmp_path)
        assert state["last_status"] == "no_url" and "last_success_at" not in state
        assert fake.ensured == 1 and not fake.runs

    async def test_unreachable_remote_is_a_network_failure(self, fake, make):
        fake.remote = None
        result = await make().handle(R18ImportPayload())
        assert result.success is False and result.error is not None and "连不上" in result.error

    async def test_new_dump_is_only_reported_when_auto_import_is_off(self, tmp_path, fake, make):
        result = await make().handle(R18ImportPayload())

        assert result.success and result.result is not None
        assert (result.result.status, result.result.imported) == ("update_available", False)
        assert not fake.runs
        state = load_state(tmp_path)
        assert state["available"]["dump_date"] == "2026-01-06" and "etag" not in state
        assert imported_at(tmp_path) is None  # 只检查过不算导入过

    @pytest.mark.parametrize(
        ("config", "payload"),
        [({"auto_import": True}, {}), ({}, {"import_now": True}), ({}, {"force": True})],
        ids=["auto_import", "import_now", "force"],
    )
    async def test_successful_import_persists_state(self, tmp_path, fake, make, config, payload):
        result = await make(**config).handle(R18ImportPayload(**payload))

        assert result.success and result.result is not None
        assert (result.result.status, result.result.imported, result.result.etag) == ("imported", True, "abc")
        state = json.loads(read_text(tmp_path / "r18_import.json"))
        assert state["etag"] == "abc" and state["imported_at"] == _NOW.isoformat()
        assert state["available"] is None and state["last_success_at"] == _NOW.isoformat()
        assert fake.runs[0]["instance_id"] == read_text(tmp_path / "r18_instance_id")

    @pytest.mark.parametrize("source", ["state_file", "database"])
    async def test_unchanged_remote_is_not_imported(self, tmp_path, fake, make, source):
        if source == "state_file":
            write_text(tmp_path / "r18_import.json", json.dumps(_meta()._asdict()))
        else:
            fake.live = {"etag": "abc", "filename": "x", "size": 100}
        result = await make(auto_import=True).handle(R18ImportPayload())

        assert result.success and result.result is not None
        assert (result.result.status, result.result.imported) == ("unchanged", False)
        assert not fake.runs and fake.ensured == 1 and fake.granted == 1

    async def test_checking_keeps_the_import_time_of_an_old_state_file(self, tmp_path, fake, make):
        path = tmp_path / "r18_import.json"
        write_text(path, json.dumps(_meta()._asdict()))
        os.utime(path, (1_700_000_000, 1_700_000_000))
        before = imported_at(tmp_path)
        await make().handle(R18ImportPayload())
        assert imported_at(tmp_path) == before

    async def test_force_imports_the_same_dump_again(self, tmp_path, fake, make):
        """同一份重导: 上一版与它的记录保持不动, 结果里说明."""
        update_state(tmp_path, **_meta()._asdict(), previous={"etag": "older"}, last_check_at="x")
        fake.live = {"etag": "abc"}
        result = await make().handle(R18ImportPayload(force=True))
        assert result.result is not None and result.result.status == "imported" and len(fake.runs) == 1
        assert fake.runs[0]["same_as_live"] is True
        assert [w.step for w in result.warnings] == ["重导同一份数据包"]
        assert load_state(tmp_path)["previous"] == {"etag": "older"}

    async def test_the_state_file_alone_does_not_make_it_a_reimport(self, tmp_path, fake, make):
        """库里没有导入记录时状态文件不算数: 照常轮换上一版."""
        update_state(tmp_path, **_meta()._asdict(), last_check_at="x")
        result = await make().handle(R18ImportPayload(force=True))
        assert fake.runs[0]["same_as_live"] is False and not result.warnings

    async def _reject(self, fake, make, kind: str, **config: Any) -> None:
        fake.result, fake.rejected, fake.rejected_kind = (False, "没过 3"), "没过 3", kind
        assert (await make(auto_import=True, **config).handle(R18ImportPayload())).success is False
        fake.result, fake.rejected = (True, ""), None
        fake.runs.clear()

    async def _skipped(self, handler, payload: R18ImportPayload) -> str:
        result = await handler.handle(payload)
        assert result.success and result.result is not None
        assert result.result.status == "update_available"
        return result.warnings[0].reason

    async def test_a_dump_with_lost_films_is_not_downloaded_again_by_checks(self, tmp_path, fake, make):
        await self._reject(fake, make, "lost")
        rejected = load_state(tmp_path)["rejected"]
        assert rejected == {
            "etag": "abc",
            "kind": "lost",
            "reason": "没过 3",
            "at": _NOW.isoformat(),
            "max_lost_hits": 0,
        }

        for payload in (R18ImportPayload(), R18ImportPayload(import_now=True)):
            reason = await self._skipped(make(auto_import=True), payload)
            assert "查不到" in reason and "没过 3" in reason and "『允许影片查不到』" in reason
            assert "allow_lost_hits" not in reason
        assert not fake.runs and load_state(tmp_path)["available"]["etag"] == "abc"

    @pytest.mark.parametrize(
        ("config", "payload"),
        [
            ({"auto_import": True}, {"allow_lost_hits": True}),
            ({}, {"import_now": True, "allow_lost_hits": True}),
            ({}, {"force": True}),
            ({"auto_import": True, "max_lost_hits": 5}, {}),
        ],
    )
    async def test_what_lets_a_dump_with_lost_films_through(self, tmp_path, fake, make, config, payload):
        await self._reject(fake, make, "lost")
        result = await make(**config).handle(R18ImportPayload(**payload))
        assert result.result is not None and result.result.status == "imported" and len(fake.runs) == 1
        assert load_state(tmp_path)["rejected"] is None

    async def test_allow_lost_hits_alone_is_not_a_request_to_import(self, tmp_path, fake, make):
        await self._reject(fake, make, "lost")
        result = await make().handle(R18ImportPayload(allow_lost_hits=True))
        assert result.result is not None and result.result.status == "update_available" and not fake.runs

    async def test_a_dump_with_too_few_rows_only_yields_to_force_or_the_setting(self, tmp_path, fake, make):
        await self._reject(fake, make, "rows")
        assert load_state(tmp_path)["rejected"]["max_row_drop_pct"] == 1.0
        for payload in (R18ImportPayload(), R18ImportPayload(import_now=True, allow_lost_hits=True)):
            reason = await self._skipped(make(auto_import=True), payload)
            assert "行数" in reason and "『行数减少上限 (%)』" in reason and "允许影片查不到" not in reason
        await self._skipped(make(auto_import=True, max_lost_hits=5), R18ImportPayload())
        assert not fake.runs

    @pytest.mark.parametrize(
        ("config", "payload"), [({}, {"force": True}), ({"auto_import": True, "max_row_drop_pct": 5.0}, {})]
    )
    async def test_what_lets_a_dump_with_too_few_rows_through(self, tmp_path, fake, make, config, payload):
        await self._reject(fake, make, "rows")
        result = await make(**config).handle(R18ImportPayload(**payload))
        assert result.result is not None and result.result.status == "imported" and len(fake.runs) == 1

    async def test_a_rejection_without_a_kind_counts_as_lost_films(self, tmp_path, fake, make):
        update_state(tmp_path, rejected={"etag": "abc", "reason": "旧记录"}, etag="older", last_check_at="x")
        assert "『允许影片查不到』" in await self._skipped(make(auto_import=True), R18ImportPayload())
        result = await make(auto_import=True).handle(R18ImportPayload(allow_lost_hits=True))
        assert result.result is not None and result.result.status == "imported"

    async def test_the_names_in_the_warnings_are_the_ones_on_screen(self):
        locales = Path(__file__).parents[2] / "web" / "src" / "i18n" / "locales" / "zh-CN"
        text = "".join((locales / name).read_text(encoding="utf-8") for name in ("settings.json", "tasks.json"))
        for label in (
            handler_module._ROW_DROP_LABEL,
            handler_module._IMPORT_NOW_LABEL,
            handler_module._ALLOW_LOST_LABEL,
        ):
            assert f'"label": "{label}"' in text

    async def test_a_new_dump_clears_the_rejection(self, tmp_path, fake, make):
        update_state(tmp_path, rejected={"etag": "older", "reason": "r"}, last_check_at="x")
        result = await make(auto_import=True).handle(R18ImportPayload())
        assert result.result is not None and result.result.status == "imported"
        assert load_state(tmp_path)["rejected"] is None

    async def test_other_failures_do_not_mark_the_dump_as_rejected(self, tmp_path, fake, make):
        fake.result = (False, "下载 dump 失败")
        await make(auto_import=True).handle(R18ImportPayload())
        assert "rejected" not in load_state(tmp_path)

    async def test_a_rejected_run_keeps_the_film_list_the_state_points_at(self, tmp_path, fake, monkeypatch):
        folder = tmp_path / "r18_affected"
        folder.mkdir()
        pointed = folder / "2025-12-30-1765000000001.json"
        write_text(pointed, "{}")
        update_state(tmp_path, affected={"file": f"r18_affected/{pointed.name}"}, last_check_at="x")
        monkeypatch.setattr(R18ImportHandler, "_compare", AsyncMock(return_value=AffectedReport()))
        fake.result, fake.rejected = (False, "查不到"), "查不到"
        cfg = R18Config(dsn=_DSN, download_url=_URL, auto_import=True, affected_keep=1)

        await R18ImportHandler(cfg, AsyncMock(), tmp_path, repo=AsyncMock()).handle(R18ImportPayload())

        assert pointed.exists() and len(list(folder.iterdir())) == 2

    async def test_force_with_a_new_dump_rotates_as_usual(self, fake, make):
        fake.live = {"etag": "older"}
        result = await make().handle(R18ImportPayload(force=True))
        assert fake.runs[0]["same_as_live"] is False and not result.warnings

    async def test_rolled_back_dump_needs_force(self, tmp_path, fake, make):
        update_state(tmp_path, skip_etag="abc", last_check_at="x")
        handler = make(auto_import=True)
        for payload in (R18ImportPayload(), R18ImportPayload(import_now=True)):
            result = await handler.handle(payload)
            assert result.result is not None and result.result.status == "skipped_version"
        assert not fake.runs and load_state(tmp_path)["late_retry"] is None
        forced = await handler.handle(R18ImportPayload(force=True))
        assert forced.result is not None and forced.result.status == "imported"
        assert load_state(tmp_path)["skip_etag"] is None

    async def test_overdue_dump_is_reported_and_rechecks_are_counted(self, tmp_path, fake, make):
        fake.remote = _meta(dump_date="2025-12-30")  # 9 天半前
        fake.live = {"etag": "abc"}
        handler = make(late_retry_hours=6, late_retry_max=2)
        due = (_NOW + timedelta(hours=6)).isoformat()
        seen = []
        for _ in range(3):
            result = await handler.handle(R18ImportPayload())
            assert result.result is not None and result.result.status == "remote_late"
            seen.append(result.result.next_check_at)
        assert seen == [due, due, None]
        state = load_state(tmp_path)
        assert state["remote_latest"] == "2025-12-30" and state["late_retry"]["count"] == 2

    async def test_a_skipped_version_is_not_rechecked_as_late(self, tmp_path, fake, make):
        fake.remote = _meta(dump_date="2025-12-23")
        update_state(tmp_path, skip_etag="abc", last_check_at="x")
        result = await make().handle(R18ImportPayload())
        assert result.result is not None and result.result.status == "skipped_version"
        assert result.result.next_check_at is None and load_state(tmp_path)["late_retry"] is None

    async def test_late_threshold_follows_the_setting(self, fake, make):
        fake.remote = _meta(dump_date="2026-01-06")  # 60 小时前
        fake.live = {"etag": "abc"}
        for hours, status in ((59, "remote_late"), (61, "unchanged")):
            result = await make(late_after_hours=hours).handle(R18ImportPayload())
            assert result.result is not None and result.result.status == status

    async def test_a_dump_a_week_old_is_not_overdue(self, fake, make):
        fake.remote = _meta(dump_date="2026-01-02")
        fake.live = {"etag": "abc"}
        result = await make().handle(R18ImportPayload())
        assert result.result is not None and result.result.status == "unchanged"

    async def test_import_failure_propagates_error(self, tmp_path, fake, make):
        fake.result = (False, "schema 校验失败")
        result = await make(auto_import=True).handle(R18ImportPayload())

        assert result.success is False and result.error == "schema 校验失败"
        state = load_state(tmp_path)
        assert state["last_status"] == "failed" and "etag" not in state and "last_success_at" not in state

    async def test_comparison_goes_into_the_result_and_the_list_file(self, tmp_path, fake, monkeypatch):
        report = AffectedReport(
            checked=4,
            unchanged=1,
            both_missing=1,
            changed=[{"metadata_id": 2, "number": "ABC-002", "fields": {}}],
            lost=[{"metadata_id": 3, "number": "ABC-003"}],
        )
        monkeypatch.setattr(R18ImportHandler, "_compare", AsyncMock(return_value=report))
        cfg = R18Config(dsn=_DSN, download_url=_URL, auto_import=True)
        handler = R18ImportHandler(cfg, AsyncMock(), tmp_path, repo=AsyncMock())

        result = await handler.handle(R18ImportPayload(allow_lost_hits=True))

        assert result.result is not None and fake.runs[0]["allow_lost_hits"] is True
        r = result.result
        assert (r.checked, r.changed, r.lost, r.both_missing) == (4, 1, 1, 1)
        assert r.unchanged + r.changed + r.newly + r.lost + r.both_missing == r.checked
        assert result.result.lost_numbers == ["ABC-003"] and result.warnings[0].count == 1
        assert result.result.affected_file is not None
        body = json.loads(read_text(tmp_path / result.result.affected_file))
        assert body["dump_date"] == "2026-01-06" and body["counts"]["changed"] == 1
        assert sum(body["counts"].values()) == body["checked"] == 4
        assert load_state(tmp_path)["affected"]["file"] == result.result.affected_file


class TestR18RollbackHandler:
    async def test_rollback_records_the_replaced_dump(self, tmp_path, monkeypatch):
        restored = {"etag": "old", "dump_date": "2025-12-30", "imported_at": _NOW}
        monkeypatch.setattr(
            "amane.handlers.r18_rollback.R18Importer.rollback",
            AsyncMock(return_value=RollbackOutcome(True, replaced={"etag": "new"}, restored=restored)),
        )
        update_state(tmp_path, etag="new", last_check_at="x")
        handler = R18RollbackHandler(R18Config(dsn=_DSN, download_url=_URL), AsyncMock(), tmp_path)

        result = await handler.handle(R18RollbackPayload())

        assert result.success and result.result is not None
        assert (result.result.dump_date, result.result.skipped_etag) == ("2025-12-30", "new")
        state = load_state(tmp_path)
        assert (state["etag"], state["skip_etag"], imported_at(tmp_path)) == ("old", "new", _NOW.isoformat())

    async def test_rollback_failure_leaves_the_state_alone(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            "amane.handlers.r18_rollback.R18Importer.rollback",
            AsyncMock(return_value=RollbackOutcome(False, "没有上一版可退回")),
        )
        handler = R18RollbackHandler(R18Config(dsn=_DSN, download_url=_URL), AsyncMock(), tmp_path)
        result = await handler.handle(R18RollbackPayload())
        assert result.success is False and result.error == "没有上一版可退回"
        assert not (tmp_path / "r18_import.json").exists()


class TestR18VersionRecords:
    async def test_import_keeps_the_replaced_version_and_rollback_swaps_them(self, tmp_path, fake, make, monkeypatch):
        """手工导入的库换下时记「不明」; 有记录的换下时记进 ``previous``; 退回时两份对调."""
        await make(auto_import=True).handle(R18ImportPayload())
        assert load_state(tmp_path)["previous"]["source"] == "unknown"
        fake.remote = _meta("def", "2026-01-07")
        await make(auto_import=True).handle(R18ImportPayload())
        state = load_state(tmp_path)
        assert state["etag"] == "def"
        assert (state["previous"]["etag"], state["previous"]["imported_at"]) == ("abc", _NOW.isoformat())

        monkeypatch.setattr(  # 两版库都没有记录表
            "amane.handlers.r18_rollback.R18Importer.rollback", AsyncMock(return_value=RollbackOutcome(True))
        )
        handler = R18RollbackHandler(R18Config(dsn=_DSN, download_url=_URL), AsyncMock(), tmp_path)
        result = await handler.handle(R18RollbackPayload())
        state = load_state(tmp_path)
        assert result.result is not None and result.result.skipped_etag == "def"
        assert (state["etag"], state["dump_date"], state["previous"]["etag"]) == ("abc", "2026-01-06", "def")
        assert (state["filename"], state["skip_etag"]) == ("r18dotdev_dump_2026-01-06.sql.gz", "def")
        await handler.handle(R18RollbackPayload())
        state = load_state(tmp_path)
        assert (state["etag"], state["previous"]["etag"], state["skip_etag"]) == ("def", "abc", "abc")

    async def test_rolling_back_to_and_from_an_unknown_version(self, tmp_path, fake, make, monkeypatch):
        await make(auto_import=True).handle(R18ImportPayload())  # 换下手工导入的库
        monkeypatch.setattr(
            "amane.handlers.r18_rollback.R18Importer.rollback", AsyncMock(return_value=RollbackOutcome(True))
        )
        handler = R18RollbackHandler(R18Config(dsn=_DSN, download_url=_URL), AsyncMock(), tmp_path)
        await handler.handle(R18RollbackPayload())
        state = load_state(tmp_path)
        assert (state["source"], state["etag"], state["filename"]) == ("unknown", None, None)
        assert imported_at(tmp_path) is None
        assert state["previous"]["etag"] == state["skip_etag"] == "abc"

        result = await handler.handle(R18RollbackPayload())  # 换下的是不明版本: 不留着 skip_etag
        state = load_state(tmp_path)
        assert result.result is not None and result.result.skipped_etag is None
        assert (state["etag"], state["skip_etag"], state["previous"]["source"]) == ("abc", None, "unknown")

    async def test_previous_record_is_untouched_when_nothing_is_kept(self, tmp_path, fake, make):
        update_state(tmp_path, previous={"etag": "older"}, last_check_at="x")
        await make(auto_import=True, keep_previous=False).handle(R18ImportPayload())
        assert load_state(tmp_path)["previous"] == {"etag": "older"}

    async def test_only_films_still_in_the_library_are_compared(self, tmp_path):
        library = _Library(
            [
                Metadata(id=1, number="ABC-001"),
                Metadata(id=2, number="ABC-002", discarded_at=_NOW),
                Metadata(id=3, number="ABC-003"),
            ]
        )
        handler = R18ImportHandler(R18Config(dsn=_DSN), AsyncMock(), tmp_path, repo=library)  # type: ignore[arg-type]
        films = await handler._library_films()
        assert [(f.metadata_id, f.number) for f in films] == [(1, "ABC-001"), (3, "ABC-003")]

    async def test_comparison_concurrency_follows_the_setting(self, tmp_path, monkeypatch):
        seen: list[int] = []

        async def compare(_old: Any, _new: Any, _films: Any, *, concurrency: int, progress: Any) -> AffectedReport:
            seen.append(concurrency)
            return AffectedReport()

        monkeypatch.setattr(
            "amane.handlers.r18_import.create_async_engine",
            lambda *_a, pool_size, **_k: seen.append(pool_size) or AsyncMock(),
        )
        monkeypatch.setattr("amane.handlers.r18_import.compare_libraries", compare)
        cfg = R18Config(dsn=_DSN, compare_concurrency=3)
        handler = R18ImportHandler(cfg, AsyncMock(), tmp_path, repo=_Library([]))  # type: ignore[arg-type]

        await handler._compare("r18dev", "r18dev_import_1")

        assert seen == [3, 3, 3]


class _Library:
    """只实现比对取片用到的几个方法的假库; ``discarded`` 按条目的弃置时刻过滤."""

    def __init__(self, films: list[Metadata]) -> None:
        self.films = {m.id or 0: m for m in films}

    async def list_metadata_ids(self, *, discarded: bool | None = None) -> list[int]:
        return [i for i, m in self.films.items() if discarded is None or (m.discarded_at is not None) is discarded]

    async def get_metadata_by_ids(self, ids: list[int]) -> list[Metadata]:
        return [self.films[i] for i in ids]

    async def list_metadata_by_numbers(self, numbers: list[str]) -> dict[str, list[Metadata]]:
        return {n: [m for m in self.films.values() if m.number == n] for n in numbers}

    async def bound_media_durations(self, ids: list[int]) -> dict[int, list[Any]]:
        return {}


# -- (fork) 库由外部程序导入 ----------------------------------------------------

_RECORD = {
    "instance_id": "external-importer",
    "etag": "e1",
    "filename": "dump.sql.gz",
    "dump_date": "2026-01-06",
    "imported_at": _NOW,
}


class _Sql(Exception):
    def __init__(self, sqlstate: str) -> None:
        self.sqlstate = sqlstate


class InsufficientPrivilegeError(Exception):
    sqlstate = "42501"


class _Outside:
    """假的只读读库与比对: 正式库与 ``_prev`` 都在, 比对结果可配."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.record: dict[str, Any] | None = dict(_RECORD)
        self.has_previous = True
        self.unreadable: Exception | None = None
        self.report = AffectedReport(checked=3, unchanged=2, changed=[{"number": "ABC-001"}])
        self.during_compare: Callable[[], None] = lambda: None
        self.compares: list[tuple[str, str, str]] = []
        self.indexed = 0
        outside = self

        async def read_record(_config: R18Config, _database: str) -> dict[str, Any] | None:
            return None if outside.record is None else dict(outside.record)

        async def database_exists(_config: R18Config, name: str) -> bool:
            assert name == "r18dev_prev"
            return outside.has_previous

        async def check_readable(_config: R18Config, _database: str) -> None:
            if outside.unreadable is not None:
                raise outside.unreadable

        async def compare(
            _self: Any, old_db: str, new_db: str, *, url: Callable[[str], str] | None = None
        ) -> AffectedReport:
            assert url is not None
            outside.compares.append((old_db, new_db, url(old_db)))
            outside.during_compare()
            return outside.report

        async def ensure(_self: Any) -> list[str]:
            outside.indexed += 1
            return []

        for name, method in (
            ("read_record", read_record),
            ("database_exists", database_exists),
            ("check_readable", check_readable),
        ):
            monkeypatch.setattr(f"amane.crawlers.r18dev.external.{name}", method)
        monkeypatch.setattr(R18ImportHandler, "_compare", compare)
        monkeypatch.setattr("amane.handlers.r18_import.R18Importer.ensure_indexes", ensure)


@pytest.fixture
def outside(monkeypatch: pytest.MonkeyPatch) -> _Outside:
    return _Outside(monkeypatch)


def _external_handler(tmp_path: Path, **config: Any) -> R18ImportHandler:
    cfg = R18Config(**{"dsn": _DSN, **config})
    handler = R18ImportHandler(cfg, AsyncMock(), tmp_path, repo=_Library([]))  # type: ignore[arg-type]
    handler.now = lambda: _NOW
    handler.sleep = AsyncMock()
    handler._followups = lambda: ["preview"]  # type: ignore[method-assign, return-value, list-item]
    return handler


class TestR18ExternalImport:
    async def test_own_record_is_still_no_url(self, tmp_path, outside):
        write_text(tmp_path / "r18_instance_id", "external-importer")
        result = await _external_handler(tmp_path).handle(R18ImportPayload())
        assert result.result is not None and result.result.status == "no_url"
        assert not outside.compares and "external" not in load_state(tmp_path)

    async def test_check_compares_with_the_previous_database(self, tmp_path, outside):
        result = await _external_handler(tmp_path).handle(R18ImportPayload())

        assert result.success and result.result is not None and not result.warnings
        outcome = result.result
        assert (outcome.status, outcome.imported, outcome.etag) == ("external_checked", False, "e1")
        assert (outcome.checked, outcome.unchanged, outcome.changed, outcome.lost) == (3, 2, 1, 0)
        assert outcome.affected_file is not None and (tmp_path / outcome.affected_file).is_file()
        [(old, new, url)] = outside.compares
        assert (old, new) == ("r18dev_prev", "r18dev") and "r18dev_readonly" in url and outside.indexed == 1
        state = load_state(tmp_path)
        assert state["external"] == {
            "seen": import_key("e1", _NOW, "dump.sql.gz"),
            "etag": "e1",
            "dump_date": "2026-01-06",
            "imported_at": _NOW.isoformat(),
            "checked_at": _NOW.isoformat(timespec="seconds"),
            "checked": True,
            "lost": 0,
            "lost_numbers": [],
            "limit": 0,
            "over_limit": False,
        }
        assert state["affected"]["file"] == outcome.affected_file
        assert result.followups == ["preview"]

    async def test_a_checked_import_is_skipped_unless_forced(self, tmp_path, outside):
        handler = _external_handler(tmp_path)
        await handler.handle(R18ImportPayload())

        again = await handler.handle(R18ImportPayload())
        assert again.result is not None and again.result.status == "external_unchanged"
        assert [w.step for w in again.warnings] == ["已跳过"] and len(outside.compares) == 1

        forced = await handler.handle(R18ImportPayload(force=True))
        assert forced.result is not None and forced.result.status == "external_checked"
        assert len(outside.compares) == 2

    async def test_without_a_previous_database_only_the_version_is_recorded(self, tmp_path, outside):
        outside.has_previous = False
        result = await _external_handler(tmp_path).handle(R18ImportPayload())

        assert result.success and result.result is not None and result.result.status == "external_first"
        assert [w.step for w in result.warnings] == ["已跳过"] and not outside.compares
        external = load_state(tmp_path)["external"]
        assert external["checked"] is False and external["seen"] == import_key("e1", _NOW, "dump.sql.gz")

    async def test_unreadable_previous_database_fails_with_the_grants_to_add(self, tmp_path, outside):
        outside.unreadable = InsufficientPrivilegeError("permission denied for table derived_video")
        result = await _external_handler(tmp_path, read_password="s3cret").handle(R18ImportPayload())

        assert result.success is False and result.error is not None
        assert "读不了 r18dev_prev（InsufficientPrivilegeError）" in result.error
        assert 'GRANT CONNECT ON DATABASE "r18dev_prev" TO r18dev_readonly' in result.error
        assert "GRANT SELECT ON ALL TABLES IN SCHEMA public TO r18dev_readonly" in result.error
        assert "s3cret" not in result.error and "external" not in load_state(tmp_path)
        assert network_reason(result.error) is None and load_state(tmp_path)["last_status"] == "failed"

    @pytest.mark.parametrize("step", ["record", "exists", "previous"])
    @pytest.mark.parametrize(
        ("error", "expected", "retried", "grant"),
        [
            (_Sql("28P01"), "只读账号登录不了", False, False),
            (ConnectionRefusedError(), "连不上", True, False),
            (_Sql("57P01"), "连不上", True, False),
            (_Sql("42501"), "", False, True),
            (_Sql("42703"), "", False, False),
        ],
        ids=["auth", "refused", "shutdown", "denied", "other"],
    )
    async def test_the_failure_text_follows_the_cause(
        self, tmp_path, outside, monkeypatch, step, error, expected, retried, grant
    ):
        target = {"record": "read_record", "exists": "database_exists", "previous": "check_readable"}[step]
        monkeypatch.setattr(r18_external, target, AsyncMock(side_effect=error))

        result = await _external_handler(tmp_path).handle(R18ImportPayload())

        assert result.success is False and result.error is not None and expected in result.error
        assert (network_reason(result.error) is not None) is retried
        assert ("GRANT" in result.error) is grant
        named = "r18dev_prev" if step == "previous" else "正式库 r18dev"
        assert named in result.error and ("r18dev_prev" in result.error) is (step == "previous")
        assert "external" not in load_state(tmp_path)

    async def test_a_missing_table_in_the_previous_database_asks_for_grants(self, tmp_path, outside):
        outside.unreadable = _Sql("42P01")
        result = await _external_handler(tmp_path).handle(R18ImportPayload())
        assert result.error is not None and "GRANT USAGE ON SCHEMA public" in result.error

    async def test_a_swap_before_the_first_version_is_recorded(self, tmp_path, outside, monkeypatch):
        outside.has_previous = False

        async def exists(_config: R18Config, _name: str) -> bool:
            outside.record = {**_RECORD, "etag": "e2"}
            return False

        monkeypatch.setattr(r18_external, "database_exists", exists)
        result = await _external_handler(tmp_path).handle(R18ImportPayload())

        assert result.success is False and result.error is not None and "又换了一次库" in result.error
        assert "external" not in load_state(tmp_path)

    @pytest.mark.parametrize("swapped", [True, False])
    async def test_a_broken_comparison_waits_before_telling_why(self, tmp_path, outside, swapped):
        waits: list[float] = []

        def break_connection() -> None:
            raise ConnectionResetError

        async def sleep(seconds: float) -> None:
            waits.append(seconds)
            if swapped:  # 记录过一会儿才换成新的
                outside.record = {**_RECORD, "etag": "e2"}

        outside.during_compare = break_connection
        handler = _external_handler(tmp_path, connect_timeout=1)
        handler.sleep = sleep

        result = await handler.handle(R18ImportPayload())

        assert result.success is False and result.error is not None and waits == [3]
        if swapped:
            assert "又换了一次库" in result.error and network_reason(result.error) is None
        else:
            assert "比对中途连接断开（ConnectionResetError），这次没核对" in result.error
            assert network_reason(result.error) is not None
        assert "external" not in load_state(tmp_path) and load_state(tmp_path)["last_status"] == "failed"

    async def test_rollback_is_refused_when_the_record_cannot_be_read(self, tmp_path, outside, monkeypatch):
        rollback = AsyncMock()
        monkeypatch.setattr("amane.handlers.r18_rollback.R18Importer.rollback", rollback)
        monkeypatch.setattr(r18_external, "read_record", AsyncMock(side_effect=ConnectionRefusedError()))
        handler = R18RollbackHandler(R18Config(dsn=_DSN), AsyncMock(), tmp_path)

        result = await handler.handle(R18RollbackPayload())

        assert result.success is False and result.error is not None and "没有退回" in result.error
        rollback.assert_not_awaited()

    async def test_only_the_read_only_comparison_limits_the_connect_time(self, tmp_path, monkeypatch):
        seen: list[Any] = []

        async def compare(*_args: Any, **_kwargs: Any) -> AffectedReport:
            return AffectedReport()

        monkeypatch.setattr(
            "amane.handlers.r18_import.create_async_engine",
            lambda *_a, **kwargs: seen.append(kwargs.get("connect_args")) or AsyncMock(),
        )
        monkeypatch.setattr("amane.handlers.r18_import.compare_libraries", compare)
        cfg = R18Config(dsn=_DSN, connect_timeout=7)
        handler = R18ImportHandler(cfg, AsyncMock(), tmp_path, repo=_Library([]))  # type: ignore[arg-type]

        await handler._compare("r18dev", "r18dev_import_1")
        await handler._compare("r18dev_prev", "r18dev", url=cfg.admin_url)

        assert seen == [None, None, {"timeout": 7}, {"timeout": 7}]

    async def test_too_many_lost_films_is_a_warning_with_the_way_back(self, tmp_path, outside):
        outside.report = AffectedReport(checked=2, lost=[{"number": "ABC-001"}, {"number": "ABC-002"}])
        result = await _external_handler(tmp_path, max_lost_hits=1).handle(R18ImportPayload())

        assert result.success
        [warning] = result.warnings
        assert warning.step == "外部导入后本库影片查不到的超过门槛（2 > 1）" and warning.count == 2
        assert "ABC-001, ABC-002" in warning.reason
        assert "把 r18dev_prev 换回 r18dev，并让导入端跳过 ETag e1 这一份" in warning.reason
        external = load_state(tmp_path)["external"]
        assert (external["lost"], external["over_limit"]) == (2, True)

    async def test_lost_films_within_the_limit(self, tmp_path, outside):
        outside.report = AffectedReport(checked=1, lost=[{"number": "ABC-001"}])
        result = await _external_handler(tmp_path, max_lost_hits=1).handle(R18ImportPayload())
        assert [w.step for w in result.warnings] == ["本库影片在新数据包里查不到"]
        assert load_state(tmp_path)["external"]["over_limit"] is False

    @pytest.mark.parametrize("broken", [False, True], ids=["finished", "disconnected"])
    async def test_a_swap_during_the_comparison_voids_the_result(self, tmp_path, outside, broken):
        def swap() -> None:
            outside.record = {**_RECORD, "etag": "e2"}
            if broken:
                raise ConnectionResetError

        outside.during_compare = swap
        result = await _external_handler(tmp_path).handle(R18ImportPayload())

        assert result.success is False and result.error is not None and "又换了一次库" in result.error
        state = load_state(tmp_path)
        assert "external" not in state and "affected" not in state
        assert not (tmp_path / "r18_affected").exists()

    async def test_rollback_is_left_to_the_importer(self, tmp_path, outside, monkeypatch):
        rollback = AsyncMock()
        monkeypatch.setattr("amane.handlers.r18_rollback.R18Importer.rollback", rollback)
        handler = R18RollbackHandler(R18Config(dsn=_DSN), AsyncMock(), tmp_path)

        result = await handler.handle(R18RollbackPayload())

        assert result.success is False and result.error is not None
        assert "外部程序导入（external-importer）" in result.error
        assert "在导入端做：把 r18dev_prev 换回 r18dev，并让导入端跳过 ETag e1" in result.error
        rollback.assert_not_awaited()


class _Engine:
    """只读读库用的假引擎: 每条查询返回同一行, 或抛给定的异常."""

    def __init__(self, row: dict[str, Any] | None = None, error: Exception | None = None) -> None:
        self.row, self.error, self.disposed = row, error, False

    def connect(self) -> Any:
        engine = self

        class _Connection:
            async def __aenter__(self) -> Any:
                return self

            async def __aexit__(self, *_exc: Any) -> None:
                return None

            async def execute(self, *_args: Any) -> Any:
                if engine.error is not None:
                    raise engine.error
                return SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: engine.row))

        return _Connection()

    async def dispose(self) -> None:
        self.disposed = True


@pytest.mark.parametrize(
    ("row", "error", "expected"),
    [
        ({"etag": "e1"}, None, {"etag": "e1"}),
        (None, None, None),
        (None, _Sql("42P01"), None),
        (None, _Sql("3D000"), None),
    ],
)
async def test_reading_the_import_record(monkeypatch, row, error, expected):
    engine = _Engine(row, error)
    urls: list[str] = []
    monkeypatch.setattr(r18_external, "create_async_engine", lambda url, **_k: urls.append(url) or engine)

    assert await r18_external.read_record(R18Config(dsn=_DSN), "r18dev_prev") == expected
    assert urls[0].endswith("/r18dev_prev") and "r18dev_readonly" in urls[0] and engine.disposed


async def test_a_record_that_may_not_be_read_is_not_absent(monkeypatch):
    monkeypatch.setattr(r18_external, "create_async_engine", lambda *_a, **_k: _Engine(error=_Sql("42501")))
    with pytest.raises(_Sql):
        await r18_external.read_record(R18Config(dsn=_DSN), "r18dev")


async def test_read_url_can_point_at_another_database():
    cfg = R18Config(dsn=_DSN, read_user="reader")
    assert cfg.read_url().endswith("/r18dev")
    assert cfg.read_url(database="r18dev_prev") == "postgresql+asyncpg://reader:r18dev_readonly@h/r18dev_prev"
