"""RECOMPUTE: 离线重算任务 — 规则变了标出差异、不写主库 / 第二层 / 第一层、单部失败不影响其它、续跑、采用 (``offline=True``) 写出的值等于候选值."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio

from amane.aggregate.edition_decision import EditionTolerance
from amane.aggregate.stale import IDENTITY_MARK, identity_mark
from amane.config import HotSettings
from amane.db.models import TaskType
from amane.enums import GenreMappingAction, GenreMappingOrigin
from amane.handlers import RecomputeHandler, RecomputePayload, ScrapeHandler, ScrapePayload
from amane.lineage import recompute as store_api
from amane.lineage import runtime as lineage_runtime
from amane.lineage.rule_reruns import rerun_rule_ids
from amane.lineage.store import LineageStore
from amane.media.pipeline import MaterializedImages
from amane.observability.recorder import _recorder_ctx
from amane.parsing import ContentType
from amane.parsing.genre_canon import load_genres
from amane.sources import runtime as sources_runtime
from amane.sources.store import SourcesStore
from tests.aggregate.moon_data import yonaka
from tests.handlers.sandbox_support import Factory, ForbiddenClient, SpyRepo, hot

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore

DMM, BUS = "dmm", "javbus"
NUMBER = "MOON-003"


@pytest_asyncio.fixture
async def layers(tmp_path: Path) -> AsyncGenerator[tuple[LineageStore, SourcesStore]]:
    lineage = LineageStore(tmp_path / "lineage.db")
    sources = SourcesStore(tmp_path / "sources.db")
    lineage_runtime.set_store(lineage)
    sources_runtime.set_store(sources)
    token = _recorder_ctx.set(None)
    yield lineage, sources
    _recorder_ctx.reset(token)
    lineage_runtime.set_store(None)
    sources_runtime.set_store(None)
    await lineage.close()
    await sources.close()


def _data() -> dict:
    return {DMM: yonaka(plot="あらすじ", tags=["羞辱", "巨乳"]), BUS: yonaka(studio="Studio B", tags=["巨乳"])}


def _handler(repo: Repository, store: ResourceStore, *, spy: bool = False) -> tuple[ScrapeHandler, Factory]:
    factory = Factory(_data())
    cfg: HotSettings = hot([DMM, BUS])
    handler = ScrapeHandler(
        repo=SpyRepo(repo) if spy else repo,  # type: ignore[arg-type]
        factory=factory,
        resource_store=store,
        pipeline_config=cfg,
        web_client=ForbiddenClient() if spy else None,  # type: ignore[arg-type]
    )
    return handler, factory


async def _first_scrape(repo: Repository, store: ResourceStore) -> int:
    handler, _ = _handler(repo, store)
    result = await handler.handle(ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED))
    assert result.success and result.result is not None and result.result.metadata_id is not None
    return result.result.metadata_id


def _recompute(repo: Repository, store: ResourceStore) -> tuple[RecomputeHandler, Factory]:
    scrape, factory = _handler(repo, store, spy=True)
    return RecomputeHandler(repo, scrape, lambda: HotSettings().rating), factory


async def _snapshot(repo: Repository, lineage: LineageStore, metadata_id: int) -> dict:
    meta = await repo.get_metadata(metadata_id)
    assert meta is not None
    return {
        "updated_at": meta.updated_at,
        "tags": list(meta.tags),
        "raw": meta.raw,
        "values": len(await lineage.rows("field_values", current=False)),
        "judgments": len(await lineage.rows("identity_judgments", current=False)),
    }


@pytest.mark.asyncio
async def test_finished_run_logs_one_summary_event(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """离线重算跑完记一条 ``recompute finished`` 汇总 (范围、各状态数、耗时), 不含逐片内容."""
    from structlog.testing import capture_logs

    metadata_id = await _first_scrape(repo, resource_store)
    handler, _ = _recompute(repo, resource_store)
    with capture_logs() as logs:
        outcome = await handler.handle(
            RecomputePayload(scope="metadata_ids", metadata_ids=[metadata_id], max_per_second=200)
        )
    assert outcome.success
    (line,) = [r for r in logs if r["event"] == "recompute finished"]
    assert line["log_level"] == "info"
    assert (line["total"], line["done"], line["same"], line["differs"], line["failed"]) == (1, 1, 1, 0, 0)
    assert line["scope"] == "metadata_ids" and line["run_id"] and isinstance(line["duration_s"], float)


@pytest.mark.asyncio
async def test_unchanged_rules_give_same_and_write_nothing_but_the_recompute_tables(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore]
) -> None:
    lineage, _ = layers
    metadata_id = await _first_scrape(repo, resource_store)
    before = await _snapshot(repo, lineage, metadata_id)
    handler, factory = _recompute(repo, resource_store)

    outcome = await handler.handle(
        RecomputePayload(scope="metadata_ids", metadata_ids=[metadata_id], max_per_second=200)
    )

    assert outcome.success and outcome.result is not None
    result = outcome.result
    assert (result.total, result.done, result.same, result.differs, result.failed) == (1, 1, 1, 0, 0)
    assert result.complete and result.last_id == metadata_id
    assert {"upsert_metadata", "lineage_record"} <= set(result.blocked_side_effects)
    assert await _snapshot(repo, lineage, metadata_id) == before
    assert factory.total_fetches() == 0
    row = await store_api.get_result(lineage, metadata_id)
    assert row is not None and row["status"] == "same" and row["detail"] == {}


@pytest.mark.asyncio
async def test_rule_change_shows_up_as_a_tags_difference_and_adopting_writes_the_candidate(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore]
) -> None:
    lineage, _ = layers
    metadata_id = await _first_scrape(repo, resource_store)
    before = await _snapshot(repo, lineage, metadata_id)
    # 规则变了: 「巨乳」现在归到类别「尻フェチ」.
    code = next(g.code for g in load_genres() if g.ja == "尻フェチ")
    await repo.set_genre_mapping("巨乳", GenreMappingAction.MAP, GenreMappingOrigin.MANUAL, code=code)
    handler, _ = _recompute(repo, resource_store)

    outcome = await handler.handle(
        RecomputePayload(scope="metadata_ids", metadata_ids=[metadata_id], max_per_second=200)
    )

    assert outcome.result is not None
    assert (outcome.result.differs, outcome.result.same) == (1, 0)
    assert outcome.result.by_field.get("tags") == 1
    assert await _snapshot(repo, lineage, metadata_id) == before  # 库里没动
    row = await store_api.get_result(lineage, metadata_id)
    assert row is not None and row["status"] == "differs" and "tags" in row["changed_fields"]
    candidate = row["detail"]["tags"]["candidate"]
    assert candidate != row["detail"]["tags"]["stored"] and "巨乳" not in candidate and "凌辱" in candidate

    # 采用: 离线刮削 (不请求、不调模型) 写出的值等于候选值.
    adopt, factory = _handler(repo, resource_store)
    adopted = await adopt.handle(
        ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, offline=True, no_organize=True)
    )
    assert adopted.success is True
    assert factory.total_fetches() == 0
    written = await repo.get_metadata(metadata_id)
    assert written is not None and written.tags == candidate


@pytest.mark.asyncio
async def test_rule_rerun_run_queues_adoption_of_differs(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """(fork) 规则登记的自动重跑: 跑完对有差异的片排离线采用 (后继任务); 不带这一项的运行照旧不排后续.
    「已重跑」不在这里记: 这时采用还没做 (且任务完成与记录不在一个事务里), 由调度在重算与采用都做完后记 (test_facet_rule_rerun)."""
    lineage, _ = layers
    metadata_id = await _first_scrape(repo, resource_store)
    code = next(g.code for g in load_genres() if g.ja == "尻フェチ")
    await repo.set_genre_mapping("巨乳", GenreMappingAction.MAP, GenreMappingOrigin.MANUAL, code=code)
    handler, factory = _recompute(repo, resource_store)

    plain = await handler.handle(RecomputePayload(scope="all", max_per_second=200))
    assert plain.result is not None and plain.result.differs == 1 and plain.followups == []

    outcome = await handler.handle(
        RecomputePayload(scope="all", max_per_second=200, adopt_differs=True, rule_change_ids=["PR142", "PR266"])
    )

    assert outcome.success and outcome.result is not None
    assert (outcome.result.differs, outcome.result.auto_adopted, outcome.result.auto_held) == (1, 1, [])
    (followup,) = outcome.followups
    assert followup.key == f"adopt:{metadata_id}" and followup.task_type is TaskType.SCRAPE
    assert followup.payload["offline"] is True and followup.payload["no_organize"] is True
    assert await rerun_rule_ids(lineage) == set()
    assert factory.total_fetches() == 0


@pytest.mark.asyncio
async def test_offline_rejudge_drops_the_old_exclusion_of_a_site_judged_usable(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """离线重判去掉旧标记按现行规则再核对, 判为可用、字段取自它时库里不再留着旧的排除标记 (没重判的标记见 test_scrape_frozen_sites)."""
    # 补认口径 (12-21 系列门槛): 系列名只有第三方给时, 要库里别的片上官方给过同名系列、且相似点够才取; 这里放一部同片商同前缀的官方片
    await repo.upsert_metadata(
        number="MOON-001", studio="Studio A", raw={"dmm": {"title": "前作", "series": "シリーズB"}}
    )
    # 片商取自 dmm: 被排除的 javbus 只供系列, 重判不触发「身份字段取自原本被排除的站」的保险
    factory = Factory(
        {
            DMM: yonaka(studio="Studio A"),
            BUS: yonaka(studio="Studio A", series="シリーズB"),
            "javdb": yonaka(studio="Studio A", series="シリーズB"),
        }
    )
    handler = ScrapeHandler(
        repo=repo, factory=factory, resource_store=resource_store, pipeline_config=hot([DMM, BUS, "javdb"])
    )
    first = await handler.handle(ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED))
    assert first.success and first.result is not None and first.result.metadata_id is not None
    meta = await repo.get_metadata(first.result.metadata_id)
    assert meta is not None and BUS in meta.raw
    marked = {**meta.raw[BUS], IDENTITY_MARK: identity_mark("excluded", "2026-12-01T00:00:00+00:00")}
    await repo.upsert_metadata(number=NUMBER, raw={**meta.raw, BUS: marked})
    fetched = factory.total_fetches()

    outcome = await handler.handle(
        ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, offline=True, no_organize=True)
    )

    assert outcome.success is True
    assert factory.total_fetches() == fetched
    written = await repo.get_metadata(first.result.metadata_id)
    assert written is not None
    assert written.series == "シリーズB" and written.field_sources.get("series") == BUS
    assert IDENTITY_MARK not in written.raw[BUS] and IDENTITY_MARK not in written.raw[DMM]


@pytest.mark.asyncio
async def test_one_failure_does_not_stop_the_batch_and_resume_continues(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore]
) -> None:
    lineage, _ = layers
    metadata_id = await _first_scrape(repo, resource_store)
    handler, _ = _recompute(repo, resource_store)

    outcome = await handler.handle(
        RecomputePayload(scope="metadata_ids", metadata_ids=[metadata_id, metadata_id + 500], max_per_second=200)
    )
    assert outcome.result is not None
    assert (outcome.result.same, outcome.result.failed, outcome.result.done) == (1, 1, 2)
    gone = await store_api.get_result(lineage, metadata_id + 500)
    assert gone is not None and gone["status"] == "failed" and gone["error"]

    run_id = outcome.result.run_id
    run = await store_api.get_run(lineage, run_id)
    assert run is not None and run["state"] == "done" and run["counts"]["done"] == 2
    # 续跑: 沿用编号与计数, 已做过的 (id 不大于 last_id) 不再做.
    again = await handler.handle(
        RecomputePayload(
            scope="metadata_ids", metadata_ids=[metadata_id, metadata_id + 500], run_id=run_id, max_per_second=200
        )
    )
    assert again.result is not None and again.result.done == 2 and again.result.run_id == run_id

    # (fork) 规则重跑缩小过的范围: 续跑按做过的跳过, 现查多出来的 id 更小的片照算, 做过的不重来
    narrowed = await handler.handle(
        RecomputePayload(
            scope="metadata_ids",
            metadata_ids=[0, metadata_id, metadata_id + 500],
            rule_change_ids=["N1"],
            run_id=run_id,
            max_per_second=200,
        )
    )
    assert narrowed.result is not None and narrowed.result.affected_only
    assert (narrowed.result.done, narrowed.result.same, narrowed.result.failed) == (3, 1, 2)


@pytest.mark.asyncio
async def test_movie_with_only_a_local_nfo_snapshot_is_no_online_source_not_failed(
    repo: Repository,
    resource_store: ResourceStore,
    layers: tuple[LineageStore, SourcesStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F1: 来源库只有旧 NFO 快照、在线刮削也「未找到元数据」的片 (NSPS-312 一类): 单列 ``no_online_source``, 不计 failed."""
    from amane.handlers import recompute as handler_module
    from amane.handlers.scrape_sandbox import SandboxRaw

    lineage, _ = layers
    metadata_id = await _first_scrape(repo, resource_store)
    nfo = {"title": "旧 NFO 标题"}

    async def only_nfo(*_args: object, **_kwargs: object) -> dict:
        return {"local_nfo": nfo}

    monkeypatch.setattr(handler_module, "current_snapshots", only_nfo)
    monkeypatch.setattr(handler_module, "build_sandbox_raw", lambda *_a: SandboxRaw(raw={"local_nfo": dict(nfo)}))
    handler, _ = _recompute(repo, resource_store)
    outcome = await handler.handle(
        RecomputePayload(scope="metadata_ids", metadata_ids=[metadata_id], max_per_second=200)
    )
    assert outcome.result is not None
    assert (outcome.result.failed, outcome.result.no_online_source, outcome.result.done) == (0, 1, 1)
    row = await store_api.get_result(lineage, metadata_id)
    assert row is not None and row["status"] == "no_online_source" and row["error"]


def test_site_states_export_demotion_identity_and_rescue_and_survive_the_detail_roundtrip() -> None:
    """E1: 各站状态 (降级及原因 / 身份判定 / 兜底站是否被采用与补上的字段) 进结果的 detail, 检查脚本直接读."""
    from types import SimpleNamespace

    outcome = SimpleNamespace(
        excluded=[{"site": "javlibrary", "dimensions": ["date"], "conflicts_with": ["dmm"]}],
        held=[{"site": "javdb", "dimensions": [], "basis": "file_witness"}],
        disputed=[{"site": "javbus", "dimensions": ["runtime"]}],
        demoted=[{"site": "r18dev", "dimensions": ["runtime"], "reason": "x"}],
        rescue_accepted=["avbase"],
        rescue_report=[
            {"site": "avbase", "key": "avbase", "status": "accepted", "fields": ["actors"]},
            {"site": "sougouwiki_film", "key": "sougouwiki_film", "status": "unused", "reason": None, "fields": []},
        ],
    )
    sites = store_api.site_states(outcome)
    assert sites["javlibrary"]["identity"] == {"status": "excluded", "dimensions": ["date"], "conflicts_with": ["dmm"]}
    assert sites["javdb"]["identity"]["status"] == "held" and sites["javbus"]["identity"]["status"] == "disputed"
    assert sites["r18dev"]["demoted"] == {"dimensions": ["runtime"], "reason": "x"}
    assert sites["avbase"] == {"rescue": "accepted", "rescue_adopted": True, "rescue_fields": ["actors"]}
    assert sites["sougouwiki_film"]["rescue_adopted"] is False and sites["sougouwiki_film"]["rescue_fields"] == []
    row = store_api.result_row(run_id="r", metadata_id=1, number="X-1", variant="", status="same", sites=sites)
    assert store_api.unpack_detail(row["detail"])["sites"] == sites


@pytest.mark.asyncio
async def test_cancel_mid_batch_never_moves_the_cursor_past_unsaved_results(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """取消发生在一批中间: 游标与计数只含已写进结果表的片, 续跑从那里接着做, 没有片被跳过."""
    import asyncio

    lineage, _ = layers
    first = await _first_scrape(repo, resource_store)
    handler, _ = _recompute(repo, resource_store)
    real = handler._one
    calls = 0

    async def cancelling(*args: object, **kwargs: object) -> dict:
        nonlocal calls
        calls += 1
        if calls == 3:
            raise asyncio.CancelledError
        return await real(*args, **kwargs)  # type: ignore[arg-type]

    handler._one = cancelling  # type: ignore[method-assign]
    ids = [first, first + 500, first + 501]
    running = 0
    inner = cancelling

    async def counted(*args: object, **kwargs: object) -> dict:
        nonlocal running
        running += 1
        try:
            return await inner(*args, **kwargs)
        finally:
            running -= 1

    handler._one = counted  # type: ignore[method-assign]
    with pytest.raises(asyncio.CancelledError):
        await handler.handle(RecomputePayload(scope="metadata_ids", metadata_ids=ids, batch=3, max_per_second=200))
    assert running == 0  # 抛出时同批的其它几部都已结束, 没有留在后台
    runs = await store_api.list_runs(lineage)
    run = runs[0]
    assert run["state"] == "interrupted"
    # 同一批里第 3 部取消 (前 2 部与它同时在跑, 等它们结束才抛出): 这一批没落表, 游标与计数都不能前进, 也不能有结果行
    assert run["last_id"] in (None, 0) and run["counts"].get("done", 0) == 0
    for metadata_id in ids:
        assert await store_api.get_result(lineage, metadata_id) is None
    handler._one = real  # type: ignore[method-assign]
    done = await handler.handle(
        RecomputePayload(scope="metadata_ids", metadata_ids=ids, batch=3, run_id=run["run_id"], max_per_second=200)
    )
    assert done.result is not None and done.result.done == 3
    assert all([await store_api.get_result(lineage, i) is not None for i in ids])


@pytest.mark.asyncio
async def test_rule_change_scope_selects_only_movies_not_yet_rerun(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore]
) -> None:
    lineage, _ = layers
    metadata_id = await _first_scrape(repo, resource_store)  # 刚刮过: 判定时间晚于任何已登记规则的生效时间
    handler, _ = _recompute(repo, resource_store)
    none_pending = await handler.handle(RecomputePayload(scope="rule_change_id", rule_change_id="PR142"))
    assert none_pending.result is not None and none_pending.result.total == 0
    unknown = await handler.handle(RecomputePayload(scope="rule_change_id", rule_change_id="NOPE"))
    assert unknown.success is False
    all_ = await handler.handle(RecomputePayload(scope="all", max_per_second=200))
    assert all_.result is not None and all_.result.total == 1 and metadata_id == all_.result.last_id
    # 结果表里每部片只留最新一次的结果行.
    conn = await lineage.connection()
    rows = await (await conn.execute("SELECT COUNT(*) FROM recompute_results WHERE superseded_by IS NULL")).fetchone()
    assert rows is not None and rows[0] == 1


def _outcome(**kw: object):
    from amane.aggregate.models import AggregatedMetadata
    from amane.handlers.scrape_sandbox import SandboxOutcome

    cand = AggregatedMetadata(number="X-1", **kw)  # type: ignore[arg-type]
    return cand, SandboxOutcome(metadata=cand, field_sources={}, item_sources={})


def test_compare_is_exact_marks_spelling_only_locked_and_needs_model() -> None:
    from amane.db.models import Metadata

    stored = Metadata(
        number="X-1", title="旧标题", studio="ＳＯＤ", tags=["巨乳"], locked_fields=["plot"], plot="手写简介"
    )
    cand, outcome = _outcome(title="旧标题", studio="sod", tags=["巨乳"], plot="新简介")
    cmp = store_api.compare(stored, outcome, HotSettings().rating)
    # S4: 写法不同 (全半角 / 大小写) 不再当 same: 算差异, 另标 spelling_only; 锁定的不计入
    assert cmp.status == "differs" and cmp.changed == ["studio"] and cmp.spelling_only == ["studio"]
    assert cmp.locked == ["plot"] and cmp.detail["studio"]["spelling_only"] is True
    # 标签 / 导演只是顺序不同不算差异; 演员名单顺序有意义 (主演在前), 顺序不同是差异
    stored2 = Metadata(number="X-1", tags=["甲", "乙"], directors=["丙", "丁"])
    _, outcome2 = _outcome(tags=["乙", "甲"], directors=["丁", "丙"])
    cmp2 = store_api.compare(stored2, outcome2, HotSettings().rating)
    assert cmp2.changed == [] and cmp2.status == "same"
    _, outcome2c = _outcome(tags=["乙", "丙"])
    cmp2c = store_api.compare(Metadata(number="X-1", tags=["甲", "乙"]), outcome2c, HotSettings().rating)
    assert cmp2c.changed == ["tags"] and cmp2c.spelling_only == []
    _, outcome2b = _outcome(tags=["ab"])
    cmp2b = store_api.compare(Metadata(number="X-1", tags=["ＡＢ"]), outcome2b, HotSettings().rating)
    assert cmp2b.changed == ["tags"] and cmp2b.spelling_only == ["tags"]
    # 完全相同才是 same
    stored3 = Metadata(number="X-1", title="T", tags=["甲"], studio="S")
    _, outcome3 = _outcome(title="T", tags=["甲"], studio="S")
    assert store_api.compare(stored3, outcome3, HotSettings().rating).status == "same"

    cand.title = "新标题"
    cmp = store_api.compare(stored, outcome, HotSettings().rating, labels=["translate:title"])
    assert cmp.needs_model == ["title"] or "title" in cmp.needs_model
    assert "title" not in cmp.changed  # 要模型才算得出的字段不计入差异


def test_compare_counts_an_image_that_left_the_candidates_as_a_difference() -> None:
    """图片不逐值比, 只看正在用的那张还在不在候选里: 不在就算差异 (采用后排「只重做图片」), 锁着的不算."""
    from amane.db.models import Metadata

    old, new = "https://old.invalid/a.jpg", "https://new.invalid/a.jpg"
    _, outcome = _outcome(title="T", thumb_urls=[new])
    cmp = store_api.compare(Metadata(number="X-1", title="T", thumb_urls=[old]), outcome, HotSettings().rating)
    assert cmp.status == "differs" and cmp.changed == ["thumb_urls"]
    assert cmp.detail["thumb_urls"] == {"stored": old, "candidate": new}
    kept = Metadata(number="X-1", title="T", thumb_urls=[old], locked_fields=["thumb_urls"])
    assert store_api.compare(kept, outcome, HotSettings().rating).status == "same"
    still_there = Metadata(number="X-1", title="T", thumb_urls=[new])
    assert store_api.compare(still_there, outcome, HotSettings().rating).status == "same"


def test_compare_counts_a_restorable_placeholder_cover_as_a_difference_unless_locked() -> None:
    """(fork, Q573) 现用网址是占位图、能换回记过的那张: 算差异 (采用后排「只重做图片」), 锁着的不算."""
    from amane.db.models import Metadata

    gone, old = "https://img.invalid/noimage.jpg", "https://img.invalid/old.jpg"
    _, outcome = _outcome(title="T", thumb_urls=[gone])
    stored = Metadata(number="X-1", title="T", thumb_urls=[gone])
    restored = {"thumb_urls": [old]}
    cmp = store_api.compare(stored, outcome, HotSettings().rating, restored=restored)
    assert (cmp.status, cmp.changed) == ("differs", ["thumb_urls"])
    assert cmp.detail["thumb_urls"] == {"stored": gone, "candidate": old}
    locked = Metadata(number="X-1", title="T", thumb_urls=[gone], locked_fields=["thumb_urls"])
    assert store_api.compare(locked, outcome, HotSettings().rating, restored=restored).status == "same"


@pytest.mark.asyncio
async def test_cover_picked_outside_the_candidates_by_the_last_materialization_is_not_a_difference(
    repo: Repository,
    resource_store: ResourceStore,
    layers: tuple[LineageStore, SourcesStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """联网物化用上了候选外的封面 (探测 / 兜底站补的): 重算的候选与库里的图都还和那次一样时不算差异, 免得每次重跑都排重做图片."""
    rescued = "https://rescue.invalid/cover.jpg"

    async def materialize(posters: list[str], thumbs: list[str], trailers: list[str], *_: Any, **__: Any) -> Any:
        return MaterializedImages(poster_urls=posters, thumb_urls=[rescued], trailer_urls=trailers)

    monkeypatch.setattr("amane.handlers.scrape.materialize_images", materialize)
    factory = Factory({DMM: yonaka(plot="あらすじ", thumb_urls=["https://dmm.invalid/t.jpg"]), BUS: yonaka()})
    online = ScrapeHandler(
        repo=repo,
        factory=factory,
        resource_store=resource_store,
        pipeline_config=hot([DMM, BUS]),
        web_client=object(),  # type: ignore[arg-type]
    )
    first = await online.handle(ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED))
    assert first.success and first.result is not None and first.result.metadata_id is not None
    metadata_id = first.result.metadata_id
    sandboxed = ScrapeHandler(
        repo=SpyRepo(repo),  # type: ignore[arg-type]
        factory=factory,
        resource_store=resource_store,
        pipeline_config=hot([DMM, BUS]),
        web_client=ForbiddenClient(),  # type: ignore[arg-type]
    )
    handler = RecomputeHandler(repo, sandboxed, lambda: HotSettings().rating)

    async def status() -> str:
        outcome = await handler.handle(
            RecomputePayload(scope="metadata_ids", metadata_ids=[metadata_id], max_per_second=200)
        )
        assert outcome.success
        row = await store_api.get_result(layers[0], metadata_id)
        assert row is not None
        return str(row["status"])

    assert await status() == "same"
    await repo.upsert_metadata(number=NUMBER, thumb_urls=["https://old.invalid/a.jpg"])  # 库里的图后来变了
    assert await status() == "differs"


def test_needs_model_label_mapping_covers_unmask_and_identity() -> None:
    """S3: ``adjudicate:unmask`` 影响标题 / 简介 / 系列; 身份裁决 (不带字段) 与不认识的标签让整部片标 needs_model."""
    assert store_api.needs_model_fields(["adjudicate:unmask"]) == {"title", "plot", "series"}
    assert store_api.needs_model_fields(["adjudicate:title,plot"]) == {"title", "plot"}
    assert store_api.needs_model_fields(["adjudicate"]) == set(store_api.COMPARED_FIELDS)
    assert store_api.needs_model_fields(["cli:whatever"]) == set(store_api.COMPARED_FIELDS)
    assert store_api.needs_model_fields(["translate:title"]) == {"title"}
    assert store_api.needs_model_fields(["genre_judge"]) == {"tags"}


def test_compared_fields_are_exactly_the_recorded_fields_minus_images() -> None:
    """S4 合同: 重算比较的字段 = 第二层登记的字段 (RECORDED) 减去图片 / 预告地址; 不比较的字段名与登记名一致."""
    from amane.lineage import fields as lineage_fields

    images = {"poster_urls", "thumb_urls", "trailer_urls", "extrafanart_urls"}
    assert set(store_api.NOT_COMPARED_FIELDS) == images
    assert set(store_api.COMPARED_FIELDS) == set(lineage_fields.RECORDED) - images


@pytest.mark.asyncio
async def test_same_number_siblings_ignore_unowned_snapshot_rows_and_changed_sites_are_recorded(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """S5: 同号有多个条目时, 重算只认明确归属这部片的快照行; 库里 raw 与来源库内容不同的站记进 changed_sites."""
    from amane.aggregate.models import SiteObservation
    from amane.handlers.scrape_sandbox import build_sandbox_raw

    _, sources = layers
    metadata_id = await _first_scrape(repo, resource_store)
    with_number = await sources.current_movie_raw(metadata_id, NUMBER)
    assert with_number  # 刮削写进来源库的行带着 metadata_id
    # 只按番号、没有归属的行: 兄弟条目可能共用, by_number=False 时不取
    await sources.record_observations(
        subject_kind="movie",
        subject_key=NUMBER,
        observations=[
            SiteObservation(
                key="javlibrary", payload={"title": "兄弟条目的快照"}, detail_url=None, fetched_at=datetime.now(UTC)
            )
        ],
        metadata_id=None,
        source="test",
    )
    assert "javlibrary" in await sources.current_movie_raw(metadata_id, NUMBER)
    assert "javlibrary" not in await sources.current_movie_raw(metadata_id, NUMBER, by_number=False)

    built = build_sandbox_raw({"dmm": {"title": "库里的"}}, {"dmm": {"title": "来源库的"}})
    assert built.changed_sites == ["dmm"]


@pytest.mark.asyncio
async def test_write_time_name_alignment_is_not_reported_as_a_difference(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """R4: 写库时名字还会按比对键归到库里已有实体 (``align_facets_to_existing``) 与套治理规则; 比较前候选要同样预演, 否则规则没变也报差异.

    库里已有片商 ``Studio B``, 这部片的来源给的是 ``studio b``: 写库时归到 ``Studio B``, 重算在规则没变时必须判 same;
    预演只读, 不改库 (没有新增实体)."""
    from sqlmodel import select

    from amane.db.models import Studio

    await repo.upsert_metadata("AAA-001", studio="Studio B", title="已有")
    data = {DMM: yonaka(studio="studio b"), BUS: yonaka(studio="studio b")}
    factory = Factory(data)
    cfg: HotSettings = hot([DMM, BUS])
    scrape = ScrapeHandler(repo=repo, factory=factory, resource_store=resource_store, pipeline_config=cfg)  # type: ignore[arg-type]
    result = await scrape.handle(ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED))
    assert result.success and result.result is not None and result.result.metadata_id is not None
    metadata_id = result.result.metadata_id
    stored = await repo.get_metadata(metadata_id)
    assert stored is not None and stored.studio == "Studio B"  # 写库时归到了已有实体

    spy_scrape = ScrapeHandler(
        repo=SpyRepo(repo),  # type: ignore[arg-type]
        factory=factory,
        resource_store=resource_store,
        pipeline_config=cfg,
        web_client=ForbiddenClient(),  # type: ignore[arg-type]
    )
    handler = RecomputeHandler(repo, spy_scrape, lambda: HotSettings().rating)
    async with repo._session() as session:
        before = len((await session.exec(select(Studio))).all())
    done = await handler.handle(RecomputePayload(scope="metadata_ids", metadata_ids=[metadata_id], max_per_second=200))
    assert done.result is not None
    lineage, _ = layers
    row = await store_api.get_result(lineage, metadata_id)
    assert row is not None and "studio" not in row["changed_fields"], row
    async with repo._session() as session:
        assert len((await session.exec(select(Studio))).all()) == before


@pytest.mark.asyncio
async def test_facet_rules_are_loaded_once_per_batch_not_per_movie(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """R4 性能: 名字规整预演的规则表全表读取, 一批只读一次, 再传给每部片的预演."""
    first = await _first_scrape(repo, resource_store)
    ids = [first, first + 500, first + 501]  # 后两个不存在, 记 failed, 不进预演
    handler, _ = _recompute(repo, resource_store)
    loads = 0
    real = repo.load_facet_rules

    async def counting() -> object:
        nonlocal loads
        loads += 1
        return await real()

    repo.load_facet_rules = counting  # type: ignore[method-assign]
    seen: list[object] = []
    real_preview = repo.preview_facet_names

    async def preview(*args: object, **kwargs: object) -> dict:
        seen.append(kwargs.get("rules_by_kind"))
        return await real_preview(*args, **kwargs)  # type: ignore[arg-type]

    repo.preview_facet_names = preview  # type: ignore[method-assign]
    await handler.handle(RecomputePayload(scope="metadata_ids", metadata_ids=ids, batch=3, max_per_second=200))
    assert loads == 1 and len(seen) == 1 and seen[0] is not None
    await handler.handle(RecomputePayload(scope="metadata_ids", metadata_ids=ids, batch=1, max_per_second=200))
    assert loads == 1 + 3  # 每批一次


@pytest.mark.asyncio
async def test_actor_names_are_previewed_with_write_time_cleaning_and_nothing_is_written(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """R1: 写库时 ``clean_actor_names`` 会拆「X（Y）」并把别名归到演员实体展示名; 重算预演同一套 (只读), 采用后写出来一样的不报差异."""
    from sqlmodel import select

    from amane.db.models import Actor, ActorAlias

    await repo.upsert_metadata("AAA-002", actors=["木下ひまり"])
    async with repo._session() as session:
        actors_before = len((await session.exec(select(Actor))).all())
        aliases_before = len((await session.exec(select(ActorAlias))).all())
    got = await repo.preview_facet_names(
        "AAA-003", None, {"actors": ["木下ひまり（花沢ひまり）", "木下ひまり", "新人 太郎"]}
    )
    assert got["actors"] == ["木下ひまり", "新人 太郎"]
    async with repo._session() as session:
        assert len((await session.exec(select(Actor))).all()) == actors_before  # 没建新人
        assert len((await session.exec(select(ActorAlias))).all()) == aliases_before  # 没并别名
    # 比较: 库里是写库后的名单, 候选是来源原样的名单; 预演后相等 -> same, 不预演 -> 差异
    from amane.db.models import Metadata

    stored = Metadata(number="AAA-003", actors=["木下ひまり", "新人 太郎"])
    from amane.crawlers.models import FilmActor

    _, outcome = _outcome(actors=[FilmActor(name="木下ひまり（花沢ひまり）"), FilmActor(name="新人 太郎")])
    rating = HotSettings().rating
    assert store_api.compare(stored, outcome, rating).changed == ["actors"]
    assert store_api.compare(stored, outcome, rating, facet_preview=got).changed == []
    # 演员顺序有意义: 规整后顺序不同仍是差异
    reordered = Metadata(number="AAA-003", actors=["新人 太郎", "木下ひまり"])
    assert store_api.compare(reordered, outcome, rating, facet_preview=got).changed == ["actors"]


@pytest.mark.asyncio
async def test_failure_text_starting_with_not_found_is_not_taken_for_no_online_source(
    repo: Repository,
    resource_store: ResourceStore,
    layers: tuple[LineageStore, SourcesStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F1: 判 ``no_online_source`` 靠沙盒上的结构化标志, 不看错误文案是不是「未找到」开头: 别处失败写了同样开头的文案也是 failed."""
    from amane.handlers import recompute as handler_module
    from amane.handlers.protocol import TaskResult
    from amane.handlers.scrape_sandbox import SandboxRaw

    lineage, _ = layers
    metadata_id = await _first_scrape(repo, resource_store)
    monkeypatch.setattr(handler_module, "current_snapshots", lambda *_a, **_k: _async({"local_nfo": {"title": "x"}}))
    monkeypatch.setattr(handler_module, "build_sandbox_raw", lambda *_a: SandboxRaw(raw={"local_nfo": {"title": "x"}}))
    handler, _ = _recompute(repo, resource_store)

    async def fail(_payload: object) -> TaskResult:
        return TaskResult(success=False, error="未找到别的什么 (与来源无关的失败)")

    monkeypatch.setattr(handler._scrape, "handle", fail)
    await handler.handle(RecomputePayload(scope="metadata_ids", metadata_ids=[metadata_id], max_per_second=200))
    row = await store_api.get_result(lineage, metadata_id)
    assert row is not None and row["status"] == "failed"


async def _async(value: dict) -> dict:
    return value


@pytest.mark.parametrize(
    ("concurrency", "allow_model_calls", "llm_concurrency", "expected_peak"),
    [(3, False, 1, 3), (4, True, 2, 2), (4, True, 3, 3), (2, True, 8, 2)],
)
@pytest.mark.asyncio
async def test_concurrency_overlaps_movies_and_keeps_results_in_id_order(
    repo: Repository,
    resource_store: ResourceStore,
    layers: tuple[LineageStore, SourcesStore],
    concurrency: int,
    allow_model_calls: bool,
    llm_concurrency: int,
    expected_peak: int,
) -> None:
    """(fork) 批内同时跑 ``concurrency`` 部: 同时在跑的不超过上限、确实叠起来了; 允许调模型时再不超过 llm.max_concurrency;
    结果与游标仍按 id 顺序, 和一部接一部一样."""
    import asyncio

    lineage, _ = layers
    first = await _first_scrape(repo, resource_store)
    scrape, _ = _handler(repo, resource_store, spy=True)
    handler = RecomputeHandler(repo, scrape, lambda: HotSettings().rating, lambda: llm_concurrency)
    real = handler._one
    running = peak = 0

    async def tracked(*args: object, **kwargs: object) -> dict:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        try:
            await asyncio.sleep(0.02)
            return await real(*args, **kwargs)  # type: ignore[arg-type]
        finally:
            running -= 1

    handler._one = tracked  # type: ignore[method-assign]
    ids = [first, first + 500, first + 501, first + 502, first + 503]
    done = await handler.handle(
        RecomputePayload(
            scope="metadata_ids",
            metadata_ids=ids,
            batch=5,
            concurrency=concurrency,
            max_per_second=200,
            allow_model_calls=allow_model_calls,
        )
    )
    assert peak == expected_peak
    assert done.result is not None and done.result.done == 5 and done.result.last_id == ids[-1]
    assert done.result.failed == 4  # 后 4 个 id 不存在: 只记失败, 不影响第一部
    row = await store_api.get_result(lineage, first)
    assert row is not None and row["status"] in ("same", "differs")


@pytest.mark.asyncio
async def test_model_run_puts_english_plot_movies_last_and_resumes_by_saved_rows(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """(fork) 调模型的重算先跑日文, 简介是英文的片排到最后 (日文译完再切英译模型); 续跑看这次运行已写进结果表的片, 不看 id 游标."""
    lineage, _ = layers
    first = await _first_scrape(repo, resource_store)
    english = (await repo.upsert_metadata(number="ENG-001", plot="Mau is a newcomer on her very first shoot.")).id
    later = (await repo.upsert_metadata(number="JPN-002", plot="あらすじです。")).id
    assert english is not None and later is not None and first < english < later
    scrape, _ = _handler(repo, resource_store, spy=True)
    handler = RecomputeHandler(repo, scrape, lambda: HotSettings().rating, lambda: 1)
    real = handler._one
    order: list[int] = []

    async def tracked(metadata_id: int, *args: object, **kwargs: object) -> dict:
        order.append(metadata_id)
        return await real(metadata_id, *args, **kwargs)  # type: ignore[arg-type]

    handler._one = tracked  # type: ignore[method-assign]
    ids = [first, english, later]

    def payload(run_id: str | None = None) -> RecomputePayload:
        return RecomputePayload(
            scope="metadata_ids",
            metadata_ids=ids,
            batch=1,
            concurrency=1,
            max_per_second=200,
            allow_model_calls=True,
            run_id=run_id,
        )

    done = await handler.handle(payload())
    assert order == [first, later, english]
    assert done.result is not None and done.result.done == 3

    # 中途断掉的运行: 只有排在前面的两部写进了结果表, 游标停在比英文那部 id 大的地方; 续跑只补英文那部.
    run_id = done.result.run_id
    conn = await lineage.connection()
    await conn.execute(
        "UPDATE recompute_results SET superseded_by = -1 WHERE run_id = ? AND metadata_id = ?", [run_id, english]
    )
    await conn.commit()
    order.clear()
    again = await handler.handle(payload(run_id=run_id))
    assert order == [english]
    assert again.result is not None and again.result.run_id == run_id


@pytest.mark.asyncio
async def test_pacer_spaces_starts_by_rate() -> None:
    """(fork) 限速是各部开始时刻的间隔, 和同时跑几部无关."""
    import asyncio
    import time

    from amane.handlers.recompute import _Pacer

    pacer = _Pacer(50)
    began = time.monotonic()
    await asyncio.gather(*(pacer.wait() for _ in range(6)))
    assert time.monotonic() - began >= 5 / 50 - 0.01


@pytest.mark.asyncio
async def test_external_cancel_stops_every_movie_in_the_batch(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """(fork) 从外面取消重算任务: 同批同时在跑的几部都被取消, 状态记 interrupted, 不落结果."""
    import asyncio

    lineage, _ = layers
    first = await _first_scrape(repo, resource_store)
    handler, _ = _recompute(repo, resource_store)
    running = 0
    started = asyncio.Event()

    async def slow(*args: object, **kwargs: object) -> dict:
        nonlocal running
        running += 1
        started.set()
        try:
            await asyncio.sleep(30)
            raise AssertionError("不该跑完")
        finally:
            running -= 1

    handler._one = slow  # type: ignore[method-assign]
    ids = [first, first + 500, first + 501]
    task = asyncio.create_task(
        handler.handle(RecomputePayload(scope="metadata_ids", metadata_ids=ids, batch=3, max_per_second=200))
    )
    await asyncio.wait_for(started.wait(), 5)
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert running == 0
    run = (await store_api.list_runs(lineage))[0]
    assert run["state"] == "interrupted" and run["counts"].get("done", 0) == 0
    assert all([await store_api.get_result(lineage, i) is None for i in ids])


@pytest.mark.asyncio
async def test_current_movie_raw_prefers_the_page_the_film_uses_over_the_latest_fetch(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """(fork) 一致性核对把选错片的站改取了另一页后, 错的那页内容变了重新抓到 (抓取时间更新) 也不让下次离线重算又拿到错片:
    库里 raw 现用的详情页 (``prefer_urls``) 先于抓取时间最晚的行."""
    from amane.aggregate.models import SiteObservation

    _, sources = layers
    metadata_id = await _first_scrape(repo, resource_store)
    base = datetime.now(UTC)
    right, wrong = "http://x.test/right", "http://x.test/wrong"
    for url, title, delta in ((right, "对的片", 0), (wrong, "错的片", 5), (wrong, "错的片 (页面改过)", 10)):
        await sources.record_observations(
            subject_kind="movie",
            subject_key=NUMBER,
            observations=[
                SiteObservation(
                    key="fakesite",
                    payload={"title": title, "source_url": url},
                    detail_url=url,
                    fetched_at=base + timedelta(seconds=delta),
                )
            ],
            metadata_id=metadata_id,
            source="test",
        )
    assert (await sources.current_movie_raw(metadata_id, NUMBER))["fakesite"]["title"] == "错的片 (页面改过)"
    preferred = await sources.current_movie_raw(metadata_id, NUMBER, prefer_urls={"fakesite": right})
    assert preferred["fakesite"]["title"] == "对的片"
    # 没有对得上的行时退回「最新」
    other = await sources.current_movie_raw(metadata_id, NUMBER, prefer_urls={"fakesite": "http://x.test/none"})
    assert other["fakesite"]["title"] == "错的片 (页面改过)"


def test_compare_counts_a_source_change_and_old_nfo_reviews_as_differs() -> None:
    """值没变、来源从旧 NFO 改成网上来源, 或库里还留着旧 NFO 判定行: 算 differs (采用后写库刮削才会改来源 / 结案); 锁着的字段不算."""
    from amane.db.models import Metadata

    stored = Metadata(number="X-1", title="T", studio="S", field_sources={"title": "local_nfo", "studio": "dmm"})
    _, outcome = _outcome(title="T", studio="S")
    outcome.field_sources = {"title": "dmm", "studio": "dmm"}
    cmp = store_api.compare(stored, outcome, HotSettings().rating)
    assert cmp.status == "differs" and cmp.changed == []
    assert cmp.source_changes == {"title": {"stored": "local_nfo", "candidate": "dmm"}}
    assert store_api.candidate_digest(cmp) != store_api.candidate_digest(
        store_api.compare(Metadata(number="X-1", title="T", studio="S"), outcome, HotSettings().rating)
    )
    # 只有旧判定行 (值与来源都没变)
    plain = Metadata(number="X-1", title="T", studio="S", field_sources={"title": "dmm"})
    cmp2 = store_api.compare(plain, outcome, HotSettings().rating, legacy_review_fields=["plot", "title"])
    assert cmp2.status == "differs" and cmp2.legacy_reviews == ["plot", "title"] and cmp2.changed == []
    # 字段被锁: 采用也改不了, 不算
    locked = Metadata(
        number="X-1", title="T", studio="S", locked_fields=["title"], field_sources={"title": "local_nfo"}
    )
    cmp3 = store_api.compare(locked, outcome, HotSettings().rating, legacy_review_fields=["title"])
    assert cmp3.status == "same" and cmp3.source_changes == {} and cmp3.legacy_reviews == []


def test_compare_counts_voided_witness_marks_as_differs() -> None:
    """(fork) 值与来源都没变、但库里还留着以前用旧 NFO 当证人判出来的排除标记 (``voided_witness_marks``): 算 differs, 采用 (离线刮削重判)
    才把旧标记让位给这次的判定; 摘要随之变, 采用时能核对。采用后标记没了就回到 same。"""
    from amane.db.models import Metadata

    stored = Metadata(number="X-1", title="T", field_sources={"title": "dmm"})
    _, outcome = _outcome(title="T")
    outcome.field_sources = {"title": "dmm"}
    same = store_api.compare(stored, outcome, HotSettings().rating)
    assert same.status == "same" and same.identity_marks == []
    outcome.voided_witness_marks = ["javdb", "r18dev:jp"]
    cmp = store_api.compare(stored, outcome, HotSettings().rating)
    assert cmp.status == "differs" and cmp.changed == [] and cmp.identity_marks == ["javdb", "r18dev:jp"]
    assert store_api.candidate_digest(cmp) != store_api.candidate_digest(same)
    row = store_api.result_row(
        run_id="r",
        metadata_id=1,
        number="X-1",
        variant="",
        status=cmp.status,
        comparison=cmp,
        voided_witness_marks=outcome.voided_witness_marks,
    )
    assert store_api._decode(row, with_detail=True)["voided_witness_marks"] == ["javdb", "r18dev:jp"]
    # 字段被锁与否不影响: 标记不是字段.
    locked = Metadata(number="X-1", title="T", locked_fields=["title"], field_sources={"title": "dmm"})
    assert store_api.compare(locked, outcome, HotSettings().rating).status == "differs"


def test_compare_counts_missing_unmask_records_as_differs() -> None:
    """(fork) 这次的还原判定里有库里的还原记录没覆盖的打码处 (旧记录只记了能还原 / 待审的, 保留的泛指与判不出的没有记): 算 differs, 采用后补记;
    库里记录已覆盖 (含更多处) 就是 same; 没给库里记录 (None) 不比; 字段被锁不比."""
    from amane.db.models import Metadata

    stored = Metadata(number="X-1", title="○○を、飼いならす", field_sources={"title": "dmm"})
    _, outcome = _outcome(title="○○を、飼いならす")
    outcome.field_sources = {"title": "dmm"}
    outcome.unmask_spans = {"title": [{"start": 0, "masked": "○○", "status": "kept"}]}
    rating = HotSettings().rating
    assert store_api.compare(stored, outcome, rating).status == "same"  # 没给记录: 不比
    cmp = store_api.compare(stored, outcome, rating, stored_unmask={})
    assert cmp.status == "differs" and cmp.unmask_records == ["title"] and cmp.changed == []
    assert store_api.candidate_digest(cmp) != store_api.candidate_digest(store_api.compare(stored, outcome, rating))
    covered = {
        "title": [{"start": 0, "masked": "○○", "status": "kept"}, {"start": 9, "masked": "●", "status": "review"}]
    }
    assert store_api.compare(stored, outcome, rating, stored_unmask=covered).status == "same"
    locked = Metadata(number="X-1", title="○○を、飼いならす", locked_fields=["title"], field_sources={"title": "dmm"})
    assert store_api.compare(locked, outcome, rating, stored_unmask={}).status == "same"


@pytest.mark.parametrize(
    ("stored_span", "status", "expect"),
    [
        # 库里记的是保留, 这次判成待审: 值没变也要采用, 记录才进审核.
        ({"status": "kept"}, "review", "differs"),
        # 大模型填过的处, 离线不问模型算成待审: 不算差异.
        ({"status": "applied", "method": "llm"}, "review", "same"),
        ({"status": "applied", "method": "llm"}, "applied", "same"),
        # 大模型填过、按新规则要保留: 算差异.
        ({"status": "applied", "method": "llm"}, "kept", "differs"),
        # 人工定过的处: 离线重算照人工判定, 状态一致.
        ({"status": "kept", "method": "manual"}, "kept", "same"),
    ],
)
def test_compare_unmask_status(stored_span: dict[str, str], status: str, expect: str) -> None:
    from amane.db.models import Metadata

    stored = Metadata(number="X-1", title="取れ●い", field_sources={"title": "dmm"})
    _, outcome = _outcome(title="取れ●い")
    outcome.field_sources = {"title": "dmm"}
    outcome.unmask_spans = {"title": [{"start": 2, "masked": "●", "status": status}]}
    records = {"title": [{"start": 2, "masked": "●", **stored_span}]}
    cmp = store_api.compare(stored, outcome, HotSettings().rating, stored_unmask=records)
    assert cmp.status == expect
    assert cmp.unmask_missing == ({"title": [[2, "●", status]]} if expect == "differs" else {})


@pytest.mark.parametrize(
    ("stored_source", "excluded", "held", "not_aggregated", "expect"),
    [
        # 库里记着的站这次被排除 / 搁置 / 因身份标记没进聚合: 值相同也要改记来源
        ("siteb", ["siteb"], [], {}, "differs"),
        ("siteb", [], ["siteb"], {}, "differs"),
        ("siteb", [], [], {"siteb": "identity:excluded"}, "differs"),
        # 只是旧快照没进聚合 (不是身份结论)、或别的站被挡: 不算
        ("siteb", [], [], {"siteb": "stale:not_fetched"}, "same"),
        ("siteb", ["sitec"], [], {}, "same"),
        # 两个都能用的站换了先后: 不算
        ("siteb", [], [], {}, "same"),
    ],
)
def test_compare_counts_a_source_from_a_barred_site_as_differs(
    stored_source: str,
    excluded: list[str],
    held: list[str],
    not_aggregated: dict[str, str],
    expect: str,
) -> None:
    """(fork) 值没变、库里记着的来源站这次被身份核对挡在外面: 算 differs, 采用后写库刮削改记成现在的站; 锁着的字段照旧不算."""
    from amane.db.models import Metadata

    _, outcome = _outcome(title="T")
    outcome.field_sources = {"title": "sitea"}
    outcome.excluded = [{"site": s} for s in excluded]
    outcome.held = [{"site": s} for s in held]
    outcome.not_aggregated = dict(not_aggregated)
    stored = Metadata(number="X-1", title="T", field_sources={"title": stored_source})
    cmp = store_api.compare(stored, outcome, HotSettings().rating)
    assert cmp.status == expect and cmp.changed == []
    assert cmp.source_changes == ({"title": {"stored": "siteb", "candidate": "sitea"}} if expect == "differs" else {})
    locked = Metadata(number="X-1", title="T", locked_fields=["title"], field_sources={"title": stored_source})
    assert store_api.compare(locked, outcome, HotSettings().rating).status == "same"


@pytest.mark.asyncio
async def test_old_nfo_review_rows_show_as_differs_and_adopting_closes_them(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """存量: 库里留着以前的旧 NFO 判定行时, 离线重算判 differs (带 legacy_reviews), 采用的离线刮削把它们结案; 用户亲手定过的行不动."""
    from amane.db.models import NfoFieldReview, NfoReviewChoice, NfoReviewStatus
    from amane.enums import MetadataField

    lineage, _ = layers
    metadata_id = await _first_scrape(repo, resource_store)
    await repo.replace_nfo_reviews(
        metadata_id,
        [
            NfoFieldReview(
                metadata_id=metadata_id,
                field=MetadataField.PLOT,
                status=NfoReviewStatus.PENDING,
                reason="旧版留下的待审",
            ),
            NfoFieldReview(
                metadata_id=metadata_id,
                field=MetadataField.TITLE,
                status=NfoReviewStatus.MANUAL,
                choice=NfoReviewChoice.ONLINE,
                reason="用户选的",
            ),
        ],
    )
    handler, _ = _recompute(repo, resource_store)

    outcome = await handler.handle(
        RecomputePayload(scope="metadata_ids", metadata_ids=[metadata_id], max_per_second=200)
    )

    assert outcome.result is not None and (outcome.result.differs, outcome.result.legacy_reviews) == (1, 1)
    row = await store_api.get_result(lineage, metadata_id)
    assert row is not None and row["status"] == "differs" and row["legacy_reviews"] == ["plot"]
    assert row["digest"]

    adopt, _ = _handler(repo, resource_store)
    adopted = await adopt.handle(
        ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, offline=True, no_organize=True)
    )
    assert adopted.success is True
    rows = [r.review for r in (await repo.list_nfo_reviews(metadata_id=metadata_id, limit=100))[0]]
    assert [(r.field, r.status) for r in rows] == [(MetadataField.TITLE, NfoReviewStatus.MANUAL)]


@pytest.mark.asyncio
async def test_old_review_on_a_field_blocked_by_the_model_is_still_closed_and_recompute_converges(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """要模型才能算的字段 (离线采用时保持库里现值) 上的旧判定行照样结案: 采用一次后再重算不再标 differs; 聚合规则转人工的行随字段保留."""
    from amane.db.models import NfoFieldReview, NfoReviewStatus
    from amane.enums import MetadataField
    from amane.llm.offline import OfflineGate, offline_gate

    _lineage, _ = layers
    metadata_id = await _first_scrape(repo, resource_store)
    await repo.replace_nfo_reviews(
        metadata_id,
        [
            NfoFieldReview(
                metadata_id=metadata_id,
                field=MetadataField.TITLE,
                status=NfoReviewStatus.PENDING,
                reason="旧版留下的待审",
            ),
            NfoFieldReview(
                metadata_id=metadata_id,
                field=MetadataField.RELEASE,
                status=NfoReviewStatus.PENDING,
                reason="规则: 发售日单一来源: 取值来自 dmm",
            ),
        ],
    )
    adopt, _ = _handler(repo, resource_store)
    gate = OfflineGate(needs_model=["translate:title", "translate:release"])
    with offline_gate(gate):
        adopted = await adopt.handle(
            ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, offline=True, no_organize=True)
        )
    assert adopted.success is True
    rows = {r.review.field: r.review for r in (await repo.list_nfo_reviews(metadata_id=metadata_id, limit=100))[0]}
    assert MetadataField.TITLE not in rows  # 要模型的字段上的旧判定行也结案了
    assert rows[MetadataField.RELEASE].reason.startswith("规则:")  # 规则转人工的行随字段保留

    handler, _ = _recompute(repo, resource_store)
    outcome = await handler.handle(
        RecomputePayload(scope="metadata_ids", metadata_ids=[metadata_id], max_per_second=200)
    )
    assert outcome.result is not None and outcome.result.legacy_reviews == 0
    assert outcome.result.differs == 0


@pytest.mark.asyncio
async def test_scope_narrows_by_field_group_and_source_site(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """按字段组 / 来源站缩小范围: 与 scope 取交集, 组内取并集; 没有所选来源站快照的片不算."""
    await _first_scrape(repo, resource_store)
    handler, _ = _recompute(repo, resource_store)

    async def total(**kw: object) -> int:
        outcome = await handler.handle(RecomputePayload(scope="all", max_per_second=200, **kw))  # type: ignore[arg-type]
        assert outcome.result is not None
        return outcome.result.total

    assert await total() == 1
    assert await total(sites=[DMM]) == 1
    assert await total(sites=["nosuchsite"]) == 0
    assert await total(sites=["nosuchsite", BUS]) == 1  # 来源站取并集
    assert await total(fields=["actors"]) == 1
    assert await total(fields=["translation"]) == 0  # 上次重算没有因为要模型而没法翻译的片
    assert await total(fields=["translation", "tags"], sites=["nosuchsite"]) == 0  # 与来源站取交集


@pytest.mark.asyncio
async def test_needs_model_result_is_reused_while_inputs_are_unchanged(
    repo: Repository,
    resource_store: ResourceStore,
    layers: tuple[LineageStore, SourcesStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """「需要模型」的结果输入没变就直接沿用 (不再跑管线); 输入变了 (库里的值改了) 或关掉复用才重算; 翻译范围据此选片."""
    lineage, _ = layers
    metadata_id = await _first_scrape(repo, resource_store)
    real_compare = store_api.compare

    def with_labels(*args: object, **kwargs: object):
        kwargs["labels"] = ["translate:title"]
        return real_compare(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(store_api, "compare", with_labels)
    handler, _ = _recompute(repo, resource_store)
    runs = 0
    real_one = handler._one

    async def counting(*args: object, **kwargs: object):
        nonlocal runs
        runs += 1
        return await real_one(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(handler, "_one", counting)

    async def go(**kw: object):
        outcome = await handler.handle(RecomputePayload(scope="all", max_per_second=200, **kw))  # type: ignore[arg-type]
        assert outcome.result is not None
        return outcome.result

    first = await go()
    assert (first.needs_model, first.reused, runs) == (1, 0, 1)
    second = await go()
    assert (second.needs_model, second.reused, runs) == (1, 1, 1)  # 沿用: 没再跑管线
    assert second.needs_model_fields.get("title") == 1
    row = await store_api.get_result(lineage, metadata_id)
    assert row is not None and row["run_id"] == second.run_id and row["needs_model"] == ["translate:title"]
    third = await go(reuse_cache=False)
    assert (third.reused, runs) == (0, 2)
    reused_again = await go(fields=["translation"])  # 翻译范围 = 上次因要模型而没法翻译的片
    assert (reused_again.total, reused_again.reused, runs) == (1, 1, 2)  # 关掉复用的那次照样记了摘要
    await repo.update_metadata(metadata_id, plot="库里改了简介")  # 输入变了
    fourth = await go()
    assert (fourth.reused, runs) == (0, 3)


def test_compare_counts_stale_bracket_costar_rows_as_differs() -> None:
    """(fork) 影片字段都没变、库里待审共演行还留着括号不配对的残段: 算 differs (采用后整组替换共演记录才换得掉), 摘要随之变化."""
    from amane.db.models import Metadata

    _, outcome = _outcome(title="T")
    stored = Metadata(number="X-1", title="T")
    same = store_api.compare(stored, outcome, HotSettings().rating)
    cmp = store_api.compare(
        stored, outcome, HotSettings().rating, stale_costar_names=["甲子（乙子", "丙子）", "甲子（乙子"]
    )
    assert same.status == "same" and cmp.status == "differs"
    assert cmp.changed == [] and cmp.stale_costars == ["丙子）", "甲子（乙子"]
    assert store_api.candidate_digest(cmp) != store_api.candidate_digest(same)


@pytest.mark.asyncio
async def test_value_dropped_by_reparsing_is_adopted_after_the_library_raw_is_synced(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """(fork) 重新解析后来源不再给的值: 库里 raw 已换成新解析内容, 旧值要从来源库被取代的那一行认出, 自动重跑照常采用."""
    from amane.aggregate.models import SiteObservation

    _, sources = layers
    # 用配信日 (与发行日同一天, 去掉后发行日不变): 标题 / 导演等来源都不给时本来就保持库里现值 (``UNSUPPLIED_KEEP_FIELDS``), 轮不到这条规则
    factory = Factory({DMM: yonaka(release_digital="2021-12-10"), BUS: yonaka()})
    scrape = ScrapeHandler(repo=repo, factory=factory, resource_store=resource_store, pipeline_config=hot([DMM, BUS]))
    first = await scrape.handle(ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED))
    assert first.result is not None and first.result.metadata_id is not None
    metadata_id = first.result.metadata_id
    meta = await repo.get_metadata(metadata_id)
    assert meta is not None and meta.release_digital == "2021-12-10"
    conn = await sources.connection()
    async with conn.execute(
        "SELECT detail_url FROM snapshots WHERE site_key = ? AND superseded_by IS NULL", [DMM]
    ) as cursor:
        [(detail_url,)] = await cursor.fetchall()
    current = await sources.current_movie_raw(metadata_id, NUMBER)
    payload = {key: value for key, value in current[DMM].items() if key != "release_digital"}
    await sources.record_observations(
        subject_kind="movie",
        subject_key=NUMBER,
        observations=[
            SiteObservation(key=DMM, payload=payload, detail_url=str(detail_url or ""), fetched_at=datetime.now(UTC))
        ],
        metadata_id=metadata_id,
        source="reparse",
    )
    await repo.upsert_metadata(number=NUMBER, raw={**meta.raw, DMM: payload})  # 同 ``sync_reparsed``
    handler, _ = _recompute(repo, resource_store)

    outcome = await handler.handle(
        RecomputePayload(scope="all", max_per_second=200, adopt_differs=True, rule_change_ids=["PR142"])
    )

    assert outcome.result is not None
    row = await store_api.get_result(layers[0], metadata_id)
    assert row is not None
    why = f"{row['status']} {row.get('error')} {row.get('changed_fields')} {row.get('needs_model')} {row['detail']}"
    assert (outcome.result.auto_adopted, outcome.result.auto_held) == (1, []), why


def test_compare_counts_a_held_mark_that_is_gone_and_pending_costar_changes() -> None:
    """(fork) 库里「没有正面一致」的 held 这次改判: 字段没变也算 differs, 采用后只有标记仍是它才算没改; 待审共演变化同样算."""
    from amane.db.models import Metadata
    from amane.lineage.recompute_settle import unresolved_reasons

    held = {"_identity": {"state": "held", "basis": "no_positive_match", "reason": "title"}}
    excluded = {"_identity": {"state": "excluded", "basis": "no_positive_conflict", "reason": "release"}}
    stored = Metadata(number="X-1", title="T", field_sources={"title": "dmm"}, raw={"javbus": held})
    _, outcome = _outcome(title="T")
    outcome.field_sources = {"title": "dmm"}
    outcome.written_raw = {"javbus": held}
    assert store_api.compare(stored, outcome, HotSettings().rating).status == "same"
    outcome.written_raw = {"javbus": excluded}
    cmp = store_api.compare(stored, outcome, HotSettings().rating)
    assert cmp.status == "differs" and cmp.identity_marks == cmp.identity_marks_unheld == ["javbus"]
    detail = {"identity_marks": ["javbus"], "identity_marks_unheld": ["javbus"]}
    assert unresolved_reasons(detail, stored)
    assert not unresolved_reasons(detail, Metadata(number="X-1", raw={"javbus": excluded}))
    assert not unresolved_reasons(detail, Metadata(number="X-1", raw={"javbus": {"_stale": "x"}}))

    outcome.written_raw = {"javbus": held}
    costars = store_api.compare(stored, outcome, HotSettings().rating, costar_changes=["-甲野花子|page_counter"])
    assert costars.status == "differs" and costars.costar_changes == ["-甲野花子|page_counter"]
    change = {"costar_changes": costars.costar_changes}
    assert unresolved_reasons(change, stored, pending_costars=["甲野花子|page_counter"])
    assert not unresolved_reasons(change, stored, pending_costars=[])


async def _add_file(repo: Repository, metadata_id: int, minutes: float) -> None:
    lib = await repo.create_library(name="lib", path="/lib")
    assert lib.id is not None
    await repo.create_media_file(
        lib.id, path=f"/lib/{NUMBER}.mp4", number=NUMBER, metadata_id=metadata_id, duration=minutes * 60
    )


async def _title_reviews(repo: Repository, metadata_id: int) -> list[str]:
    rows, _ = await repo.list_nfo_reviews(metadata_id=metadata_id, limit=100)
    return [r.review.reason for r in rows if str(r.review.field) == "title"]


@pytest.mark.asyncio
async def test_edition_conflict_review_is_listed_created_by_adopting_and_converges(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """文件比网上片长长 10 分 (超出版次容差 5%, 片长核对 10% 之内): 重算列「新增版次待审」, 采用后真的建出行, 再算就没有差异."""
    lineage, _ = layers
    metadata_id = await _first_scrape(repo, resource_store)
    await _add_file(repo, metadata_id, 157)
    payload = RecomputePayload(scope="metadata_ids", metadata_ids=[metadata_id], max_per_second=200)

    handler, _ = _recompute(repo, resource_store)
    await handler.handle(payload)
    row = await store_api.get_result(lineage, metadata_id)
    assert row is not None and row["status"] == "differs"
    assert row["edition_reviews"] == ["title"] and row["legacy_reviews"] == []
    assert await _title_reviews(repo, metadata_id) == []

    adopt, _ = _handler(repo, resource_store)
    adopted = await adopt.handle(
        ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, offline=True, no_organize=True)
    )
    assert adopted.success is True
    (reason,) = await _title_reviews(repo, metadata_id)
    assert reason.startswith("规则: 版次待定: 文件与各来源片长冲突")
    assert "请在影片页的版本里选" in reason  # (fork, Q364 复核建议 1)

    again, _ = _recompute(repo, resource_store)
    await again.handle(payload)
    row = await store_api.get_result(lineage, metadata_id)
    assert row is not None and row["edition_reviews"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["none", "handled_row", "locked_title", "chosen_version", "duration_review"])
async def test_edition_conflict_review_is_not_listed_when_already_answered(
    repo: Repository, resource_store: ResourceStore, case: str
) -> None:
    from amane.db.models import NfoFieldReview, NfoReviewChoice, NfoReviewStatus
    from amane.enums import MetadataField
    from amane.handlers.recompute import _missing_edition_review

    metadata_id = await _first_scrape(repo, resource_store)
    await _add_file(repo, metadata_id, 190 if case == "duration_review" else 157)
    if case == "handled_row":
        handled = NfoFieldReview(
            metadata_id=metadata_id,
            field=MetadataField.TITLE,
            status=NfoReviewStatus.MANUAL,
            choice=NfoReviewChoice.ONLINE,
            reason="用户选的",
        )
        await repo.replace_nfo_reviews(metadata_id, [handled])
    elif case == "locked_title":
        await repo.set_metadata_locks(metadata_id, [MetadataField.TITLE])
    elif case == "chosen_version":
        await repo.set_release_version_choice(metadata_id, "DOD")
    elif case == "duration_review":
        await repo.sync_duration_review(metadata_id, tolerance_percent=10, tolerance_minutes=5)
    meta = await repo.get_metadata(metadata_id)
    assert meta is not None

    expected = ["title"] if case == "none" else []
    assert await _missing_edition_review(repo, meta, EditionTolerance()) == expected
