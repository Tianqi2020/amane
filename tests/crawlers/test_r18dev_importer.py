"""r18dev 导入器: 换名前在临时库补建查询索引."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from amane.config import R18Config
from amane.crawlers.r18dev import importer as importer_module
from amane.crawlers.r18dev.importer import R18Importer
from amane.crawlers.r18dev.repository import R18Repository


class _FakeConn:
    def __init__(self, executed: list[str], fail: bool, existing: list[str] | None = None) -> None:
        self._executed = executed
        self._fail = fail
        self._existing = existing or []

    async def __aenter__(self) -> _FakeConn:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def execute(self, statement: object) -> list[tuple[str]]:
        if self._fail:
            raise RuntimeError("boom")
        if "pg_indexes" in str(statement):
            return [(definition,) for definition in self._existing]
        self._executed.append(str(statement))
        return []


def _fake_engine(executed: list[str], *, fail: bool = False, existing: list[str] | None = None) -> MagicMock:
    engine = MagicMock()
    engine.connect.side_effect = lambda: _FakeConn(executed, fail, existing)
    engine.dispose = AsyncMock()
    return engine


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [False, True], ids=["ok", "failure_does_not_reject_import"])
async def test_ensure_indexes_creates_upper_dvd_id_index(monkeypatch: pytest.MonkeyPatch, fail: bool) -> None:
    executed: list[str] = []
    engine = _fake_engine(executed, fail=fail)
    monkeypatch.setattr(importer_module, "create_async_engine", lambda *_a, **_k: engine)
    config = R18Config(dsn="postgresql+asyncpg://u:p@localhost/postgres")
    await R18Importer(config, MagicMock())._ensure_indexes("tmp_db")
    engine.dispose.assert_awaited_once()
    if not fail:
        assert executed == list(R18Repository.index_statements())
        assert "derived_video_upper_dvd_id_idx ON derived_video (upper(dvd_id))" in executed[0]
        assert len(executed) == 3


@pytest.mark.asyncio
async def test_ensure_indexes_skips_expressions_the_official_dump_already_indexes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """官方 dump 自带的索引名是 PG 自动取的 (``derived_video_lower_idx3``), 定义里带 ``::text`` 转换: 按表达式比, 不重复建."""
    existing = [
        "CREATE INDEX derived_video_upper_dvd_id_idx ON public.derived_video USING btree (upper((dvd_id)::text))",
        "CREATE INDEX derived_video_lower_idx3 ON public.derived_video USING btree "
        "(lower(replace(replace((content_id)::text, '0'::text, ''::text), '-'::text, ''::text)))",
    ]
    executed: list[str] = []
    engine = _fake_engine(executed, existing=existing)
    monkeypatch.setattr(importer_module, "create_async_engine", lambda *_a, **_k: engine)
    config = R18Config(dsn="postgresql+asyncpg://u:p@localhost/postgres")
    await R18Importer(config, MagicMock())._ensure_indexes("tmp_db")
    assert len(executed) == 1 and "maker_id" in executed[0]  # 只剩片商索引还没有


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [False, True], ids=["ok", "failure_only_warns"])
async def test_ensure_indexes_on_the_live_database_reports_what_it_built(
    monkeypatch: pytest.MonkeyPatch, fail: bool
) -> None:
    executed: list[str] = []
    engine = _fake_engine(executed, fail=fail)
    urls: list[str] = []

    def create(url: str, **_kwargs: object) -> MagicMock:
        urls.append(url)
        return engine

    monkeypatch.setattr(importer_module, "create_async_engine", create)
    config = R18Config(dsn="postgresql+asyncpg://u:p@localhost/postgres")
    built = await R18Importer(config, MagicMock()).ensure_indexes()
    assert urls == [config.admin_url(config.db_name)]
    if fail:
        assert built is None
    else:
        assert built == ["derived_video_upper_dvd_id_idx", "derived_video_lower_idx3", "derived_video_maker_id_idx"]


@pytest.mark.parametrize(
    ("left", "right", "same"),
    [
        ("(upper((dvd_id)::text))", "(upper(dvd_id))", True),
        ("(lower(replace((dvd_id)::text, '-'::text, ''::text)))", "(lower(replace(dvd_id, '-', '')))", True),
        ("(upper(dvd_id))", "(lower(dvd_id))", False),
        ("(maker_id)", "(label_id)", False),
    ],
)
def test_index_signature_ignores_casts_parentheses_and_whitespace(left: str, right: str, same: bool) -> None:
    def wrap(body: str) -> str:
        return f"CREATE INDEX x ON public.derived_video USING btree {body}"

    def wrap_plain(body: str) -> str:
        return f"CREATE INDEX IF NOT EXISTS y ON derived_video {body}"

    assert (R18Repository.index_signature(wrap(left)) == R18Repository.index_signature(wrap_plain(right))) is same


class _RoleConn(_FakeConn):
    """CREATE ROLE 失败时, 驱动异常文本带整条语句 (含明文密码)."""

    async def exec_driver_sql(self, statement: str) -> None:
        if statement.startswith("CREATE ROLE"):
            raise RuntimeError(f"permission denied [SQL: {statement}]")

    async def execute(self, statement: object, params: object = None) -> MagicMock:
        result = MagicMock()
        result.scalar.return_value = None
        return result


@pytest.mark.asyncio
async def test_create_role_failure_does_not_leak_password(monkeypatch: pytest.MonkeyPatch) -> None:
    read_pw = "FAKE-READ-PW-9a8b7c"
    config = R18Config(dsn="postgresql+asyncpg://admin:FAKE-DSN-PW-1d2e3f@localhost/postgres", read_password=read_pw)

    async def _ident(_conn: object, name: str) -> str:
        return f'"{name}"'

    async def _literal(_conn: object, value: str) -> str:
        return f"'{value}'"

    monkeypatch.setattr(importer_module, "_quote_ident", _ident)
    monkeypatch.setattr(importer_module, "_quote_literal", _literal)
    admin = MagicMock()
    admin.connect.side_effect = lambda: _RoleConn([], False)
    with pytest.raises(RuntimeError) as info:
        await R18Importer(config, MagicMock())._ensure_readonly_role(admin)
    assert read_pw not in str(info.value)
    assert info.value.__cause__ is None and info.value.__suppress_context__


def test_import_error_text_is_scrubbed() -> None:
    config = R18Config(
        dsn="postgresql+asyncpg://admin:FAKE-DSN-PW-1d2e3f@localhost/postgres", read_password="FAKE-RP-77"
    )
    text = R18Importer(config, MagicMock())._scrub("psql: connection FAKE-DSN-PW-1d2e3f failed; PASSWORD 'FAKE-RP-77'")
    assert "FAKE-DSN-PW-1d2e3f" not in text and "FAKE-RP-77" not in text and "***" in text


def test_psql_dbname_arg_is_always_a_quoted_conninfo_value() -> None:
    from amane.crawlers.r18dev.importer import _psql_dbname_arg

    assert _psql_dbname_arg("r18dev_import_1") == "dbname='r18dev_import_1'"
    # 即使库名里混进连接串语法, 也只会被当作库名 (引号与反斜杠被转义)
    assert _psql_dbname_arg("x' host='evil") == "dbname='x\\' host=\\'evil'"
    assert _psql_dbname_arg("a\\b") == "dbname='a\\\\b'"


@pytest.mark.asyncio
async def test_psql_import_passes_dbname_as_quoted_conninfo(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    seen: list[tuple[object, ...]] = []

    class _Proc:
        returncode = 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    async def fake_exec(*cmd: object, **_: object) -> _Proc:
        seen.append(cmd)
        return _Proc()

    monkeypatch.setattr(importer_module.asyncio, "create_subprocess_exec", fake_exec)
    sql = tmp_path / "dump.sql"
    sql.write_text("select 1;")
    config = R18Config(dsn="postgresql://admin:FAKE-PW-1@db:5432/postgres", db_name="r18dev")
    await R18Importer(config, MagicMock())._psql_import(sql, "r18dev_import_42")
    cmd = seen[0]
    assert cmd[cmd.index("-d") + 1] == "dbname='r18dev_import_42'"
    assert "FAKE-PW-1" not in " ".join(str(c) for c in cmd)
