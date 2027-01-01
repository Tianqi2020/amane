"""SOURCES_BACKFILL 的 ``r18dev_recheck``: 按刮削的方式构造查询 (年份线索), 版本对不上不写快照, 查不到只记尝试."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from amane.config import VideoInfoConfig
from amane.crawlers.http import HttpClient
from amane.crawlers.models import SearchQuery
from amane.crawlers.r18dev import R18Repository
from amane.crawlers.r18dev.models import R18Video, R18VideoDetail
from amane.crawlers.sites.r18dev import R18DevCrawler
from amane.db.repository import Repository
from amane.handlers import SourcesBackfillHandler, SourcesBackfillPayload
from amane.lineage import append_only as ao
from amane.sources import RAW_PAGES_DB_NAME, SOURCES_DB_NAME, RawPageStore, SourcesStore
from amane.sources import runtime as sources_runtime


class _FakeDb:
    @asynccontextmanager
    async def session(self) -> AsyncIterator[object]:  # 查询本身被换成假的, 这里只要能开关会话
        yield object()


class _Factory:
    def __init__(self, crawler: R18DevCrawler) -> None:
        self._crawler = crawler

    async def get_crawlers(self, names: list[str]) -> dict[str, R18DevCrawler]:
        return {"r18dev": self._crawler}


def _detail(content_id: str) -> R18VideoDetail:
    return R18VideoDetail(
        video=R18Video(content_id=content_id, dvd_id="SSIS-497", title_ja="タイトル", title_en="Title")
    )


@pytest_asyncio.fixture
async def store(tmp_path: Path):
    pages = RawPageStore(tmp_path / RAW_PAGES_DB_NAME)
    sources = SourcesStore(tmp_path / SOURCES_DB_NAME, pages)
    sources_runtime.set_store(sources)
    yield sources
    sources_runtime.set_store(None)
    await sources.close()
    await pages.close()


def _handler(repo: Repository) -> tuple[SourcesBackfillHandler, list[int | None]]:
    years: list[int | None] = []
    crawler = R18DevCrawler(HttpClient(web=AsyncMock()), db=_FakeDb())  # type: ignore[arg-type]
    return SourcesBackfillHandler(repo, data_dir=None, factory=_Factory(crawler)), years  # type: ignore[arg-type]


async def _movie(repo: Repository, content_id: str = "ssis00497", **snapshot: object) -> int:
    raw: dict[str, dict[str, object]] = {
        "r18dev:jp": {"number": "SSIS-497", "title": "旧", "external_id": content_id, **snapshot}
    }
    meta = await repo.upsert_metadata("SSIS-497", title="T", release="2021-05-01", raw=raw)
    assert meta.id is not None
    return meta.id


def _payload(**extra: Any) -> SourcesBackfillPayload:
    return SourcesBackfillPayload(
        site_keys=["r18dev:jp"], include_archive=False, include_resources=False, r18dev_recheck=True, **extra
    )


async def _attempts(store: SourcesStore) -> list[str]:
    return [r["reason"] for r in await ao.history_rows(await store.connection(), "fetch_attempts")]


async def _snapshots(store: SourcesStore) -> list[dict]:
    """这次重查写的快照 (回填 raw 本身写的行 ``source`` 不是 r18dev_recheck)."""
    rows = await ao.history_rows(await store.connection(), "snapshots")
    return [r for r in rows if r["source"] == "r18dev_recheck"]


@pytest.mark.asyncio(loop_scope="function")
async def test_same_edition_is_recorded_as_a_real_observation_without_a_hint_for_a_single_entry(
    repo: Repository, store: SourcesStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _movie(repo)
    seen: list[tuple[str, int | None]] = []

    async def fake(
        self: R18Repository,
        number: str,
        year: int | None = None,
        file_duration: object = None,
        hint: object = None,
        file_path: object = None,
    ):
        seen.append((number, year))
        return _detail("ssis00497")

    monkeypatch.setattr(R18Repository, "get_detail", fake)
    handler, _ = _handler(repo)
    res = await handler.handle(_payload())
    assert res.success and res.result is not None
    assert (res.result.r18dev_rechecked, res.result.r18dev_edition_mismatch, res.result.r18dev_recheck_missing) == (
        1,
        0,
        0,
    )
    assert seen == [("SSIS-497", None)]  # S8: 单个条目与日常刮削一致, 不带年份提示
    rows = await _snapshots(store)
    assert [r["site_key"] for r in rows] == ["r18dev:jp"] and rows[0]["source"] == "r18dev_recheck"
    assert await _attempts(store) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_other_edition_is_not_written_as_a_snapshot(
    repo: Repository, store: SourcesStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """镜像库里同号查到的是另一版 (内容 id 对不上): 不写快照, 只记 ``edition_mismatch`` 尝试."""
    await _movie(repo, content_id="ssis00497")

    async def fake(
        self: R18Repository,
        number: str,
        year: int | None = None,
        file_duration: object = None,
        hint: object = None,
        file_path: object = None,
    ):
        return _detail("1ssis00497v")

    monkeypatch.setattr(R18Repository, "get_detail", fake)
    handler, _ = _handler(repo)
    res = await handler.handle(_payload())
    assert res.result is not None and res.result.r18dev_edition_mismatch == 1
    assert await _snapshots(store) == []
    assert await _attempts(store) == ["edition_mismatch"]


@pytest.mark.asyncio(loop_scope="function")
async def test_not_in_mirror_records_only_an_attempt(
    repo: Repository, store: SourcesStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _movie(repo)

    async def fake(
        self: R18Repository,
        number: str,
        year: int | None = None,
        file_duration: object = None,
        hint: object = None,
        file_path: object = None,
    ):
        return None

    monkeypatch.setattr(R18Repository, "get_detail", fake)
    handler, _ = _handler(repo)
    res = await handler.handle(_payload())
    assert res.result is not None and res.result.r18dev_recheck_missing == 1
    assert await _snapshots(store) == []
    assert await _attempts(store) == ["r18dev_not_in_mirror"]


@pytest.mark.asyncio(loop_scope="function")
async def test_after_id_resumes_past_already_processed_movies(
    repo: Repository, store: SourcesStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = await _movie(repo)
    calls: list[str] = []

    async def fake(
        self: R18Repository,
        number: str,
        year: int | None = None,
        file_duration: object = None,
        hint: object = None,
        file_path: object = None,
    ):
        calls.append(number)
        return _detail("ssis00497")

    monkeypatch.setattr(R18Repository, "get_detail", fake)
    handler, _ = _handler(repo)
    done = await handler.handle(_payload(r18dev_after_id=first))
    assert done.result is not None and done.result.r18dev_rechecked == 0 and calls == []
    full = await handler.handle(_payload())
    assert full.result is not None and full.result.r18dev_rechecked == 1 and full.result.r18dev_last_id == first


def _by_cid(monkeypatch: pytest.MonkeyPatch, present: dict[str, R18VideoDetail]) -> list[str]:
    """假镜像: 精确查只认 ``present`` 里有的 content_id; 记下精确查的 id 与按番号查的调用顺序."""
    calls: list[str] = []

    async def exact(self: R18Repository, content_id: str, number: str, file_duration: object = None):
        calls.append(f"exact:{content_id}")
        return present.get(content_id)

    async def by_number(
        self: R18Repository,
        number: str,
        year: int | None = None,
        file_duration: object = None,
        hint: object = None,
        file_path: object = None,
    ):
        calls.append(f"number:{number}:{year}")
        return _detail("sqte450")

    monkeypatch.setattr(R18Repository, "get_detail_by_content_id", exact)
    monkeypatch.setattr(R18Repository, "get_detail", by_number)
    return calls


@pytest.mark.asyncio(loop_scope="function")
async def test_stored_content_id_found_exactly_is_the_same_edition(
    repo: Repository, store: SourcesStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """库里快照的 content_id 在镜像里精确查到: 就是同一版, 写快照与页面记录, 不再按番号查 (按番号会改选另一个写法)."""
    await _movie(repo, content_id="sqte00450")
    calls = _by_cid(monkeypatch, {"sqte00450": _detail("sqte00450")})
    handler, _ = _handler(repo)
    res = await handler.handle(_payload())
    assert res.result is not None
    assert (res.result.r18dev_edition_mismatch, res.result.r18dev_recheck_missing, res.result.r18dev_exact_hits) == (
        0,
        0,
        1,
    )
    assert calls == ["exact:sqte00450"]
    assert [r["site_key"] for r in await _snapshots(store)] == ["r18dev:jp"]
    assert await _attempts(store) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_stored_content_id_missing_falls_back_to_number_and_edition_check(
    repo: Repository, store: SourcesStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """镜像里已没有库里记的 content_id: 退回按番号查, 查到的 id 对不上照旧判 edition_mismatch, 不写快照."""
    await _movie(repo, content_id="sqte00450")
    calls = _by_cid(monkeypatch, {})
    handler, _ = _handler(repo)
    res = await handler.handle(_payload())
    assert res.result is not None and res.result.r18dev_edition_mismatch == 1 and res.result.r18dev_exact_hits == 0
    assert calls == ["exact:sqte00450", "number:SSIS-497:None"]
    assert await _snapshots(store) == []
    assert await _attempts(store) == ["edition_mismatch"]


@pytest.mark.asyncio(loop_scope="function")
async def test_exact_query_has_no_hint_and_fallback_hint_only_for_same_number_siblings(repo: Repository) -> None:
    """精确查不带提示 (不过年份核对), 仍带片长; 退回按番号查时与日常刮削一致: 同号有多个条目才建提示 (年份、片商、发行商、演员), 单个条目没有提示."""
    video_info = VideoInfoConfig()
    single = await repo.upsert_metadata(
        "MDBK-222", title="T", release="2023-02-01", studio="片商甲", publisher="厂牌乙", actors=["演员丙"]
    )
    assert single.id is not None
    handler, _ = _handler(repo)
    ctx = (await repo.recheck_context([single.id]))[single.id]
    plain: SearchQuery = await handler._recheck_query(single.id, "MDBK-222", ctx, video_info)
    assert plain.known_ids is None and plain.hint is None  # S8: 单个条目与日常刮削一致, 没有提示
    exact = await handler._recheck_query(single.id, "MDBK-222", ctx, video_info, exact_content_id="mdbk00222")
    assert exact.hint is None and exact.known_ids == {"r18dev": "mdbk00222"}

    # 同号第二个条目 (variant): 两个条目都建提示
    sibling = await repo.upsert_metadata("MDBK-222", variant="2020", title="T2", release="2020-05-01")
    assert sibling.id is not None
    contexts = await repo.recheck_context([single.id, sibling.id])
    fallback = await handler._recheck_query(single.id, "MDBK-222", contexts[single.id], video_info)
    assert fallback.known_ids is None and fallback.hint is not None
    assert (fallback.hint.year, fallback.hint.studio, fallback.hint.publisher, fallback.hint.actors) == (
        2023,
        "片商甲",
        "厂牌乙",
        ("演员丙",),
    )
    year_variant = await handler._recheck_query(sibling.id, "MDBK-222", contexts[sibling.id], video_info)
    assert year_variant.hint is not None and year_variant.hint.year == 2020


@pytest.mark.asyncio(loop_scope="function")
async def test_hint_conflict_is_recorded_as_such_not_as_not_in_mirror(
    repo: Repository, store: SourcesStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S8: 镜像里查到了、但与提示对不上被丢掉, 记 hint_conflict (单列计数), 不记成镜像里没有."""
    await _movie(repo)
    await repo.upsert_metadata("SSIS-497", variant="2019", title="另一条", release="2019-01-01")  # 同号有兄弟 -> 带提示

    async def fake(
        self: R18Repository,
        number: str,
        year: int | None = None,
        file_duration: object = None,
        hint: object = None,
        file_path: object = None,
    ):
        return R18VideoDetail(
            video=R18Video(
                content_id="ssis00497", dvd_id="SSIS-497", title_ja="タイトル", release_date=date(2024, 9, 9)
            )
        )

    async def no_exact(self: R18Repository, content_id: str, number: str, file_duration: object = None):
        return None

    monkeypatch.setattr(R18Repository, "get_detail", fake)
    monkeypatch.setattr(R18Repository, "get_detail_by_content_id", no_exact)
    handler, _ = _handler(repo)
    res = await handler.handle(_payload(metadata_ids=[1]))
    assert res.result is not None
    assert res.result.r18dev_hint_conflict == 1 and res.result.r18dev_recheck_missing == 0
    assert await _attempts(store) == ["hint_conflict"]


@pytest.mark.asyncio(loop_scope="function")
async def test_get_detail_by_content_id_picks_digital_first_and_reselects_by_duration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S7: 同 cid 多行按 pick_rows 口径 (配信优先, 不是最早发行的行); 精确命中后照样按片长走版本重选 (带 file_duration)."""
    from amane.crawlers.models import FileDuration

    rows = [
        {"content_id": "x00001", "service_code": "mono", "release_date": date(2020, 1, 1), "runtime_mins": 100},
        {"content_id": "x00001", "service_code": "digital", "release_date": date(2020, 2, 1), "runtime_mins": 100},
    ]

    class _Mappings:
        def all(self) -> list[dict]:
            return rows

    class _Result:
        def mappings(self) -> _Mappings:
            return _Mappings()

    class _Session:
        async def execute(self, *_a: object, **_k: object) -> _Result:
            return _Result()

    repo = R18Repository(_Session())  # type: ignore[arg-type]
    seen: dict[str, object] = {}

    async def find_video_rows(number: str) -> list[dict]:
        return []

    async def finish(number: str, row: dict, mono_row: dict | None, year: int | None, file_duration: object) -> str:
        seen.update(row=row, year=year, duration=file_duration)
        return "detail"

    monkeypatch.setattr(repo, "find_video_rows", find_video_rows)
    monkeypatch.setattr(repo, "_finish_detail", finish)
    duration = FileDuration(6000.0, 5.0, 2.0)
    assert await repo.get_detail_by_content_id("x00001", "X-1", duration) == "detail"
    assert seen["row"]["service_code"] == "digital" and seen["duration"] is duration and seen["year"] is None  # type: ignore[index]


@pytest.mark.asyncio(loop_scope="function")
async def test_snapshot_with_edition_info_skips_the_exact_query(
    repo: Repository, store: SourcesStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1: 库里记的是日常刮削按片长重选出的特典版 (快照带 edition / edition_candidates): 精确查拿到的行不会重算这些信息,
    写回会把它们丢掉, 所以不走精确查, 直接按番号查 (带片长重选, 与日常刮削一致), 精确查一次都不调用."""
    await _movie(repo, content_id="ssis00497vr", edition={"kind": "special", "label": "特典"})
    await repo.upsert_metadata(
        "SSIS-498",
        title="T",
        raw={
            "r18dev:jp": {"number": "SSIS-498", "external_id": "ssis00498", "edition_candidates": [{"kind": "split"}]}
        },
    )
    calls = _by_cid(monkeypatch, {"ssis00497vr": _detail("ssis00497vr"), "ssis00498": _detail("ssis00498")})
    handler, _ = _handler(repo)
    res = await handler.handle(_payload())
    assert res.result is not None and res.result.r18dev_exact_hits == 0
    assert not any(c.startswith("exact:") for c in calls)
    assert calls == ["number:SSIS-497:None", "number:SSIS-498:None"]


@pytest.mark.asyncio(loop_scope="function")
async def test_siblings_without_a_distinguishing_hint_are_not_adopted(
    repo: Repository, store: SourcesStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R5: 同号有兄弟条目、却拿不出能区分这一部片的线索 (没有年份 / 片商 / 演员 ...): 与日常刮削一样不采用站点结果,
    记 hint_ambiguous (单列计数), 不查镜像、不写快照."""
    first = await repo.upsert_metadata(
        "SSIS-497", title="", raw={"r18dev:jp": {"number": "SSIS-497", "external_id": "ssis00497", "edition": {"k": 1}}}
    )
    await repo.upsert_metadata("SSIS-497", variant="x", title="")  # 兄弟条目, 两边都没有任何可用线索
    assert first.id is not None
    calls = _by_cid(monkeypatch, {})
    handler, _ = _handler(repo)
    res = await handler.handle(_payload(metadata_ids=[first.id]))
    assert res.result is not None
    assert res.result.r18dev_hint_ambiguous == 1 and res.result.r18dev_recheck_missing == 0
    assert calls == []
    assert await _snapshots(store) == []
    assert await _attempts(store) == ["hint_ambiguous"]


@pytest.mark.asyncio(loop_scope="function")
async def test_lost_edition_info_does_not_replace_the_stored_snapshot(
    repo: Repository, store: SourcesStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1 的口子: 库里快照只带 edition_candidates, 这次拿不到片长, 按番号查落在同一个 cid 上、新观测不带 candidates:
    不写快照 (旧行保持), 记 edition_info_lost 并单独计数."""
    await _movie(repo, content_id="ssis00497", edition_candidates=[{"kind": "split"}])
    calls = _by_cid(monkeypatch, {})

    async def same_cid(
        self: R18Repository,
        number: str,
        year: int | None = None,
        file_duration: object = None,
        hint: object = None,
        file_path: object = None,
    ):
        calls.append(f"number:{number}:{year}")
        return _detail("ssis00497")  # 同一个 cid, 没有 edition / edition_candidates

    monkeypatch.setattr(R18Repository, "get_detail", same_cid)
    handler, _ = _handler(repo)
    res = await handler.handle(_payload())
    assert res.result is not None and res.result.r18dev_edition_info_lost == 1
    assert res.result.r18dev_edition_mismatch == 0 and res.result.r18dev_exact_hits == 0
    assert await _snapshots(store) == []
    assert await _attempts(store) == ["edition_info_lost"]


async def _db_pages(store: SourcesStore) -> list[dict]:
    return [r for r in await ao.history_rows(await store.connection(), "page_fetches") if r["origin_kind"] == "db"]


@pytest.mark.asyncio(loop_scope="function")
async def test_rechecking_unchanged_content_does_not_append_page_records(
    repo: Repository, store: SourcesStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同一份内容重查两次页面记录数不变 (只多一条 ``snapshot_seen``); 内容变了才新增快照与页面记录."""
    await _movie(repo)
    current = {"title": "タイトル"}

    async def fake(
        self: R18Repository,
        number: str,
        year: int | None = None,
        file_duration: object = None,
        hint: object = None,
        file_path: object = None,
    ):
        return R18VideoDetail(
            video=R18Video(content_id="ssis00497", dvd_id="SSIS-497", title_ja=current["title"], title_en="Title")
        )

    monkeypatch.setattr(R18Repository, "get_detail", fake)
    handler, _ = _handler(repo)

    async def counts() -> tuple[int, int, int]:
        conn = await store.connection()
        return (
            len(await _db_pages(store)),
            len([r for r in await ao.history_rows(conn, "snapshot_seen") if r["source"] == "r18dev_recheck"]),
            len(await _snapshots(store)),
        )

    await handler.handle(_payload())
    pages, seen, snapshots = await counts()
    assert pages >= 1 and snapshots == 1
    for n in (1, 2):
        await handler.handle(_payload())
        assert await counts() == (pages, seen + n, snapshots)  # 页面记录与快照不增, 只多 seen 行
    current["title"] = "新しいタイトル"
    await handler.handle(_payload())
    new_pages, new_seen, new_snapshots = await counts()
    assert (new_pages, new_seen, new_snapshots) == (pages + 1, seen + 2, snapshots + 1)


@pytest.mark.asyncio(loop_scope="function")
async def test_unreadable_mirror_is_not_recorded_as_missing(
    repo: Repository, store: SourcesStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(fork) 镜像库读不出是没取到: 不记 ``r18dev_not_in_mirror``, 任务失败, 续跑位置停在这一部之前."""
    await _movie(repo)

    async def fake(*args: object, **kwargs: object) -> None:
        raise ConnectionRefusedError

    monkeypatch.setattr(R18Repository, "get_detail", fake)
    monkeypatch.setattr(R18Repository, "get_detail_by_content_id", fake)
    handler, _ = _handler(repo)
    res = await handler.handle(_payload())
    assert not res.success and res.result is not None and res.error is not None
    assert (res.result.r18dev_rechecked, res.result.r18dev_recheck_missing, res.result.r18dev_last_id) == (0, 0, 0)
    assert await _attempts(store) == [] and await _snapshots(store) == []
