"""(fork, Q336) 刮削交给第二层的演员表上下文 (``CastWrite``)、离线采用的运行编号与重算的改动预览.

``trigger_for_task`` (S1) 与解释器 (S2) 在这里都换成假的: 只核刮削这一侧交出去的内容.
"""

from __future__ import annotations

import dataclasses
from collections.abc import AsyncGenerator, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio

from amane.crawlers.models import MediaMetadata
from amane.db.models import MetadataActor
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.handlers import scrape as scrape_module
from amane.handlers.rule_rerun import adopt_payload
from amane.handlers.scrape_sandbox import SandboxOutcome
from amane.lineage import cast_changes as cc
from amane.lineage import recompute as store_api
from amane.lineage import runtime as lineage_runtime
from amane.lineage.cast_changes import CastChange, CastMember, CastTrigger, CastWrite, ChangeKind, Reason, TriggerKind
from amane.lineage.store import LineageStore
from amane.observability.recorder import _recorder_ctx
from amane.parsing import ContentType
from tests.aggregate.moon_data import yonaka
from tests.handlers.sandbox_support import Factory, hot

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore

DMM, BUS = "dmm", "javbus"
NUMBER = "MOON-003"


@pytest_asyncio.fixture
async def lineage(tmp_path: Path) -> AsyncGenerator[LineageStore]:
    store = LineageStore(tmp_path / "lineage.db")
    lineage_runtime.set_store(store)
    token = _recorder_ctx.set(None)
    yield store
    _recorder_ctx.reset(token)
    lineage_runtime.set_store(None)
    await store.close()


def _explain(changes: Sequence[CastChange], **_: Any) -> list[CastChange]:
    return [
        dataclasses.replace(
            c, reason=Reason.UNEXPLAINED if c.change is ChangeKind.REMOVED else Reason.MULTI_SOURCE, reason_text="x"
        )
        for c in changes
    ]


@pytest.fixture
def written(monkeypatch: pytest.MonkeyPatch) -> list[CastWrite]:
    """截下交给 ``record_scrape`` 的 ``CastWrite``, 并像第二层那样调一次 ``annotate``."""
    seen: list[CastWrite] = []
    real = scrape_module.record_scrape

    async def capture(*args: Any, cast: CastWrite | None = None, **kwargs: Any) -> int:
        assert cast is not None and cast.annotate is not None
        seen.append(cast)
        cast.annotate(
            [
                CastChange(metadata_id=1, number=NUMBER, change=kind, person=name, person_key=name)
                for kind, name in _diff(cast)
            ]
        )
        return await real(*args, cast=cast, **kwargs)

    async def trigger(*_: Any, adopt_run_id: str | None = None) -> CastTrigger:
        kind = TriggerKind.ADOPT if adopt_run_id else TriggerKind.SCRAPE
        return CastTrigger(kind=kind, run_id=adopt_run_id)

    monkeypatch.setattr(scrape_module, "record_scrape", capture)
    monkeypatch.setattr(scrape_module, "trigger_for_task", trigger)
    monkeypatch.setattr(scrape_module, "annotate_from_result", _explain)
    return seen


def _diff(write: CastWrite) -> list[tuple[ChangeKind, str]]:
    before = {m.name for m in write.before or ()}
    after = {m.name for m in write.after}
    return [(ChangeKind.ADDED, n) for n in sorted(after - before)] + [
        (ChangeKind.REMOVED, n) for n in sorted(before - after)
    ]


async def _scrape(
    repo: Repository, resource_store: ResourceStore, actors: list[str], payload: ScrapePayload | None = None
) -> Any:
    data: dict[str, MediaMetadata] = {site: yonaka(actors=actors) for site in (DMM, BUS)}
    handler = ScrapeHandler(
        repo=repo, factory=Factory(data), resource_store=resource_store, pipeline_config=hot([DMM, BUS])
    )
    # 不复用库里的快照: 第二次刮削要拿到新名单
    result = await handler.handle(
        payload or ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, use_cache=set())
    )
    assert result.success and result.result is not None
    return result.result


@pytest.mark.asyncio
async def test_scrape_hands_before_after_and_reports_unexplained(
    repo: Repository, resource_store: ResourceStore, lineage: LineageStore, written: list[CastWrite]
) -> None:
    first = await _scrape(repo, resource_store, ["花子", "桜"])
    assert written[-1].before == []
    assert sorted(m.name for m in written[-1].after) == ["桜", "花子"]
    assert all(m.actor_id is not None for m in written[-1].after)
    assert not [w for w in first.warnings if "unexplained" in w]

    second = await _scrape(repo, resource_store, ["花子", "葵"])
    write = written[-1]
    before, after = write.before or [], list(write.after)
    assert sorted(m.name for m in before) == ["桜", "花子"]
    assert sorted(m.name for m in after) == ["花子", "葵"]
    assert {m.actor_id for m in before if m.name == "花子"} == {m.actor_id for m in after if m.name == "花子"}
    assert write.trigger is not None and write.trigger.kind is TriggerKind.SCRAPE
    assert [w for w in second.warnings if "unexplained" in w and "桜" in w]


@pytest.mark.asyncio
async def test_offline_adopt_carries_the_run_id(
    repo: Repository, resource_store: ResourceStore, lineage: LineageStore, written: list[CastWrite]
) -> None:
    await _scrape(repo, resource_store, ["花子"])
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None
    assert adopt_payload(meta).adopt_run_id is None
    payload = adopt_payload(meta, "run-7")
    await _scrape(repo, resource_store, ["花子"], payload)
    trigger = written[-1].trigger
    assert trigger is not None and (trigger.kind, trigger.run_id) == (TriggerKind.ADOPT, "run-7")


@pytest.mark.asyncio
async def test_cast_context_failure_does_not_fail_the_scrape(
    repo: Repository, resource_store: ResourceStore, lineage: LineageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(*_: Any, **__: Any) -> Any:
        raise OSError("unreadable")

    monkeypatch.setattr(repo, "get_movie_cast_members", boom)
    await _scrape(repo, resource_store, ["花子"])
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and meta.actors == ["花子"]


@pytest.mark.asyncio
async def test_scrape_records_a_link_only_change_as_relink(
    repo: Repository, resource_store: ResourceStore, lineage: LineageStore
) -> None:
    """名单没变、这次刮削只是把演员重新挂上 (真实的记录与解释器)."""
    await _scrape(repo, resource_store, ["花子", "桜"])
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and meta.id is not None
    ids = dict(await repo.get_movie_cast_members(meta.id))
    async with repo._write_session() as session:
        link = await session.get(MetadataActor, (meta.id, ids["花子"]))
        assert link is not None
        await session.delete(link)
        await session.commit()

    second = await _scrape(repo, resource_store, ["花子", "桜"])

    rows = [r.change for r in await cc.list_for_movie(await lineage.connection(), meta.id)]
    [change] = [c for c in rows if c.change is ChangeKind.RELINKED]
    assert (change.person, change.person_before, change.reason) == ("花子", "花子", Reason.RELINK)
    assert (change.actor_id_before, change.actor_id) == (None, ids["花子"])
    assert not [w for w in second.warnings if "unexplained" in w]


def _outcome(result: Any) -> SandboxOutcome:
    return SandboxOutcome(
        metadata=None,  # type: ignore[arg-type]
        field_sources={},
        item_sources={},
        aggregate_result=result,
    )


@pytest.mark.asyncio
async def test_recompute_preview_explains_the_cast_diff(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    from amane.aggregate import cast_explain

    meta = await repo.upsert_metadata(number="PV-1", actors=["花子", "桜"])
    assert meta.id is not None
    before = [CastMember(*item) for item in await repo.get_movie_cast_members(meta.id)]
    assert [m.name for m in before] == ["花子", "桜"] and all(m.actor_id for m in before)
    monkeypatch.setattr(cast_explain, "annotate_from_result", _explain)
    monkeypatch.setattr(store_api, "annotate_from_result", _explain)
    preview = store_api.cast_preview(meta, _outcome(object()), before, ["花子"])
    assert [(i["change"], i["person"], i["reason"]) for i in preview] == [("removed", "桜", "unexplained")]
    assert "event_key" not in preview[0] and "anchor" not in preview[0]
    row = store_api.result_row(
        run_id="r",
        metadata_id=meta.id,
        number="PV-1",
        variant="",
        status="differs",
        comparison=store_api.Comparison(
            status="differs",
            changed=["actors"],
            detail={"actors": {"stored": ["花子", "桜"], "candidate": ["花子"]}},
            cast_changes=preview,
        ),
    )
    assert store_api.unpack_detail(row["detail"])["cast_changes"] == preview


@pytest.mark.asyncio
async def test_recompute_preview_failure_is_not_fatal(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_: Any, **__: Any) -> Any:
        raise NotImplementedError

    meta = await repo.upsert_metadata(number="PV-2", actors=["花子"])
    monkeypatch.setattr(store_api, "annotate_from_result", boom)
    assert store_api.cast_preview(meta, _outcome(object()), ["花子"], ["葵"]) == []
