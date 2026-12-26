"""离线采用 (批 10 审查 B1 / B2 / I1 / I2 / I3): 保留字段不作废译文记录、不联网、基线守人名且只对本片有效、旧 NFO 不当基线、
需要模型的演员字段不写演员相关的库."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio

from amane.aggregate.unmask import FieldUnmask, UnmaskSpan, UnmaskStatus
from amane.db.models import TaskType
from amane.enums import MetadataField
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.handlers.models import CacheKind, ScrapePart
from amane.lineage import runtime as lineage_runtime
from amane.lineage.store import LineageStore
from amane.llm import LLMTranslator, TranslationCache, offline
from amane.llm.cache import BASELINE_MODEL
from amane.media.pipeline import MaterializedImages
from amane.observability.recorder import _recorder_ctx
from amane.parsing import ContentType
from amane.sources import runtime as sources_runtime
from amane.sources.store import SourcesStore
from tests.aggregate.moon_data import yonaka
from tests.handlers.sandbox_support import CountingModel, Factory, hot

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore

DMM, BUS = "dmm", "javbus"
NUMBER = "MOON-003"


@pytest_asyncio.fixture
async def lineage(tmp_path: Path) -> AsyncGenerator[LineageStore]:
    store = LineageStore(tmp_path / "lineage.db")
    sources = SourcesStore(tmp_path / "sources.db")
    lineage_runtime.set_store(store)
    sources_runtime.set_store(sources)
    token = _recorder_ctx.set(None)
    yield store
    _recorder_ctx.reset(token)
    lineage_runtime.set_store(None)
    sources_runtime.set_store(None)
    await store.close()
    await sources.close()


class RecordingClient:
    """记下每次属性访问 (= 一次网络 / 下载调用) 的客户端: 离线采用必须一次也没有 (物化里的异常会被吞掉, 所以不能只靠抛错)."""

    def __init__(self) -> None:
        self.accesses: list[str] = []

    def __getattr__(self, name: str) -> Any:
        self.accesses.append(name)
        raise AssertionError(f"离线采用碰了网络客户端: {name}")


def _handler(
    repo: Repository,
    store: ResourceStore,
    plot: str,
    translator: Any,
    *,
    client: Any = None,
    thumb: str | None = None,
) -> ScrapeHandler:
    extra: dict[str, object] = {"thumb_urls": [thumb], "poster_urls": [thumb]} if thumb else {}
    return ScrapeHandler(
        repo=repo,
        factory=Factory({DMM: yonaka(plot=plot, **extra), BUS: yonaka(studio="Studio B")}),
        resource_store=store,
        pipeline_config=hot([DMM, BUS]),
        translator=translator,
        web_client=client,
    )


def _online() -> ScrapePayload:
    return ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, no_organize=True)


def _refetch() -> ScrapePayload:
    """重新请求来源 (不复用库里的快照), 译文缓存照用."""
    return ScrapePayload(
        number=NUMBER, content_type=ContentType.CENSORED, no_organize=True, use_cache={CacheKind.trans}
    )


def _adopt() -> ScrapePayload:
    return ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, offline=True, no_organize=True)


async def _plot(repo: Repository) -> str | None:
    meta = await repo.get_metadata_by_number(NUMBER, "")
    assert meta is not None
    return meta.plot


@pytest_asyncio.fixture
async def translator_for(
    tmp_path: Path,
) -> AsyncGenerator[Callable[[CountingModel], tuple[LLMTranslator, TranslationCache]]]:
    """造带译文缓存的翻译器; 缓存连接 (aiosqlite 线程) 在夹具收尾时关, 断言失败时也会关 (不关的话失败的测试会让 pytest 进程退不出来)."""
    caches: list[TranslationCache] = []

    def make(model: CountingModel) -> tuple[LLMTranslator, TranslationCache]:
        cache = TranslationCache(tmp_path / f"trans{len(caches)}.db")
        caches.append(cache)
        return LLMTranslator(model.model(), cache, rate_limit=1000), cache

    yield make
    for cache in caches:
        await cache.close()


@pytest.mark.asyncio
async def test_offline_adopt_keeping_the_plot_does_not_void_its_translation_record(
    repo: Repository,
    resource_store: ResourceStore,
    lineage: LineageStore,
    tmp_path: Path,
    translator_for: Callable[[CountingModel], tuple[LLMTranslator, TranslationCache]],
) -> None:
    """B1: 记录 A -> 原文改成 B -> 离线采用 (简介要模型, 保留库里原值) -> 在线刮削: 译文记录仍在, 简介没有被当成新原文的基线, 模型被调用."""
    model = CountingModel("译文A")
    translator, _cache = translator_for(model)
    first = await _handler(repo, resource_store, "あらすじ", translator).handle(_online())
    assert first.success and await _plot(repo) == "译文A"
    assert [r["field"] for r in await lineage.current_translations(NUMBER, "")].count("plot") == 1
    calls = model.calls

    # 原文换成 B: 来源库里的快照变了 (这次没有翻译器, 译文记录要原样保留), 库里的简介仍是 A 的译文
    await _handler(repo, resource_store, "新しいあらすじです。", None).handle(_refetch())
    await repo.upsert_metadata(number=NUMBER, plot="译文A")
    adopted = await _handler(repo, resource_store, "新しいあらすじです。", translator).handle(_adopt())
    assert adopted.success and adopted.result is not None
    assert "plot" in adopted.result.kept_for_model
    assert await _plot(repo) == "译文A"
    assert model.calls == calls
    # 保留字段的译文记录没有被作废, 来源记库里原值的来源
    assert [r["output"] for r in await lineage.current_translations(NUMBER, "") if r["field"] == "plot"] == ["译文A"]
    meta = await repo.get_metadata_by_number(NUMBER, "")
    assert meta is not None and meta.field_sources.get("plot") == "dmm"  # 库里原值的来源, 不是候选值的
    # 第二层的取值行也不记候选值的来源
    plot_rows = [r for r in await lineage.rows("field_values", {"number": NUMBER}) if r["field"] == "plot"]
    assert len(plot_rows) == 1 and plot_rows[0]["value"] == '"译文A"'

    model.reply = "译文B"
    online = await _handler(repo, resource_store, "新しいあらすじです。", translator).handle(_refetch())
    assert online.success
    assert model.calls > calls  # 新原文没有被配上旧译文
    assert await _plot(repo) == "译文B"


@pytest.mark.asyncio
async def test_online_scrape_without_translator_keeps_translation_records(
    repo: Repository,
    resource_store: ResourceStore,
    lineage: LineageStore,
    tmp_path: Path,
    translator_for: Callable[[CountingModel], tuple[LLMTranslator, TranslationCache]],
) -> None:
    """B1: translator=None 的在线刮削没有译文可记, 也不能把已有的译文记录作废."""
    model = CountingModel("译文A")
    translator, _cache = translator_for(model)
    await _handler(repo, resource_store, "あらすじ", translator).handle(_online())
    before = await lineage.current_translations(NUMBER, "")
    assert before
    await _handler(repo, resource_store, "あらすじ", None).handle(_online())
    assert [r["output"] for r in await lineage.current_translations(NUMBER, "")] == [r["output"] for r in before]


@pytest.mark.asyncio
async def test_offline_adopt_makes_no_request_and_keeps_stored_images(
    repo: Repository, resource_store: ResourceStore, lineage: LineageStore
) -> None:
    """B2: 离线采用不物化图片、不核对封面: 网络客户端零访问, 图片字段保持库里现值, 结果里写明原因是离线."""
    # 第一次刮削 (没有网络客户端, 不物化) 就让快照带上图片地址: 离线采用读的是库里的快照, 没有图片地址时撤掉离线判断也不会触发物化
    thumb = "https://example.invalid/new.jpg"
    await _handler(repo, resource_store, "あらすじ", None, thumb=thumb).handle(_online())
    before = await repo.get_metadata_by_number(NUMBER, "")
    assert before is not None and before.thumb_urls
    client = RecordingClient()
    result = await _handler(repo, resource_store, "あらすじ", None, client=client, thumb=thumb).handle(_adopt())
    assert result.success and result.result is not None
    assert client.accesses == []
    assert set(result.result.kept_offline) == {"poster_urls", "thumb_urls", "trailer_urls", "extrafanart"}
    after = await repo.get_metadata_by_number(NUMBER, "")
    assert after is not None
    assert (after.poster_urls, after.thumb_urls, after.trailer_urls, after.extrafanart_urls) == (
        before.poster_urls,
        before.thumb_urls,
        before.trailer_urls,
        before.extrafanart_urls,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored_cover", "redo"),
    [
        # 库里的封面已不在按当前快照算出的候选里 (来源站被排除 / 快照过期 / 规则换了首选): 采用后排「只重做图片」
        pytest.param("https://old.invalid/old.jpg", True, id="现值不在候选里"),
        # 现值还在候选里: 不排
        pytest.param("https://example.invalid/new.jpg", False, id="现值仍在候选里"),
        # 现值是本地资源 (裁切 / 手动导入): 不是哪个站给的, 不比
        pytest.param("/api/resources/0123456789abcdef", False, id="本地资源不比"),
    ],
)
async def test_offline_adopt_queues_an_image_redo_when_the_stored_image_left_the_candidates(
    repo: Repository,
    resource_store: ResourceStore,
    lineage: LineageStore,
    monkeypatch: pytest.MonkeyPatch,
    stored_cover: str,
    redo: bool,
) -> None:
    queued: list[set[str] | None] = []  # (fork) 结算重算结果时带上这次真排了重做的字段

    async def settle(*_: Any, images_queued: set[str] | None = None, **__: Any) -> None:
        queued.append(images_queued)

    monkeypatch.setattr("amane.handlers.scrape.settle_adopted", settle)
    thumb = "https://example.invalid/new.jpg"
    await _handler(repo, resource_store, "あらすじ", None, thumb=thumb).handle(_online())
    await repo.upsert_metadata(number=NUMBER, thumb_urls=[stored_cover], poster_urls=[stored_cover])
    client = RecordingClient()
    result = await _handler(repo, resource_store, "あらすじ", None, client=client, thumb=thumb).handle(_adopt())
    assert result.success and client.accesses == []  # 采用本身照旧不联网
    after = await repo.get_metadata_by_number(NUMBER, "")
    assert after is not None and after.thumb_urls == [stored_cover]  # 采用本身不动图片
    followups = [f for f in result.followups if f.key.startswith("image-redo:")]
    assert len(followups) == int(redo)
    assert len(queued) == 1 and ("thumb_urls" in (queued[0] or set())) is redo
    if redo:
        payload = ScrapePayload.model_validate(followups[0].payload)
        assert followups[0].task_type is TaskType.SCRAPE
        assert payload.parts == {ScrapePart.images} and payload.no_organize and not payload.offline
        assert payload.number == NUMBER


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("touched_later", "redo"),
    [
        # 上次联网物化就是按这些候选挑出的这张 (兜底站 / 探测补的, 离线候选里没有): 重做只会挑出同一张, 不排
        pytest.param(False, False, id="同样的候选物化过"),
        # 库里的图后来被别的路径换掉: 记录对不上库值, 照常按现值判
        pytest.param(True, True, id="物化之后库里的图变了"),
    ],
)
async def test_offline_adopt_skips_an_image_redo_already_made_from_the_same_candidates(
    repo: Repository,
    resource_store: ResourceStore,
    lineage: LineageStore,
    monkeypatch: pytest.MonkeyPatch,
    touched_later: bool,
    redo: bool,
) -> None:
    thumb = "https://example.invalid/new.jpg"
    rescued = "https://rescue.invalid/cover.jpg"

    async def materialize(posters: list[str], thumbs: list[str], trailers: list[str], *_: Any, **__: Any) -> Any:
        return MaterializedImages(poster_urls=posters, thumb_urls=[rescued], trailer_urls=trailers)

    monkeypatch.setattr("amane.handlers.scrape.materialize_images", materialize)
    online = await _handler(repo, resource_store, "あらすじ", None, client=object(), thumb=thumb).handle(_online())
    assert online.success
    meta = await repo.get_metadata_by_number(NUMBER, "")
    assert meta is not None and meta.thumb_urls == [rescued]
    if touched_later:
        await repo.upsert_metadata(number=NUMBER, thumb_urls=["https://old.invalid/old.jpg"])
    result = await _handler(repo, resource_store, "あらすじ", None, client=RecordingClient(), thumb=thumb).handle(
        _adopt()
    )
    assert result.success
    assert len([f for f in result.followups if f.key.startswith("image-redo:")]) == int(redo)


NAMED_SOURCE = "松本いちか主演のあらすじ。"
NAMED_STORED = "库里原有的合格中文简介, 由松本いちか主演, 来自早先的翻译."


@pytest.mark.asyncio
async def test_baseline_guards_names_and_is_not_shared_through_the_cache(
    repo: Repository,
    resource_store: ResourceStore,
    lineage: LineageStore,
    tmp_path: Path,
    translator_for: Callable[[CountingModel], tuple[LLMTranslator, TranslationCache]],
) -> None:
    """I1: 带人名的简介立基线后, 记录按送翻译的写法 (人名占位符) 存、不写跨片共用缓存; 离线、在线各再跑一次, 不调模型、简介不变."""
    await _handler(repo, resource_store, NAMED_SOURCE, None).handle(_online())
    await repo.upsert_metadata(number=NUMBER, plot=NAMED_STORED)
    model = CountingModel("不该被调用")
    translator, cache = translator_for(model)

    first = await _handler(repo, resource_store, NAMED_SOURCE, translator).handle(_online())
    assert first.success and await _plot(repo) == NAMED_STORED
    calls = model.calls  # 标题的翻译; 简介没有调模型
    records = [r for r in await lineage.current_translations(NUMBER, "") if r["field"] == "plot"]
    assert [(r["model"], r["output"]) for r in records] == [
        (BASELINE_MODEL, NAMED_STORED.replace("松本いちか", "⟦T1⟧"))
    ]
    assert await cache.candidates(NAMED_SOURCE.replace("松本いちか", "⟦T1⟧"), "zh_cn", "plot") == []  # type: ignore[arg-type]

    adopted = await _handler(repo, resource_store, NAMED_SOURCE, translator).handle(_adopt())
    assert adopted.success and adopted.result is not None and "plot" not in adopted.result.kept_for_model
    second = await _handler(repo, resource_store, NAMED_SOURCE, translator).handle(_online())
    assert second.success
    assert model.calls == calls
    assert await _plot(repo) == NAMED_STORED


@pytest.mark.asyncio
async def test_baseline_is_not_set_when_the_stored_plot_lost_a_required_name(
    repo: Repository,
    resource_store: ResourceStore,
    lineage: LineageStore,
    tmp_path: Path,
    translator_for: Callable[[CountingModel], tuple[LLMTranslator, TranslationCache]],
) -> None:
    """I1: 库里的简介缺了原文里的必需人名: 不能立基线 (正常译文也要过人名核对), 在线照常翻译."""
    await _handler(repo, resource_store, NAMED_SOURCE, None).handle(_online())
    await repo.upsert_metadata(number=NUMBER, plot="库里原有的合格中文简介, 没有写出演员, 来自早先的翻译.")
    model = CountingModel("⟦T1⟧主演的故事")
    translator, _cache = translator_for(model)
    await _handler(repo, resource_store, NAMED_SOURCE, translator).handle(_online())
    assert await _plot(repo) == "松本いちか主演的故事"  # 调了模型, 没有沿用库里缺名字的旧简介


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["local_nfo", None])
async def test_plot_from_old_nfo_or_unknown_source_is_not_a_baseline(
    repo: Repository,
    resource_store: ResourceStore,
    lineage: LineageStore,
    tmp_path: Path,
    source: str | None,
    translator_for: Callable[[CountingModel], tuple[LLMTranslator, TranslationCache]],
) -> None:
    """I2: 库里简介来自旧 NFO (或来源不明) 不立基线: 离线算「需要模型」并保留库里原值, 在线照常翻译."""
    await _handler(repo, resource_store, "あらすじ", None).handle(_online())
    meta = await repo.get_metadata_by_number(NUMBER, "")
    assert meta is not None
    stored = "库里原有的合格中文简介, 来自旧 NFO."
    sources = {k: v for k, v in meta.field_sources.items() if k != "plot"}
    if source is not None:
        sources["plot"] = source
    await repo.upsert_metadata(number=NUMBER, plot=stored, field_sources=sources)
    model = CountingModel("在线译文")
    translator, _cache = translator_for(model)

    adopted = await _handler(repo, resource_store, "あらすじ", translator).handle(_adopt())
    assert adopted.success and adopted.result is not None and "plot" in adopted.result.kept_for_model
    assert await _plot(repo) == stored
    assert model.calls == 0
    assert await lineage.current_translations(NUMBER, "") == []  # 离线什么也不写

    await _handler(repo, resource_store, "あらすじ", translator).handle(_online())
    assert await _plot(repo) == "在线译文"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source_plot", "expected"),
    [
        # 来源原文带着现在会去掉的声明: 库里的译文是连声明一起译的, 不当基线, 按去掉声明的原文重译
        ("あらすじ。\n※当作品において18歳未満の出演者はおりません。", "在线译文"),
        # 对照: 原文没有套话, 库里的合格译文照常当基线
        ("あらすじ。", "库里原有的合格中文简介。"),
    ],
)
async def test_translation_of_a_source_with_boilerplate_is_not_a_baseline(
    repo: Repository,
    resource_store: ResourceStore,
    lineage: LineageStore,
    translator_for: Callable[[CountingModel], tuple[LLMTranslator, TranslationCache]],
    source_plot: str,
    expected: str,
) -> None:
    await _handler(repo, resource_store, source_plot, None).handle(_online())
    await repo.upsert_metadata(number=NUMBER, plot="库里原有的合格中文简介。")
    translator, _cache = translator_for(CountingModel("在线译文"))

    await _handler(repo, resource_store, source_plot, translator).handle(_online())
    assert await _plot(repo) == expected


@pytest.mark.asyncio
async def test_actors_kept_for_model_skip_namesake_and_costar_writes(
    repo: Repository, resource_store: ResourceStore, lineage: LineageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """I3: 演员字段因需要模型而保留库里原值时, 同名异人登记与共演记录都不写 (它们依赖这次算出的演员名单)."""
    await _handler(repo, resource_store, "あらすじ", None).handle(_online())
    calls: list[str] = []
    real_costars = repo.replace_costar_records

    async def costars(*args: Any, **kw: Any) -> Any:
        calls.append("costars")
        return await real_costars(*args, **kw)

    monkeypatch.setattr(repo, "replace_costar_records", costars)
    handler = _handler(repo, resource_store, "あらすじ", None)

    async def namesakes(*args: Any, **kw: Any) -> None:
        calls.append("namesakes")

    monkeypatch.setattr(handler, "_record_year_namesakes", namesakes)

    gate = offline.OfflineGate(
        needs_model=["facet_dedup"]
    )  # 分类查重要模型: 标签 / 演员 / 导演 / 片商 / 发行商 / 系列都保留
    with offline.offline_gate(gate):
        result = await handler.handle(_adopt())
    assert result.success and result.result is not None and "actors" in result.result.kept_for_model
    assert calls == []

    # 对照: 不需要模型时两步照常做
    await _handler(repo, resource_store, "あらすじ", None).handle(_adopt())
    assert "costars" in calls


def _pending_records() -> list[FieldUnmask]:
    """标题与简介各一条带一处待审的还原记录."""
    span = UnmaskSpan(start=1, end=2, masked="●", context="春●", status=UnmaskStatus.REVIEW)
    return [
        FieldUnmask(field=field, original="春●", restored="春●", spans=[span], lexicon_version="v1")
        for field in (MetadataField.TITLE, MetadataField.PLOT)
    ]


@pytest.mark.asyncio
async def test_offline_adopt_keeping_the_plot_leaves_its_unmask_record_and_pending_review(
    repo: Repository,
    resource_store: ResourceStore,
    lineage: LineageStore,
    translator_for: Callable[[CountingModel], tuple[LLMTranslator, TranslationCache]],
) -> None:
    """简介要调模型、保持库里现值: 它的还原记录 (连同待审) 仍是当前行; 同一部里没保持的字段 (标题) 照常按这次结果取代."""
    model = CountingModel("译文A")
    translator, _cache = translator_for(model)
    await _handler(repo, resource_store, "あらすじ", translator).handle(_online())
    meta = await repo.get_metadata_by_number(NUMBER, "")
    assert meta is not None and meta.id is not None
    await repo.record_unmask(meta.id, _pending_records())

    await _handler(repo, resource_store, "新しいあらすじです。", None).handle(_refetch())
    await repo.record_unmask(meta.id, _pending_records())
    await repo.upsert_metadata(number=NUMBER, plot="译文A")
    adopted = await _handler(repo, resource_store, "新しいあらすじです。", translator).handle(_adopt())

    assert adopted.success and adopted.result is not None and "plot" in adopted.result.kept_for_model
    [row] = await repo.list_unmask_records(meta.id)
    assert (row.field, row.pending, row.original) == (MetadataField.PLOT, 1, "春●")


@pytest.mark.asyncio
async def test_offline_adopt_keeps_the_stored_plot_of_a_voided_restore_until_a_new_translation_exists(
    repo: Repository,
    resource_store: ResourceStore,
    lineage: LineageStore,
    translator_for: Callable[[CountingModel], tuple[LLMTranslator, TranslationCache]],
) -> None:
    """(fork) 库里的简介是按作废的还原文本译的, 现在这份文本还没有译文: 离线采用记「需要模型」, 库里的中文简介不动."""
    old, now = "改正前のあらすじです。", "改正後のあらすじです。"
    model = CountingModel("译文甲")
    translator, _cache = translator_for(model)
    await _handler(repo, resource_store, old, translator).handle(_online())
    assert await _plot(repo) == "译文甲"
    await _handler(repo, resource_store, now, None).handle(_refetch())  # 换快照; 没有翻译器, 译文记录原样
    await repo.upsert_metadata(number=NUMBER, plot="译文甲")
    meta = await repo.get_metadata_by_number(NUMBER, "")
    assert meta is not None and meta.id is not None
    await repo.record_unmask(meta.id, [FieldUnmask(field=MetadataField.PLOT, original=now, restored=old, spans=[])])
    calls = model.calls

    adopted = await _handler(repo, resource_store, now, translator).handle(_adopt())

    assert adopted.success and adopted.result is not None
    assert "plot" in adopted.result.kept_for_model
    assert await _plot(repo) == "译文甲" and model.calls == calls
