"""按部分重刮 (``ScrapePayload.parts``): 范围外的站不发请求、范围外的字段保持库里现值、范围外的步骤不做."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, cast

import pytest
import pytest_asyncio
from PIL import Image
from sqlmodel import select

from amane.aggregate.models import AggregatedMetadata
from amane.aggregate.stale import IDENTITY_MARK
from amane.compilation.avbase import AvbaseWork
from amane.compilation.store import COMPILATION_DB_NAME, CompilationStore
from amane.config import HotSettings
from amane.crawlers.models import MediaMetadata
from amane.db.models import Resource
from amane.enums import Language, MetadataField
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.handlers.models import CacheKind, ScrapePart
from amane.handlers.scrape_parts import PartsScope, covers_missing, sites_without_snapshot, stills_round_sites
from amane.lineage import runtime as lineage_runtime
from amane.lineage.image_drift import covers_digest, duga_was_compared, image_drift, last_materialized
from amane.lineage.store import LineageStore
from amane.media.duga_cover import COMPARE_VERSION, CoverComparison
from amane.media.pipeline import MaterializedImages, materialize_images
from amane.observability.recorder import Recorder, _recorder_ctx
from amane.parsing import ContentType
from tests.media.test_pipeline import FakeClient

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterable, Iterator
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.media import ResourceStore
    from amane.net.http import WebClient

P = ScrapePart
_DIRS: list[Path] = []


@pytest.fixture(autouse=True)
def _recorder(tmp_path: Path) -> Iterator[None]:
    _DIRS[:] = [tmp_path]
    token = _recorder_ctx.set(None)
    _new_task()
    yield
    _recorder_ctx.reset(token)


def _new_task() -> None:
    root = _DIRS[0] / f"task{len(list(_DIRS[0].glob('task*')))}"
    root.mkdir()
    _recorder_ctx.set(Recorder(root, 1))


class _Site:
    """假爬虫: 数请求次数; ``thumb`` 为空时快照里没有封面候选."""

    def __init__(self, title: str, *, thumb: str | None = None, plot: str = "", still: str | None = None) -> None:
        self.title, self.thumb, self.plot, self.still = title, thumb, plot, still
        self.calls = 0

    async def fetch(self, query: Any, options: Any = None) -> MediaMetadata | None:
        self.calls += 1
        data: dict[str, Any] = {"number": "MIDV-123", "title": self.title, "actors": ["Actor A"], "studio": "S"}
        if self.thumb:
            data["thumb_urls"] = [self.thumb]
        if self.plot:
            data["plot"] = self.plot
        if self.still:
            data["extrafanart"] = [self.still]
        return MediaMetadata.model_validate(data)


class _Factory:
    def __init__(self, sites: dict[str, _Site]) -> None:
        self.sites = sites

    async def get_crawlers(self, names: Iterable[str]) -> dict[str, Any]:
        return {name: self.sites[name] for name in names if name in self.sites}


class _Translator:
    def __init__(self) -> None:
        self.calls: list[tuple[str, bool]] = []

    async def translate(
        self,
        value: str,
        target: Language,
        field: MetadataField,
        *,
        use_cache: bool = True,
        glossary: Sequence[str] = (),
    ) -> str:
        self.calls.append((value, use_cache))
        return f"译:{value}"

    async def is_cached_output(self, value: str) -> bool:
        return False


class _Env:
    def __init__(self, handler: ScrapeHandler, factory: _Factory, translator: _Translator, repo: Repository) -> None:
        self.handler, self.factory, self.translator, self.repo = handler, factory, translator, repo
        self.materialized = 0
        self.duga_covers: list[str] = []
        self.gone: set[str] = set()
        """下不到的封面地址 (已下架): 物化照样把它留在候选里, 但资源表没有行."""

    async def run(self, **payload: Any) -> Any:
        _new_task()
        result = await self.handler.handle(
            ScrapePayload(number="MIDV-123", content_type=ContentType.CENSORED, **payload)
        )
        assert result.success is True, result.error
        assert result.result is not None
        return result.result

    def calls(self) -> dict[str, int]:
        return {name: site.calls for name, site in self.factory.sites.items()}

    def reset(self) -> None:
        for site in self.factory.sites.values():
            site.calls = 0
        self.translator.calls.clear()
        self.materialized = 0


def _env(repo: Repository, store: ResourceStore, monkeypatch: pytest.MonkeyPatch, **sites: _Site) -> _Env:
    factory = _Factory(sites)
    translator = _Translator()
    env = _Env(
        ScrapeHandler(
            repo=repo,
            factory=factory,
            resource_store=store,
            pipeline_config=HotSettings.model_validate(
                {"llm": {"translate_fields": ["title", "plot"]}}
            ),  # 用例要翻标题
            web_client=object(),  # type: ignore[arg-type]
            translator=translator,  # type: ignore[arg-type]
        ),
        factory,
        translator,
        repo,
    )

    async def fake_materialize(posters: list[str], thumbs: list[str], trailers: list[str], *_: Any, **kw: Any) -> Any:
        env.materialized += 1
        env.duga_covers = list(kw["duga_covers"])
        local = [f"local:{u}" for u in thumbs]
        async with repo._session() as session:  # 下到的图在资源表有行 (完整度据此判封面真下到了没有)
            for url in local:
                exists = (await session.exec(select(Resource).where(Resource.url == url))).first()
                if url.removeprefix("local:") not in env.gone and exists is None:
                    session.add(Resource(url=url, file_path=f"aa/{abs(hash(url)):x}.jpg"))
            await session.commit()
        return MaterializedImages(poster_urls=posters, thumb_urls=local, trailer_urls=trailers)

    monkeypatch.setattr("amane.handlers.scrape.materialize_images", fake_materialize)
    return env


async def _meta(repo: Repository) -> Any:
    meta = await repo.get_metadata_by_number("MIDV-123")
    assert meta is not None
    return meta


FULL = {CacheKind.metadata, CacheKind.trans}


@pytest.mark.asyncio(loop_scope="function")
async def test_metadata_part_remerges_from_snapshots_without_any_request(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """文本字段按快照重新合并: 一个站也不请求 (连库里没有快照的站), 图片不碰."""
    env = _env(repo, resource_store, monkeypatch, javdb=_Site("javdb title", thumb="http://a/1.jpg"))
    await env.run()
    env.factory.sites["dmm"] = _Site("dmm title", thumb="http://b/1.jpg")  # 路由里新出现、没有快照的站
    await repo.upsert_metadata(number="MIDV-123", studio="Hand Edited")
    env.reset()

    await env.run(parts={P.metadata}, use_cache=FULL)

    assert env.calls() == {"javdb": 0, "dmm": 0}
    assert env.materialized == 0
    meta = await _meta(repo)
    assert meta.studio == "S"  # 文本字段按快照重新合并
    assert meta.thumb_urls == ["local:http://a/1.jpg"]  # 图片范围外, 保持现值


@pytest.mark.asyncio(loop_scope="function")
async def test_without_parts_the_missing_site_is_requested(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """对照: 不带 parts 的带缓存重刮会去请求没有快照的站 (默认行为不变)."""
    env = _env(repo, resource_store, monkeypatch, javdb=_Site("javdb title", thumb="http://a/1.jpg"))
    await env.run()
    env.factory.sites["dmm"] = _Site("dmm title", thumb="http://b/1.jpg")
    env.reset()
    await env.run(use_cache=FULL)
    assert env.calls() == {"javdb": 0, "dmm": 1}
    assert env.materialized == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_images_part_repicks_images_and_keeps_text(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _env(repo, resource_store, monkeypatch, javdb=_Site("javdb title", thumb="http://a/1.jpg"))
    await env.run()
    await repo.upsert_metadata(number="MIDV-123", title="Hand Edited", studio="Hand Studio")
    env.reset()
    env.factory.sites["dmm"] = _Site("dmm title", thumb="http://b/1.jpg")

    await env.run(parts={P.images})

    assert env.calls() == {"javdb": 0, "dmm": 0}  # 已有封面候选: 不为补候选请求没快照的站
    assert env.materialized == 1
    assert env.translator.calls == []  # 范围外的翻译不做
    meta = await _meta(repo)
    assert (meta.title, meta.studio) == ("Hand Edited", "Hand Studio")
    assert meta.thumb_urls == ["local:http://a/1.jpg"]


@pytest.mark.asyncio(loop_scope="function")
async def test_images_part_without_cover_candidates_fetches_only_sites_without_snapshot(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """没有任何封面候选: 只请求图片字段链上还没有快照的站; 有快照 (哪怕没给图) 的站不再请求."""
    env = _env(repo, resource_store, monkeypatch, javdb=_Site("javdb title", thumb=None))
    await env.run()
    assert (await _meta(repo)).thumb_urls == []
    env.factory.sites["dmm"] = _Site("dmm title", thumb="http://b/1.jpg")
    env.reset()

    await env.run(parts={P.images})

    assert env.calls() == {"javdb": 0, "dmm": 1}
    assert (await _meta(repo)).thumb_urls == ["local:http://b/1.jpg"]


@pytest.mark.asyncio(loop_scope="function")
async def test_images_part_with_only_gone_cover_candidates_fetches_sites_without_snapshot(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """有封面候选但一个都没下到 (全部失效): 和没有候选一样, 请求图片字段链上还没有快照的站."""
    env = _env(repo, resource_store, monkeypatch, javdb=_Site("javdb title", thumb="http://a/1.jpg"))
    env.gone.add("http://a/1.jpg")
    await env.run()
    env.factory.sites["dmm"] = _Site("dmm title", thumb="http://b/1.jpg")
    env.reset()

    await env.run(parts={P.images})

    assert env.calls() == {"javdb": 0, "dmm": 1}
    assert (await _meta(repo)).thumb_urls == ["local:http://b/1.jpg", "local:http://a/1.jpg"]  # 字段链里 dmm 在前


@pytest.mark.asyncio(loop_scope="function")
async def test_translation_part_retranslates_only_translated_fields(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _env(repo, resource_store, monkeypatch, javdb=_Site("テスト題名", thumb="http://a/1.jpg", plot="あらすじ"))
    await env.run()
    await repo.upsert_metadata(number="MIDV-123", studio="Hand Studio")
    env.factory.sites["dmm"] = _Site("other")
    env.reset()

    # use_cache 不含 trans: 强制重译 (跳过译文缓存).
    await env.run(parts={P.translation}, use_cache={CacheKind.metadata})

    assert env.calls() == {"javdb": 0, "dmm": 0}
    assert env.materialized == 0
    assert env.translator.calls and all(not cached for _, cached in env.translator.calls)
    meta = await _meta(repo)
    assert meta.title == "译:テスト題名"
    assert meta.studio == "Hand Studio"  # 翻译范围外
    assert meta.thumb_urls == ["local:http://a/1.jpg"]


@pytest.mark.asyncio(loop_scope="function")
async def test_named_sites_are_the_only_ones_requested(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _env(repo, resource_store, monkeypatch, javdb=_Site("javdb title"), dmm=_Site("dmm title"))
    await env.run()
    env.reset()

    await env.run(parts={P.metadata}, only_sites=["dmm"], fresh_sites=["dmm"])

    assert env.calls() == {"javdb": 0, "dmm": 1}


@pytest.mark.asyncio(loop_scope="function")
async def test_parts_run_keeps_locked_fields_and_provenance_of_other_steps(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _env(repo, resource_store, monkeypatch, javdb=_Site("javdb title", thumb="http://a/1.jpg"))
    await env.run()
    meta = await _meta(repo)
    assert meta.id is not None
    before = await repo.get_provenance(meta.id)
    assert before is not None and {"aggregate", "images"} <= set(before.stages)
    fingerprint = before.stages["images"]["fingerprint"]

    await env.run(parts={P.translation}, use_cache=FULL)

    after = await repo.get_provenance(meta.id)
    assert after is not None
    assert after.stages["images"]["fingerprint"] == fingerprint  # 图片步骤这次没动, 来历原样留着
    assert "translate" in after.stages


def test_scope_table() -> None:
    none = PartsScope()
    assert none.active is False and none.keep_fields == frozenset() and none.reads_text and none.images
    img = PartsScope(frozenset({P.images}))
    assert not img.reads_text and not img.translates and img.images and not img.actor_followups
    assert MetadataField.THUMB_URLS not in img.keep_fields and MetadataField.TITLE in img.keep_fields
    assert img.keep_links
    tr = PartsScope(frozenset({P.translation}))
    assert tr.translates and not tr.images and tr.keep_fields >= {MetadataField.ACTORS, MetadataField.THUMB_URLS}
    assert MetadataField.TITLE not in tr.keep_fields and MetadataField.PLOT not in tr.keep_fields
    meta = PartsScope(frozenset({P.metadata}))
    assert meta.actor_followups and not meta.keep_links
    assert meta.keep_fields == {
        MetadataField.POSTER_URLS,
        MetadataField.THUMB_URLS,
        MetadataField.TRAILER_URLS,
        MetadataField.EXTRAFANART,
    }


@pytest.mark.parametrize(
    ("raw", "missing"),
    [
        (None, True),
        ({}, True),
        ({"a": {"title": "t"}}, True),
        ({"a": {"thumb_urls": []}, "b": "bad"}, True),
        ({"a": {"thumb_urls": ["http://x/1.jpg"]}}, False),
        # 身份核对判为别的片 / 待审的快照给的图不算候选
        ({"a": {"thumb_urls": ["http://x/1.jpg"], IDENTITY_MARK: {"state": "excluded"}}}, True),
        ({"a": {"thumb_urls": ["http://x/1.jpg"], IDENTITY_MARK: {"state": "held"}}}, True),
        ({"a": {"thumb_urls": ["http://x/1.jpg"], IDENTITY_MARK: {"state": "disputed"}}}, False),
        (
            {
                "a": {"thumb_urls": ["http://x/1.jpg"], IDENTITY_MARK: {"state": "excluded"}},
                "b": {"thumb_urls": ["http://y/1.jpg"]},
            },
            False,
        ),
    ],
)
def test_covers_missing(raw: Any, missing: bool) -> None:
    assert covers_missing(raw) is missing


@pytest.mark.parametrize(
    ("named", "images_part", "expected"),
    [
        # 只重做图片: 点名的站加库里没有快照的站, 保持回合顺序
        (set(), True, ["avbase", "javdb"]),
        ({"wayback_dmm"}, True, ["wayback_dmm", "avbase", "javdb"]),
        # 别的限定范围 (点名重刮 / 离线 / 沙盒): 只有点名的站
        ({"wayback_dmm"}, False, ["wayback_dmm"]),
        (set(), False, []),
    ],
)
def test_stills_round_sites(named: set[str], images_part: bool, expected: list[str]) -> None:
    raw = {"wayback_dmm": {"title": "t"}, "javtrailers:ja": {"title": "t"}}
    sites = ["wayback_dmm", "javtrailers", "avbase", "javdb"]
    assert stills_round_sites(sites, named, raw, images_part=images_part) == expected


def test_sites_without_snapshot_counts_language_nodes() -> None:
    raw = {"javdb": {"x": 1}, "dmm:zh": {"x": 1}}
    assert sites_without_snapshot(raw, ["javdb", "dmm", "javbus"]) == ["javbus"]
    assert sites_without_snapshot(None, ["a"]) == ["a"]


@pytest.mark.parametrize(
    ("parts", "reconciles"),
    [
        (set(), True),
        ({P.metadata}, True),
        ({P.metadata, P.images}, True),
        ({P.translation}, False),
        ({P.images}, False),
    ],
)
def test_reconciles_nfo_only_with_the_metadata_part(parts: set[ScrapePart], reconciles: bool) -> None:
    assert PartsScope(frozenset(parts)).reconciles_nfo is reconciles


@pytest.mark.asyncio(loop_scope="function")
async def test_partial_rescrape_of_an_unscraped_number_fails(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """条目不存在 (没刮过): 没有快照可复用, 只重做一部分直接失败并提示整部刮削; 不带 parts 照常刮."""
    env = _env(repo, resource_store, monkeypatch, javdb=_Site("javdb title"))
    for parts in ({P.metadata}, {P.images}, {P.translation}):
        _new_task()
        result = await env.handler.handle(
            ScrapePayload(number="MIDV-123", content_type=ContentType.CENSORED, parts=parts)
        )
        assert result.success is False and result.error is not None and "还没刮过" in result.error
    assert env.calls() == {"javdb": 0}
    assert await repo.get_metadata_by_number("MIDV-123") is None
    await env.run()
    assert env.calls() == {"javdb": 1}


@pytest.mark.asyncio(loop_scope="function")
async def test_image_part_gets_the_duga_cover_found_by_the_compilation_lookup(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """合集识别补查存下的 DUGA 封面交给物化去比对, 不为它请求来源站."""
    env = _env(repo, resource_store, monkeypatch, javdb=_Site("javdb title", thumb="http://a/1.jpg"))
    await env.run()
    assert env.duga_covers == []
    cover = "https://pic.duga.jp/unsecure/maker/0001/noauth/jacket.jpg"
    found = CompilationStore(resource_store.data_dir / COMPILATION_DB_NAME)
    await found.put_works([AvbaseWork("MIDV-123", "", covers=(cover,))])
    await found.close()
    env.reset()

    await env.run(parts={P.images}, use_cache=FULL)

    assert (env.calls(), env.materialized, env.duga_covers) == ({"javdb": 0}, 1, [cover])


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("locked", [MetadataField.PLOT, MetadataField.TITLE])
async def test_locked_field_is_not_sent_to_the_model(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch, locked: MetadataField
) -> None:
    """(fork) 锁定的字段重译了也写不进去: 原文不发给模型."""
    env = _env(repo, resource_store, monkeypatch, javdb=_Site("テスト題名", thumb="http://a/1.jpg", plot="あらすじ"))
    await env.run()
    meta = await _meta(repo)
    assert meta.id is not None
    stored = getattr(meta, str(locked))
    await repo.set_metadata_locks(meta.id, {locked})
    env.reset()

    await env.run(parts={P.translation}, use_cache={CacheKind.metadata})

    original = {MetadataField.PLOT: "あらすじ", MetadataField.TITLE: "テスト題名"}
    sent = [value for value, _ in env.translator.calls]
    assert original[locked] not in sent
    assert {v for f, v in original.items() if f is not locked} <= set(sent)
    assert getattr(await _meta(repo), str(locked)) == stored


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("part", [P.images, P.translation], ids=str)
async def test_images_or_translation_part_leaves_costar_records_alone(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch, part: ScrapePart
) -> None:
    """演员不在范围内: 共演待审行原样保留 (整组替换只跟着演员字段走)."""
    env = _env(repo, resource_store, monkeypatch, javdb=_Site("テスト題名", thumb="http://a/1.jpg"))
    await env.run()
    meta = await _meta(repo)
    entry = {"name": "Pending B", "status": "pending", "reason": "single_source", "sources": ["javdb"], "written": {}}
    await repo.replace_costar_records(meta.id, [entry])
    env.reset()

    await env.run(parts={part}, use_cache={CacheKind.metadata})

    assert [(r.name, str(r.status)) for r in await repo.list_costar_records(meta.id)] == [("Pending B", "pending")]


_COVER = "http://a/1.jpg"
_DUGA = "https://pic.duga.jp/unsecure/maker/0001/noauth/jacket.jpg"


def _real_images(env: _Env, monkeypatch: pytest.MonkeyPatch) -> None:
    """换回真的物化, 下载的是按尺寸生成的纯色图."""
    monkeypatch.setattr("amane.handlers.scrape.materialize_images", materialize_images)
    env.handler._web_client = cast("WebClient", FakeClient({_COVER: (800, 538), _DUGA: (1000, 672)}))


async def _poster_size(repo: Repository, store: ResourceStore) -> tuple[int, int]:
    found = await store.get_by_url_hash((await _meta(repo)).poster_urls[0].rsplit("/", 1)[-1])
    assert found is not None
    with Image.open(found[1]) as image:
        return image.size


async def _assert_compared(repo: Repository, lineage: LineageStore, cover: str) -> None:
    """记下的比对摘要是现行版本的, 图片不再算差异."""
    candidate = AggregatedMetadata(number="MIDV-123", thumb_urls=[cover])
    candidate.duga_covers = [_DUGA]
    materialized = await last_materialized(lineage, "MIDV-123", "")
    assert materialized is not None and materialized.covers == covers_digest(candidate)
    assert image_drift(await _meta(repo), candidate, materialized=materialized) == {}


@pytest_asyncio.fixture
async def lineage(tmp_path: Path) -> AsyncIterator[LineageStore]:
    store = LineageStore(tmp_path / "lineage.db")
    lineage_runtime.set_store(store)
    yield store
    lineage_runtime.set_store(None)
    await store.close()


@pytest.mark.asyncio(loop_scope="function")
async def test_images_part_puts_the_original_cover_back_when_the_new_rules_reject_the_duga_one(
    repo: Repository, resource_store: ResourceStore, lineage: LineageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _env(repo, resource_store, monkeypatch, javdb=_Site("javdb title", thumb=_COVER))
    _real_images(env, monkeypatch)
    await env.run()
    found = CompilationStore(resource_store.data_dir / COMPILATION_DB_NAME)
    await found.put_works([AvbaseWork("MIDV-123", "", covers=(_DUGA,))])
    await found.close()

    # 旧版比对规则: 当成同一张, 换上 DUGA 图
    monkeypatch.setattr("amane.lineage.image_drift.COMPARE_VERSION", COMPARE_VERSION - 1)
    monkeypatch.setattr("amane.media.duga_cover.compare_covers", lambda *_: CoverComparison(0.0))
    await env.run(parts={P.images}, use_cache=FULL)
    assert (await _meta(repo)).thumb_urls[0] == _DUGA
    assert await _poster_size(repo, resource_store) == (470, 672)
    # (Q550) 之后的重刮不再比对, 「比对过、换上来的」仍认得出
    await env.run(parts={P.images}, use_cache=FULL)
    meta = await _meta(repo)
    assert meta.thumb_urls[0] == _DUGA and await duga_was_compared(lineage, meta.id, _DUGA)

    # 现行规则: 不是同一张
    monkeypatch.setattr("amane.lineage.image_drift.COMPARE_VERSION", COMPARE_VERSION)
    monkeypatch.setattr("amane.media.duga_cover.compare_covers", lambda *_: CoverComparison(float("inf")))
    await env.run(parts={P.images}, use_cache=FULL)

    assert (await _meta(repo)).thumb_urls[0] == _COVER
    assert await _poster_size(repo, resource_store) == (376, 538)
    await _assert_compared(repo, lineage, _COVER)


@pytest.mark.asyncio(loop_scope="function")
async def test_a_first_choice_duga_cover_is_recorded_as_compared(
    repo: Repository, resource_store: ResourceStore, lineage: LineageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """首选候选本来就是 DUGA 图: 无从比, 也记下摘要, 免得一直算没比过."""
    env = _env(repo, resource_store, monkeypatch, javdb=_Site("javdb title", thumb=_DUGA))
    _real_images(env, monkeypatch)

    await env.run()

    assert (await _meta(repo)).thumb_urls[0] == _DUGA
    await _assert_compared(repo, lineage, _DUGA)
    assert not await duga_was_compared(lineage, (await _meta(repo)).id, _DUGA)  # (Q550) 排第一不等于比对过


@pytest.mark.asyncio(loop_scope="function")
async def test_bare_host_group_is_gone_after_the_image_redo(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """离线采用见库里备用组只有图床根地址, 排一次只重做图片; 做完不再排."""
    still, bare = "http://a/s1.jpg", "https://bare.invalid/"
    env = _env(repo, resource_store, monkeypatch, javdb=_Site("javdb title", thumb="http://a/1.jpg", still=still))
    await env.run()
    await repo.upsert_metadata(number="MIDV-123", extrafanart_urls={"javdb": [still], "old": [bare]})

    async def redo_followups() -> list[Any]:
        _new_task()
        result = await env.handler.handle(
            ScrapePayload(number="MIDV-123", content_type=ContentType.CENSORED, offline=True, no_organize=True)
        )
        assert result.success is True, result.error
        return [f for f in result.followups if f.key.startswith("image-redo:")]

    [followup] = await redo_followups()
    redo = ScrapePayload.model_validate(followup.payload)
    assert redo.parts == {P.images}
    _new_task()
    assert (await env.handler.handle(redo)).success

    urls = [url for group in (await _meta(repo)).extrafanart_urls.values() for url in group]
    assert bare not in urls
    assert await redo_followups() == []
