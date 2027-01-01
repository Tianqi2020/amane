"""R18ImportHandler / R18RollbackHandler 测试: 结局判定与状态持久化.

真实导入 (psql/PG) 不在单测覆盖: 这里换掉 R18Importer 的联网与库操作, 验证 handler 的编排与状态管理.
"""

import json
import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from amane.config import R18Config
from amane.crawlers.r18dev import RemoteMeta
from amane.crawlers.r18dev.affected import AffectedReport
from amane.crawlers.r18dev.importer import RollbackOutcome
from amane.crawlers.r18dev_version import imported_at, load_state, update_state
from amane.db.models import Metadata
from amane.handlers import R18ImportHandler, R18ImportPayload, R18RollbackHandler, R18RollbackPayload
from amane.handlers import r18_import as handler_module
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
        handler = R18RollbackHandler(R18Config(dsn=_DSN), AsyncMock(), tmp_path)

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
        handler = R18RollbackHandler(R18Config(dsn=_DSN), AsyncMock(), tmp_path)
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
        handler = R18RollbackHandler(R18Config(dsn=_DSN), AsyncMock(), tmp_path)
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
        handler = R18RollbackHandler(R18Config(dsn=_DSN), AsyncMock(), tmp_path)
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
