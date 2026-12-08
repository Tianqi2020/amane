"""综合评分列: 写入时派生、全库重算与按评分排序."""

from collections.abc import AsyncGenerator
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from amane.config import RatingConfig, RatingMode
from amane.db.models import Metadata, MetadataSortField, SortOrder
from amane.db.repo_types import WriteMode
from amane.db.repository import Repository
from tests.schema_template import copy_schema

_WEIGHTED = RatingConfig()
_PRIORITY = RatingConfig(mode=RatingMode.PRIORITY)


class _Holder:
    """可在用例中途切换的评分配置."""

    def __init__(self, cfg: RatingConfig) -> None:
        self.cfg = cfg

    def __call__(self) -> RatingConfig:
        return self.cfg


@pytest_asyncio.fixture
async def engine(tmp_path: Path) -> AsyncGenerator[AsyncEngine]:
    db_path = tmp_path / "amane.db"
    copy_schema(db_path)
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    yield engine
    await engine.dispose()


@pytest.fixture
def holder() -> _Holder:
    return _Holder(_WEIGHTED)


@pytest.fixture
def rated_repo(engine: AsyncEngine, holder: _Holder) -> Repository:
    return Repository(engine, rating_config=holder)


def _raw(**counts: int | None) -> dict[str, dict[str, object]]:
    return {site: {"score_count": count} for site, count in counts.items()}


async def _rating(repo: Repository, number: str) -> float | None:
    meta = await repo.get_metadata_by_number(number)
    assert meta is not None
    return meta.rating


@pytest.mark.asyncio
async def test_upsert_derives_rating_from_scores_and_counts(rated_repo: Repository) -> None:
    meta = await rated_repo.upsert_metadata(
        number="AAA-001", scores={"dmm": 6.0, "javdb": 9.0}, raw=_raw(dmm=30, javdb=70)
    )
    assert meta.rating == 8.09
    assert meta.score == 8.09

    # 补刮只带来新的人数: 评分随快照重算 (merge_raw 保留未重抓的站点).
    await rated_repo.upsert_metadata(number="AAA-001", raw=_raw(dmm=70, javdb=30), merge_raw=True)
    assert await _rating(rated_repo, "AAA-001") == 7.0

    # 清空评分: 派生值回到 None.
    await rated_repo.upsert_metadata(number="AAA-001", scores={})
    assert await _rating(rated_repo, "AAA-001") is None


@pytest.mark.asyncio
async def test_manual_score_locks_rating_to_first_value(rated_repo: Repository) -> None:
    meta = await rated_repo.upsert_metadata(number="AAA-002", scores={"dmm": 6.0, "javdb": 9.0}, raw=_raw(dmm=30))
    assert meta.id is not None

    # 手动改评分自动锁定 score 字段: 取用户所定的首值, 不修正.
    updated = await rated_repo.update_metadata(meta.id, mode=WriteMode.MANUAL, scores={"manual": 5.0})
    assert updated is not None
    assert (updated.rating, updated.locked_fields) == (5.0, ["score"])

    # 锁定后自动刮削的评分被过滤, 综合分保持锁定值.
    await rated_repo.upsert_metadata(number="AAA-002", scores={"dmm": 9.9}, raw=_raw(dmm=500))
    assert await _rating(rated_repo, "AAA-002") == 5.0

    assert await rated_repo.update_metadata(999_999, scores={"a": 1.0}) is None


@pytest.mark.asyncio
async def test_repository_without_config_keeps_first_score(engine: AsyncEngine) -> None:
    repo = Repository(engine)
    meta = await repo.upsert_metadata(number="AAA-003", scores={"dmm": 6.0, "javdb": 9.0}, raw=_raw(dmm=1, javdb=1000))
    assert meta.rating == 6.0


def test_score_falls_back_to_first_value_when_rating_is_missing() -> None:
    assert Metadata(number="X-1", scores={"a": 4.0, "b": 9.0}).score == 4.0
    assert Metadata(number="X-2", scores={"a": 4.0}, rating=7.5).score == 7.5
    assert Metadata(number="X-3").score is None


@pytest.mark.asyncio
async def test_recompute_updates_only_changed_rows(
    rated_repo: Repository, holder: _Holder, monkeypatch: pytest.MonkeyPatch
) -> None:
    holder.cfg = _PRIORITY
    for number, scores, raw in [
        ("R-1", {"a": 6.0, "b": 9.0}, _raw(a=30, b=70)),
        ("R-2", {"a": 10.0}, _raw(a=1)),
        ("R-3", {}, {}),
        ("R-4", {"a": 7.0, "b": 8.0}, {}),
        ("R-5", {"a": 6.0}, _raw(a=100)),
    ]:
        await rated_repo.upsert_metadata(number=number, scores=scores, raw=raw)
    locked = await rated_repo.get_metadata_by_number("R-4")
    assert locked is not None and locked.id is not None
    await rated_repo.update_metadata(locked.id, mode=WriteMode.MANUAL, scores={"manual": 3.0})
    before = {m.number: m.updated_at for m in (await rated_repo.list_metadata(limit=50))[0]}
    hook = AsyncMock()
    rated_repo.set_media_hook(hook)
    # 每批 2 行: 覆盖跨批推进.
    monkeypatch.setattr("amane.db.repos.metadata._RATING_BATCH_SIZE", 2)

    changed = await rated_repo.recompute_ratings(_WEIGHTED)

    ratings = {m.number: m.rating for m in (await rated_repo.list_metadata(limit=50))[0]}
    # R-3 无评分仍为 None; R-4 已锁定, 保持锁定值.
    assert ratings == {"R-1": 8.09, "R-2": 8.18, "R-3": None, "R-4": 3.0, "R-5": 6.18}
    assert changed == 3
    assert {m.number: m.updated_at for m in (await rated_repo.list_metadata(limit=50))[0]} == before
    hook.metadata_changed.assert_not_called()

    # 同一配置再次重算不改动任何行; 换回 priority 则恢复首值.
    assert await rated_repo.recompute_ratings(_WEIGHTED) == 0
    assert await rated_repo.recompute_ratings(_PRIORITY) == 3
    assert await _rating(rated_repo, "R-1") == 6.0


@pytest.mark.asyncio
async def test_recompute_on_empty_library(rated_repo: Repository) -> None:
    assert await rated_repo.recompute_ratings(_WEIGHTED) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("order", "expected"),
    [
        (SortOrder.DESC, ["Q", "P", "NONE"]),
        (SortOrder.ASC, ["NONE", "P", "Q"]),
    ],
)
async def test_sort_by_score_uses_rating(rated_repo: Repository, order: SortOrder, expected: list[str]) -> None:
    # 首值口径下 P (9.5) 高于 Q (6.0); 综合评分里 P 被另一站的大量低分拉低.
    await rated_repo.upsert_metadata(number="P", scores={"a": 9.5, "b": 2.0}, raw=_raw(a=1, b=99))
    await rated_repo.upsert_metadata(number="Q", scores={"a": 6.0}, raw=_raw(a=100))
    await rated_repo.upsert_metadata(number="NONE", scores={})

    items, _ = await rated_repo.list_metadata(sort_by=MetadataSortField.SCORE, order=order)
    assert [m.number for m in items] == expected
