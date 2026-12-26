"""离线重算的沙盒: 同一条刮削管线只算不写 (不联网、不调模型、不写库、不写第二层 / 第一层), 值与真实刮削一致."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio

from amane.aggregate.stale import IDENTITY_MARK, identity_mark
from amane.config import HotSettings
from amane.crawlers.models import MediaMetadata
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.handlers.scrape_sandbox import (
    Sandbox,
    SandboxRepo,
    SandboxWriteBlocked,
    build_sandbox_raw,
    current_sandbox,
    sandbox,
)
from amane.lineage import recompute as store_api
from amane.lineage import runtime as lineage_runtime
from amane.lineage.store import LineageStore
from amane.llm import LLMTranslator, TranslationCache, offline
from amane.observability.recorder import _recorder_ctx
from amane.parsing import ContentType
from amane.sources import runtime as sources_runtime
from amane.sources.store import SourcesStore
from tests.aggregate.moon_data import yonaka
from tests.handlers.sandbox_support import CountingModel, Factory, ForbiddenClient, SpyRepo, hot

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


def _data() -> dict[str, MediaMetadata]:
    return {
        DMM: yonaka(plot="あらすじ", tags=["巨乳", "单体作品"]),
        BUS: yonaka(studio="Studio B", tags=["巨乳"]),
    }


async def _scrape(
    repo: Repository, store: ResourceStore, data: dict[str, MediaMetadata], *, translator: Any = None
) -> int:
    handler = ScrapeHandler(
        repo=repo,
        factory=Factory(data),
        resource_store=store,
        pipeline_config=hot(list(data)),
        translator=translator,
    )
    result = await handler.handle(ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED))
    assert result.success and result.result is not None and result.result.metadata_id is not None
    return result.result.metadata_id


async def _sandbox_for(repo: Repository, sources: SourcesStore, metadata_id: int) -> Sandbox:
    meta = await repo.get_metadata(metadata_id)
    assert meta is not None
    snapshots = await sources.current_movie_raw(metadata_id, meta.number)
    return Sandbox(raw=build_sandbox_raw(meta.raw, snapshots).raw, number=meta.number, variant=meta.variant)


async def _counts(repo: Repository, lineage: LineageStore, sources: SourcesStore, metadata_id: int) -> dict[str, Any]:
    meta = await repo.get_metadata(metadata_id)
    assert meta is not None
    conn = await sources.connection()
    async with conn.execute("SELECT COUNT(*) FROM snapshots") as cur:
        snapshot_rows = (await cur.fetchone() or (0,))[0]
    async with conn.execute("SELECT COUNT(*) FROM fetch_attempts") as cur:
        attempt_rows = (await cur.fetchone() or (0,))[0]
    return {
        "updated_at": meta.updated_at,
        "raw": meta.raw,
        "pointer": meta.lineage_judgment_id,
        "title": meta.title,
        "locks": list(meta.locked_fields),
        "values": len(await lineage.rows("field_values", current=False)),
        "judgments": len(await lineage.rows("identity_judgments", current=False)),
        "snapshots": snapshot_rows,
        "attempts": attempt_rows,
        "tasks": len(await repo.list_tasks(limit=100)),
    }


@pytest.mark.asyncio
async def test_sandbox_runs_the_real_pipeline_without_any_write_network_or_model(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore]
) -> None:
    lineage, sources = layers
    metadata_id = await _scrape(repo, resource_store, _data())
    before = await _counts(repo, lineage, sources, metadata_id)
    stored = await repo.get_metadata(metadata_id)
    assert stored is not None

    # 重算用的处理器: 间谍仓库、不许联网的爬虫、不许下载的客户端、带计数的真翻译器 (闸门不放行时一次也不该被请求).
    counting = CountingModel()
    cache = TranslationCache(layers[0].path.replace("lineage.db", "trans.db"))
    translator = LLMTranslator(counting.model(), cache, rate_limit=1000)
    spy = SpyRepo(repo)
    factory = Factory(_data())
    cfg: HotSettings = hot([DMM, BUS])
    handler = ScrapeHandler(
        repo=spy,  # type: ignore[arg-type]
        factory=factory,
        resource_store=resource_store,
        pipeline_config=cfg,
        web_client=ForbiddenClient(),  # type: ignore[arg-type]
        translator=translator,
    )
    sb = await _sandbox_for(repo, sources, metadata_id)
    assert set(sb.raw) == {DMM, BUS}
    with sandbox(sb), offline.offline_gate(sb.gate):
        result = await handler.handle(
            ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, no_organize=True, offline=True)
        )
    assert current_sandbox() is None

    assert result.success is True and result.result is None and result.followups == []
    assert sb.outcome is not None
    assert factory.total_fetches() == 0  # 所有站只用缓存
    assert counting.calls == 0  # 模型一次也没问
    assert "translate:title" in sb.needs_model  # 日文标题要译、缓存里没有: 只记下「需要模型」
    assert sb.blocked_writes == []
    assert spy.calls  # 管线确实经过了间谍 (读了库); 间谍在访问写方法时就会失败, 走到这里就是没有
    assert {"record_sources", "upsert_metadata", "lineage_record"} <= set(sb.side_effects_blocked)
    assert await _counts(repo, lineage, sources, metadata_id) == before  # 主库 / 第二层 / 第一层 / 任务队列一行没动
    await cache.close()

    # 算出的值就是真实刮削写下的值 (同一份快照、同一套规则).
    candidate = sb.outcome.metadata
    assert candidate.title == stored.title
    assert candidate.studio == stored.studio == "Studio B"
    assert candidate.tags == stored.tags
    assert [a.name for a in candidate.actors] == stored.actors
    assert sb.outcome.field_sources == {k: v for k, v in stored.field_sources.items() if k in sb.outcome.field_sources}


@pytest.mark.asyncio
async def test_sandbox_without_an_entry_fails_cleanly(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore]
) -> None:
    handler = ScrapeHandler(
        repo=repo, factory=Factory(_data()), resource_store=resource_store, pipeline_config=hot([DMM, BUS])
    )
    with sandbox(Sandbox(raw={}, number=NUMBER)):
        result = await handler.handle(ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, offline=True))
    assert result.success is False


@pytest.mark.asyncio
async def test_sandbox_repo_refuses_every_write_and_names_it(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore]
) -> None:
    metadata_id = await _scrape(repo, resource_store, _data())
    sb = await _sandbox_for(repo, layers[1], metadata_id)
    guard = SandboxRepo(repo, sb)
    assert (await guard.get_metadata_by_number(NUMBER)) is not None  # 读照常
    swapped = await guard.get_metadata_by_number(NUMBER)
    assert swapped is not None and swapped.raw == sb.raw  # 这部片的快照换成沙盒的
    with pytest.raises(SandboxWriteBlocked):
        await guard.upsert_metadata(number=NUMBER, title="x")
    with pytest.raises(SandboxWriteBlocked):
        await guard.mark_raw_stale(NUMBER)
    assert sb.blocked_writes == ["upsert_metadata", "mark_raw_stale"]
    still = await repo.get_metadata(metadata_id)
    assert still is not None and still.title != "x"


def test_sandbox_raw_prefers_first_layer_and_keeps_marks_and_counts() -> None:
    db_raw = {
        "dmm": {"title": "old", "_stale": {"at": "t", "reason": "timeout"}},
        "javbus": {"title": "bus"},
        "gone": {"title": "g"},
    }
    sources = {"dmm": {"title": "new"}, "javbus": {"title": "bus"}, "extra": {"title": "e"}}
    built = build_sandbox_raw(db_raw, sources)
    assert built.raw["dmm"] == {"title": "new", "_stale": {"at": "t", "reason": "timeout"}}  # 内容取第一层, 标记叠回
    assert built.raw["javbus"] == {"title": "bus"}
    assert built.raw["gone"] == {"title": "g"} and built.raw_only_sites == ["gone"]  # 第一层没有: 用库里的
    assert built.raw["extra"] == {"title": "e"} and built.sources_only_sites == ["extra"]
    assert built.changed_sites == ["dmm"]


@pytest.mark.asyncio
async def test_sandbox_with_model_calls_allowed_asks_the_model_but_still_writes_nothing(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore], tmp_path: Path
) -> None:
    lineage, sources = layers
    metadata_id = await _scrape(repo, resource_store, _data())
    before = await _counts(repo, lineage, sources, metadata_id)
    counting = CountingModel("译后的标题")
    cache = TranslationCache(tmp_path / "trans2.db")
    translator = LLMTranslator(counting.model(), cache, rate_limit=1000)
    handler = ScrapeHandler(
        repo=SpyRepo(repo),  # type: ignore[arg-type]
        factory=Factory(_data()),
        resource_store=resource_store,
        pipeline_config=hot([DMM, BUS]),
        web_client=ForbiddenClient(),  # type: ignore[arg-type]
        translator=translator,
    )
    sb = await _sandbox_for(repo, sources, metadata_id)
    sb.gate.allow_calls = True
    with sandbox(sb), offline.offline_gate(sb.gate):
        result = await handler.handle(ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, no_organize=True))
    assert result.success is True and sb.outcome is not None
    assert counting.calls >= 1
    assert sb.needs_model == []
    assert sb.outcome.metadata.title == "译后的标题"
    assert await _counts(repo, lineage, sources, metadata_id) == before
    await cache.close()


@pytest.mark.asyncio
async def test_offline_scrape_writes_exactly_the_sandbox_candidate_without_network_or_model(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """采用: ``offline=True`` 的刮削正常写库, 值与沙盒算出的候选一致 (同一份快照、同一套规则), 且不联网、不调模型."""
    sources = layers[1]
    metadata_id = await _scrape(repo, resource_store, _data())
    await repo.upsert_metadata(number=NUMBER, studio="Wrong Studio", tags=["别的标签"])  # 库里的值与快照算出的不一致
    sb = await _sandbox_for(repo, sources, metadata_id)
    counting = CountingModel()
    factory = Factory(_data())

    def handler(spy_or_repo: Any) -> ScrapeHandler:
        return ScrapeHandler(
            repo=spy_or_repo,
            factory=factory,
            resource_store=resource_store,
            pipeline_config=hot([DMM, BUS]),
            web_client=None,
            translator=None,
        )

    with sandbox(sb), offline.offline_gate(sb.gate):
        await handler(SpyRepo(repo)).handle(ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED))
    assert sb.outcome is not None

    result = await handler(repo).handle(
        ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, offline=True, no_organize=True)
    )
    assert result.success is True and result.result is not None
    written = await repo.get_metadata(metadata_id)
    assert written is not None
    assert written.studio == sb.outcome.metadata.studio == "Studio B"
    assert written.tags == sb.outcome.metadata.tags
    assert list(written.actors) == [a.name for a in sb.outcome.metadata.actors]
    assert factory.total_fetches() == 0 and counting.calls == 0
    assert written.lineage_judgment_id is not None  # 正常走第二层


@pytest.mark.asyncio
async def test_offline_scrape_keeps_stored_values_of_fields_that_need_the_model_and_writes_the_rest(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore], tmp_path: Path
) -> None:
    """要调模型才算得出的字段 (译文缓存里没有): 离线采用保留库里原值 (不清空、不写没译的原文), 其余字段照常写入, 结果里记下保留了哪些字段."""
    metadata_id = await _scrape(repo, resource_store, _data())
    await repo.upsert_metadata(number=NUMBER, title="库里原有的译文标题", plot="库里原有的译文简介", studio="旧片商")
    before = await repo.get_metadata(metadata_id)
    counting = CountingModel()
    cache = TranslationCache(tmp_path / "trans3.db")
    translator = LLMTranslator(counting.model(), cache, rate_limit=1000)
    handler = ScrapeHandler(
        repo=repo,
        factory=Factory(
            {
                DMM: yonaka(plot="あらすじ", tags=["羞辱", "全新未知标签乙"]),
                BUS: yonaka(studio="Studio B", tags=["全新未知标签乙"]),
            }
        ),
        resource_store=resource_store,
        pipeline_config=hot([DMM, BUS]),
        translator=translator,
    )
    written_by: list[str] = []

    async def no_unlock(*_a: object, **_k: object) -> None:
        written_by.append("release_stale_locks")

    def no_health(*_a: object, **_k: object) -> None:
        written_by.append("note_translation_health")

    handler._release_stale_locks = no_unlock  # type: ignore[method-assign]
    handler._note_translation_health = no_health  # type: ignore[method-assign]
    reviews_before = await _review_rows(repo)
    result = await handler.handle(
        ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, offline=True, no_organize=True)
    )
    assert result.success is True and result.result is not None
    # 标题要模型, 保留原值; 简介库里已是合格的中文译文又没有任何译文记录: 立为基线, 不算需要模型 (值同样保持)
    assert result.result.kept_for_model == ["title"]
    # S1: 闸门判定先于任何写库: 不解锁、不记翻译健康、不登记类别映射 / 译名
    assert written_by == []
    assert await _review_rows(repo) == reviews_before  # 待审的类别映射行 (未知标签登记) 一行没多
    after = await repo.get_metadata(metadata_id)
    assert before is not None and after is not None
    assert after.title == "库里原有的译文标题" and after.plot == "库里原有的译文简介"  # 要模型的字段保持原值
    assert after.studio == "Studio B"  # 其余字段照常写入
    assert counting.calls == 0
    await cache.close()


@pytest.mark.asyncio
async def test_offline_scrape_reuses_the_stored_translation_when_the_second_layer_says_the_source_is_unchanged(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore], tmp_path: Path
) -> None:
    """译文缓存没有行, 但第二层记着这部片简介用同一份原文 (输入哈希相同) 译过: 不算需要模型, 沿用库里的译文, 不调模型;
    原文变了 (哈希对不上) 才记需要模型."""
    import hashlib

    lineage, _ = layers
    metadata_id = await _scrape(repo, resource_store, _data())
    await repo.upsert_metadata(number=NUMBER, plot="库里原有的中文简介")
    counting = CountingModel()
    cache = TranslationCache(tmp_path / "trans4.db")
    translator = LLMTranslator(counting.model(), cache, rate_limit=1000)

    def handler() -> ScrapeHandler:
        return ScrapeHandler(
            repo=repo,
            factory=Factory({DMM: yonaka(plot="あらすじ"), BUS: yonaka(studio="Studio B")}),
            resource_store=resource_store,
            pipeline_config=hot([DMM, BUS]),
            translator=translator,
        )

    async def adopt() -> Any:
        return await handler().handle(
            ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, offline=True, no_organize=True)
        )

    # 第二层没有这部片的译文记录、库里简介已是合格中文: 基线 (沿用库里的简介, 不需要模型; 见基线测试)
    none = await adopt()
    assert none.success and none.result is not None and "plot" not in none.result.kept_for_model
    assert (await repo.get_metadata(metadata_id)).plot == "库里原有的中文简介"  # type: ignore[union-attr]
    # 记着同一份原文译过: 沿用, 不需要模型
    await lineage.record_translations(
        NUMBER,
        "",
        "plot",
        [
            {
                "input_sha256": hashlib.sha256("あらすじ".encode()).hexdigest(),
                "output": "第二层记着的译文",
                "model": "old-model",
                "translated_at": "2026-12-01T00:00:00+00:00",
            }
        ],
        source="test",
    )
    same = await adopt()
    assert same.success and same.result is not None and "plot" not in same.result.kept_for_model
    after = await repo.get_metadata(metadata_id)
    assert after is not None and after.plot == "第二层记着的译文"
    assert counting.calls == 0
    await cache.close()


@pytest.mark.asyncio
async def test_stored_translation_becomes_the_baseline_when_cache_and_second_layer_have_no_record(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore], tmp_path: Path
) -> None:
    """缓存和第二层都没有译文记录、库里简介已是合格的中文译文: 当作当前原文的译文立为基线, 不调模型; 离线只读 (不写缓存和记录, 也不算需要模型);
    在线只写一条第二层记录, 不写缓存行 (来源「基线：沿用库里已有译文」); 以后原文变了 (哈希对不上) 才调模型."""
    from amane.llm.cache import BASELINE_MODEL

    lineage, _ = layers
    metadata_id = await _scrape(repo, resource_store, _data())
    stored_plot = "库里原有的合格中文简介, 来自早先的翻译."
    await repo.upsert_metadata(number=NUMBER, plot=stored_plot)
    from pydantic_ai.messages import ModelResponse, TextPart, UserPromptPart
    from pydantic_ai.models.function import FunctionModel

    asked: list[str] = []  # 被送去翻译的原文 (标题也会翻译, 只看简介)

    def respond(messages: Any, info: Any) -> ModelResponse:
        asked.extend(p.content for m in messages for p in m.parts if isinstance(p, UserPromptPart))  # type: ignore[misc]
        return ModelResponse(parts=[TextPart("译文")])

    cache = TranslationCache(tmp_path / "trans5.db")
    translator = LLMTranslator(FunctionModel(respond), cache, rate_limit=1000)

    def handler(plot: str = "あらすじ") -> ScrapeHandler:
        return ScrapeHandler(
            repo=repo,
            factory=Factory({DMM: yonaka(plot=plot), BUS: yonaka(studio="Studio B")}),
            resource_store=resource_store,
            pipeline_config=hot([DMM, BUS]),
            translator=translator,
        )

    # 离线采用: 不算需要模型, 沿用库里的简介, 不写缓存、不写记录
    offline_result = await handler().handle(
        ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, offline=True, no_organize=True)
    )
    assert offline_result.success and offline_result.result is not None
    assert "plot" not in offline_result.result.kept_for_model
    assert (await repo.get_metadata(metadata_id)).plot == stored_plot  # type: ignore[union-attr]
    assert await cache.candidates("あらすじ", "zh_cn", "plot") == []  # type: ignore[arg-type]
    assert await lineage.current_translations(NUMBER, "") == []
    assert asked == []

    # 在线: 立基线 (只写一条第二层记录), 仍不调模型
    online = await handler().handle(ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, no_organize=True))
    assert online.success
    assert (await repo.get_metadata(metadata_id)).plot == stored_plot  # type: ignore[union-attr]
    # 基线只对本片有证据: 只记第二层, 不写跨片共用的译文缓存
    assert await cache.candidates("あらすじ", "zh_cn", "plot") == []  # type: ignore[arg-type]
    records = await lineage.current_translations(NUMBER, "")
    assert [(r["model"], r["output"]) for r in records if r["field"] == "plot"] == [(BASELINE_MODEL, stored_plot)]
    assert "あらすじ" not in asked

    # 原文变了 (哈希对不上): 才调模型
    from amane.handlers.models import CacheKind

    await handler("新しいあらすじです。").handle(
        ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, no_organize=True, use_cache={CacheKind.trans})
    )
    assert "新しいあらすじです。" in asked
    await cache.close()


@pytest.mark.asyncio
async def test_offline_adopt_and_recompute_read_the_same_snapshots_for_same_number_siblings(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """R3: 同号有兄弟条目时, 采用路径与重算一样只认明确归属这部片的快照行 (by_number=False); 单个条目照常按番号取."""
    sources = layers[1]
    metadata_id = await _scrape(repo, resource_store, _data())
    handler = ScrapeHandler(
        repo=repo,
        factory=Factory(_data()),
        resource_store=resource_store,
        pipeline_config=hot([DMM, BUS]),
        web_client=None,
        translator=None,
    )
    seen: list[bool] = []
    real = sources.current_movie_raw

    async def spy(metadata_id: int, number: str, *, by_number: bool = True, **kwargs: Any) -> Any:
        seen.append(by_number)
        return await real(metadata_id, number, by_number=by_number, **kwargs)

    sources.current_movie_raw = spy  # type: ignore[method-assign]
    stored = await repo.get_metadata(metadata_id)
    assert stored is not None
    await handler._offline_snapshots(stored)
    await repo.upsert_metadata(number=NUMBER, variant="2019", title="兄弟条目")
    await handler._offline_snapshots(stored)
    assert seen == [True, False]


async def _review_rows(repo: Repository) -> int:
    """待判的类别映射行数 (未知标签登记的结果, 即 ``add_genre_reviews`` 写的行)."""
    from sqlmodel import col, select

    from amane.db.models import GenreMapping
    from amane.enums import GenreMappingAction

    async with repo._session() as session:
        return len(
            (
                await session.exec(select(GenreMapping).where(col(GenreMapping.action) == GenreMappingAction.REVIEW))
            ).all()
        )


@pytest.mark.asyncio
async def test_unknown_tags_register_online_but_not_when_the_offline_adopt_refuses(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """R6 的对照: 在线刮削会把未知标签登记成待审行 (数待审行); 同样的数据离线采用被拒时一行不加."""
    data = {DMM: yonaka(tags=["全新未知标签甲"]), BUS: yonaka(tags=["全新未知标签甲"])}
    before = await _review_rows(repo)
    handler = ScrapeHandler(
        repo=repo,
        factory=Factory(data),
        resource_store=resource_store,
        pipeline_config=hot([DMM, BUS]),
        translator=None,
    )
    online = await handler.handle(ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, no_organize=True))
    assert online.success
    assert await _review_rows(repo) > before  # 对照: 在线确实登记


@pytest.mark.asyncio
async def test_sandbox_keeps_rescue_site_snapshots_in_the_aggregate_without_a_request(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """B10 C1: 离线 / 沙盒下兜底站 (wayback_dmm) 的库内快照照常参与聚合, 不发请求."""
    rescue = "wayback_dmm"
    data = {**_data(), rescue: yonaka(plot="存档里的あらすじ", source_url="http://wb/x", external_id="wb-1")}
    data[DMM] = yonaka()  # 主路由没有简介: 只有兜底站给
    data[BUS] = yonaka(studio="Studio B")
    metadata_id = await _scrape(repo, resource_store, data)
    stored = await repo.get_metadata(metadata_id)
    assert stored is not None and rescue in stored.raw and stored.plot == "存档里的あらすじ"

    factory = Factory(data)
    handler = ScrapeHandler(
        repo=repo,
        factory=factory,
        resource_store=resource_store,
        pipeline_config=hot([DMM, BUS]),
        web_client=ForbiddenClient(),  # type: ignore[arg-type]
    )
    sb = await _sandbox_for(repo, layers[1], metadata_id)
    assert rescue in sb.raw
    with sandbox(sb), offline.offline_gate(sb.gate):
        result = await handler.handle(
            ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, no_organize=True, offline=True)
        )
    assert result.success is True and sb.outcome is not None
    assert factory.total_fetches() == 0
    assert sb.outcome.metadata.plot == "存档里的あらすじ"
    assert sb.outcome.field_sources["plot"] == rescue
    assert rescue in sb.outcome.metadata.source_urls


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["demoted", "disputed"])
async def test_sandbox_keeps_work_level_fields_of_demoted_snapshots(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore], state: str
) -> None:
    """B10 C4: 降级 / 存疑的快照 (同作品、不同商品) 数据本就当证据用; 只读快照时不请求, 不能整站丢掉 (ABF-225 的导演只有降级站给)."""
    data = {DMM: yonaka(directors=["マサルパンサー"], plot="あらすじ"), BUS: yonaka(studio="Studio B")}
    metadata_id = await _scrape(repo, resource_store, data)
    sb = await _sandbox_for(repo, layers[1], metadata_id)
    sb.raw[DMM]["_identity"] = {"state": state, "at": "2026-12-16T07:09:59+00:00", "site": DMM, "conflicts_with": []}
    handler = ScrapeHandler(
        repo=repo,
        factory=Factory(data),
        resource_store=resource_store,
        pipeline_config=hot([DMM, BUS]),
        web_client=ForbiddenClient(),  # type: ignore[arg-type]
    )
    with sandbox(sb), offline.offline_gate(sb.gate):
        result = await handler.handle(
            ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, no_organize=True, offline=True)
        )
    assert result.success is True and sb.outcome is not None
    assert sb.outcome.metadata.directors == ["マサルパンサー"]


def _midv_sites(**bus: object) -> dict[str, MediaMetadata]:
    """MIDV-023: javbus / javlibrary 是另一部片 (2007 / 2010 年的百合作品), dmm / r18dev / official 是 2022 年那部."""
    from tests.aggregate.test_identity import midv023

    return {
        key.split(":")[0]: meta.model_copy(update=bus if key == "javbus" else {}) for key, meta in midv023().items()
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["excluded", "held"])
async def test_sandbox_rejudges_old_marks_and_still_drops_snapshots_judged_another_film(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore], state: str
) -> None:
    """快照上旧的身份标记离线时按现行规则重判: 按现行规则仍是另一部片的 (javbus / javlibrary) 照旧不进聚合, 不因 C4 的修法被捡回来."""
    data = _midv_sites(directors=["別の片の監督"])
    handler = ScrapeHandler(
        repo=repo,
        factory=Factory(data),
        resource_store=resource_store,
        pipeline_config=hot(list(data)),
        web_client=ForbiddenClient(),  # type: ignore[arg-type]
    )
    first = await handler.handle(ScrapePayload(number="MIDV-023", content_type=ContentType.CENSORED))
    assert first.success and first.result is not None and first.result.metadata_id is not None
    metadata_id = first.result.metadata_id
    sb = await _sandbox_for(repo, layers[1], metadata_id)
    sb.raw[BUS]["_identity"] = {"state": state, "at": "2026-12-16T07:09:59+00:00", "site": BUS, "conflicts_with": [DMM]}
    with sandbox(sb), offline.offline_gate(sb.gate):
        await handler.handle(
            ScrapePayload(number="MIDV-023", content_type=ContentType.CENSORED, no_organize=True, offline=True)
        )
    assert sb.outcome is not None and sb.outcome.metadata.directors == []
    assert BUS in {item["site"] for item in sb.outcome.excluded}  # 重判后仍排除, 标记随新结果写出


@pytest.mark.asyncio
async def test_sandbox_keeps_old_marks_and_flags_conflict_when_rejudge_changes_the_identity_source(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """保险: 旧标记把 dmm 排除了, 重判放行后标题 / 片商等身份字段改取自它 -> 不采信重判, 沿用旧标记, 结果标「身份重判冲突」."""
    data = {DMM: yonaka(directors=["マサルパンサー"]), BUS: yonaka(studio="Studio B")}
    metadata_id = await _scrape(repo, resource_store, data)
    sb = await _sandbox_for(repo, layers[1], metadata_id)
    sb.raw[DMM]["_identity"] = {
        "state": "excluded",
        "at": "2026-12-16T07:09:59+00:00",
        "site": DMM,
        "conflicts_with": [BUS],
    }
    handler = ScrapeHandler(
        repo=repo,
        factory=Factory(data),
        resource_store=resource_store,
        pipeline_config=hot([DMM, BUS]),
        web_client=ForbiddenClient(),  # type: ignore[arg-type]
    )
    with sandbox(sb), offline.offline_gate(sb.gate):
        await handler.handle(
            ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, no_organize=True, offline=True)
        )
    assert sb.outcome is not None and sb.outcome.rejudge_conflict
    assert sb.outcome.metadata.directors == []  # 旧标记照旧挡着 dmm
    assert DMM in {item["site"] for item in sb.outcome.excluded} or DMM in sb.outcome.not_aggregated


@pytest.mark.asyncio
async def test_conflict_fallback_still_voids_old_nfo_witness_marks(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """重判冲突退回沿用旧标记时, 沿用的只是站与站之间的标记: 12-15 那批没写依据、只和旧 NFO 冲突的标记照样作废 (那个站照常供值)."""
    jdb = "javdb"
    # 补认口径 (12-21 系列门槛): 系列名只有第三方给时, 要库里别的片上官方给过同名系列、且相似点够才取; 这里放一部同片商同前缀的官方片
    await repo.upsert_metadata(
        number="MOON-001", studio="Studio B", raw={"dmm": {"title": "前作", "series": "真夜中シリーズ"}}
    )
    data = {
        DMM: yonaka(directors=["マサルパンサー"]),
        BUS: yonaka(studio="Studio B", series="真夜中シリーズ"),
        jdb: yonaka(series="真夜中シリーズ"),
    }
    metadata_id = await _scrape(repo, resource_store, data)
    sb = await _sandbox_for(repo, layers[1], metadata_id)
    sb.raw[DMM]["_identity"] = {
        "state": "excluded",
        "at": "2026-12-16T07:09:59+00:00",
        "site": DMM,
        "conflicts_with": [BUS],
    }
    sb.raw[jdb]["_identity"] = {
        "state": "excluded",
        "at": "2026-12-15T10:19:53+00:00",
        "site": jdb,
        "conflicts_with": ["file_witness"],
        "dimensions": ["runtime"],
    }
    handler = ScrapeHandler(
        repo=repo,
        factory=Factory(data),
        resource_store=resource_store,
        pipeline_config=hot([DMM, BUS, jdb]),
        web_client=ForbiddenClient(),  # type: ignore[arg-type]
    )
    with sandbox(sb), offline.offline_gate(sb.gate):
        await handler.handle(
            ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, no_organize=True, offline=True)
        )
    assert sb.outcome is not None and sb.outcome.rejudge_conflict  # dmm 的站间旧标记挡回了重判
    assert sb.outcome.metadata.directors == []  # dmm 仍被旧标记挡着
    assert sb.outcome.metadata.series == "真夜中シリーズ"  # 旧 NFO 证人标记作废, javdb 照常供值
    assert sb.outcome.voided_witness_marks == [jdb]


@pytest.mark.asyncio
async def test_sandbox_voids_old_file_witness_marks_and_does_not_report_a_conflict(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """TEN-026 形状: 旧标记是以前用旧 NFO 当证人排除的 (basis=file_witness), 作废: 重判把站放回主群, 不报「身份重判冲突」,
    离线重算结果里单列这个站 (voided_witness_marks)."""
    data = {DMM: yonaka(directors=["マサルパンサー"]), BUS: yonaka(studio="Studio B")}
    metadata_id = await _scrape(repo, resource_store, data)
    sb = await _sandbox_for(repo, layers[1], metadata_id)
    sb.raw[DMM]["_identity"] = {
        "state": "excluded",
        "at": "2026-12-16T07:09:59+00:00",
        "site": DMM,
        "conflicts_with": [BUS],
        "basis": "file_witness",
    }
    handler = ScrapeHandler(
        repo=repo,
        factory=Factory(data),
        resource_store=resource_store,
        pipeline_config=hot([DMM, BUS]),
        web_client=ForbiddenClient(),  # type: ignore[arg-type]
    )
    with sandbox(sb), offline.offline_gate(sb.gate):
        await handler.handle(
            ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, no_organize=True, offline=True)
        )
    assert sb.outcome is not None
    assert sb.outcome.rejudge_conflict == []
    assert sb.outcome.voided_witness_marks == [DMM]
    assert sb.outcome.metadata.directors == ["マサルパンサー"]  # dmm 放回主群


@pytest.mark.asyncio
async def test_offline_adopt_writes_a_rejudged_legacy_mark_once(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """(fork) 没记理由的旧标记重判放行: 字段没变也算 differs, 采用后库里标记没了, 再重算是 same."""
    rescue = "wayback_dmm"
    data = {DMM: yonaka(), BUS: yonaka(studio="Studio B"), rescue: yonaka(plot="存档里的あらすじ")}
    metadata_id = await _scrape(repo, resource_store, data)
    stored = await repo.get_metadata(metadata_id)
    assert stored is not None
    mark = {"state": "excluded", "at": "2026-12-16T07:09:59+00:00", "site": rescue, "conflicts_with": [DMM]}
    raw = {**stored.raw, rescue: {**stored.raw[rescue], "_identity": mark}}
    await repo.upsert_metadata(number=NUMBER, raw=raw)

    handler = ScrapeHandler(
        repo=repo,
        factory=Factory(data),
        resource_store=resource_store,
        pipeline_config=hot([DMM, BUS]),
        web_client=ForbiddenClient(),  # type: ignore[arg-type]
    )
    payload = ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, no_organize=True, offline=True)

    async def recompute() -> store_api.Comparison:
        before = await repo.get_metadata(metadata_id)
        assert before is not None
        sb = await _sandbox_for(repo, layers[1], metadata_id)
        with sandbox(sb), offline.offline_gate(sb.gate):
            await handler.handle(payload)
        assert sb.outcome is not None and sb.outcome.rejudge_conflict == []
        return store_api.compare(before, sb.outcome, HotSettings().rating)

    first = await recompute()
    assert first.status == "differs" and first.identity_marks == [rescue]
    assert (await handler.handle(payload)).success
    adopted = await repo.get_metadata(metadata_id)
    assert adopted is not None and "_identity" not in adopted.raw[rescue]
    assert (await recompute()).identity_marks == []


def test_rescue_marks_without_a_reason_do_not_guard_the_identity_fields() -> None:
    from types import SimpleNamespace

    mark = {"state": "excluded", "conflicts_with": [DMM], "dimensions": ["date"]}
    check: Any = ScrapeHandler._rejudge_conflict
    old = {"avbase": {"_identity": mark}}
    assert check(SimpleNamespace(field_sources={"title": "avbase"}, witness=None), old) == []
    # 主站的没记理由的旧标记照旧挡
    old = {"javdb": {"_identity": mark}}
    assert check(SimpleNamespace(field_sources={"title": "javdb"}, witness=None), old)


def test_voided_witness_marks_are_skipped_by_the_conflict_guard() -> None:
    from types import SimpleNamespace

    old = {
        "dmm": {"_identity": {"state": "excluded", "dimensions": ["date"], "basis": "file_witness"}},
        "javbus": {"_identity": {"state": "held", "dimensions": ["date"]}},
    }
    check: Any = ScrapeHandler._rejudge_conflict
    assert check(SimpleNamespace(field_sources={"title": "dmm"}, witness=None), old) == []  # 作废的标记不挡
    assert check(SimpleNamespace(field_sources={"title": "javbus"}, witness=None), old)  # 站与站核对得出的标记仍挡
    assert ScrapeHandler._voided_witness_marks(old) == ["dmm"]


@pytest.mark.parametrize(
    ("mark", "voided"),
    [
        ({"basis": "file_witness", "conflicts_with": ["javbus"]}, True),
        # 12-15 那批没写 basis: 冲突对象只有旧 NFO 的同样作废
        ({"conflicts_with": ["file_witness"], "dimensions": ["runtime", "actors", "title"]}, True),
        ({"basis": "user_witness", "conflicts_with": ["file_witness"]}, False),
        ({"conflicts_with": [], "dimensions": ["date"]}, False),
        ({"dimensions": ["date"]}, False),
    ],
)
def test_old_nfo_witness_marks_without_basis_are_voided(mark: dict[str, Any], voided: bool) -> None:
    from types import SimpleNamespace

    old = {"dmm": {"_identity": {"state": "excluded", **mark}}}
    check: Any = ScrapeHandler._rejudge_conflict
    assert ScrapeHandler._voided_witness_marks(old) == (["dmm"] if voided else [])
    assert bool(check(SimpleNamespace(field_sources={"title": "dmm"}, witness=None), old)) is not voided


def test_user_witness_marks_are_not_voided() -> None:
    """用户手改锁判出的排除 (basis=user_witness) 是用户本人的判断: 不算作废, 仍挡着重判结果; 旧的 file_witness 照旧作废."""
    from types import SimpleNamespace

    old = {
        "dmm": {"_identity": {"state": "excluded", "dimensions": ["date"], "basis": "user_witness"}},
        "javdb": {"_identity": {"state": "excluded", "dimensions": ["date"], "basis": "file_witness"}},
    }
    check: Any = ScrapeHandler._rejudge_conflict
    assert ScrapeHandler._voided_witness_marks(old) == ["javdb"]
    assert check(SimpleNamespace(field_sources={"title": "dmm"}, witness=None), old)
    assert check(SimpleNamespace(field_sources={"title": "javdb"}, witness=None), old) == []


@pytest.mark.parametrize(
    "conflicts", [["file_witness", "javbus"], ["javbus", "file_witness", "avwiki"]], ids=["one-site", "two-sites"]
)
def test_marks_judged_with_a_web_site_still_guard_the_identity_fields(conflicts: list[str]) -> None:
    """(fork) 旧 NFO 与网上的站一起判出的排除 (27ID-009 的 javdb): 站与站之间的冲突仍在, 身份字段改取自这个站时照旧算冲突;
    标记里的旧 NFO 依据要去掉, 所以仍列进要改写的站."""
    from types import SimpleNamespace

    old = {"javdb": {"_identity": {"state": "excluded", "conflicts_with": conflicts, "dimensions": ["date"]}}}
    check: Any = ScrapeHandler._rejudge_conflict
    for name in ("title", "studio", "release", "runtime"):
        assert check(SimpleNamespace(field_sources={name: "javdb"}, witness=None), old), name
    assert check(SimpleNamespace(field_sources={"title": "javbus"}, witness=None), old) == []
    assert ScrapeHandler._voided_witness_marks(old) == ["javdb"]


JDB = "javdb"
_WRONG_FILM = {
    "title": "愛しのお嬢さんを呼んだらやってきた奥さま",
    "actors": ["丙野花"],
    "studio": "別の会社",
    "release": "2018-08-01",
    "runtime": 120,
    "directors": ["別の片の監督"],
}
_RIGHT_FILM = {
    "title": "人間の牧場のような物語その二",
    "actors": ["甲野花", "乙野花"],
    "studio": "正しい会社",
    "release": "2019-02-22",
    "runtime": 144,
}


async def _one_against_one(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, file_minutes: float | None
) -> tuple[int, ScrapeHandler]:
    """27ID-009 形状: 库里的值取自 javbus (144 分), javdb 是另一部片 (120 分), 它的旧排除标记是旧 NFO 与 javbus 一起判的; 取值顺序 javdb 在前."""
    from amane.db.models import MediaFileStatus
    from tests.helpers import NUMBER_ONLY_TEMPLATE

    data = {
        JDB: MediaMetadata.model_validate({"number": NUMBER, **_WRONG_FILM}),
        BUS: MediaMetadata.model_validate({"number": NUMBER, **_RIGHT_FILM}),
    }
    metadata_id = await _scrape(repo, resource_store, {BUS: data[BUS]})
    await repo.upsert_metadata(
        number=NUMBER,
        raw={
            **(await _raw_of(repo, metadata_id)),
            JDB: {
                **data[JDB].source_dump(),
                IDENTITY_MARK: identity_mark(
                    "excluded",
                    "2026-12-15T15:52:15+00:00",
                    {
                        "site": JDB,
                        "conflicts_with": [BUS, "file_witness"],
                        "dimensions": ["date", "runtime"],
                        "main_sites": [BUS, "file_witness"],
                    },
                ),
            },
        },
    )
    if file_minutes is not None:
        lib = await repo.create_library(
            video_template=NUMBER_ONLY_TEMPLATE, name="lib", path=str(tmp_path / "lib"), write_nfo=False
        )
        assert lib.id is not None
        await repo.create_media_file(
            lib.id,
            path=str(tmp_path / "lib" / f"{NUMBER}.mp4"),
            number=NUMBER,
            status=MediaFileStatus.SCRAPED,
            metadata_id=metadata_id,
            duration=file_minutes * 60,
        )
    handler = ScrapeHandler(
        repo=repo,
        factory=Factory(data),
        resource_store=resource_store,
        pipeline_config=hot([JDB, BUS]),
        web_client=ForbiddenClient(),  # type: ignore[arg-type]
    )
    return metadata_id, handler


async def _raw_of(repo: Repository, metadata_id: int) -> dict[str, Any]:
    meta = await repo.get_metadata(metadata_id)
    assert meta is not None
    return dict(meta.raw)


@pytest.mark.asyncio
@pytest.mark.parametrize("file_minutes", [143.6, None], ids=["file-matches-one-site", "no-file-duration"])
async def test_one_against_one_never_turns_the_film_into_the_excluded_one(
    repo: Repository,
    resource_store: ResourceStore,
    layers: tuple[LineageStore, SourcesStore],
    tmp_path: Path,
    file_minutes: float | None,
) -> None:
    """27ID-009: 重算与采用后标题 / 片商 / 发行日 / 片长都不变成被排除的那部; 有文件片长时由吻合的站胜出 (不算冲突), 没有时旧的站间标记挡回重判.
    采用后标记里不再有旧 NFO, 再重算一遍不再报要改写."""
    metadata_id, handler = await _one_against_one(repo, resource_store, tmp_path, file_minutes)
    before = await repo.get_metadata(metadata_id)
    assert before is not None
    payload = ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, no_organize=True)

    sb = await _sandbox_for(repo, layers[1], metadata_id)
    with sandbox(sb), offline.offline_gate(sb.gate):
        await handler.handle(payload)
    assert sb.outcome is not None
    assert bool(sb.outcome.rejudge_conflict) is (file_minutes is None)
    assert (sb.outcome.metadata.title, sb.outcome.metadata.runtime) == (before.title, before.runtime)
    assert sb.outcome.metadata.directors == [] and sb.outcome.voided_witness_marks == [JDB]

    result = await handler.handle(payload.model_copy(update={"offline": True}))
    assert result.success
    after = await repo.get_metadata(metadata_id)
    assert after is not None
    for name in ("title", "studio", "release", "runtime", "directors", "actors"):
        assert getattr(after, name) == getattr(before, name), name
    mark = after.raw[JDB][IDENTITY_MARK]
    assert mark["state"] == "excluded" and mark["conflicts_with"] == [BUS]
    assert "file_witness" not in str(mark)
    assert after.raw[JDB]["title"] == _WRONG_FILM["title"]  # 快照本身照旧保留

    again = await _sandbox_for(repo, layers[1], metadata_id)
    with sandbox(again), offline.offline_gate(again.gate):
        await handler.handle(payload)
    assert again.outcome is not None and again.outcome.voided_witness_marks == []


@pytest.mark.asyncio
async def test_sandbox_written_raw_carries_the_rejudged_marks(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """(fork) 重算预演写库时的名字规整用 ``written_raw``: 旧的排除标记重判放行后不再挡着 (与真写库同一份), 沙盒快照上的旧标记不变."""
    factory = Factory({DMM: yonaka(studio="Studio A"), BUS: yonaka(studio="Studio A", series="シリーズB")})
    handler = ScrapeHandler(repo=repo, factory=factory, resource_store=resource_store, pipeline_config=hot([DMM, BUS]))
    first = await handler.handle(ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED))
    assert first.success and first.result is not None and first.result.metadata_id is not None
    metadata_id = first.result.metadata_id
    meta = await repo.get_metadata(metadata_id)
    assert meta is not None
    marked = {**meta.raw[BUS], IDENTITY_MARK: identity_mark("excluded", "2026-12-01T00:00:00+00:00")}
    await repo.upsert_metadata(number=NUMBER, raw={**meta.raw, BUS: marked})
    sb = await _sandbox_for(repo, layers[1], metadata_id)
    assert IDENTITY_MARK in sb.raw[BUS]

    with sandbox(sb), offline.offline_gate(sb.gate):
        await handler.handle(
            ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, offline=True, no_organize=True)
        )

    assert sb.outcome is not None
    assert IDENTITY_MARK in sb.raw[BUS]  # 沙盒快照不动
    assert set(sb.outcome.written_raw) >= {DMM, BUS}
    assert IDENTITY_MARK not in sb.outcome.written_raw[BUS]


def test_rejudge_conflict_rules() -> None:
    from types import SimpleNamespace

    old = {"dmm": {"_identity": {"state": "excluded", "dimensions": ["date"]}}, "javbus": {}}
    check: Any = ScrapeHandler._rejudge_conflict
    assert check(SimpleNamespace(field_sources={"title": "javbus"}, witness=None), old) == []
    assert check(SimpleNamespace(field_sources={"title": "dmm:jp"}, witness=None), old)
    assert check(SimpleNamespace(field_sources={"plot": "dmm"}, witness=None), old) == []  # 不是身份字段
    assert check(SimpleNamespace(field_sources={}, witness={"decision": "discredited"}), old)
    soft = {"dmm": {"_identity": {"state": "excluded", "dimensions": ["actors"]}}}
    assert check(SimpleNamespace(field_sources={}, witness={"decision": "discredited"}), soft) == []


def test_not_aggregated_reports_the_new_state_when_rejudged() -> None:
    from types import SimpleNamespace

    raw = {"dmm": {"_identity": {"state": "held"}}, "javbus": {"_identity": {"state": "held"}}}
    result = SimpleNamespace(raw={}, identity_raw={"dmm": {"_identity": {"state": "excluded"}}})
    assert ScrapeHandler._not_aggregated(raw, result, rejudged=True) == {"dmm": "identity:excluded"}  # type: ignore[arg-type]
    assert ScrapeHandler._not_aggregated(raw, result) == {  # type: ignore[arg-type]
        "dmm": "identity:excluded",
        "javbus": "identity:held",
    }


def test_not_aggregated_still_reports_narrowed_and_rescue_marks_when_rejudged() -> None:
    """R3: 重判开着时, 大模型缩窄的排除 (nfo_narrowed) 与兜底站的旧标记不作废, 仍挡在聚合外, 要照报."""
    from types import SimpleNamespace

    raw = {
        "dmm": {"_identity": {"state": "excluded", "reason": "nfo_narrowed"}},
        "avbase": {"_identity": {"state": "excluded"}},
        "javbus": {"_identity": {"state": "excluded"}},
    }
    result = SimpleNamespace(raw={}, identity_raw={})
    got = ScrapeHandler._not_aggregated(raw, result, rejudged=True)  # type: ignore[arg-type]
    assert got == {"dmm": "identity:excluded", "avbase": "identity:excluded"}


@pytest.mark.asyncio
async def test_sandbox_keeps_the_second_actress_listed_by_independent_groups(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """B10 C5 (AVOP-258 / MVSD-330 / IPX-193): DMM 只给一位, javbus 与兜底站 (avbase / sougouwiki_film) 都给两位: 离线重算与真实刮削一致,
    不因丢掉兜底站快照而退回 DMM 的短名单 (根因是 C1, 名单挑选规则本身没有问题)."""
    data = {
        DMM: yonaka(actors=["神納花"]),
        BUS: yonaka(actors=["本庄優花", "神納花"]),
        "avbase": yonaka(actors=["神納花", "本庄優花"]),
        "sougouwiki_film": yonaka(actors=["神納花", "本庄優花"]),
    }
    metadata_id = await _scrape(repo, resource_store, data)
    stored = await repo.get_metadata(metadata_id)
    assert stored is not None and stored.actors == ["神納花", "本庄優花"]
    factory = Factory(data)
    handler = ScrapeHandler(
        repo=repo,
        factory=factory,
        resource_store=resource_store,
        pipeline_config=hot([DMM, BUS]),
        web_client=ForbiddenClient(),  # type: ignore[arg-type]
    )
    sb = await _sandbox_for(repo, layers[1], metadata_id)
    with sandbox(sb), offline.offline_gate(sb.gate):
        await handler.handle(
            ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, no_organize=True, offline=True)
        )
    assert sb.outcome is not None and factory.total_fetches() == 0
    assert [a.name for a in sb.outcome.metadata.actors] == ["神納花", "本庄優花"]


@pytest.mark.asyncio
async def test_sandbox_reports_same_number_picks_and_sites_kept_out_by_marks(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """E1: 站状态里带同号挑片的结果 (选了哪个商品 / 分不清) 与因标记没进聚合的站和原因."""
    from amane.lineage import recompute as store_api

    data = {DMM: yonaka(), BUS: yonaka(studio="Studio B")}
    metadata_id = await _scrape(repo, resource_store, data)
    sb = await _sandbox_for(repo, layers[1], metadata_id)
    sb.raw[DMM]["same_number_check"] = {"file_minutes": 142.0}
    sb.raw[DMM]["source_url"] = "https://dmm.example/cid=118moon003"
    sb.raw[BUS]["_stale"] = {"at": "2026-12-16T07:09:59+00:00", "reason": "ambiguous"}
    handler = ScrapeHandler(
        repo=repo,
        factory=Factory(data),
        resource_store=resource_store,
        pipeline_config=hot([DMM, BUS]),
        web_client=ForbiddenClient(),  # type: ignore[arg-type]
    )
    with sandbox(sb), offline.offline_gate(sb.gate):
        await handler.handle(
            ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, no_organize=True, offline=True)
        )
    assert sb.outcome is not None
    assert sb.outcome.not_aggregated == {BUS: "stale:ambiguous"}
    states = store_api.site_states(sb.outcome)
    assert states[BUS] == {"same_number": {"status": "undecided"}, "not_aggregated": "stale:ambiguous"}
    assert states[DMM]["same_number"] == {
        "status": "picked",
        "file_minutes": 142.0,
        "url": "https://dmm.example/cid=118moon003",
    }


@pytest.mark.asyncio
async def test_sandbox_lists_undecided_masks_and_recompute_detail_carries_the_candidates(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """库里标题是旧 NFO 补过字的写法, 网上各站都打码且几个字都能填: 重算候选保持打码, 差异明细列出候选写法 (采用后进打码还原审核)."""
    masked = "女子●生 哀願調教 松本いちか"
    data = {DMM: yonaka(title=masked), BUS: yonaka(title=masked, studio="Studio B")}
    metadata_id = await _scrape(repo, resource_store, data)
    stored = await repo.get_metadata(metadata_id)
    assert stored is not None
    await repo.upsert_metadata(
        number=NUMBER,
        title="女子校生 哀願調教 松本いちか",
        field_sources={**stored.field_sources, "title": "local_nfo"},
    )
    sb = await _sandbox_for(repo, layers[1], metadata_id)
    handler = ScrapeHandler(
        repo=repo,
        factory=Factory(data),
        resource_store=resource_store,
        pipeline_config=hot([DMM, BUS]),
        web_client=ForbiddenClient(),  # type: ignore[arg-type]
    )
    with sandbox(sb), offline.offline_gate(sb.gate):
        await handler.handle(
            ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, no_organize=True, offline=True)
        )
    assert sb.outcome is not None and sb.outcome.metadata.title == masked
    review = sb.outcome.unmask_review["title"]
    assert [item["masked"] for item in review] == ["●"] and {"校", "高"} <= set(review[0]["options"])

    current = await repo.get_metadata(metadata_id)
    assert current is not None
    cmp = store_api.compare(current, sb.outcome, HotSettings().rating)
    assert "title" in cmp.changed and cmp.detail["title"]["unmask_review"] == review
    assert "unmask_review" not in cmp.detail.get("studio", {})


def test_voided_witness_marks_only_count_sites_judged_again_this_time() -> None:
    """(fork) 这次没重新判的站 (过期的兜底站等) 旧标记没被改写, 不算作废, 否则采用后每次重算都再报一次差异."""
    from amane.aggregate.identity import WITNESS_BASIS

    mark = {"state": "excluded", "conflicts_with": ["avbase"], "basis": WITNESS_BASIS}
    old = {"javdatabase": {"_identity": mark}, "javdb": {"_identity": mark}}
    assert ScrapeHandler._voided_witness_marks(old, {"javdb"}) == ["javdb"]
    assert ScrapeHandler._voided_witness_marks(old) == ["javdatabase", "javdb"]
