"""POST /media/batch/update-nfo-rating: 就地把 NFO 的 <rating> 校正为条目的生效分."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio

from amane.api.models import NfoRatingCounts
from amane.db.repo_types import WriteMode
from amane.handlers import LibraryTaskLocks, TestModeUndoHandler, TestModeUndoPayload, nfo_rating
from amane.library.journal import ChangeJournal
from amane.media.nfo_marks import NfoRatingOutcome
from tests.helpers import tree_snapshot

if TYPE_CHECKING:
    from collections.abc import Callable

    from fastapi import FastAPI
    from httpx2 import AsyncClient

    from amane.app.runtime import AppRuntime
    from amane.db.repository import Repository

NFO = "<movie>\n  <title>T</title>\n  <actor>\n    <name>A</name>\n  </actor>\n  <rating>5.00</rating>\n</movie>\n"
OLD = b"old-mdcx-image"


@dataclass
class Case:
    media_id: int
    library_id: int
    metadata_id: int | None
    library_root: Path
    folder: Path
    video: Path

    @property
    def nfo(self) -> Path:
        return self.video.with_suffix(".nfo")


@pytest_asyncio.fixture(autouse=True)
async def _pin_prior_mean(client: AsyncClient) -> None:
    """用例按先验均分 C=8 推算期望 (单来源 8.0 分 → 8.00), 固定下来与默认值脱钩."""
    assert (await client.patch("config", json={"rating": {"prior_mean": 8.0}})).status_code == 200


@pytest.fixture
def runtime(app: FastAPI, client: AsyncClient) -> AppRuntime:
    return app.state.runtime


@pytest_asyncio.fixture
async def make_case(seed_library: Repository, safe_path: Path) -> Callable[..., Any]:
    counter = 0

    async def make(
        *,
        scores: dict[str, float] | None = None,
        user_rating: float | None = None,
        nfo: str | None = NFO,
        bound: bool = True,
        video: bool = True,
        **library: Any,
    ) -> Case:
        nonlocal counter
        counter += 1
        root = safe_path / f"lib{counter}"
        folder = root / "ABC-123"
        folder.mkdir(parents=True)
        lib = await seed_library.create_library(name=f"lib{counter}", path=str(root), **library)
        assert lib.id is not None
        video_path = folder / "ABC-123.mp4"
        if video:
            video_path.write_bytes(b"video")
        if nfo is not None:
            video_path.with_suffix(".nfo").write_text(nfo, encoding="utf-8", newline="")
        for name in ("thumb.jpg", "poster.jpg"):
            (folder / name).write_bytes(OLD)
        metadata_id: int | None = None
        if bound:
            metadata = await seed_library.upsert_metadata(number=f"ABC-{counter}23", scores=scores or {})
            assert metadata.id is not None
            metadata_id = metadata.id
            if user_rating is not None:
                await seed_library.update_metadata(metadata.id, mode=WriteMode.MANUAL, user_rating=user_rating)
        media = await seed_library.create_media_file(library_id=lib.id, path=str(video_path), metadata_id=metadata_id)
        assert media.id is not None
        return Case(media.id, lib.id, metadata_id, root, folder, video_path)

    return make


def _snapshot(folder: Path) -> dict[str, tuple[bytes, int]]:
    """内容与 mtime."""
    return {
        p.relative_to(folder).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns)
        for p in folder.rglob("*")
        if p.is_file()
    }


def _without_nfo(files: dict[str, tuple[bytes, int]]) -> dict[str, tuple[bytes, int]]:
    return {name: value for name, value in files.items() if not name.endswith((".nfo", ".nfo.bak"))}


async def _run(client: AsyncClient, *ids: int) -> dict[str, Any]:
    resp = await client.post("media/batch/update-nfo-rating", json={"ids": list(ids)})
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("scores", "user_rating", "nfo", "outcome", "expected_nfo"),
    [
        pytest.param(
            {"a": 8.0}, 9.5, NFO, "changed", NFO.replace("5.00", "9.50"), id="personal-rating-replaces-composite"
        ),
        pytest.param({"a": 8.0}, None, NFO, "changed", NFO.replace("5.00", "8.00"), id="composite-when-no-personal"),
        pytest.param({}, 0.0, NFO, "changed", NFO.replace("5.00", "0.00"), id="personal-zero-is-a-value"),
        pytest.param({"a": 8.0}, 5.0, NFO, "unchanged", NFO, id="same-value-not-written"),
        pytest.param({}, None, NFO, "skipped_no_rating", NFO, id="no-effective-score-leaves-file"),
        pytest.param(
            {"a": 8.0},
            None,
            "<movie>\n  <title>T</title>\n</movie>\n",
            "changed",
            "<movie>\n  <title>T</title>\n  <rating>8.00</rating>\n</movie>\n",
            id="missing-rating-inserted",
        ),
        pytest.param({"a": 8.0}, None, None, "no_nfo", None, id="no-nfo"),
        pytest.param(
            {"a": 8.0}, None, "<movie>\n  <title>半截", "failed", "<movie>\n  <title>半截", id="broken-nfo-fails"
        ),
    ],
)
async def test_batch_outcomes(
    client: AsyncClient,
    make_case: Callable[..., Any],
    seed_library: Repository,
    scores: dict[str, float],
    user_rating: float | None,
    nfo: str | None,
    outcome: str,
    expected_nfo: str | None,
) -> None:
    case = await make_case(scores=scores, user_rating=user_rating, nfo=nfo)
    before_meta = await seed_library.get_metadata(case.metadata_id) if case.metadata_id else None
    before_files = _snapshot(case.folder)

    body = await _run(client, case.media_id)

    (item,) = body["results"]
    assert item["nfo"] == outcome
    assert body["counts"][outcome] == 1 and sum(body["counts"].values()) == 1
    assert body["missing"] == []
    if expected_nfo is None:
        assert not case.nfo.exists()
    else:
        assert case.nfo.read_text(encoding="utf-8") == expected_nfo
    if outcome == "failed":
        assert item["notes"]
    # 只动 NFO (及其首次备份 .nfo.bak): 图片与文件名不变, 条目不变.
    after_files = _snapshot(case.folder)
    assert _without_nfo(after_files) == _without_nfo(before_files)
    if outcome in ("unchanged", "skipped_no_rating", "no_nfo", "failed"):
        assert after_files == before_files
    after_meta = await seed_library.get_metadata(case.metadata_id) if case.metadata_id else None
    assert after_meta == before_meta


@pytest.mark.asyncio(loop_scope="function")
async def test_unbound_and_link_template_and_missing_video_are_skipped(
    client: AsyncClient, make_case: Callable[..., Any], tmp_path: Path
) -> None:
    unbound = await make_case(bound=False)
    linked = await make_case(scores={"a": 8.0}, link_template=str(tmp_path / "links" / "{number}.strm"))
    gone = await make_case(scores={"a": 8.0}, video=False)

    body = await _run(client, unbound.media_id, linked.media_id, gone.media_id)

    assert [r["nfo"] for r in body["results"]] == ["skipped_unbound", "skipped_link", "failed"]
    assert body["results"][2]["notes"] == ["视频不存在"]
    for case in (unbound, linked, gone):
        assert case.nfo.read_text(encoding="utf-8") == NFO


@pytest.mark.asyncio(loop_scope="function")
async def test_failure_does_not_stop_the_batch_and_counts_missing(
    client: AsyncClient, make_case: Callable[..., Any]
) -> None:
    """跨库的多个视频按请求顺序返回; 重复 id 只处理一次; 不存在的 id 进 missing; 一个失败不影响其余."""
    broken = await make_case(scores={"a": 8.0}, nfo="<movie>\n  <title>半截")
    fine = await make_case(user_rating=6.0)

    body = await _run(client, broken.media_id, 999_999, fine.media_id, broken.media_id)

    assert [r["id"] for r in body["results"]] == [broken.media_id, fine.media_id]
    assert [r["nfo"] for r in body["results"]] == ["failed", "changed"]
    assert body["missing"] == [999_999]
    assert NfoRatingCounts.model_validate(body["counts"]) == NfoRatingCounts(failed=1, changed=1)
    assert set(body["counts"]) == {outcome.value for outcome in NfoRatingOutcome}
    assert "<rating>6.00</rating>" in fine.nfo.read_text(encoding="utf-8")


@pytest.mark.asyncio(loop_scope="function")
async def test_nfo_follows_library_template(client: AsyncClient, make_case: Callable[..., Any]) -> None:
    """已绑定条目优先改整理模板算出的 NFO 路径, 不碰视频旁的同名 NFO."""
    case = await make_case(scores={"a": 8.0}, nfo_template="{link_dir}/movie.nfo")
    templated = case.folder / "movie.nfo"
    templated.write_text(NFO, encoding="utf-8", newline="")

    (item,) = (await _run(client, case.media_id))["results"]

    assert item["nfo"] == "changed"
    assert "<rating>8.00</rating>" in templated.read_text(encoding="utf-8")
    assert case.nfo.read_text(encoding="utf-8") == NFO


@pytest.mark.asyncio(loop_scope="function")
async def test_rating_follows_personal_rating_changes(
    client: AsyncClient, make_case: Callable[..., Any], seed_library: Repository
) -> None:
    """个人评分变化后需手动点按钮才改 NFO; 清空个人评分后按钮把 NFO 恢复为综合评分."""
    case = await make_case(scores={"a": 8.0}, nfo="<movie>\n</movie>\n")
    assert case.metadata_id is not None

    await seed_library.update_metadata(case.metadata_id, mode=WriteMode.MANUAL, user_rating=9.0)
    assert case.nfo.read_text(encoding="utf-8") == "<movie>\n</movie>\n"
    await _run(client, case.media_id)
    assert "<rating>9.00</rating>" in case.nfo.read_text(encoding="utf-8")

    await seed_library.update_metadata(case.metadata_id, mode=WriteMode.MANUAL, user_rating=None)
    (item,) = (await _run(client, case.media_id))["results"]
    assert item["nfo"] == "changed" and item["old"] == "9.00"
    assert "<rating>8.00</rating>" in case.nfo.read_text(encoding="utf-8")


@pytest.mark.asyncio(loop_scope="function")
async def test_library_lock_held_returns_409_and_changes_nothing(
    client: AsyncClient, runtime: AppRuntime, make_case: Callable[..., Any]
) -> None:
    case = await make_case(scores={"a": 8.0})
    other = await make_case(scores={"a": 8.0})
    lock = await runtime.library_locks.get(other.library_id)

    async with lock:
        resp = await client.post("media/batch/update-nfo-rating", json={"ids": [case.media_id, other.media_id]})

    assert resp.status_code == 409
    assert resp.json()["detail"] == "该库有整理或删除任务正在执行, 请稍后重试"
    assert case.nfo.read_text(encoding="utf-8") == NFO
    assert other.nfo.read_text(encoding="utf-8") == NFO


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("ids", [[], list(range(1001))], ids=["empty", "over-limit"])
async def test_rejects_invalid_id_lists(client: AsyncClient, ids: list[int]) -> None:
    resp = await client.post("media/batch/update-nfo-rating", json={"ids": ids})
    assert resp.status_code == 422


@pytest.mark.asyncio(loop_scope="function")
async def test_test_mode_records_write_and_undo_restores(
    client: AsyncClient,
    make_case: Callable[..., Any],
    seed_library: Repository,
    test_mode_journal: ChangeJournal,
) -> None:
    """测试模式: NFO 写入按「保全原件 + 创建新件」记账, 库内不留临时文件, 撤回后目录树逐字节回到原样."""
    case = await make_case(scores={"a": 8.0})
    before = tree_snapshot(case.library_root)

    (item,) = (await _run(client, case.media_id))["results"]

    assert item["nfo"] == "changed"
    assert test_mode_journal.effective_entries()
    assert not list(case.folder.glob("*.tmp"))
    assert "<rating>8.00</rating>" in case.nfo.read_text(encoding="utf-8")

    result = await TestModeUndoHandler(seed_library, library_locks=LibraryTaskLocks()).handle(TestModeUndoPayload())

    assert result.success is True and result.result is not None
    assert (result.result.skipped, result.result.failed) == (0, 0)
    assert tree_snapshot(case.library_root) == before
    assert test_mode_journal.effective_entries() == []


@pytest.mark.asyncio(loop_scope="function")
async def test_template_render_failure_falls_back_to_video_side(
    client: AsyncClient, make_case: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """模板渲染失败: NFO 退回视频旁口径照常更新, 原因记在结果的 notes 里."""
    case = await make_case(scores={"a": 8.0})

    async def broken(*args: object, **kwargs: object) -> None:
        raise ValueError("模板坏了")

    monkeypatch.setattr(nfo_rating, "render_companion_paths", broken)

    (item,) = (await _run(client, case.media_id))["results"]

    assert item["nfo"] == "changed"
    assert item["notes"] == ["附属文件路径渲染失败, 按视频旁口径查找 NFO: 模板坏了"]
    assert "<rating>8.00</rating>" in case.nfo.read_text(encoding="utf-8")
