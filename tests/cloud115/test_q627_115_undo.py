"""(fork, Q627) 115: 手填值、原版核实表的结论经修改记录取回; 撤销移动 / 复制 / 换包后不留下归档标记."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from amane.cloud115.apply import Applier
from amane.cloud115.classify import Classifier
from amane.cloud115.plan import Cloud115PlanKind
from amane.cloud115.repack.pipeline import batch_of
from amane.cloud115.scope import Scope
from amane.db.cloud115_models import Cloud115OriginalProblem, Cloud115OriginalStatus
from amane.db.repos.cloud115_originals import OriginalQuery

from ..undo_snapshot import assert_restored, snapshot
from .repack.test_service import CONFIG, Stage, _settled, stage  # noqa: F401
from .repack.test_sync_originals import _seed, _sources
from .test_copy_mode import Watched
from .test_flow import ALL_KINDS, _apply, _messy, _scan, _undo
from .test_resume import _run
from .test_undo_moves import _COPY, _undo as _undo_copies

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")

_SCANNED = {"cloud115_files": {"seen_scan", "listed_scan"}}


async def _restore_last(repo: Repository, kind: str) -> None:
    records, _ = await repo.list_undo_records(kind=kind, limit=1)
    assert records, "没有修改记录"
    assert await repo.restore_undo(records[0].id or 0) is not None


async def _marks(repo: Repository) -> list[str]:
    return (await snapshot(repo))["cloud115_marks"]


async def test_annotated_values_can_be_restored(repo: Repository) -> None:
    await _scan(_messy(), repo)
    row = next(r for r in await repo.cloud115_files() if r.name == "MIDE-500-cd1.mp4")
    await repo.cloud115_annotate(row.id, manual_number="AAA-001", hold=True, version="DMM")
    before = await snapshot(repo)

    await repo.cloud115_annotate(row.id, manual_number="BBB-002", hold=False, version="")
    await _restore_last(repo, "cloud115_annotate")

    assert_restored(before, await snapshot(repo))


async def _originals(repo: Repository) -> dict[str, int]:
    await repo.cloud115_sync_originals([_seed("p"), _seed("q")])
    rows, _ = await repo.cloud115_query_originals(OriginalQuery(), offset=0, limit=9)
    ids = {row.source_id: row.id for row in rows if row.id is not None}
    await repo.cloud115_change_original(
        ids["q"], status=Cloud115OriginalStatus.PROBLEM, problem=Cloud115OriginalProblem.MISSING_VOLUME, detail="缺卷 2"
    )
    return ids


async def test_ignored_problem_original_can_be_restored(repo: Repository) -> None:
    ids = await _originals(repo)
    before = await snapshot(repo)

    await repo.cloud115_ignore_originals([ids["q"]])
    await _restore_last(repo, "cloud115_original")

    assert_restored(before, await snapshot(repo))


async def test_retried_problem_original_can_be_restored(repo: Repository) -> None:
    ids = await _originals(repo)
    before = await snapshot(repo)

    await repo.cloud115_retry_originals([ids["q"]], acceptable=(Cloud115OriginalProblem.MISSING_VOLUME,))
    await _restore_last(repo, "cloud115_original")

    assert_restored(before, await snapshot(repo))


@pytest.mark.parametrize(
    "seeds",
    [
        pytest.param([_seed("p")], id="deleted"),
        pytest.param([_seed("p"), _seed("q", sources=_sources("q", sha1="B"))], id="reset"),
    ],
)
async def test_problem_lost_by_sync_can_be_restored(repo: Repository, seeds: list[Any]) -> None:
    await _originals(repo)
    before = await snapshot(repo)

    await repo.cloud115_sync_originals(seeds)
    await _restore_last(repo, "cloud115_original")

    after = await snapshot(repo)
    assert_restored(before, after, columns={"cloud115_originals": {"sources"}})


async def test_problem_comes_back_onto_a_picked_again_original(repo: Repository) -> None:
    await _originals(repo)
    before = await snapshot(repo)

    await repo.cloud115_sync_originals([_seed("p")])
    await repo.cloud115_sync_originals([_seed("p"), _seed("q")])
    await _restore_last(repo, "cloud115_original")

    assert_restored(before, await snapshot(repo), columns={"cloud115_originals": {"id"}})


async def test_undone_move_leaves_no_marks(repo: Repository) -> None:
    fake = _messy()
    await _scan(fake, repo)
    before = await _marks(repo)
    await _apply(fake, repo, ALL_KINDS)
    assert await _marks(repo) != before

    await _undo(fake, repo, 7)

    assert await _marks(repo) == before


async def test_undone_copy_leaves_no_marks(repo: Repository) -> None:
    fake = Watched()
    fake.add("/片/甲/SSIS-001.mp4", size=9, sha1="A" * 40)
    fake.add("/片/乙/SSIS-003.mp4", size=7, sha1="C" * 40)
    await _scan(fake, repo, _COPY)
    before = await snapshot(repo)
    kinds = set(Cloud115PlanKind) - {Cloud115PlanKind.RESTORE_ORIGINALS}
    assert (await _run(fake, repo, _COPY, kinds)).copied

    await _undo_copies(fake, repo, 7, 20)

    assert_restored(before, await snapshot(repo), allowed=("cloud115_ops", "cloud115_scans"), columns=_SCANNED)


async def test_undone_swap_leaves_no_marks(stage: Stage) -> None:  # noqa: F811
    repo = stage.bench.repo
    before = await _marks(repo)
    stage.service.start()
    await stage.service.begin(trial=1)
    await _settled(stage)
    [row], _ = await repo.cloud115_query_originals(
        OriginalQuery(status=Cloud115OriginalStatus.VERIFIED), offset=0, limit=9
    )
    assert row.id is not None
    async with stage.service.hub.quiet():
        scope, classifier = Scope.from_config(CONFIG), Classifier.from_config(CONFIG)
        applier = Applier(
            stage.bench.cloud,
            repo,
            classifier,
            batch=99,
            scan_id=1,
            scope=scope,
            step_limit=None,
            page_size=100,
            read_only=lambda _: False,
        )
        await applier.undo(batch_of(row.id))

    assert await _marks(repo) == before
