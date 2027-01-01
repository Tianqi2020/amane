"""r18dev 查本机镜像库时把命中的那一行记进第一层, 带库指纹与导入时间; 连接串、库名与状态文件里的下载地址不进第一层."""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from amane.aggregate.engine import aggregate, compile_priority
from amane.crawlers.http import HttpClient, collect_details
from amane.crawlers.models import FetchOptions, SearchQuery
from amane.crawlers.r18dev import R18Repository
from amane.crawlers.r18dev.models import R18Video, R18VideoDetail
from amane.crawlers.r18dev_version import CACHE_SECONDS, STATE_FILENAME, mirror_version
from amane.crawlers.sites.r18dev import R18DevCrawler
from amane.enums import Language, MetadataField, SiteName
from amane.lineage import append_only as ao
from amane.sources import RAW_PAGES_DB_NAME, SOURCES_DB_NAME, RawPageStore, SourcesStore
from amane.sources.store import ORIGIN_DETAIL_KEYS

FAKE_DSN = "postgresql://amane:S3cretPw@db.internal:5432/r18_private"
STAMP = datetime(2026, 12, 13, 8, 30, 0, tzinfo=UTC)


class _Result:
    def all(self) -> list[tuple[int]]:
        return [(4242,)]


class _Session:
    def __init__(self, counter: list[int]) -> None:
        self._counter = counter

    async def execute(self, *_args: Any, **_kwargs: Any) -> _Result:
        self._counter.append(1)
        return _Result()


class _FakeDb:
    """只够 ``mirror_version`` 查指纹; 带一个含假密码的连接串属性, 用来证明它不会被写进第一层."""

    def __init__(self) -> None:
        self.dsn = FAKE_DSN
        self.queries: list[int] = []

    @asynccontextmanager
    async def session(self) -> AsyncIterator[_Session]:
        yield _Session(self.queries)


def _detail() -> R18VideoDetail:
    return R18VideoDetail(
        video=R18Video(content_id="ssis00497", dvd_id="SSIS-497", title_ja="タイトル", title_en="Title")
    )


@pytest.fixture
def detail(monkeypatch: pytest.MonkeyPatch) -> R18VideoDetail:
    value = _detail()

    async def fake(
        self: R18Repository,
        number: str,
        year: int | None = None,
        file_duration: object = None,
        hint: object = None,
        file_path: object = None,
    ):
        return value

    monkeypatch.setattr(R18Repository, "get_detail", fake)
    return value


def _state(tmp_path: Path, **keys: Any) -> None:
    path = tmp_path / STATE_FILENAME
    path.write_text(json.dumps(keys), encoding="utf-8")
    os.utime(path, (STAMP.timestamp(), STAMP.timestamp()))


async def _fetch(crawler: R18DevCrawler, language: Language):
    with collect_details() as collector:
        meta = await crawler.fetch(SearchQuery(number="SSIS-497"), FetchOptions(language=language))
    assert meta is not None
    return collector.pages


@pytest.mark.asyncio
async def test_page_carries_version_import_time_and_whitelisted_detail(
    http_client: HttpClient, tmp_path: Path, detail: R18VideoDetail
) -> None:
    _state(tmp_path, etag="etag-1", file_url="https://dump.example/r18.sql?token=TOKENXYZ", filename="r18.sql", size=1)
    db = _FakeDb()
    crawler = R18DevCrawler(http_client, db=db, data_dir=tmp_path)  # type: ignore[arg-type]
    (page,) = await _fetch(crawler, Language.JP)
    assert (page.method, page.url, page.content_type) == ("DB", "r18dev://ssis00497?lang=jp", "application/json")
    assert (page.origin_kind, page.origin_version, page.origin_time) == ("db", "4242", STAMP)
    assert page.origin_detail == {
        "content_id": "ssis00497",
        "dvd_id": "SSIS-497",
        "imported_at_basis": "state_file",
        "dump_etag": "etag-1",
        "dump_last_modified": None,
    }
    assert set(page.origin_detail or {}) <= ORIGIN_DETAIL_KEYS["db"]
    assert json.loads(page.body)["video"]["content_id"] == "ssis00497"
    assert (
        page.body
        == json.dumps(
            detail.model_dump(mode="json"), sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode()
    )
    dumped = repr(page)
    assert "S3cretPw" not in dumped and "r18_private" not in dumped and "TOKENXYZ" not in dumped


@pytest.mark.asyncio
async def test_without_state_file_the_import_time_is_empty(
    http_client: HttpClient, tmp_path: Path, detail: R18VideoDetail
) -> None:
    crawler = R18DevCrawler(http_client, db=_FakeDb(), data_dir=tmp_path)  # type: ignore[arg-type]
    (page,) = await _fetch(crawler, Language.JP)
    assert page.origin_time is None and page.origin_version == "4242"
    assert page.origin_detail is not None and page.origin_detail["imported_at_basis"] is None
    assert not (tmp_path / "r18_seen.json").exists()  # 第一层不再写「第一次见到」文件


@pytest.mark.asyncio
async def test_version_is_cached_for_a_minute(
    http_client: HttpClient, tmp_path: Path, detail: R18VideoDetail, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _FakeDb()
    crawler = R18DevCrawler(http_client, db=db, data_dir=tmp_path)  # type: ignore[arg-type]
    await _fetch(crawler, Language.JP)
    await _fetch(crawler, Language.ZH_CN)
    assert len(db.queries) == 2  # (fork) 指纹 + 库内导入记录表
    clock = {"now": 0.0}
    monkeypatch.setattr("amane.crawlers.r18dev_version.time.monotonic", lambda: clock["now"])
    other = _FakeDb()
    await mirror_version(other, tmp_path)  # type: ignore[arg-type]
    clock["now"] = CACHE_SECONDS - 1
    await mirror_version(other, tmp_path)  # type: ignore[arg-type]
    assert len(other.queries) == 2
    clock["now"] = CACHE_SECONDS + 1
    await mirror_version(other, tmp_path)  # type: ignore[arg-type]
    assert len(other.queries) == 4  # 过期后重新查: 导入换库后能看到新版本


@pytest.mark.asyncio
async def test_unreachable_fingerprint_leaves_the_version_empty(http_client: HttpClient, tmp_path: Path) -> None:
    class _Broken:
        @asynccontextmanager
        async def session(self) -> AsyncIterator[Any]:
            raise RuntimeError(f"connect failed for {FAKE_DSN}")
            yield

    version = await mirror_version(_Broken(), tmp_path)  # type: ignore[arg-type]
    assert version.fingerprint is None and version.imported_at is None and version.etag is None


@pytest.mark.asyncio
async def test_a_missed_fingerprint_is_not_cached_nor_filled_from_the_state_file(tmp_path: Path) -> None:
    """(fork) 连不上时版本记成没取到 (状态文件里的可能是旧版), 下一次照常再查."""
    (tmp_path / "r18_import.json").write_text(
        json.dumps({"etag": "old", "imported_at": "2026-01-01T00:00:00+00:00"}), encoding="utf-8"
    )

    class _Flaky(_FakeDb):
        down = True

        @asynccontextmanager
        async def session(self) -> AsyncIterator[Any]:
            if self.down:
                raise ConnectionRefusedError
            async with super().session() as session:
                yield session

    db = _Flaky()
    missed = await mirror_version(db, tmp_path)  # type: ignore[arg-type]
    assert (missed.fingerprint, missed.imported_at, missed.basis, missed.etag) == (None, None, None, None)
    db.down = False
    assert (await mirror_version(db, tmp_path)).fingerprint == 4242  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_engine_snapshot_detail_url_stays_empty_and_both_languages_share_one_body(
    http_client: HttpClient, tmp_path: Path, detail: R18VideoDetail
) -> None:
    """快照的 ``detail_url`` 不会取到 ``r18dev://...``; 日文与简体中文两次查询正文相同, 原文库只存一份."""
    crawler = R18DevCrawler(http_client, db=_FakeDb(), data_dir=tmp_path)  # type: ignore[arg-type]
    result = await aggregate(
        SearchQuery(number="SSIS-497"),
        {"r18dev": crawler},
        compile_priority([SiteName.R18DEV], {}, {}),
        {MetadataField.TITLE: Language.JP, MetadataField.PLOT: Language.ZH_CN},
        None,
        multi_lang_sites=frozenset({SiteName.R18DEV}),
    )
    assert {o.key for o in result.observations} == {"r18dev:jp", "r18dev:zh_cn"}
    for obs in result.observations:
        assert not obs.detail_url
        assert [p.origin_kind for p in obs.pages] == ["db"]
    pages = RawPageStore(tmp_path / RAW_PAGES_DB_NAME)
    store = SourcesStore(tmp_path / SOURCES_DB_NAME, pages)
    await store.record_observations(
        subject_kind="movie", subject_key="SSIS-497", observations=result.observations, task_id=1
    )
    rows = await ao.history_rows(await store.connection(), "page_fetches")
    assert {r["url"] for r in rows} >= {"r18dev://ssis00497?lang=jp"}
    assert len({r["page_sha256"] for r in rows}) == 1 and len(rows) >= 2
    assert all(r["origin_version"] == "4242" and r["body_stored"] is not None for r in rows)
    for table in ("snapshots", "page_fetches"):  # 假连接串里的任何片段都不在第一层
        text = json.dumps(await ao.history_rows(await store.connection(), table), default=str)
        assert "S3cretPw" not in text and "r18_private" not in text
    await store.close()
    await pages.close()


@pytest.mark.asyncio
async def test_a_failing_row_record_does_not_break_the_scrape(
    http_client: HttpClient, tmp_path: Path, detail: R18VideoDetail, monkeypatch: pytest.MonkeyPatch
) -> None:
    """第一层记录出错 (版本指纹查询、原文库写入等) 只记 error, 刮削结果照常返回."""
    crawler = R18DevCrawler(http_client, db=_FakeDb(), data_dir=tmp_path)  # type: ignore[arg-type]

    async def boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("record failed")

    monkeypatch.setattr(crawler, "_record_row", boom)
    meta = await crawler.fetch(SearchQuery(number="SSIS-497"), FetchOptions(language=Language.JP))
    assert meta is not None and meta.number
