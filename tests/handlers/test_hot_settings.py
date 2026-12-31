"""任务跑到一半保存了设置: 之后的步骤 / 单项用上新值, 来历与日志如实反映."""

from __future__ import annotations

import io
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from PIL import Image
from structlog.testing import capture_logs

from amane.api.support.provenance_redo import stale_fingerprints
from amane.app.runtime import LiveHotSource
from amane.config import ColdSettings, ConfigManager, HotSettings
from amane.crawlers.models import MediaMetadata
from amane.db.models import MediaFileStatus
from amane.enums import Language, MetadataField, SiteName
from amane.handlers import (
    LibraryTaskLocks,
    OrganizeHandler,
    OrganizePayload,
    PosterUpscaleHandler,
    PosterUpscalePayload,
    ScrapeHandler,
    ScrapePayload,
)
from amane.handlers import file as file_mod
from amane.handlers import poster_upscale as poster_mod
from amane.media.pipeline import MaterializedImages
from amane.observability.provenance import ProvenanceStage, StageJudge, snapshots
from amane.parsing import ContentType
from amane.sr.run import SrResult

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence

    from amane.db.repository import Repository
    from amane.media import ResourceStore

S = ProvenanceStage
CHANGED_EVENT = "settings changed during task"


def _with(hot: HotSettings, **sections: dict[str, Any]) -> HotSettings:
    """在 ``hot`` 上覆盖若干设置段里的个别键."""
    dump = hot.model_dump(mode="json")
    for name, values in sections.items():
        dump[name] = {**dump[name], **values}
    return HotSettings.model_validate(dump)


class _Source:
    """可在任务中途切换的来源."""

    def __init__(self, hot: HotSettings, translator: Any = None, web_client: Any = None) -> None:
        self.current_hot, self.current_translator, self.current_web_client = hot, translator, web_client

    def switch(self, hot: HotSettings, translator: Any = None, web_client: Any = None) -> None:
        self.current_hot, self.current_translator, self.current_web_client = hot, translator, web_client

    def hot(self) -> HotSettings:
        return self.current_hot

    def translator(self) -> Any:
        return self.current_translator

    def web_client(self) -> Any:
        return self.current_web_client


def _changed(logs: Sequence[Mapping[str, Any]]) -> Sequence[Mapping[str, Any]]:
    return [entry for entry in logs if entry["event"] == CHANGED_EVENT]


# --- 刮削 ---


class _Translator:
    def __init__(self) -> None:
        self.fields: list[MetadataField] = []

    async def translate(
        self,
        value: str,
        target: Language,
        field: MetadataField,
        *,
        use_cache: bool = True,
        glossary: Sequence[str] = (),
    ) -> str:
        self.fields.append(field)
        return value

    async def is_cached_output(self, value: str) -> bool:
        return False


class _Crawler:
    name = SiteName.JAVDB

    def __init__(self, on_fetch: Callable[[], None]) -> None:
        self._on_fetch = on_fetch

    async def fetch(self, query: Any, options: Any = None) -> MediaMetadata | None:
        self._on_fetch()  # 聚合进行中: 此时保存了新设置
        return MediaMetadata.model_validate(
            {"number": "MIDV-123", "title": "Mock Title", "actors": ["Actor A"], "tags": ["Drama"], "studio": "S"}
        )


class _Factory:
    def __init__(self, crawler: Any) -> None:
        self._crawler = crawler
        self.asked: list[list[str]] = []

    async def get_crawlers(self, names: Iterable[str]) -> dict[str, Any]:
        self.asked.append(list(names))
        return {name: self._crawler for name in names if name == "javdb"}


@pytest.fixture
def materialize_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, HotSettings]]:
    calls: list[tuple[Any, HotSettings]] = []

    async def fake(
        posters: list[str], thumbs: list[str], trailers: list[str], store: Any, web: Any, cfg: Any, *_: Any, **__: Any
    ):
        calls.append((web, cfg))
        return MaterializedImages(poster_urls=posters, thumb_urls=thumbs, trailer_urls=trailers)

    monkeypatch.setattr("amane.handlers.scrape.materialize_images", fake)
    return calls


def _scrape_configs() -> tuple[HotSettings, HotSettings]:
    base = HotSettings()
    old = _with(
        base,
        llm={"translate_fields": [], "api_key": None},
        scraping={"crop_poster": False, "content_routes": {"censored": ["javdb"]}, "rescue_routes": {"censored": []}},
    )
    new = _with(
        old,
        llm={"translate_fields": ["title"], "api_key": "sk-SECRET-VALUE"},
        scraping={
            "crop_poster": True,
            "content_routes": {"censored": ["javdb", "dmm"]},
            "rescue_routes": {"censored": []},
        },
    )
    return old, new


async def _run_scrape(
    repo: Repository,
    store: ResourceStore,
    source: _Source,
    on_fetch: Callable[[], None],
    path: str = "/media/MIDV-123.mp4",
) -> tuple[int, _Factory]:
    factory = _Factory(_Crawler(on_fetch))
    handler = ScrapeHandler(
        repo=repo,
        factory=factory,
        resource_store=store,
        pipeline_config=source.hot(),
        translator=source.translator(),
        web_client=source.web_client(),
        hot_source=source,
    )
    media = await repo.create_media_file(library_id=1, path=path)
    result = await handler.handle(
        ScrapePayload(media_file_id=media.id, number="MIDV-123", content_type=ContentType.CENSORED)
    )
    assert result.success is True and result.result is not None and result.result.metadata_id is not None
    return result.result.metadata_id, factory


@pytest.mark.asyncio(loop_scope="function")
async def test_scrape_translate_and_images_use_settings_saved_during_aggregate(
    repo: Repository, resource_store: ResourceStore, materialize_calls: list[tuple[Any, HotSettings]]
) -> None:
    old, new = _scrape_configs()
    old_translator, new_translator = _Translator(), _Translator()
    old_web, new_web = object(), object()
    source = _Source(old, old_translator, old_web)
    assert snapshots(old)[S.TRANSLATE].fingerprint != snapshots(new)[S.TRANSLATE].fingerprint
    assert snapshots(old)[S.IMAGES].fingerprint != snapshots(new)[S.IMAGES].fingerprint
    assert snapshots(old)[S.AGGREGATE].fingerprint != snapshots(new)[S.AGGREGATE].fingerprint

    with capture_logs() as logs:
        metadata_id, factory = await _run_scrape(
            repo, resource_store, source, lambda: source.switch(new, new_translator, new_web)
        )

    # 聚合 (站点路由) 用开始时的那份
    assert factory.asked == [["javdb"]]
    # 翻译: 旧配置不翻任何字段, 新配置翻标题; 用新的翻译器
    assert new_translator.fields == [MetadataField.TITLE]
    assert old_translator.fields == []
    # 图片: 新的 crop_poster 与新的网络栈
    ((web, cfg),) = materialize_calls
    assert web is new_web
    assert cfg.scraping.crop_poster is True

    row = await repo.get_provenance(metadata_id)
    assert row is not None
    assert set(row.stages) == {"aggregate", "translate", "images"}
    assert row.stages["aggregate"]["fingerprint"] == snapshots(old)[S.AGGREGATE].fingerprint
    assert row.stages["translate"]["fingerprint"] == snapshots(new)[S.TRANSLATE].fingerprint
    assert row.stages["images"]["fingerprint"] == snapshots(new)[S.IMAGES].fingerprint

    steps = {entry["step"]: entry for entry in _changed(logs)}
    assert set(steps) == {"translate", "images"}
    assert "llm.translate_fields" in steps["translate"]["changed"]
    assert "scraping.crop_poster" in steps["images"]["changed"]
    assert steps["translate"]["number"] == "MIDV-123"
    # 只列路径, 不列值
    assert "sk-SECRET-VALUE" not in repr(logs)


@pytest.mark.asyncio(loop_scope="function")
async def test_scrape_aggregate_uses_construction_generation_not_hot_source(
    repo: Repository, resource_store: ResourceStore, materialize_calls: list[tuple[Any, HotSettings]]
) -> None:
    """站点工厂与裁决器是处理器构造时那一代: 聚合与 aggregate 来历用构造时的设置, 只有翻译 / 图片取来源的最新值 (PR80)."""
    old, new = _scrape_configs()
    new_translator = _Translator()
    source = _Source(new, new_translator, object())  # 来源已领先构造时的设置
    factory = _Factory(_Crawler(lambda: None))
    handler = ScrapeHandler(
        repo=repo,
        factory=factory,
        resource_store=resource_store,
        pipeline_config=old,
        translator=None,
        web_client=None,
        hot_source=source,
    )
    media = await repo.create_media_file(library_id=1, path="/media/MIDV-123.mp4")
    result = await handler.handle(
        ScrapePayload(media_file_id=media.id, number="MIDV-123", content_type=ContentType.CENSORED)
    )
    assert result.success is True and result.result is not None and result.result.metadata_id is not None

    assert factory.asked == [["javdb"]]  # 路由取构造时的 (新设置有 dmm, 工厂并不是那一代)
    assert new_translator.fields == [MetadataField.TITLE]  # 翻译取来源的最新值
    ((_, cfg),) = materialize_calls
    assert cfg.scraping.crop_poster is True

    row = await repo.get_provenance(result.result.metadata_id)
    assert row is not None
    assert row.stages["aggregate"]["fingerprint"] == snapshots(old)[S.AGGREGATE].fingerprint
    assert row.stages["translate"]["fingerprint"] == snapshots(new)[S.TRANSLATE].fingerprint


@pytest.mark.asyncio(loop_scope="function")
async def test_rescrape_without_translation_drops_old_translate_and_images_records(
    repo: Repository, resource_store: ResourceStore, materialize_calls: list[tuple[Any, HotSettings]]
) -> None:
    """关掉翻译 / 图片物化失败后重刮: 旧的 translate / images 条目随之删除, 不再算受影响 (审查 M3)."""
    _, new = _scrape_configs()
    source = _Source(new, _Translator(), object())
    metadata_id, _ = await _run_scrape(repo, resource_store, source, lambda: None)
    row = await repo.get_provenance(metadata_id)
    assert row is not None and set(row.stages) == {"aggregate", "translate", "images"}
    assert await stale_fingerprints(repo, StageJudge(new), S.TRANSLATE) == set()

    # 关翻译 (translator 为 None) 且没有网络栈 (图片没物化): 两步都没执行.
    off = _with(new, llm={"translate_fields": [], "api_key": None})
    source.switch(off, None, None)
    await _run_scrape(repo, resource_store, source, lambda: None, "/media/again/MIDV-123.mp4")
    row = await repo.get_provenance(metadata_id)
    assert row is not None
    assert set(row.stages) == {"aggregate"} and set(row.values) == {"aggregate"}
    assert await stale_fingerprints(repo, StageJudge(off), S.TRANSLATE) == set()
    assert await stale_fingerprints(repo, StageJudge(off), S.IMAGES) == set()


@pytest.mark.asyncio(loop_scope="function")
async def test_scrape_without_change_logs_nothing(
    repo: Repository, resource_store: ResourceStore, materialize_calls: list[tuple[Any, HotSettings]]
) -> None:
    old, _ = _scrape_configs()
    translator = _Translator()
    source = _Source(old, translator, object())
    with capture_logs() as logs:
        await _run_scrape(repo, resource_store, source, lambda: None)
    assert _changed(logs) == []
    assert len(materialize_calls) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_scrape_logs_when_only_the_translator_object_was_replaced(
    repo: Repository, resource_store: ResourceStore, materialize_calls: list[tuple[Any, HotSettings]]
) -> None:
    """密钥轮换脱敏后看不出差别, 但翻译器换新了: 照样记一条."""
    old, _ = _scrape_configs()
    source = _Source(old, _Translator(), object())
    with capture_logs() as logs:
        await _run_scrape(repo, resource_store, source, lambda: source.switch(old, _Translator(), source.web_client()))
    (entry,) = _changed(logs)
    assert entry["step"] == "translate" and entry["changed"] == [] and entry["object_replaced"] is True


# --- 整理 ---


@pytest.mark.asyncio(loop_scope="function")
async def test_organize_second_file_uses_settings_saved_after_the_first(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = _with(HotSettings(), nfo={"mpaa": "OLD-RATING"})
    new = _with(HotSettings(), nfo={"mpaa": "NEW-RATING"}, watermark={"enabled": True})
    source = _Source(old)

    src = tmp_path / "src"
    src.mkdir()
    library = await repo.create_library(name="lib", path=str(src), video_template="{number}/{number}.{ext}")
    assert library.id is not None
    metadata_ids = {}
    for number in ("MIDV-123", "MIDV-124"):
        video = src / f"{number}.mp4"
        video.write_bytes(b"v")
        meta = await repo.upsert_metadata(number=number, title=number)
        assert meta.id is not None
        metadata_ids[number] = meta.id
        await repo.create_media_file(
            library.id, path=str(video), number=number, status=MediaFileStatus.SCRAPED, metadata_id=meta.id
        )

    seen: list[HotSettings] = []
    order: list[str] = []
    original = file_mod.apply_file_operations

    async def spy(repo_: Any, media_id: Any, metadata: Any, config: HotSettings, *args: Any, **kwargs: Any) -> Any:
        seen.append(config)
        order.append(metadata.number)
        try:
            return await original(repo_, media_id, metadata, config, *args, **kwargs)
        finally:
            if len(seen) == 1:
                source.switch(new)  # 第一个文件整理完, 保存了新设置

    monkeypatch.setattr(file_mod, "apply_file_operations", spy)
    payload = OrganizePayload(library_id=library.id, path=str(src))
    await payload.resolve(repo)
    with capture_logs() as logs:
        result = await OrganizeHandler(
            repo, old, resource_store, None, library_locks=LibraryTaskLocks(), hot_source=source
        ).handle(payload)
    assert result.success is True, result.error

    assert [cfg.nfo.mpaa for cfg in seen] == ["OLD-RATING", "NEW-RATING"]
    first = await repo.get_provenance(metadata_ids[order[0]])
    second = await repo.get_provenance(metadata_ids[order[1]])
    assert first is not None and second is not None
    assert first.stages["nfo_write"]["fingerprint"] == snapshots(old)[S.NFO_WRITE].fingerprint
    assert second.stages["nfo_write"]["fingerprint"] == snapshots(new)[S.NFO_WRITE].fingerprint
    nfos = {p.stem: p.read_text("utf-8") for p in src.rglob("*.nfo")}
    assert "OLD-RATING" in nfos[order[0]] and "NEW-RATING" not in nfos[order[0]]
    assert "NEW-RATING" in nfos[order[1]] and "OLD-RATING" not in nfos[order[1]]
    (entry,) = _changed(logs)
    assert (
        entry["step"] == "organize_file" and "nfo.mpaa" in entry["changed"] and "watermark.enabled" in entry["changed"]
    )
    assert "NEW-RATING" not in repr(entry["changed"])


# --- 批量超分 ---

_SMALL = (800, 538)


def _jpeg(size: tuple[int, int]) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, "blue").save(buf, "JPEG")
    return buf.getvalue()


async def _poster(store: ResourceStore, name: str) -> str:
    data = _jpeg(_SMALL)

    async def producer(dest: Path) -> bool:
        dest.write_bytes(data)
        return True

    res = await store.acquire_derived(f"https://s/{name}.jpg", "crop", "0.7", producer)
    assert res is not None
    return f"/api/resources/{store.url_hash(res.url)}"


async def _poster_run(
    repo: Repository, store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, switch: bool
) -> tuple[Any, list[Path], Sequence[Mapping[str, Any]]]:
    root = tmp_path / "lib"
    library = await repo.create_library(name="lib", path=str(root))
    assert library.id is not None
    for number in ("A-001", "A-002"):
        url = await _poster(store, number)
        meta = await repo.upsert_metadata(number, studio="S", poster_urls=[url])
        folder = root / "S" / number
        folder.mkdir(parents=True)
        video = folder / f"{number}.mp4"
        video.write_bytes(b"v")
        await repo.create_media_file(library.id, path=str(video), metadata_id=meta.id, number=number)

    old = HotSettings()
    old.sr.enabled = True
    old.watermark.enabled = False
    new = _with(old, sr={"min_short_side": 100})  # 短边 538 不再低于阈值: 不用做了
    source = _Source(old)
    ran: list[Path] = []

    async def run(inp: Path, out: Path, cfg: Any, data_dir: Path, **kwargs: object) -> SrResult:
        ran.append(inp)
        out.write_bytes(_jpeg((1600, 1076)))
        if switch:
            source.switch(new)  # 第一张做完, 保存了新设置
        return SrResult(success=True, output=out)

    monkeypatch.setattr(poster_mod, "run_SR", run)
    handler = PosterUpscaleHandler(repo, store, old, hot_source=source)
    with capture_logs() as logs:
        result = await handler.handle(PosterUpscalePayload())
    return result, ran, _changed(logs)


@pytest.mark.asyncio(loop_scope="function")
async def test_poster_upscale_second_poster_judged_by_settings_saved_after_the_first(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result, ran, changed = await _poster_run(repo, resource_store, tmp_path, monkeypatch, switch=True)
    assert result.result is not None
    assert (result.result.candidates, result.result.upscaled, result.result.skipped) == (2, 1, 1)
    assert len(ran) == 1
    (entry,) = changed
    assert entry["step"] == "poster" and entry["changed"] == ["sr.min_short_side"]
    assert "100" not in repr(entry["changed"])


@pytest.mark.asyncio(loop_scope="function")
async def test_poster_upscale_without_change_runs_both_and_logs_nothing(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result, ran, changed = await _poster_run(repo, resource_store, tmp_path, monkeypatch, switch=False)
    assert result.result is not None and result.result.upscaled == 2
    assert len(ran) == 2
    assert changed == []


# --- 实时来源 ---


def test_live_source_reuses_translator_until_its_inputs_change() -> None:
    config = ConfigManager(ColdSettings(), _with(HotSettings(), llm={"enabled": True, "api_key": "k"}))
    source = LiveHotSource(config)
    first = source.translator()
    assert first is not None
    # 只改翻哪些字段 / 与翻译无关的段: 同一个翻译器
    config._hot = _with(config.hot, llm={"translate_fields": ["tags"]})
    assert source.translator() is first
    # 改了模型: 新翻译器
    config._hot = _with(config.hot, llm={"model": "another-model"})
    second = source.translator()
    assert second is not None and second is not first
    assert source.hot() is config.hot
    # 关掉: 没有翻译器
    config._hot = _with(config.hot, llm={"enabled": False})
    assert source.translator() is None
    marker: Any = object()
    source.set_web_client(marker)
    assert source.web_client() is marker


@pytest.mark.asyncio(loop_scope="function")
async def test_browser_pool_waits_for_earlier_retired_workers_before_closing() -> None:
    """退役 worker 里的任务可能取过后来那一代的 WebClient (含它的浏览器池): 池要等更早退役的 worker 也排空才能关."""
    import asyncio
    from functools import partial

    from amane.app.runtime import AppRuntime, RetiringWorker

    class _Worker:
        def __init__(self, gate: asyncio.Event | None = None) -> None:
            self._gate = gate
            self.active_count = 0

        async def drain(self) -> None:
            if self._gate is not None:
                await self._gate.wait()

    class _Browser:
        closed = False

        async def close(self) -> None:
            self.closed = True

    gate = asyncio.Event()
    runtime: Any = AppRuntime
    retiring: Any = RetiringWorker
    older = retiring(worker=_Worker(gate), r18=None, browser=None)
    pool = _Browser()
    newer = retiring(worker=_Worker(), r18=None, browser=pool)
    fake: Any = SimpleNamespace(_retiring=[older, newer], browser=None, _retire_tasks=set())
    fake._release_browser = partial(runtime._release_browser, fake)
    fake._release_r18 = partial(runtime._release_r18, fake)

    task = asyncio.create_task(runtime._drain_and_close(fake, newer))
    await asyncio.sleep(0.05)
    assert pool.closed is False  # 更早的 worker 还有任务在跑
    gate.set()
    await task
    assert pool.closed is True


@pytest.mark.asyncio(loop_scope="function")
async def test_poster_upscale_stops_when_super_resolution_is_switched_off(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(Q556) 关掉超分开关要停正在跑的, 不只挡新提交."""
    root = tmp_path / "lib"
    library = await repo.create_library(name="lib", path=str(root))
    assert library.id is not None
    for number in ("A-001", "A-002"):
        url = await _poster(resource_store, number)
        meta = await repo.upsert_metadata(number, studio="S", poster_urls=[url])
        video = root / f"{number}.mp4"
        video.parent.mkdir(parents=True, exist_ok=True)
        video.write_bytes(b"v")
        await repo.create_media_file(library.id, path=str(video), metadata_id=meta.id, number=number)
    on = HotSettings()
    on.sr.enabled = True
    on.watermark.enabled = False
    off = _with(on, sr={"enabled": False})
    source = _Source(on)
    ran: list[Path] = []

    async def run(inp: Path, out: Path, cfg: Any, data_dir: Path, **kwargs: object) -> SrResult:
        ran.append(inp)
        out.write_bytes(_jpeg((1600, 1076)))
        source.switch(off)
        return SrResult(success=True, output=out)

    monkeypatch.setattr(poster_mod, "run_SR", run)
    result = await PosterUpscaleHandler(repo, resource_store, on, hot_source=source).handle(PosterUpscalePayload())
    assert result.result is not None
    assert (result.result.upscaled, result.result.stop_reason, result.result.remaining) == (1, "sr_disabled", 1)
    assert len(ran) == 1
