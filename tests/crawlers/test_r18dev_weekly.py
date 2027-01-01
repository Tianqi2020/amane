"""(fork) r18dev 每周更新: 取包、核对、换库 / 退回、残留清理、导入记录表、本库影片比对、调度表. 全部用假对象, 不连库不联网."""

import hashlib
import os
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from amane.config import R18Config
from amane.crawlers import r18dev_version
from amane.crawlers.r18dev import R18Importer, RemoteMeta
from amane.crawlers.r18dev import affected as affected_module
from amane.crawlers.r18dev import importer as importer_module
from amane.crawlers.r18dev.affected import AffectedReport, LibraryFilm, compare_libraries, field_changes
from amane.crawlers.r18dev.models import R18Named, R18Video, R18VideoDetail
from amane.enums import TaskType
from amane.net.errors import RequestError
from amane.scheduler.worker import DEFAULT_TYPE_CONCURRENCY, MUTUALLY_EXCLUSIVE_TYPES
from amane.transient import NETWORK_RETRY_TYPES

_DSN = "postgresql://admin:FAKE-PW@localhost:5432"
_BUCKET = "https://bucket.test/?list-type=2&prefix=dumps/"


def _listing(*keys: str, token: str | None = None) -> str:
    body = "".join(f"<Contents><Key>{key}</Key></Contents>" for key in keys)
    if token:
        body += f"<NextContinuationToken>{token}</NextContinuationToken>"
    return f'<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">{body}</ListBucketResult>'


def _client(*responses: Any) -> MagicMock:
    client = MagicMock()
    client.request = AsyncMock(side_effect=list(responses))
    return client


def _head(**headers: str) -> SimpleNamespace:
    return SimpleNamespace(headers=headers)


_FILE_HEAD = _head(**{"content-length": "10", "etag": '"e"', "last-modified": "Tue, 06 Jan 2026 03:03:00 GMT"})


# -- 取远端信息 ------------------------------------------------------------


@pytest.mark.asyncio
async def test_entry_is_asked_with_the_program_user_agent() -> None:
    target = "https://files.test/dumps/r18dotdev_dump_2026-01-06.sql.gz"
    client = _client(_head(Location=target), _FILE_HEAD)
    meta = await R18Importer(R18Config(download_url="https://x.test/dumps/latest"), client).fetch_remote_meta()

    assert meta is not None and (meta.file_url, meta.source, meta.dump_date) == (target, "entry", "2026-01-06")
    assert meta.last_modified == "Tue, 06 Jan 2026 03:03:00 GMT"
    ua = importer_module.PROGRAM_UA
    assert ua.startswith("amane") and "@" not in ua and "http" not in ua
    for call in client.request.await_args_list:
        assert call.kwargs["headers"] == {"User-Agent": ua} and "access" not in call.kwargs


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", [RequestError("403 challenge"), _head()], ids=["error", "no_redirect"])
async def test_challenged_entry_falls_back_to_the_newest_dump_in_the_bucket(entry: Any) -> None:
    listing = SimpleNamespace(text=_listing("dumps/r18dotdev_dump_2025-12-30.sql.gz", "dumps/readme.txt", token="t"))
    second = SimpleNamespace(
        text=_listing("dumps/r18dotdev_dump_2026-01-06.sql.gz", "dumps/r18dotdev_dump_2025-12-23.sql.gz")
    )
    client = _client(entry, listing, second, _FILE_HEAD)
    config = R18Config(download_url="https://x.test/dumps/latest", bucket_list_url=_BUCKET)

    meta = await R18Importer(config, client).fetch_remote_meta()

    assert meta is not None and meta.source == "bucket"
    assert meta.file_url == "https://bucket.test/dumps/r18dotdev_dump_2026-01-06.sql.gz"
    assert "continuation-token=t" in client.request.await_args_list[2].args[1]


@pytest.mark.asyncio
async def test_empty_bucket_setting_disables_the_fallback() -> None:
    client = _client(RequestError("403"))
    config = R18Config(download_url="https://x.test/dumps/latest", bucket_list_url="")
    assert await R18Importer(config, client).fetch_remote_meta() is None
    assert client.request.await_count == 1


@pytest.mark.asyncio
async def test_a_direct_file_address_is_used_as_is() -> None:
    url = "https://files.test/r18.sql.gz"
    meta = await R18Importer(R18Config(download_url=url), _client(_head(), _FILE_HEAD)).fetch_remote_meta()
    assert meta is not None and meta.file_url == url and meta.dump_date == "2026-01-06"  # 用 Last-Modified


def test_old_state_files_still_load() -> None:
    meta = RemoteMeta(filename="a.gz", size=1, etag="e", file_url="https://x/a.gz")
    assert (meta.dump_date, meta.last_modified, meta.source) == (None, None, "entry")


# -- 校验值 ----------------------------------------------------------------


def test_multipart_etag_matches_the_s3_rule(tmp_path: Path) -> None:
    data = os.urandom(2500)
    path = tmp_path / "a"
    path.write_bytes(data)
    parts = b"".join(hashlib.md5(data[i : i + 1000]).digest() for i in range(0, 2500, 1000))
    assert importer_module.multipart_etag(path, 1000) == f"{hashlib.md5(parts).hexdigest()}-3"
    path.write_bytes(data[:2000])  # 整段整除时不多出一个空段
    assert importer_module.multipart_etag(path, 1000).endswith("-2")
    assert importer_module.file_md5(path) == hashlib.md5(data[:2000]).hexdigest()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("make_etag", "ok"),
    [
        (lambda data: hashlib.md5(hashlib.md5(data).digest()).hexdigest() + "-1", True),
        (lambda data: hashlib.md5(data).hexdigest(), True),
        (lambda data: "0" * 32 + "-1", False),
        (lambda data: "0" * 32, False),
        (lambda data: "0" * 32 + "-9", False),  # 没有哪个段长对得上段数
        (lambda data: "not-an-md5", True),  # 没法核对只告警
        (lambda data: None, True),
    ],
)
async def test_downloaded_file_is_checked_against_the_etag(tmp_path: Path, make_etag: Any, ok: bool) -> None:
    path = tmp_path / "a.gz"
    path.write_bytes(b"dump-bytes")
    error = await R18Importer(R18Config(), MagicMock())._verify_checksum(path, make_etag(b"dump-bytes"))
    assert (error is None) is ok


# -- 换库 / 退回 / 清理 (假服务器: 一组库名) ---------------------------------


class _Server:
    def __init__(self, *databases: str) -> None:
        self.databases = set(databases)
        self.busy: set[str] = set()
        self.fail_rename: set[str] = set()
        self.statements: list[str] = []
        self.locked_elsewhere = False  # 别的 worker 持着导入 / 退回锁

    def connect(self) -> _Server:
        return self

    async def __aenter__(self) -> _Server:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def execute(self, statement: object, _params: object = None) -> MagicMock:
        self.statements.append(str(statement))
        result = MagicMock()
        if "pg_try_advisory_lock" in str(statement):
            result.scalar.return_value = not self.locked_elsewhere
        return result

    async def dispose(self) -> None:
        return None


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Server:
    fake = _Server("r18dev")
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))

    async def exists(_conn: object, name: str) -> bool:
        return name in fake.databases

    async def create(_conn: object, name: str) -> None:
        fake.databases.add(name)

    async def drop(_conn: object, name: str) -> None:
        fake.databases.discard(name)

    async def rename(_conn: object, old: str, new: str) -> None:
        if old in fake.fail_rename:
            raise RuntimeError("rename failed")
        assert old in fake.databases and new not in fake.databases, (old, new)
        fake.databases.remove(old)
        fake.databases.add(new)

    async def listing(_conn: object) -> list[str]:
        return sorted(fake.databases)

    async def connections(_conn: object, name: str) -> int:
        return 1 if name in fake.busy else 0

    for name, replacement in (
        ("_db_exists", exists),
        ("_create_db", create),
        ("_drop_db", drop),
        ("_rename_db", rename),
        ("_list_databases", listing),
        ("_connection_count", connections),
    ):
        monkeypatch.setattr(importer_module, name, replacement)
    monkeypatch.setattr(importer_module, "create_async_engine", lambda *_a, **_k: fake)
    return fake


def _importer(monkeypatch: pytest.MonkeyPatch, **config: Any) -> R18Importer:
    async def download(_url: str, target: Path, **_: object) -> bool:
        target.write_bytes(b"dump-bytes")
        return True

    web = MagicMock()
    web.download = download
    importer = R18Importer(R18Config(dsn=_DSN, download_url="https://x.test/latest", **config), web)
    monkeypatch.setattr(importer_module, "_gunzip", lambda _src, dst: dst.write_text("select 1;"))
    monkeypatch.setattr(importer, "_temp_db_name", AsyncMock(return_value="r18dev_import_42"))
    for name, value in (("_psql_import", None), ("_validate", (True, "")), ("_ensure_indexes", [])):
        monkeypatch.setattr(importer, name, AsyncMock(return_value=value))
    monkeypatch.setattr(importer, "_ensure_readonly_role", AsyncMock())
    monkeypatch.setattr(importer, "_count_rows", AsyncMock(return_value={}))
    return importer


_REMOTE = RemoteMeta(filename="d.sql.gz", size=10, etag=None, file_url="https://x.test/d.sql.gz")


def _report(*lost: str) -> AffectedReport:
    return AffectedReport(checked=10, unchanged=10 - len(lost), lost=[{"number": n} for n in lost])


@pytest.mark.asyncio
async def test_the_previous_version_is_kept_and_older_ones_dropped(monkeypatch, server: _Server) -> None:
    server.databases.add("r18dev_prev")
    ok, error, _ = await _importer(monkeypatch).run(meta=_REMOTE)
    assert ok, error
    assert server.databases == {"r18dev", "r18dev_prev"}


@pytest.mark.asyncio
async def test_without_keep_previous_only_the_live_database_remains(monkeypatch, server: _Server) -> None:
    ok, error, _ = await _importer(monkeypatch, keep_previous=False).run(meta=_REMOTE)
    assert ok, error
    assert server.databases == {"r18dev"}


@pytest.mark.asyncio
async def test_failed_swap_restores_the_live_name(monkeypatch, server: _Server) -> None:
    server.fail_rename.add("r18dev_import_42")
    ok, _, _ = await _importer(monkeypatch).run(meta=_REMOTE)
    assert not ok and server.databases == {"r18dev"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("after", "ok"), [(990, True), (989, False)])
async def test_row_drop_threshold(monkeypatch, server: _Server, after: int, ok: bool) -> None:
    importer = _importer(monkeypatch, max_row_drop_pct=1.0)
    monkeypatch.setattr(
        importer, "_count_rows", AsyncMock(side_effect=[{"derived_video": 1000}, {"derived_video": after}])
    )
    success, error, _ = await importer.run(meta=_REMOTE)
    assert success is ok, error
    if not ok:
        assert "1000" in error and str(after) in error and server.databases == {"r18dev"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("max_lost", "allow", "ok"), [(0, False, False), (1, False, False), (2, False, True), (0, True, True)]
)
async def test_lost_films_threshold(monkeypatch, server: _Server, max_lost: int, allow: bool, ok: bool) -> None:
    compare = AsyncMock(return_value=_report("ABC-001", "ABC-002"))
    success, error, _ = await _importer(monkeypatch, max_lost_hits=max_lost).run(
        meta=_REMOTE, compare=compare, allow_lost_hits=allow
    )
    assert success is ok, error
    compare.assert_awaited_once_with("r18dev", "r18dev_import_42")
    if not ok:
        assert "ABC-001" in error and "核对 10 部" in error and server.databases == {"r18dev"}


@pytest.mark.asyncio
async def test_first_import_has_nothing_to_compare_with(monkeypatch, server: _Server) -> None:
    server.databases.clear()
    compare = AsyncMock()
    ok, error, _ = await _importer(monkeypatch).run(meta=_REMOTE, compare=compare)
    assert ok, error
    compare.assert_not_awaited()


@pytest.mark.asyncio
async def test_checksum_mismatch_rejects_before_anything_is_created(monkeypatch, server: _Server) -> None:
    ok, error, _ = await _importer(monkeypatch).run(meta=_REMOTE._replace(etag="0" * 32))
    assert not ok and "校验值" in error and server.databases == {"r18dev"}


@pytest.mark.asyncio
async def test_meta_table_is_written_before_the_swap(monkeypatch, server: _Server) -> None:
    ok, error, _ = await _importer(monkeypatch).run(meta=_REMOTE, instance_id="me")
    assert ok, error
    created = [s for s in server.statements if "amane_import_meta" in s]
    assert [s.split()[0] for s in created] == ["DROP", "CREATE", "INSERT"]


@pytest.mark.asyncio
async def test_rolling_back_twice_returns_to_where_it_was(monkeypatch, server: _Server) -> None:
    server.databases.add("r18dev_prev")
    importer = _importer(monkeypatch)
    versions = {"r18dev": "new", "r18dev_prev": "old"}
    rename = importer_module._rename_db

    async def tracked(conn: Any, old: str, new: str) -> None:
        await rename(conn, old, new)
        versions[new] = versions.pop(old)

    monkeypatch.setattr(importer_module, "_rename_db", tracked)
    monkeypatch.setattr(
        importer, "read_meta", AsyncMock(side_effect=lambda db=None: {"etag": versions[db or "r18dev"]})
    )

    first = await importer.rollback()
    assert first.success and first.replaced == {"etag": "new"} and versions == {"r18dev": "old", "r18dev_prev": "new"}
    second = await importer.rollback()
    assert second.replaced == {"etag": "old"} and versions == {"r18dev": "new", "r18dev_prev": "old"}
    assert server.databases == {"r18dev", "r18dev_prev"}


@pytest.mark.asyncio
async def test_rollback_without_a_previous_version_fails(monkeypatch, server: _Server) -> None:
    outcome = await _importer(monkeypatch).rollback()
    assert not outcome.success and "没有上一版" in outcome.error and server.databases == {"r18dev"}


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["live", "prev", "rb"])
async def test_a_failed_rollback_step_restores_every_name(monkeypatch, server: _Server, step: str) -> None:
    server.databases.add("r18dev_prev")
    rename = importer_module._rename_db
    failed: list[str] = []

    async def flaky(conn: Any, old: str, new: str) -> None:
        kind = "rb" if "_rb_" in old else "prev" if old.endswith("_prev") else "live"
        if kind == step and (step == "live" or not failed):  # 第一步会重试: 一直失败
            failed.append(old)
            raise RuntimeError("rename failed")
        await rename(conn, old, new)

    monkeypatch.setattr(importer_module, "_rename_db", flaky)
    importer = _importer(monkeypatch)
    importer._sleep = AsyncMock()
    outcome = await importer.rollback()
    assert not outcome.success and server.databases == {"r18dev", "r18dev_prev"}


@pytest.mark.asyncio
async def test_leftovers_of_killed_runs_are_removed(monkeypatch, server: _Server, tmp_path: Path) -> None:
    # 手工起名的 ``_old_`` 不是本程序的格式
    busy = "r18dev_import_1767000000007"
    kept = {"r18dev", "r18dev_prev", "r18dev_old_20261201", "r18dev_import_20261201", "other_import_1", busy}
    server.databases |= kept | {
        "r18dev_import_1767000000001",
        "r18dev_old_1767000000002",
        "r18dev_rb_1767000000003",
    }
    server.busy.add(busy)  # 另一个实例正在导入
    old, fresh = tmp_path / "amane-r18-import-old", tmp_path / "amane-r18-import-new"
    old.mkdir()
    fresh.mkdir()
    long_ago = time.time() - 13 * 3600
    os.utime(old, (long_ago, long_ago))

    await _importer(monkeypatch, stale_temp_hours=24)._clean_leftovers(server)
    assert old.exists()  # 时限按设置
    await _importer(monkeypatch)._clean_leftovers(server)

    assert server.databases == kept
    assert not old.exists() and fresh.exists()


@pytest.mark.asyncio
async def test_what_may_be_the_only_previous_version_is_not_cleaned(monkeypatch, server: _Server) -> None:
    kept = {"r18dev_old_1767000000000", "r18dev_rb_1767000000001"}
    server.databases |= kept | {"r18dev_import_1767000000002"}  # 没有 _prev
    await _importer(monkeypatch)._clean_leftovers(server)
    assert server.databases == kept | {"r18dev"}


@pytest.mark.asyncio
async def test_leftovers_are_kept_when_the_live_database_is_gone(monkeypatch, server: _Server) -> None:
    server.databases = {"r18dev_old_1"}
    await _importer(monkeypatch)._clean_leftovers(server)
    assert server.databases == {"r18dev_old_1"}


# -- 导入记录表的读取与回退 --------------------------------------------------


class _Session:
    def __init__(self, row: dict[str, Any] | None) -> None:
        self.row = row

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def execute(self, statement: object) -> MagicMock:
        result = MagicMock()
        if "pg_database" in str(statement):
            result.all.return_value = [(7,)]
        elif self.row is None:
            raise RuntimeError("relation does not exist")
        else:
            result.mappings.return_value.first.return_value = self.row
        return result


def _database(row: dict[str, Any] | None) -> Any:
    db = MagicMock()
    db.session = lambda: _Session(row)
    return db


@pytest.mark.asyncio
async def test_version_comes_from_the_database_table(tmp_path: Path) -> None:
    stamp = datetime(2026, 1, 6, 9, tzinfo=UTC)
    row = {"imported_at": stamp, "etag": "db", "dump_date": "2026-01-06", "filename": "f", "instance_id": "i"}
    r18dev_version.update_state(tmp_path, etag="file")
    version = await r18dev_version.mirror_version(_database(row), tmp_path)
    assert (version.basis, version.imported_at, version.etag) == ("db_meta", stamp, "db")
    assert (version.dump_date, version.filename, version.instance_id, version.fingerprint) == (
        "2026-01-06",
        "f",
        "i",
        7,
    )


@pytest.mark.asyncio
async def test_version_falls_back_to_the_state_file_without_the_table(tmp_path: Path) -> None:
    r18dev_version.update_state(tmp_path, etag="file", imported_at="2026-01-01T00:00:00+00:00", dump_date="2025-12-30")
    version = await r18dev_version.mirror_version(_database(None), tmp_path)
    assert (version.basis, version.etag, version.dump_date) == ("state_file", "file", "2025-12-30")


def test_instance_id_is_created_once(tmp_path: Path) -> None:
    assert r18dev_version.read_instance_id(tmp_path) is None
    first = r18dev_version.instance_id(tmp_path)
    assert r18dev_version.instance_id(tmp_path) == first and str(tmp_path) not in first


# -- 本库影片比对 ------------------------------------------------------------


def _detail(title: str, categories: tuple[int, ...] = (1, 2)) -> R18VideoDetail:
    return R18VideoDetail(
        video=R18Video(content_id="abc00001", title_ja=title), categories=[R18Named(id=i) for i in categories]
    )


def test_changes_are_listed_per_key_and_list_order_is_ignored() -> None:
    assert field_changes(_detail("a"), _detail("a", (2, 1))) == {}
    changes = field_changes(_detail("a"), _detail("b", (1, 3)))
    assert set(changes) == {"video.title_ja", "categories"}
    assert changes["video.title_ja"] == {"before": "a", "after": "b"}


@pytest.mark.asyncio
async def test_films_are_sorted_into_four_groups(monkeypatch: pytest.MonkeyPatch) -> None:
    old = {"SAME": _detail("a"), "DIFF": _detail("a"), "LOST": _detail("a")}
    new = {"SAME": _detail("a"), "DIFF": _detail("b"), "NEW": _detail("a")}
    sessions = iter([old, new])
    monkeypatch.setattr(affected_module, "async_sessionmaker", lambda *_a, **_k: next(sessions))

    async def lookup(source: dict[str, R18VideoDetail], film: LibraryFilm) -> R18VideoDetail | None:
        return source.get(film.number)

    monkeypatch.setattr(affected_module, "_lookup", lookup)
    films = [LibraryFilm(i, n) for i, n in enumerate(["SAME", "DIFF", "LOST", "NEW", "NONE"])]
    report = await compare_libraries(MagicMock(), MagicMock(), films, concurrency=2)

    assert (report.checked, report.unchanged, report.both_missing, report.found) == (5, 1, 1, 2)
    assert [c["number"] for c in report.changed] == ["DIFF"] and report.lost_numbers == ["LOST"]
    assert [c["number"] for c in report.newly] == ["NEW"]


@pytest.mark.asyncio
async def test_a_query_error_fails_the_whole_comparison(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(affected_module, "async_sessionmaker", lambda *_a, **_k: None)
    monkeypatch.setattr(affected_module, "_lookup", AsyncMock(side_effect=RuntimeError("boom")))
    with pytest.raises(RuntimeError, match="boom"):
        await compare_libraries(MagicMock(), MagicMock(), [LibraryFilm(1, "ABC-001")], concurrency=1)


@pytest.mark.asyncio
async def test_lookup_passes_the_same_arguments_as_the_crawler(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    class _Repo:
        def __init__(self, _session: object) -> None:
            pass

        async def get_detail(self, *args: Any, **kwargs: Any) -> None:
            calls.append((args, kwargs))

    monkeypatch.setattr(affected_module, "R18Repository", _Repo)
    sessions: Any = MagicMock(side_effect=lambda: _Session(None))
    await affected_module._lookup(sessions, LibraryFilm(1, "ABC-001", file_path="p", preferred_cid="cid"))
    await affected_module._lookup(sessions, LibraryFilm(1, "ABC-001"))
    assert calls == [
        (("ABC-001", None, None, None, "p"), {"preferred_cid": "cid"}),
        (("ABC-001", None, None, None, None), {}),
    ]


# -- 调度 --------------------------------------------------------------------


def test_import_and_rollback_run_one_at_a_time_and_apart_from_recompute() -> None:
    assert DEFAULT_TYPE_CONCURRENCY[TaskType.R18_IMPORT] == DEFAULT_TYPE_CONCURRENCY[TaskType.R18_ROLLBACK] == 1
    together = {TaskType.R18_IMPORT, TaskType.R18_ROLLBACK, TaskType.RECOMPUTE, TaskType.FACET_NAMES_SYNC}
    assert any(together <= group for group in MUTUALLY_EXCLUSIVE_TYPES)
    assert TaskType.R18_ROLLBACK not in NETWORK_RETRY_TYPES  # 重跑会又换回去


# -- 比对前与退回后的索引、授权 ----------------------------------------------


@pytest.mark.asyncio
async def test_live_indexes_are_built_before_comparing(monkeypatch, server: _Server) -> None:
    importer = _importer(monkeypatch)
    order: list[str] = []

    async def indexes(db_name: str) -> None:  # 建失败返回 None, 不挡导入
        order.append(db_name)

    async def compare(_old: str, _new: str) -> AffectedReport:
        order.append("compare")
        return _report()

    monkeypatch.setattr(importer, "_ensure_indexes", indexes)
    ok, error, _ = await importer.run(meta=_REMOTE, compare=compare)
    assert ok, error
    assert order == ["r18dev_import_42", "r18dev", "compare"]


@pytest.mark.asyncio
@pytest.mark.parametrize("grant_fails", [False, True])
async def test_rollback_restores_grants_and_indexes(monkeypatch, server: _Server, grant_fails: bool) -> None:
    server.databases.add("r18dev_prev")
    importer = _importer(monkeypatch)
    grant = AsyncMock(side_effect=RuntimeError("no grant for FAKE-PW") if grant_fails else None)
    indexes = AsyncMock(return_value=[])
    monkeypatch.setattr(importer, "_ensure_readonly_role", grant)
    monkeypatch.setattr(importer, "_ensure_indexes", indexes)
    monkeypatch.setattr(importer, "read_meta", AsyncMock(return_value=None))
    warned = MagicMock()
    monkeypatch.setattr(importer_module.task_issues, "warn", warned)

    outcome = await importer.rollback()

    assert outcome.success and server.databases == {"r18dev", "r18dev_prev"}
    grant.assert_awaited_once()
    indexes.assert_awaited_once_with("r18dev")
    assert warned.call_count == int(grant_fails)
    assert "FAKE-PW" not in str(warned.call_args_list)


# -- 授权失败、让位失败、互斥、重导同一份 ---------------------------------------


def _track(monkeypatch: pytest.MonkeyPatch, versions: dict[str, str]) -> None:
    """记下每个库名现在装的是哪一版."""
    rename, drop = importer_module._rename_db, importer_module._drop_db

    async def renamed(conn: Any, old: str, new: str) -> None:
        await rename(conn, old, new)
        versions[new] = versions.pop(old, "new")

    async def dropped(conn: Any, name: str) -> None:
        await drop(conn, name)
        versions.pop(name, None)

    monkeypatch.setattr(importer_module, "_rename_db", renamed)
    monkeypatch.setattr(importer_module, "_drop_db", dropped)


@pytest.mark.asyncio
async def test_a_failed_grant_after_the_swap_is_only_a_warning(monkeypatch, server: _Server) -> None:
    importer = _importer(monkeypatch)
    monkeypatch.setattr(importer, "_ensure_readonly_role", AsyncMock(side_effect=RuntimeError("no FAKE-PW")))
    warned = MagicMock()
    monkeypatch.setattr(importer_module.task_issues, "warn", warned)

    ok, error, _ = await importer.run(meta=_REMOTE)

    assert ok and not error and server.databases == {"r18dev", "r18dev_prev"}
    assert warned.call_args.args[0] == "r18 已换库、授权没做成"
    assert "FAKE-PW" not in str(warned.call_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize("databases", [("r18dev",), ()], ids=["live", "no_live"])
async def test_grants_are_topped_up_only_when_the_live_database_exists(
    monkeypatch, server: _Server, databases: tuple[str, ...]
) -> None:
    server.databases = set(databases)
    importer = _importer(monkeypatch)
    await importer.ensure_readonly()
    assert importer._ensure_readonly_role.await_count == len(databases)  # type: ignore[attr-defined]


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", ["r18dev", "r18dev_import_42"], ids=["live_not_moved", "temp_not_named"])
async def test_a_failed_swap_keeps_the_previous_version(monkeypatch, server: _Server, failing: str) -> None:
    server.databases.add("r18dev_prev")
    versions = {"r18dev": "live", "r18dev_prev": "older"}
    _track(monkeypatch, versions)
    server.fail_rename.add(failing)
    importer = _importer(monkeypatch, swap_retries=2)
    importer._sleep = AsyncMock()

    ok, _, _ = await importer.run(meta=_REMOTE)

    assert not ok and server.databases == {"r18dev", "r18dev_prev"}
    assert versions == {"r18dev": "live", "r18dev_prev": "older"}
    assert importer._sleep.await_count == (2 if failing == "r18dev" else 0)


@pytest.mark.asyncio
async def test_moving_the_live_database_is_retried(monkeypatch, server: _Server) -> None:
    server.databases.add("r18dev_prev")
    rename = importer_module._rename_db
    failures_left = [1]

    async def flaky(conn: Any, old: str, new: str) -> None:
        if old == "r18dev" and failures_left[0]:
            failures_left[0] -= 1
            raise RuntimeError("being accessed by other users")
        await rename(conn, old, new)

    monkeypatch.setattr(importer_module, "_rename_db", flaky)
    importer = _importer(monkeypatch)
    importer._sleep = AsyncMock()

    ok, error, _ = await importer.run(meta=_REMOTE)

    assert ok, error
    assert server.databases == {"r18dev", "r18dev_prev"} and importer._sleep.await_count == 1


@pytest.mark.asyncio
async def test_reimporting_the_live_dump_leaves_the_previous_version(monkeypatch, server: _Server) -> None:
    server.databases.add("r18dev_prev")
    versions = {"r18dev": "live", "r18dev_prev": "older"}
    _track(monkeypatch, versions)

    ok, error, _ = await _importer(monkeypatch).run(meta=_REMOTE, same_as_live=True)

    assert ok, error
    assert server.databases == {"r18dev", "r18dev_prev"}
    assert versions == {"r18dev": "new", "r18dev_prev": "older"}


@pytest.mark.asyncio
async def test_import_and_rollback_refuse_to_run_beside_another_one(monkeypatch, server: _Server) -> None:
    server.databases |= {"r18dev_prev", "r18dev_import_1"}
    server.locked_elsewhere = True
    importer = _importer(monkeypatch)

    ok, error, _ = await importer.run(meta=_REMOTE)
    outcome = await importer.rollback()

    assert not ok and error == outcome.error == "另一个 r18dev 导入或退回在跑" and not outcome.success
    assert server.databases == {"r18dev", "r18dev_prev", "r18dev_import_1"}  # 别人的临时库没动
    assert not any("pg_advisory_unlock" in s for s in server.statements)


@pytest.mark.asyncio
async def test_the_lock_is_released_after_a_run(monkeypatch, server: _Server) -> None:
    ok, error, _ = await _importer(monkeypatch).run(meta=_REMOTE)
    assert ok, error
    assert sum("pg_advisory_unlock" in s for s in server.statements) == 1


@pytest.mark.asyncio
async def test_rollback_is_refused_when_the_previous_schema_does_not_match(monkeypatch, server: _Server) -> None:
    server.databases.add("r18dev_prev")
    importer = _importer(monkeypatch)
    validate = AsyncMock(return_value=(False, "探针失败 [SELECT x]: column does not exist"))
    monkeypatch.setattr(importer, "_validate", validate)
    rename = AsyncMock()
    monkeypatch.setattr(importer_module, "_rename_db", rename)

    outcome = await importer.rollback()

    assert not outcome.success and "column does not exist" in outcome.error
    validate.assert_awaited_once_with("r18dev_prev")
    rename.assert_not_awaited()


# -- 存储桶翻页与清单保留 ------------------------------------------------------


@pytest.mark.asyncio
async def test_bucket_listing_is_followed_to_the_last_page() -> None:
    pages = [
        _listing("dumps/r18dotdev_dump_2025-12-16.sql.gz", token="a+b="),
        _listing("dumps/r18dotdev_dump_2025-12-23.sql.gz", token="second"),
        _listing("dumps/r18dotdev_dump_2026-01-06.sql.gz"),
    ]
    client = _client(*[SimpleNamespace(text=page) for page in pages])
    importer = R18Importer(R18Config(bucket_list_url=_BUCKET), client)

    latest = await importer._bucket_latest()

    assert latest == "https://bucket.test/dumps/r18dotdev_dump_2026-01-06.sql.gz"
    asked = [call.args[1] for call in client.request.await_args_list]
    assert asked == [_BUCKET, f"{_BUCKET}&continuation-token=a%2Bb%3D", f"{_BUCKET}&continuation-token=second"]


def test_only_the_newest_film_lists_are_kept(tmp_path: Path) -> None:
    folder = tmp_path / "r18_affected"
    folder.mkdir()
    old = [folder / f"2025-12-0{i}-176500000000{i}.json" for i in range(1, 4)]
    other = folder / "notes.json"
    for path in (*old, other):
        path.write_text("{}", encoding="utf-8")

    name = affected_module.write_report(tmp_path, "2026-01-06", AffectedReport(), keep=2)

    assert sorted(p.name for p in folder.iterdir()) == sorted([old[2].name, Path(name).name, "notes.json"])


@pytest.mark.asyncio
async def test_rollback_retries_moving_the_live_database(monkeypatch, server: _Server) -> None:
    server.databases.add("r18dev_prev")
    rename = importer_module._rename_db
    failures_left = [1]

    async def flaky(conn: Any, old: str, new: str) -> None:
        if old == "r18dev" and failures_left[0]:
            failures_left[0] -= 1
            raise RuntimeError("being accessed by other users")
        await rename(conn, old, new)

    monkeypatch.setattr(importer_module, "_rename_db", flaky)
    importer = _importer(monkeypatch)
    importer._sleep = AsyncMock()
    monkeypatch.setattr(importer, "read_meta", AsyncMock(return_value=None))

    outcome = await importer.rollback()

    assert outcome.success, outcome.error
    assert server.databases == {"r18dev", "r18dev_prev"} and importer._sleep.await_count == 1


@pytest.mark.asyncio
async def test_a_previous_version_that_cannot_be_renamed_back_is_kept(monkeypatch, server: _Server) -> None:
    """换库失败后 ``_old_`` 改不回 ``_prev``: 只告警, 那一版还在, 下一次清理也不删."""
    server.databases.add("r18dev_prev")
    server.fail_rename |= {"r18dev_import_42", "r18dev_old_42"}
    versions = {"r18dev": "live", "r18dev_prev": "older"}
    _track(monkeypatch, versions)
    warned = MagicMock()
    monkeypatch.setattr(importer_module.task_issues, "warn", warned)
    importer = _importer(monkeypatch)

    ok, _, _ = await importer.run(meta=_REMOTE)

    assert not ok and versions == {"r18dev": "live", "r18dev_old_42": "older"}
    assert server.databases == {"r18dev", "r18dev_old_42"}
    assert "r18 上一版库名没改回" in [c.args[0] for c in warned.call_args_list]


@pytest.mark.asyncio
async def test_nothing_is_dropped_when_the_live_database_cannot_be_restored(monkeypatch, server: _Server) -> None:
    server.databases.add("r18dev_prev")
    server.fail_rename.add("r18dev_import_1767000000042")  # 临时库改不成正式名
    rename = importer_module._rename_db

    async def stuck(conn: Any, old: str, new: str) -> None:
        if new == "r18dev":  # 任何库都改不回正式名
            raise RuntimeError("rename failed")
        await rename(conn, old, new)

    monkeypatch.setattr(importer_module, "_rename_db", stuck)
    importer = _importer(monkeypatch)
    monkeypatch.setattr(importer, "_temp_db_name", AsyncMock(return_value="r18dev_import_1767000000042"))

    ok, error, _ = await importer.run(meta=_REMOTE)

    left = {"r18dev_prev", "r18dev_old_1767000000042", "r18dev_import_1767000000042"}
    assert not ok and "改不回原名" in error and server.databases == left
    await importer._clean_leftovers(server)
    assert server.databases == left


def test_a_pointed_at_film_list_survives_pruning(tmp_path: Path) -> None:
    folder = tmp_path / "r18_affected"
    folder.mkdir()
    pointed = folder / "2025-12-01-1765000000001.json"
    stale = folder / "2025-12-02-1765000000002.json"
    for path in (pointed, stale):
        path.write_text("{}", encoding="utf-8")

    name = affected_module.write_report(tmp_path, "2026-01-06", AffectedReport(), keep=1, protect={pointed.name})

    assert sorted(p.name for p in folder.iterdir()) == sorted([pointed.name, Path(name).name])


@pytest.mark.asyncio
@pytest.mark.parametrize(("rows_error", "kind"), [("行数少了", "rows"), (None, "lost")])
async def test_the_gate_says_which_check_refused(monkeypatch, server: _Server, rows_error, kind) -> None:
    importer = _importer(monkeypatch)
    monkeypatch.setattr(importer, "_ensure_indexes", AsyncMock())
    monkeypatch.setattr(importer, "_check_row_counts", AsyncMock(return_value=rows_error))
    monkeypatch.setattr(importer, "_check_lost_hits", MagicMock(return_value="查不到"))
    assert await importer._gate(server, "r18dev_import_1", AsyncMock(), False)
    assert importer.rejected_kind == kind
