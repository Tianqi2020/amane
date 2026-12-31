"""测试 UPSCALE handler - 扫描资源就地超分, 跳过判据为标记加盘上字节."""

import io
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from PIL import Image

from amane.config import HotSettings
from amane.handlers import UpscaleHandler, UpscalePayload
from amane.handlers import upscale as upscale_mod
from amane.media import ResourceStore, UpscaleOutcome, derived_locator

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

    _SetMime = Callable[[str, str | None], Awaitable[None]]

_URL = "https://s/small.jpg"
_LOCATOR = derived_locator(_URL, "crop", "0.7")  # 派生资源的 locator 才是 Resource.url
_LOW_QUALITY_SIZE = (800, 538)  # 最长边 800 < 阈值 1200
_SR_SIZE = (900, 605)


def _hot() -> HotSettings:
    cfg = HotSettings()
    cfg.sr.enabled = True
    return cfg


def _jpeg_bytes(size: tuple[int, int], color: str) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "JPEG")
    return buf.getvalue()


def _png_bytes(size: tuple[int, int]) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, "blue").save(buf, "PNG")
    return buf.getvalue()


async def _seed_image(store: ResourceStore, url: str, size: tuple[int, int]) -> None:
    # 字节一律经 _jpeg_bytes 得到: PIL 写文件与写缓冲区的结果不逐字节相同.
    data = _jpeg_bytes(size, "blue")

    async def producer(dest: Path) -> bool:
        dest.write_bytes(data)
        return True

    await store.acquire_derived(url, "crop", "0.7", producer)


async def _seed_binary(store: ResourceStore, set_mime: _SetMime, url: str, data: bytes) -> None:
    """造存量行: 先按正常入库写入, 再改写成改造前遗留的通用二进制形态."""

    async def producer(dest: Path) -> bool:
        dest.write_bytes(data)
        return True

    resource = await store.acquire_derived(url, "crop", "0.7", producer, ext=".bin")
    assert resource is not None
    await set_mime(resource.url, "application/octet-stream")


async def _seed_upscaled(store: ResourceStore, url: str, *, product_damaged: bool) -> bytes:
    """造一行已有成品的超分结果; ``product_damaged`` 时把成品改坏 (登记的那份文件不在了). 返回成品字节."""
    await _seed_image(store, url, _LOW_QUALITY_SIZE)
    record = await store.get_by_url(derived_locator(url, "crop", "0.7"))
    assert record is not None
    sr_bytes = _jpeg_bytes(_SR_SIZE, "green")

    async def sr_producer(src: Path, out: Path) -> bool:
        out.write_bytes(sr_bytes)
        return True

    assert await store.upscale_in_place(record, {"scale": 2}, sr_producer) is UpscaleOutcome.UPSCALED
    if product_damaged:
        product = store.sr_path(await store.get_by_url(record.url))  # type: ignore[arg-type]
        assert product is not None
        product.write_bytes(b"truncated")
    return sr_bytes


@pytest.fixture
def _fake_sr(monkeypatch):
    from amane.sr.run import SrResult

    async def fake_run_sr(inp, out, cfg, data_dir, **kwargs):
        out.write_bytes(_jpeg_bytes(_SR_SIZE, "green"))
        return SrResult(success=True, output=out)

    monkeypatch.setattr(upscale_mod, "run_SR", fake_run_sr)


@pytest.mark.asyncio
async def test_upscales_low_quality(resource_store: ResourceStore, _fake_sr):
    await _seed_image(resource_store, _URL, _LOW_QUALITY_SIZE)
    cfg = _hot()
    handler = UpscaleHandler(resource_store, cfg)
    result = await handler.handle(UpscalePayload())
    assert result.success
    assert result.result is not None
    assert result.result.upscaled == 1
    # 已打 sr 标记
    all_res = await resource_store.list_all()
    assert len(all_res) == 1
    res = await resource_store.get_by_url(all_res[0].url)
    assert res is not None and res.meta is not None and "sr" in res.meta


@pytest.mark.asyncio
async def test_skips_already_upscaled(resource_store: ResourceStore, _fake_sr):
    await _seed_image(resource_store, _URL, _LOW_QUALITY_SIZE)
    handler = UpscaleHandler(resource_store, _hot())
    await handler.handle(UpscalePayload())  # 第一次超分
    result = await handler.handle(UpscalePayload())  # 第二次应全部跳过
    assert result.result is not None
    assert result.result.upscaled == 0
    assert result.result.skipped == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("product_damaged", "expect_upscaled", "expect_skipped"),
    [
        (True, 1, 0),  # 登记的成品不在了 → 重跑并重记
        (False, 0, 1),  # 成品完好 → 跳过, 不重复超分
    ],
)
async def test_reruns_when_product_gone(
    resource_store: ResourceStore,
    _fake_sr,
    monkeypatch: pytest.MonkeyPatch,
    product_damaged: bool,
    expect_upscaled: int,
    expect_skipped: int,
):
    """存量不一致行经 UPSCALE 自愈: 跳过只在登记的成品仍在盘上时成立; 原图始终不动."""

    baseline = await _seed_upscaled(resource_store, _URL, product_damaged=product_damaged)
    original = _jpeg_bytes(_LOW_QUALITY_SIZE, "blue")
    calls = {"n": 0}
    fake_run_sr = upscale_mod.run_SR

    async def counting_run_sr(*args, **kwargs):
        calls["n"] += 1
        return await fake_run_sr(*args, **kwargs)

    monkeypatch.setattr(upscale_mod, "run_SR", counting_run_sr)
    result = await UpscaleHandler(resource_store, _hot()).handle(UpscalePayload())

    assert result.result is not None
    assert result.result.upscaled == expect_upscaled
    assert result.result.skipped == expect_skipped
    assert result.result.failed == 0
    assert calls["n"] == expect_upscaled

    record = await resource_store.get_by_url(_LOCATOR)
    assert record is not None
    product = resource_store.sr_path(record)
    assert (product is not None and product.read_bytes() == baseline) is (not product_damaged or expect_upscaled == 1)
    assert resource_store.full_path(record).read_bytes() == original


@pytest.mark.asyncio
async def test_skips_high_resolution(resource_store: ResourceStore, _fake_sr):
    await _seed_image(resource_store, "https://s/big.jpg", (2000, 1346))  # 最长边 2000 ≥ 阈值 1200
    handler = UpscaleHandler(resource_store, _hot())
    result = await handler.handle(UpscalePayload())
    assert result.result is not None
    assert result.result.upscaled == 0
    assert result.result.skipped == 1


@pytest.mark.asyncio
async def test_upscales_octet_stream_image(resource_store: ResourceStore, set_resource_mime: _SetMime, _fake_sr):
    """存量记录类型未定: ``.bin`` 的图片按内容判定, 不能跳过."""
    await _seed_binary(resource_store, set_resource_mime, "https://s/noext", _jpeg_bytes(_LOW_QUALITY_SIZE, "blue"))
    result = await UpscaleHandler(resource_store, _hot()).handle(UpscalePayload())

    assert result.result is not None
    assert result.result.upscaled == 1
    assert result.result.skipped == 0


@pytest.mark.asyncio
async def test_upscale_refreshes_mime_type(resource_store: ResourceStore, _fake_sr):
    """原图记录不随超分改动; 成品的媒体类型记在 ``meta["sr"]["file"]``, 与成品字节一致."""
    png = _png_bytes(_LOW_QUALITY_SIZE)

    async def producer(dest: Path) -> bool:
        dest.write_bytes(png)
        return True

    resource = await resource_store.acquire_derived("https://s/noext-png", "crop", "0.7", producer, ext=".png")
    assert resource is not None
    assert resource.mime_type == "image/png"

    result = await UpscaleHandler(resource_store, _hot()).handle(UpscalePayload())
    assert result.result is not None
    assert result.result.upscaled == 1

    record = await resource_store.get_by_url(resource.url)
    assert record is not None
    assert record.mime_type == "image/png"  # 原图仍是 PNG
    assert record.meta["sr"]["file"]["mime"] == "image/jpeg"


@pytest.mark.asyncio
async def test_skips_octet_stream_non_image(resource_store: ResourceStore, set_resource_mime: _SetMime):
    """内容不是图片的记录照常跳过."""
    await _seed_binary(
        resource_store, set_resource_mime, "https://s/noext-video", b"\x00\x00\x00\x20ftypisom" + b"\x00" * 8
    )
    result = await UpscaleHandler(resource_store, _hot()).handle(UpscalePayload())

    assert result.result is not None
    assert result.result.upscaled == 0
    assert result.result.skipped == 1


@pytest.mark.asyncio
async def test_empty_store(resource_store: ResourceStore):
    handler = UpscaleHandler(resource_store, _hot())
    result = await handler.handle(UpscalePayload())
    assert result.result is not None
    assert result.result.scanned == 0
    assert result.result.upscaled == 0


@pytest.mark.asyncio
async def test_limit_caps_batch(resource_store: ResourceStore, _fake_sr):
    for i in range(3):
        await _seed_image(resource_store, f"https://s/img{i}.jpg", (800, 538))
    handler = UpscaleHandler(resource_store, _hot())
    result = await handler.handle(UpscalePayload(limit=2))
    assert result.result is not None
    assert result.result.upscaled == 2  # 上限 2


@pytest.mark.parametrize(
    ("mime", "data", "expected"),
    [
        ("image/jpeg", b"<html>blocked</html>", True),  # 记录给出确定类型时不再读内容
        ("video/mp4", b"\xff\xd8\xff\xe0", False),
        ("application/octet-stream", b"\xff\xd8\xff\xe0", True),
        ("application/octet-stream", b"<html>blocked</html>", False),
        (None, b"\xff\xd8\xff\xe0", True),
    ],
    ids=["record-wins", "record-video", "placeholder-image", "placeholder-junk", "missing-image"],
)
def test_image_decision_order(tmp_path: Path, mime: str | None, data: bytes, expected: bool):
    """记录优先; 类型未定时按内容兜底."""
    path = tmp_path / "resource.bin"
    path.write_bytes(data)

    assert upscale_mod._is_image(mime, path) is expected


@pytest.mark.asyncio
async def test_disabled_sr_does_not_run(resource_store: ResourceStore, _fake_sr):
    await _seed_image(resource_store, _URL, _LOW_QUALITY_SIZE)
    cfg = HotSettings()  # sr.enabled 默认关
    result = await UpscaleHandler(resource_store, cfg).handle(UpscalePayload())

    assert not result.success and result.error is not None and "未启用" in result.error
    assert result.result is not None and result.result.enabled is False and result.result.scanned == 0


class _LoadedOllama:
    def __init__(self) -> None:
        self.unloaded: list[str] = []

    async def loaded_models(self) -> list[str] | None:
        return [] if self.unloaded else ["m"]

    async def unload(self, model: str) -> None:
        self.unloaded.append(model)


@pytest.mark.asyncio
async def test_upscale_unloads_ollama_first_and_stops_when_translation_queued(
    resource_store: ResourceStore, repo, _fake_sr
):
    from amane.db.models import TaskType
    from amane.handlers import ScrapePayload

    for i in range(2):
        await _seed_image(resource_store, f"https://s/g{i}.jpg", (800, 538))
    cfg = _hot()
    cfg.llm.enabled = True
    ollama = _LoadedOllama()
    handler = UpscaleHandler(resource_store, cfg, repo=repo, ollama_factory=lambda url: ollama)

    ran = await handler.handle(UpscalePayload())  # 没有翻译任务: 卸载后照常做
    assert ran.result is not None and ran.result.upscaled == 2 and ollama.unloaded == ["m"]

    await repo.create_task(TaskType.SCRAPE, ScrapePayload(number="A-1", media_file_id=1))
    busy_llm = _LoadedOllama()
    busy_llm.unloaded = []
    await _seed_image(resource_store, "https://s/g9.jpg", (800, 538))
    busy = UpscaleHandler(resource_store, cfg, repo=repo, ollama_factory=lambda url: busy_llm)
    stopped = await busy.handle(UpscalePayload())
    assert stopped.result is not None and stopped.result.stop_reason == "gpu_busy" and stopped.result.upscaled == 0
    assert busy_llm.unloaded == []  # 翻译在排队: 不卸载它


# --- 演员头像超分开关 (Q150) ---

_AVATAR_URL = "https://s/avatar.jpg"


async def _seed_avatar(
    store: ResourceStore, repo, url: str = _AVATAR_URL, *, name: str = "Avatar Actor", internal: bool = True
) -> str:
    """造一张低清头像资源并挂到演员的 ``image_urls`` (默认内部 URL 形式, 与线上一致; ``internal=False`` 直接挂资源地址). 返回资源 locator."""
    from amane.db.models import FacetKind
    from amane.db.repo_types import WriteMode
    from amane.media.resource_store import RESOURCE_URL_PREFIX

    await _seed_image(store, url, _LOW_QUALITY_SIZE)
    locator = derived_locator(url, "crop", "0.7")
    await repo.upsert_metadata(number=f"AV-{name}", actors=[name])
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    actor_id = next(a.id for a in actors if a.name == name)
    ref = f"{RESOURCE_URL_PREFIX}/{store.url_hash(locator)}" if internal else locator
    assert await repo.update_actor(actor_id, mode=WriteMode.MANUAL, image_urls=[ref]) is not None
    return locator


@pytest.fixture
def _count_sr(monkeypatch: pytest.MonkeyPatch, _fake_sr) -> dict[str, int]:
    calls = {"n": 0}
    fake = upscale_mod.run_SR

    async def counting(*args, **kwargs):
        calls["n"] += 1
        return await fake(*args, **kwargs)

    monkeypatch.setattr(upscale_mod, "run_SR", counting)
    return calls


@pytest.mark.asyncio
@pytest.mark.parametrize(("avatar_on", "expect_upscaled"), [(False, 0), (True, 1)], ids=["default-off", "on"])
async def test_actor_avatar_follows_toggle(
    resource_store: ResourceStore, repo, _count_sr: dict[str, int], avatar_on: bool, expect_upscaled: int
):
    """``sr.actor_avatar`` 默认关: 头像不调用超分; 打开才超分. 非头像的图不受开关影响."""
    locator = await _seed_avatar(resource_store, repo)
    await _seed_image(resource_store, "https://s/other.jpg", _LOW_QUALITY_SIZE)
    cfg = _hot()
    assert cfg.sr.actor_avatar is False  # 默认值
    cfg.sr.actor_avatar = avatar_on

    result = await UpscaleHandler(resource_store, cfg, repo=repo).handle(UpscalePayload())

    assert result.result is not None
    assert result.result.upscaled == 1 + expect_upscaled  # 另一张普通图总会做
    assert _count_sr["n"] == 1 + expect_upscaled
    record = await resource_store.get_by_url(locator)
    assert record is not None
    assert (resource_store.sr_path(record) is not None) is bool(expect_upscaled)
    assert resource_store.full_path(record).read_bytes() == _jpeg_bytes(_LOW_QUALITY_SIZE, "blue")  # 原图不动


@pytest.mark.asyncio
async def test_actor_avatar_product_records_provenance(resource_store: ResourceStore, repo, _fake_sr):
    """头像成品与封面同一做法: 原图保留, 参数与原图哈希记在 ``meta["sr"]``."""
    locator = await _seed_avatar(resource_store, repo)
    cfg = _hot()
    cfg.sr.actor_avatar = True

    await UpscaleHandler(resource_store, cfg, repo=repo).handle(UpscalePayload())

    record = await resource_store.get_by_url(locator)
    assert record is not None and record.meta is not None
    assert record.meta["sr"]["src_sha256"] == record.content_hash
    assert record.meta["sr"]["file"]["path"]


@pytest.mark.asyncio
async def test_actor_avatar_failure_keeps_original_and_counts(
    resource_store: ResourceStore, repo, monkeypatch: pytest.MonkeyPatch
):
    from amane.sr.run import SrResult

    async def failing(inp, out, cfg, data_dir, **kwargs):
        return SrResult(success=False, output=None)

    monkeypatch.setattr(upscale_mod, "run_SR", failing)
    locator = await _seed_avatar(resource_store, repo)
    cfg = _hot()
    cfg.sr.actor_avatar = True

    result = await UpscaleHandler(resource_store, cfg, repo=repo).handle(UpscalePayload())

    assert not result.success
    assert result.result is not None and result.result.failed == 1 and result.result.upscaled == 0
    record = await resource_store.get_by_url(locator)
    assert record is not None
    assert resource_store.full_path(record).read_bytes() == _jpeg_bytes(_LOW_QUALITY_SIZE, "blue")
    assert resource_store.sr_path(record) is None
    assert "sr" not in (record.meta or {})


@pytest.mark.asyncio
async def test_actor_avatar_with_direct_url_is_skipped(resource_store: ResourceStore, repo, _count_sr: dict[str, int]):
    """``image_urls`` 里不是内部 URL (直接是资源地址) 的头像同样跳过."""
    await _seed_avatar(resource_store, repo, internal=False)

    result = await UpscaleHandler(resource_store, _hot(), repo=repo).handle(UpscalePayload())

    assert result.result is not None and result.result.upscaled == 0 and result.result.skipped == 1
    assert _count_sr["n"] == 0


@pytest.mark.asyncio
async def test_actor_avatar_skip_covers_all_pages(
    resource_store: ResourceStore, repo, _count_sr: dict[str, int], monkeypatch: pytest.MonkeyPatch
):
    """演员数超过一页时, 每一页的头像都要跳过 (页大小改小, 3 个演员分 2 页)."""
    monkeypatch.setattr(upscale_mod, "_ACTOR_PAGE", 2)
    for i in range(3):
        await _seed_avatar(resource_store, repo, f"https://s/a{i}.jpg", name=f"Actor {i}")

    result = await UpscaleHandler(resource_store, _hot(), repo=repo).handle(UpscalePayload())

    assert result.result is not None and result.result.upscaled == 0 and result.result.skipped == 3
    assert _count_sr["n"] == 0


@pytest.mark.asyncio
async def test_avatar_off_without_repo_warns(resource_store: ResourceStore, _fake_sr):
    """没给 repo 无法分辨头像: 开关关着时不能静默放过, 记 warning (图片照常处理)."""
    from structlog.testing import capture_logs

    await _seed_image(resource_store, _URL, _LOW_QUALITY_SIZE)
    with capture_logs() as logs:
        result = await UpscaleHandler(resource_store, _hot()).handle(UpscalePayload())

    assert result.result is not None and result.result.upscaled == 1
    assert any(e["log_level"] == "warning" and "actor_avatar" in e["event"] for e in logs)


@pytest.mark.asyncio
async def test_already_upscaled_never_reaches_the_gpu_gate(
    resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
):
    """已有成品的图在过显存守卫之前就跳过: 守卫会卸模型, 显卡忙时还会停掉整批."""
    await _seed_upscaled(resource_store, _URL, product_damaged=False)
    waited: list[object] = []

    class Gate:
        async def wait(self, *args: object) -> str:
            waited.append(args)
            return "gpu_busy"

    handler = UpscaleHandler(resource_store, _hot())
    monkeypatch.setattr(handler, "_gate", Gate())
    result = await handler.handle(UpscalePayload())

    assert result.result is not None
    assert (waited, result.result.skipped, result.result.stop_reason) == ([], 1, None)


@pytest.mark.asyncio(loop_scope="function")
async def test_stops_when_super_resolution_is_switched_off(
    resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(Q556) 关掉超分开关要停正在跑的, 不只挡新提交."""
    for name in ("a", "b"):
        await _seed_image(resource_store, f"https://s/{name}.jpg", _LOW_QUALITY_SIZE)
    live = _hot()
    ran: list[Path] = []

    async def run(inp: Path, out: Path, cfg: object, data_dir: Path) -> object:
        ran.append(inp)
        out.write_bytes(_jpeg_bytes(_SR_SIZE, "green"))
        live.sr.enabled = False
        return SimpleNamespace(success=True)

    monkeypatch.setattr(upscale_mod, "run_SR", run)
    source = SimpleNamespace(hot=lambda: live)
    result = await UpscaleHandler(resource_store, _hot(), hot_source=source).handle(UpscalePayload())  # type: ignore[arg-type]

    assert result.result is not None
    assert (result.result.upscaled, result.result.stop_reason) == (1, "sr_disabled")
    assert len(ran) == 1
