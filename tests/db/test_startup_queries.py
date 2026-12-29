"""(fork) 启动提速的几处查询: 改了读法, 结果与写库要与原来一样."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from sqlalchemy import func, text
from sqlmodel import col, select

from amane.app.bootstrap import label_legacy_translations
from amane.config import RatingConfig, RatingMode
from amane.db.models import Actor, Metadata, Task, TaskStatus, TaskType
from amane.db.repos.metadata import _derive_rating
from amane.db.repository import Repository
from amane.lineage.store import LineageStore, _backfill_child_metadata_id
from amane.llm.cache import BASIS_INFERRED, LEGACY_MODEL_KEY, TranslationCache
from amane.parsing.placeholder import is_placeholder

# ---- 第二层子表回填的部分索引


@pytest.mark.asyncio
async def test_child_backfill_uses_partial_index(tmp_path: Path) -> None:
    store = LineageStore(tmp_path / "lineage.db")
    conn = await store.connection()
    statements: list[str] = []
    await conn.set_trace_callback(statements.append)
    await _backfill_child_metadata_id(conn)
    await conn.set_trace_callback(cast("Any", None))
    updates = {s.split()[1]: s for s in statements if s.startswith("UPDATE ")}
    assert sorted(updates) == ["field_values", "identity_site_verdicts"]
    for table, statement in updates.items():
        index = f"ix_{table}_metadata_missing"
        cur = await conn.execute("SELECT sql FROM sqlite_master WHERE type='index' AND name=?", (index,))
        row = await cur.fetchone()
        assert row is not None and "WHERE metadata_id IS NULL" in row[0]
        plan = await (await conn.execute(f"EXPLAIN QUERY PLAN {statement}")).fetchall()
        assert any(index in str(step[-1]) for step in plan), plan
    await store.close()


# ---- 全库重算评分

_SNAPSHOTS: list[Any] = [
    {"score_count": 40},
    {"score_count": 0},
    {"score_count": -3},
    {"score_count": True},
    {"score_count": False},
    {"score_count": "5"},
    {"score_count": 5.0},
    {"score_count": 7.5},
    {"score_count": None},
    {"score_count": [3]},
    {"score_count": {"n": 3}},
    {},
    "not-a-dict",
    ["score_count", 3],
    None,
    7,
]


def _films() -> list[Metadata]:
    scores = {"dmm": 6.0, "javdb": 9.0}
    films = [
        Metadata(number=f"S-{i}", scores=dict(scores), raw={"dmm": snapshot, "javdb": {"score_count": 3}})
        for i, snapshot in enumerate(_SNAPSHOTS)
    ]
    big = {"dmm": {"score_count": 400}, "javdb": {"score_count": 2}}
    films += [
        Metadata(number="MISSING-SITE", scores=dict(scores), raw={"javdb": {"score_count": 90}}),
        Metadata(number="RAW-EMPTY", scores=dict(scores), raw={}),
        Metadata(number="RAW-NULL", scores=dict(scores)),
        Metadata(number="RAW-JSON-NULL", scores=dict(scores), raw=None),  # type: ignore[arg-type]
        Metadata(number="SCORES-EMPTY", scores={}, raw=big, rating=4.0),
        Metadata(number="SCORES-NULL", raw=big, rating=4.0),
        Metadata(number="SCORES-JSON-NULL", scores=None, raw=big, rating=4.0),  # type: ignore[arg-type]
        Metadata(number="LOCKED", scores=dict(scores), raw=big, locked_fields=["score"]),
        Metadata(number="LOCKED-BAD", scores=dict(scores), raw=big, locked_fields=["nope", "score"]),
        Metadata(number="ONLY-BAD", scores=dict(scores), raw=big, locked_fields=["nope"]),
        Metadata(number="NFO", scores={"local_nfo": 2.0, "dmm": 8.0}, raw={"dmm": {"score_count": 50}}),
        Metadata(number="NFO-ONLY", scores={"local_nfo": 2.0}, raw={"local_nfo": {"score_count": 9}}),
        Metadata(number="ORDER", scores={"javdb": 9.0, "dmm": 6.0}, raw=big),
        # 站键含引号或反斜杠: JSON 路径要转义, 否则取不到评分人数.
        Metadata(number="KEY-QUOTE", scores={'ja"v': 9.0, "dmm": 6.0}, raw={'ja"v': {"score_count": 400}}),
        Metadata(number="KEY-BACKSLASH", scores={"ja\\v": 9.0, "dmm": 6.0}, raw={"ja\\v": {"score_count": 400}}),
    ]
    return films


async def _ratings(repo: Repository) -> dict[str, float | None]:
    async with repo._session() as session:
        return {m.number: m.rating for m in (await session.exec(select(Metadata))).all()}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cfg", [RatingConfig(prior_mean=8.0), RatingConfig(mode=RatingMode.PRIORITY)], ids=["weighted", "priority"]
)
async def test_recompute_matches_per_row_derivation(
    repo: Repository, monkeypatch: pytest.MonkeyPatch, cfg: RatingConfig
) -> None:
    monkeypatch.setattr("amane.db.repos.metadata._RATING_BATCH_SIZE", 4)
    async with repo._write_session() as session:
        session.add_all(_films())
        await session.commit()
        for column, number in (("raw", "RAW-NULL"), ("scores", "SCORES-NULL")):
            await session.exec(text(f"UPDATE metadata SET {column}=NULL WHERE number='{number}'"))  # type: ignore[call-overload]
        await session.commit()
    async with repo._session() as session:
        films = (await session.exec(select(Metadata))).all()
        expected = {m.number: _derive_rating(m, cfg) for m in films}
        changed = sum(1 for m in films if expected[m.number] != m.rating)

    assert await repo.recompute_ratings(cfg) == changed
    assert await _ratings(repo) == expected
    assert await repo.recompute_ratings(cfg) == 0


# ---- 需要补刮的演员


@pytest.mark.asyncio
async def test_actors_needing_scrape(repo: Repository) -> None:
    now = datetime.now(UTC)
    retry_after, within = timedelta(days=1), timedelta(days=7)
    other = {"javdb": {}}
    actors: dict[str, dict[str, Any]] = {
        "sql-null": {},
        "json-null": {"raw": None},
        "empty": {"raw": {}},
        "wiki-only": {"raw": {"sougouwiki": {}}},
        "wiki-and-other": {"raw": {"sougouwiki": {}, **other}},
        "other-only": {"raw": other},
        "other-null-value": {"raw": {"javdb": None}},
        "done": {},
        "queued": {},
        "running": {},
        "failed-recent": {},
        "failed-old": {},
        "failed-old-and-scraped-recent": {"last_scraped_at": now},
        "failed-no-time": {},
        "scraped-recent": {"last_scraped_at": now - timedelta(days=1)},
        "scraped-old": {"last_scraped_at": now - timedelta(days=30)},
        "-": {},
    }
    tasks: dict[str, tuple[TaskStatus, datetime | None]] = {
        "done": (TaskStatus.DONE, now),
        "queued": (TaskStatus.QUEUED, None),
        "running": (TaskStatus.RUNNING, None),
        "failed-recent": (TaskStatus.FAILED, now - timedelta(hours=1)),
        "failed-old": (TaskStatus.FAILED, now - timedelta(days=3)),
        "failed-old-and-scraped-recent": (TaskStatus.FAILED, now - timedelta(days=3)),
        "failed-no-time": (TaskStatus.FAILED, None),
    }
    ids: dict[str, int] = {}
    async with repo._write_session() as session:
        for name, fields in actors.items():
            actor = Actor(name=name, **fields)
            session.add(actor)
            await session.flush()
            assert actor.id is not None
            ids[name] = actor.id
        for name, (status, finished_at) in tasks.items():
            session.add(
                Task(
                    type=TaskType.ACTOR_SCRAPE, status=status, finished_at=finished_at, payload={"actor_id": ids[name]}
                )
            )
        await session.commit()
        await session.exec(text("UPDATE actors SET raw=NULL WHERE name='sql-null'"))  # type: ignore[call-overload]
        await session.commit()
    assert is_placeholder("-")

    found = await repo.list_actor_ids_needing_scrape(failed_retry_after=retry_after, now=now, scraped_within=within)

    expected = [
        "sql-null",
        "json-null",
        "empty",
        "wiki-only",
        "failed-old",
        "failed-old-and-scraped-recent",
        "scraped-old",
    ]
    assert found == sorted(ids[name] for name in expected)


@pytest.mark.asyncio
async def test_actors_needing_scrape_across_id_batches(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("amane.db.repos.base.SQL_IN_CHUNK_SIZE", 2)
    async with repo._write_session() as session:
        session.add_all([Actor(name=f"a{i}", raw={"javdb": {}} if i % 3 == 0 else {}) for i in range(9)])
        await session.commit()
        ids = list((await session.exec(select(Actor.id).order_by(col(Actor.id)))).all())
    found = await repo.list_actor_ids_needing_scrape(
        failed_retry_after=timedelta(days=1), now=datetime.now(UTC), scraped_within=timedelta(days=7)
    )
    assert found == [i for n, i in enumerate(ids) if n % 3]


# ---- 还没有某站快照的 (演员, 站)


@pytest.mark.asyncio
async def test_never_fetched_pairs(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("amane.db.repos.base.SQL_IN_CHUNK_SIZE", 2)
    raws: dict[str, Any] = {
        "sql-null": {},
        "json-null": None,
        "empty": {},
        "null-value": {"javdb": None},
        "present": {"javdb": {}, "wikipedia": {"a": 1}},
        "other": {"sougouwiki": {}},
    }
    sites = ["javdb", "wikipedia", "sougouwiki", "minnano"]
    async with repo._write_session() as session:
        actors = [Actor(name=name, raw=raw) for name, raw in raws.items()]
        session.add_all(actors)
        await session.commit()
        await session.exec(text("UPDATE actors SET raw=NULL WHERE name='sql-null'"))  # type: ignore[call-overload]
        await session.commit()
        ids = list((await session.exec(select(Actor.id))).all())
    pairs = [(int(i), site) for i in [*ids, 999_999] if i is not None for site in sites]

    # 原来的读法: 每个站查一遍 json_type.
    expected: set[tuple[int, str]] = set()
    async with repo._session() as session:
        for site in sites:
            rows = await session.exec(select(Actor.id).where(func.json_type(col(Actor.raw), f'$."{site}"').is_(None)))
            expected |= {(int(i), site) for i in rows.all() if i is not None}

    assert await repo.never_fetched_pairs(iter(pairs + pairs[:3])) == expected
    assert not any(actor_id == 999_999 for actor_id, _ in expected)
    assert await repo.never_fetched_pairs([]) == set()


# ---- 旧译文缓存标模型


class _Models:
    def __init__(self) -> None:
        self.calls = 0

    async def translate_stage_models(self) -> set[str]:
        self.calls += 1
        return {"m-1"}


async def _label(repo: _Models, cache: TranslationCache) -> None:
    await label_legacy_translations(cast("Repository", repo), cache)


@pytest.mark.asyncio
async def test_label_legacy_skips_without_cache_file(tmp_path: Path) -> None:
    repo, cache = _Models(), TranslationCache(tmp_path / "translations.db")
    await _label(repo, cache)
    assert repo.calls == 0
    assert not (tmp_path / "translations.db").exists()


@pytest.mark.asyncio
async def test_label_legacy_runs_once_then_skips_query(tmp_path: Path) -> None:
    path = tmp_path / "translations.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE translations (text_hash TEXT NOT NULL, target TEXT NOT NULL, field TEXT NOT NULL,"
        " prompt_hash TEXT NOT NULL, translation TEXT NOT NULL, PRIMARY KEY (text_hash, target, field, prompt_hash))"
    )
    conn.execute("INSERT INTO translations VALUES ('h', 'zh-CN', 'title', 'p', 'x')")
    conn.commit()
    conn.close()
    repo, cache = _Models(), TranslationCache(path)

    await _label(repo, cache)

    assert repo.calls == 1
    await cache.close()
    conn = sqlite3.connect(path)
    assert conn.execute("SELECT model, model_basis FROM translations").fetchall() == [("m-1", BASIS_INFERRED)]
    assert conn.execute("SELECT COUNT(*) FROM meta WHERE key=?", (LEGACY_MODEL_KEY,)).fetchone() == (1,)
    conn.close()

    # 标记已在: 新开的缓存 (下一次启动) 不再查刮削来历.
    again = TranslationCache(path)
    await _label(repo, again)
    assert repo.calls == 1
    await again.close()
