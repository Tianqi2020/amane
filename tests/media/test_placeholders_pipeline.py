"""占位图相关的管线接线: 类别与大小判据交给 store、预告片已知被清时停在候选链上 (S5)、设置默认值."""

from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest
from pydantic import ValidationError

from amane.config import HotSettings, ScrapingConfig
from amane.enums import DownloadableResource
from amane.media import ResourceStore, materialize_images
from amane.media.placeholders import ImageKind
from amane.net.http import WebClient
from amane.parsing import ContentType
from tests.media.test_pipeline import FakeClient

pytestmark = pytest.mark.placeholder_size


class _Spy:
    def __init__(self, store: ResourceStore) -> None:
        self.calls: list[dict[str, object]] = []
        self._store = store
        self._real = store.acquire
        store.acquire = self.acquire  # type: ignore[method-assign]

    async def acquire(self, url: str, client: object, **kwargs: object):
        self.calls.append({"url": url, **kwargs})
        return await self._real(url, client, **kwargs)  # type: ignore[arg-type]


async def _run(store: ResourceStore, client: FakeClient, cfg: HotSettings, tmp: Path, **urls: list[str]) -> None:
    await materialize_images(
        urls.get("posters", []),
        urls.get("thumbs", []),
        urls.get("trailers", []),
        store,
        cast("WebClient", client),
        cfg,
        tmp,
        content_type=ContentType.CENSORED,
        extrafanart_urls={"dmm": urls["fanart"]} if "fanart" in urls else None,
    )


@pytest.mark.asyncio
async def test_kinds_and_policy_reach_store(resource_store: ResourceStore, tmp_path: Path) -> None:
    spy = _Spy(resource_store)
    cfg = HotSettings(
        scraping=ScrapingConfig(
            download_resources=[
                DownloadableResource.thumb,
                DownloadableResource.poster,
                DownloadableResource.extrafanart,
            ],
            crop_poster=False,
            verify_cover=False,
            placeholder_min_ratio=0.25,
        )
    )
    cfg.scraping.placeholder_min_bytes.cover = 123
    client = FakeClient({"https://s/t.jpg": (80, 54), "https://s/p.jpg": (30, 42), "https://s/f.jpg": (60, 40)})
    await _run(
        resource_store,
        client,
        cfg,
        tmp_path,
        thumbs=["https://s/t.jpg"],
        posters=["https://s/p.jpg"],
        fanart=["https://s/f.jpg"],
    )
    kinds = {cast("str", c["url"]): c["kind"] for c in spy.calls}
    assert kinds == {"https://s/t.jpg": "cover", "https://s/p.jpg": "poster", "https://s/f.jpg": "fanart"}
    policy = spy.calls[0]["size_policy"]
    assert policy.min_ratio == 0.25  # type: ignore[attr-defined]
    assert policy.min_bytes["cover"] == 123  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_tiny_cover_not_adopted_and_chain_continues(resource_store: ResourceStore, tmp_path: Path) -> None:
    """封面小于下限: 不采用 (没有记录), 候选链换下一个."""
    cfg = HotSettings(
        scraping=ScrapingConfig(download_resources=[DownloadableResource.thumb], crop_poster=False, verify_cover=False)
    )
    cfg.scraping.placeholder_min_bytes.cover = 2000
    client = FakeClient({"https://s/a.jpg": (8, 8), "https://s/b.jpg": (400, 300)})
    await _run(resource_store, client, cfg, tmp_path, thumbs=["https://s/a.jpg", "https://s/b.jpg"])
    assert await resource_store.get_by_url("https://s/a.jpg") is None
    assert await resource_store.get_by_url("https://s/b.jpg") is not None
    assert "https://s/a.jpg" in resource_store.ledger.snapshot()["suspects"]


@pytest.mark.parametrize(
    ("thumbs", "kinds", "pin", "missing"),
    [
        (["https://s/a.jpg"], [DownloadableResource.thumb], False, True),  # 唯一的候选不采用
        (["https://s/a.jpg", "https://s/b.jpg"], [DownloadableResource.thumb], False, False),
        ([], [DownloadableResource.thumb], False, True),  # 没有候选
        (["https://s/a.jpg"], [], False, False),  # 不下封面: 谈不上没下到
        (["https://s/a.jpg"], [DownloadableResource.thumb], True, False),  # 封面锁着: 原样保留, 不找替代
    ],
)
@pytest.mark.asyncio
async def test_cover_missing_flag(
    resource_store: ResourceStore,
    tmp_path: Path,
    thumbs: list[str],
    kinds: list[DownloadableResource],
    pin: bool,
    missing: bool,
) -> None:
    """(fork) 封面兜底回合的触发: 要下封面、没锁定, 却一张也没下到."""
    cfg = HotSettings(scraping=ScrapingConfig(download_resources=kinds, crop_poster=False, verify_cover=False))
    cfg.scraping.placeholder_min_bytes.cover = 2000
    client = FakeClient({"https://s/a.jpg": (8, 8), "https://s/b.jpg": (400, 300)})
    out = await materialize_images(
        [], thumbs, [], resource_store, cast("WebClient", client), cfg, tmp_path,
        content_type=ContentType.CENSORED, pin_thumb=pin,
    )  # fmt: skip
    assert out.cover_missing is missing


def test_defaults_and_validation() -> None:
    s = ScrapingConfig()
    assert s.placeholder_min_bytes.model_dump() == {
        "cover": 20000,
        "poster": 6000,
        "fanart": 8000,
        "actor": 0,
        "other": 0,
    }
    assert s.placeholder_min_ratio == 0.5
    with pytest.raises(ValidationError):
        ScrapingConfig(placeholder_min_ratio=1.5)
    with pytest.raises(ValidationError):
        ScrapingConfig(resource_recheck_hours=24 * 365 * 10 + 1)  # N2: 上限
    assert ScrapingConfig(resource_recheck_hours=24 * 365 * 10).resource_recheck_hours == 24 * 365 * 10


async def _offload(store: ResourceStore, url: str, client: FakeClient) -> None:
    assert await store.acquire(url, cast("WebClient", client), kind="video") is not None
    row = await store.get_by_url(url)
    assert row is not None
    async with store._write_session() as session:
        assert await store._offload_locked(session, row, "age") is not None


@pytest.mark.asyncio
async def test_offloaded_second_candidate_stops_before_downloading_first(
    resource_store: ResourceStore, tmp_path: Path
) -> None:
    """S5: 已知被清的在第二个候选上, 也不先去下第一个新网址."""
    client = FakeClient({})
    urls = ["https://s/new.mp4", "https://s/old.mp4"]
    await _offload(resource_store, urls[1], client)
    client.downloaded.clear()
    cfg = HotSettings(scraping=ScrapingConfig(download_resources=[DownloadableResource.trailer]))
    out = await materialize_images(
        [], [], urls, resource_store, cast("WebClient", client), cfg, tmp_path, content_type=ContentType.CENSORED
    )
    assert client.downloaded == []
    assert out.trailer_urls[0] == urls[1]  # 已知的前置
    assert await resource_store.get_by_url(urls[0]) is None


@pytest.mark.asyncio
async def test_image_candidates_do_not_query_known_offloaded(
    resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """N4: 图片候选 (kind 不是 video) 不调 known_offloaded (少一次查库)."""
    asked: list[str] = []
    real = resource_store.known_offloaded

    async def spy(url: str, **kwargs: object) -> bool:
        asked.append(url)
        return await real(url, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(resource_store, "known_offloaded", spy)
    cfg = HotSettings(
        scraping=ScrapingConfig(download_resources=[DownloadableResource.thumb], crop_poster=False, verify_cover=False)
    )
    cfg.scraping.placeholder_min_bytes.cover = 0
    client = FakeClient({"https://s/t.jpg": (40, 30)})
    await _run(resource_store, client, cfg, tmp_path, thumbs=["https://s/t.jpg"])
    assert asked == []


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["cover", "poster", "fanart", "actor", "other"])
async def test_min_bytes_setting_decides_adoption(resource_store: ResourceStore, kind: ImageKind) -> None:
    """``scraping.placeholder_min_bytes.<类别>``: 同一张 2800 B 的图, 下限设到 3000 被拒, 设为 0 被采用."""
    from amane.media.placeholders import size_policy_from_config
    from tests.media.test_placeholders import _img
    from tests.media.test_resource_recheck import _Client, _wc

    content = _img(2800)
    strict = ScrapingConfig()
    setattr(strict.placeholder_min_bytes, kind, 3000)
    assert (
        await resource_store.acquire(
            "https://s/a.jpg",
            _wc(_Client(content)),
            kind=kind,
            size_policy=replace(size_policy_from_config(strict), fanart_min_long_side=0),  # type: ignore[arg-type]
        )
        is None
    )
    lax = ScrapingConfig()
    setattr(lax.placeholder_min_bytes, kind, 0)
    assert (
        await resource_store.acquire(
            "https://s/a.jpg",
            _wc(_Client(content)),
            kind=kind,
            size_policy=replace(size_policy_from_config(lax), fanart_min_long_side=0),  # type: ignore[arg-type]
        )
        is not None
    )


@pytest.mark.asyncio
async def test_min_ratio_setting_decides_adoption(resource_store: ResourceStore) -> None:
    """``scraping.placeholder_min_ratio``: 重下的新文件是旧文件的 60%, 比例 0.8 被拒, 0.5 被采用."""
    from amane.media.placeholders import size_policy_from_config
    from amane.net.http import RemoteInfo
    from tests.media.test_placeholders import _img
    from tests.media.test_resource_recheck import _age_check, _Client, _row, _wc

    client = _Client(_img(10000))
    path = await resource_store.acquire("https://s/a.jpg", _wc(client), kind="poster")
    assert path is not None
    sizes: dict[float, int] = {}
    for ratio in (0.8, 0.5):
        await _age_check(resource_store, "https://s/a.jpg", 48)
        client.head = RemoteInfo(6000 + int(ratio * 10), "e2", "lm1", None)
        client.content = _img(6000, "blue")
        cfg = ScrapingConfig(placeholder_min_ratio=ratio)
        cfg.placeholder_min_bytes.poster = 0
        await resource_store.acquire(
            "https://s/a.jpg", _wc(client), kind="poster", size_policy=size_policy_from_config(cfg), recheck_hours=24
        )
        sizes[ratio] = (await _row(resource_store, "https://s/a.jpg")).size or 0
    assert sizes == {0.8: 10000, 0.5: 6000}


# ---- 默认判据 + 真实大小的端到端 (复审第 2 轮 #5): 封面约 150 KB、海报约 12 KB、DMM 小样图 -1.jpg 约 5 KB ----


def _sized(size: tuple[int, int], total: int) -> bytes:
    """合法 PNG 后补零到 ``total`` 字节."""
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", size, "blue").save(buf, format="PNG")
    data = buf.getvalue()
    assert total >= len(data)
    return data + b"\0" * (total - len(data))


class _BytesClient:
    def __init__(self, payloads: dict[str, bytes]) -> None:
        self.payloads = payloads

    async def head_info(self, url: str, **_kwargs: object) -> None:
        return None

    async def download(self, url: str, dest: Path, **_kwargs: object) -> bool:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(self.payloads[url])
        return True


E2E_COVER = "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/abc00001/abc00001pl.jpg"
E2E_POSTER = "https://pics.dmm.co.jp/digital/video/abc00001/abc00001ps.jpg"
E2E_SAMPLE = "https://pics.dmm.co.jp/digital/video/abc00001/abc00001-1.jpg"  # DMM 小样图 (类别 other), 正常就 3~6 KB
E2E_JP1 = "https://pics.dmm.co.jp/digital/video/abc00001/abc00001jp-1.jpg"


@pytest.mark.asyncio
async def test_default_policy_real_sizes_normal_cover_and_poster_adopted(
    resource_store: ResourceStore, tmp_path: Path
) -> None:
    cfg = HotSettings(
        scraping=ScrapingConfig(
            download_resources=[DownloadableResource.thumb, DownloadableResource.poster],
            poster_min_height=0,  # 这里只测占位判据, 不测海报高度下限
        )
    )
    client = _BytesClient({E2E_COVER: _sized((800, 538), 150_000), E2E_POSTER: _sized((300, 420), 12_000)})
    out = await materialize_images(
        [E2E_POSTER],
        [E2E_COVER],
        [],
        resource_store,
        cast("WebClient", client),
        cfg,
        tmp_path,
        content_type=ContentType.CENSORED,
    )
    assert out.thumb_urls == [E2E_COVER]
    assert resource_store.ledger.snapshot()["suspects"] == {}
    for url, size in ((E2E_COVER, 150_000), (E2E_POSTER, 12_000)):
        row = await resource_store.get_by_url(url)
        assert row is not None and row.size == size


@pytest.mark.asyncio
async def test_default_policy_real_sizes_irregular_cover_branch_adopts_small_sample(
    resource_store: ResourceStore, tmp_path: Path
) -> None:
    """封面不规范 (16:9, 不是封套扫描图) 的分支: 借剧照首张 (DMM ``-1.jpg`` 约 5 KB) 当海报. 它按剧照类别 (other, 不按大小判),
    不会被海报的 6000 字节下限误拒."""
    cfg = HotSettings(
        scraping=ScrapingConfig(download_resources=[DownloadableResource.thumb, DownloadableResource.poster])
    )
    client = _BytesClient(
        {
            E2E_COVER: _sized((1280, 720), 150_000),
            E2E_SAMPLE: _sized((300, 420), 5_000),
            E2E_POSTER: _sized((300, 420), 12_000),
        }
    )
    out = await materialize_images(
        [E2E_POSTER],
        [E2E_COVER],
        [],
        resource_store,
        cast("WebClient", client),
        cfg,
        tmp_path,
        content_type=ContentType.CENSORED,
        extrafanart_urls={"dmm": [E2E_SAMPLE, E2E_JP1]},
    )
    assert out.thumb_urls == [E2E_COVER]
    sample = await resource_store.get_by_url(E2E_SAMPLE)
    assert sample is not None and sample.size == 5_000
    assert resource_store.ledger.snapshot()["suspects"] == {}


@pytest.mark.asyncio
async def test_default_policy_real_sizes_tiny_cover_and_poster_on_dmm_rejected(
    resource_store: ResourceStore, tmp_path: Path
) -> None:
    """真实大小下的反例: 3 KB 的封面、2 KB 的海报在 DMM 上被拒并记进待审清单."""
    cfg = HotSettings(
        scraping=ScrapingConfig(download_resources=[DownloadableResource.thumb, DownloadableResource.poster])
    )
    client = _BytesClient({E2E_COVER: _sized((800, 538), 3_000), E2E_POSTER: _sized((300, 420), 2_000)})
    await materialize_images(
        [E2E_POSTER],
        [E2E_COVER],
        [],
        resource_store,
        cast("WebClient", client),
        cfg,
        tmp_path,
        content_type=ContentType.CENSORED,
    )
    assert await resource_store.get_by_url(E2E_COVER) is None
    assert await resource_store.get_by_url(E2E_POSTER) is None
    # 小的 ps 海报按网址就认得出是预览缩略图: 照旧不采用, 但不进待审 (台账 Q212)
    assert set(resource_store.ledger.snapshot()["suspects"]) == {E2E_COVER}


@pytest.mark.asyncio
async def test_demoted_fallback_poster_judged_by_size_on_dmm(resource_store: ResourceStore, tmp_path: Path) -> None:
    """降级站海报 (main 合入的新入口) 同样带判据: DMM 上 2 KB 的海报不采用 (ps 预览图不进待审清单)."""
    cfg = HotSettings(
        scraping=ScrapingConfig(
            download_resources=[DownloadableResource.thumb, DownloadableResource.poster], crop_poster=False
        )
    )
    client = _BytesClient({E2E_COVER: _sized((800, 538), 150_000), E2E_POSTER: _sized((300, 420), 2_000)})
    out = await materialize_images(
        [],
        [E2E_COVER],
        [],
        resource_store,
        cast("WebClient", client),
        cfg,
        tmp_path,
        content_type=ContentType.CENSORED,
        fallback_poster_urls=[E2E_POSTER],
    )
    assert await resource_store.get_by_url(E2E_POSTER) is None
    assert E2E_POSTER not in resource_store.ledger.snapshot()["suspects"]  # ps 预览缩略图不进待审 (台账 Q212)
    assert out.poster_urls == [E2E_POSTER]  # 没采用时原样给地址, 与其它没物化成的路径一致
