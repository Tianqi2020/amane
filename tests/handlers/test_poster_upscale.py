"""POSTER_UPSCALE: 批量补做海报超分. 判定可从数据查出 (无 sr 标记即待做), 已整理影片的库内海报随之更新."""

from __future__ import annotations

import io
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from PIL import Image
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from amane.config import HotSettings
from amane.db.models import Resource, TaskType
from amane.enums import WatermarkTarget
from amane.handlers import PosterUpscaleHandler, PosterUpscalePayload, ScrapePayload, find_pending_posters
from amane.handlers import poster_upscale as mod
from amane.media import ResourceStore, derived_locator
from amane.media import resource_store as resource_store_module
from amane.sr.run import SrResult
from tests.helpers import finish_task

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.library.journal import ChangeJournal

_SMALL = (800, 538)
_SR_SIZE = (1600, 1076)


def _jpeg(size: tuple[int, int], color: str) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "JPEG")
    return buf.getvalue()


def _cfg(*, enabled: bool = True) -> HotSettings:
    cfg = HotSettings()
    cfg.sr.enabled = enabled
    cfg.watermark.enabled = False
    cfg.scraping.keep_existing_images = False  # 放图测试要替换库内已有的海报
    return cfg


async def _poster(store: ResourceStore, name: str, size: tuple[int, int]) -> str:
    """落一张海报资源, 返回 Metadata 里用的内部 URL."""
    data = _jpeg(size, "blue")

    async def producer(dest: Path) -> bool:
        dest.write_bytes(data)
        return True

    res = await store.acquire_derived(f"https://s/{name}.jpg", "crop", "0.7", producer)
    assert res is not None
    return f"/api/resources/{store.url_hash(res.url)}"


async def _mark_organized(repo: Repository, lib_id: int, media_id: int) -> None:
    """一条 DONE 的整理记录: 库内那份海报是 amane 写出的."""
    task = await repo.create_task(TaskType.ORGANIZE, {"library_id": lib_id, "media_file_ids": [media_id]})
    assert task.id is not None
    await finish_task(
        repo, task.id, {"type": "organize", "organized": 1, "misfit": 0, "skipped": 0, "conflicted": 0, "failed": 0}
    )


async def _film(
    repo: Repository,
    lib_id: int,
    lib_root: Path,
    number: str,
    poster_url: str | None,
    *,
    organized: bool = True,
    amane_wrote: bool = True,
) -> int:
    meta = await repo.upsert_metadata(number, studio="S", poster_urls=[poster_url] if poster_url else [])
    assert meta.id is not None
    folder = lib_root / "S" / number
    folder.mkdir(parents=True)
    video = folder / f"{number}.mp4"
    video.write_bytes(b"v")
    if organized:
        (folder / "poster.jpg").write_bytes(b"old-poster")
    media = await repo.create_media_file(lib_id, path=str(video), metadata_id=meta.id, number=number)
    assert media.id is not None
    if organized and amane_wrote:
        await _mark_organized(repo, lib_id, media.id)
    return media.id


@pytest.fixture
def fake_sr(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    calls: list[Path] = []

    async def run(inp: Path, out: Path, cfg: object, data_dir: Path, **kwargs: object) -> SrResult:
        calls.append(inp)
        out.write_bytes(_jpeg(_SR_SIZE, "green"))
        return SrResult(success=True, output=out)

    monkeypatch.setattr(mod, "run_SR", run)
    return calls


async def _setup(repo: Repository, tmp_path: Path):
    lib_root = tmp_path / "lib"
    library = await repo.create_library(name="lib", path=str(lib_root))
    assert library.id is not None
    return library.id, lib_root


@pytest.mark.asyncio(loop_scope="function")
async def test_selection_missed_failed_done_and_force(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib_id, root = await _setup(repo, tmp_path)
    small = await _poster(resource_store, "small", _SMALL)  # 超分关闭期间刮到的: 无标记
    big = await _poster(resource_store, "big", (2000, 1400))  # 够大, 不需要
    done = await _poster(resource_store, "done", _SMALL)
    a = await _film(repo, lib_id, root, "A-001", small)
    await _film(repo, lib_id, root, "A-002", big)
    await _film(repo, lib_id, root, "A-003", done)
    await _film(repo, lib_id, root, "A-004", None)  # 没有海报
    await _film(repo, lib_id, root, "A-005", "https://never/downloaded.jpg")  # 没有本地资源
    cfg = _cfg()

    async def ok(inp: Path, out: Path, c: object, d: Path, **kw: object) -> SrResult:
        out.write_bytes(_jpeg(_SR_SIZE, "green"))
        return SrResult(success=True, output=out)

    monkeypatch.setattr(mod, "run_SR", ok)
    # 先把 done 做掉: 它带标记, 之后不再被选中
    rec = await resource_store.get_by_url(derived_locator("https://s/done.jpg", "crop", "0.7"))
    assert rec is not None
    handler = PosterUpscaleHandler(repo, resource_store, cfg)
    await handler.handle(PosterUpscalePayload(media_file_ids=[a + 2]))
    assert resource_store.is_upscaled(await resource_store.get_by_url(rec.url))  # type: ignore[arg-type]

    pending = await find_pending_posters(repo, resource_store, cfg.sr)
    assert [c.media[0][0].number for c in pending] == ["A-001"]

    # 失败: 不打标记, 仍在待做里
    async def fail(inp: Path, out: Path, c: object, d: Path, **kw: object) -> SrResult:
        return SrResult(success=False, error="boom")

    monkeypatch.setattr(mod, "run_SR", fail)
    failed = await handler.handle(PosterUpscalePayload())
    assert failed.result is not None and (failed.result.failed, failed.result.upscaled) == (1, 0)
    assert not failed.success
    assert len(await find_pending_posters(repo, resource_store, cfg.sr)) == 1

    # 成功: 之后不再待做; 超分后仍低于阈值的图也不会重复做 (标记为准)
    monkeypatch.setattr(mod, "run_SR", ok)
    again = await handler.handle(PosterUpscalePayload())
    assert again.success and again.result is not None and again.result.upscaled == 1
    assert await find_pending_posters(repo, resource_store, cfg.sr) == []
    cfg.sr.max_dim_threshold = 8192  # 超分结果 (1600) 现在也低于阈值: 有标记的仍不重做, 没标记的大图 A-002 变成待做
    cfg.sr.min_short_side = 4000
    relaxed = await find_pending_posters(repo, resource_store, cfg.sr)
    assert [c.media[0][0].number for c in relaxed] == ["A-002"]
    # force 只重做「参数变了」的已超分海报; 参数相同的不动
    same = await find_pending_posters(repo, resource_store, cfg.sr, force=True)
    assert [c.media[0][0].number for c in same] == ["A-002"]
    cfg.sr.outscale = 3
    forced = await find_pending_posters(repo, resource_store, cfg.sr, force=True)
    assert {c.media[0][0].number for c in forced} == {"A-001", "A-003", "A-002"}


@pytest.mark.asyncio(loop_scope="function")
async def test_force_redoes_from_original_only_when_params_changed(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_sr: list[Path]
) -> None:
    lib_id, root = await _setup(repo, tmp_path)
    await _film(repo, lib_id, root, "A-001", await _poster(resource_store, "p", _SMALL))
    cfg = _cfg()
    handler = PosterUpscaleHandler(repo, resource_store, cfg)

    first = await handler.handle(PosterUpscalePayload())
    record = await resource_store.get_by_url(derived_locator("https://s/p.jpg", "crop", "0.7"))
    assert record is not None
    original = resource_store.full_path(record)
    assert original.read_bytes() == _jpeg(_SMALL, "blue")  # Resource 的文件始终是原图
    product = resource_store.sr_path(record)
    assert product is not None and product.parent.parent == resource_store.sr_dir  # 成品另存, 数据目录内
    assert record.meta["sr"]["file"]["size"] == product.stat().st_size
    assert (record.meta["sr"]["outscale"], record.meta["sr"]["jpeg_quality"]) == (4, 92)

    same = await handler.handle(PosterUpscalePayload(force=True))  # 参数没变: 不重做
    cfg.sr.outscale = 3
    default_run = await handler.handle(PosterUpscalePayload())  # 参数变了但没 force: 不重做
    forced = await handler.handle(PosterUpscalePayload(force=True))

    assert first.result is not None and first.result.upscaled == 1
    assert same.result is not None and same.result.candidates == 0
    assert default_run.result is not None and default_run.result.candidates == 0
    assert forced.result is not None and forced.result.upscaled == 1
    assert fake_sr[1] == original  # 重新超分从原图出发, 不在超分结果上叠加
    after = await resource_store.get_by_url(record.url)
    assert after is not None and after.meta["sr"]["outscale"] == 3
    assert original.read_bytes() == _jpeg(_SMALL, "blue")


class _Client:
    """替身下载通道: 按预设结果写出原图."""

    def __init__(
        self, *, ok: bool = True, placeholder: bool = False, size: tuple[int, int] = _SMALL, status: int | None = None
    ) -> None:
        self.ok, self.placeholder, self.size, self.status, self.downloads = ok, placeholder, size, status, 0
        self.kwargs: list[dict[str, object]] = []

    async def download(self, url: str, dest: Path, **kwargs: object) -> bool:
        self.downloads += 1
        self.kwargs.append(kwargs)
        out = kwargs.get("status_out")
        if self.status is not None and isinstance(out, list):
            out.append(self.status)
            return False
        reject = kwargs.get("reject_final_url")
        if self.placeholder and callable(reject) and reject("https://s/now_printing/x.jpg"):
            return False
        if not self.ok:
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(_jpeg(self.size, "blue"))
        return True

    async def get_filesize(self, url: str, **kwargs: object) -> int | None:
        return None


async def _legacy_overwritten(
    repo: Repository, store: ResourceStore, tmp_path: Path, client: _Client, cfg: HotSettings, *, remote: bool
):
    """造一条早先就地覆盖了原图的旧资源: 资源文件是放大后的字节, 标记没有成品路径, 记录的大小与哈希跟着改过."""
    lib_id, root = await _setup(repo, tmp_path)
    if remote:
        assert await store.acquire("https://s/p.jpg", client) is not None  # type: ignore[arg-type]
        url = locator = "https://s/p.jpg"
    else:
        url = await _poster(store, "p", _SMALL)
        locator = derived_locator("https://s/p.jpg", "crop", "0.7")
    await _film(repo, lib_id, root, "A-001", url)
    record = await store.get_by_url(locator)
    assert record is not None
    legacy_bytes = _jpeg(_SR_SIZE, "green")
    store.full_path(record).write_bytes(legacy_bytes)
    async with AsyncSession(store._engine, expire_on_commit=False) as session:
        row = (await session.exec(select(Resource).where(Resource.url == locator))).one()
        row.size, row.content_hash = len(legacy_bytes), ResourceStore._hash_file(store.full_path(record))
        row.meta = {**row.meta, "sr": {"preset": cfg.sr.preset, "scale": 2}}
        session.add(row)
        await session.commit()
    client.downloads = 0
    cfg.sr.outscale = 3  # 参数变了, force 才会重做


@pytest.mark.asyncio(loop_scope="function")
async def test_legacy_inplace_restored_and_redone_by_default(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_sr: list[Path]
) -> None:
    client, cfg = _Client(), _cfg()
    await _legacy_overwritten(repo, resource_store, tmp_path, client, cfg, remote=True)

    result = await PosterUpscaleHandler(repo, resource_store, cfg, web_client=client).handle(  # type: ignore[arg-type]
        PosterUpscalePayload()  # 不带 force: 旧的就地覆盖资源默认就处理
    )

    assert result.result is not None and (
        result.result.upscaled,
        result.result.repaired,
        result.result.repair_failed,
    ) == (1, 1, 0)
    assert client.downloads == 1
    record = await resource_store.get_by_url("https://s/p.jpg")
    assert record is not None
    assert resource_store.full_path(record).read_bytes() == _jpeg(_SMALL, "blue")  # 原图写回原位
    assert resource_store.sr_path(record) is not None and record.meta["sr"]["outscale"] == 3
    assert fake_sr[-1] == resource_store.full_path(record)  # 按新设置从取回的原图重做


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("client", "reason"),
    [
        pytest.param(_Client(ok=False), "重新下载失败", id="下载失败"),
        pytest.param(_Client(placeholder=True), "占位图", id="占位图"),
        pytest.param(_Client(size=(500, 300)), "尺寸与原图不符", id="尺寸不符"),
    ],
)
async def test_missing_original_not_restorable_is_skipped_with_reason(
    repo: Repository,
    resource_store: ResourceStore,
    tmp_path: Path,
    fake_sr: list[Path],
    client: _Client,
    reason: str,
) -> None:
    cfg = _cfg()
    await _legacy_overwritten(repo, resource_store, tmp_path, _Client(), cfg, remote=True)
    calls_before = len(fake_sr)
    before = _snapshot(resource_store)

    result = await PosterUpscaleHandler(repo, resource_store, cfg, web_client=client).handle(  # type: ignore[arg-type]
        PosterUpscalePayload()
    )

    assert result.result is not None
    assert (result.result.upscaled, result.result.repaired, result.result.repair_failed) == (0, 0, 1)
    assert reason in result.result.notes[0]
    assert len(fake_sr) == calls_before  # 没有在已超分的图上叠加
    assert _snapshot(resource_store) == before  # 盘上现有那份不动


def _snapshot(store: ResourceStore) -> dict[Path, bytes]:
    return {p: p.read_bytes() for p in (store.data_dir / "resources").rglob("*") if p.is_file()}


@pytest.mark.asyncio(loop_scope="function")
async def test_disabled_sr_does_not_run(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_sr: list[Path]
) -> None:
    lib_id, root = await _setup(repo, tmp_path)
    await _film(repo, lib_id, root, "A-001", await _poster(resource_store, "p", _SMALL))

    result = await PosterUpscaleHandler(repo, resource_store, _cfg(enabled=False)).handle(PosterUpscalePayload())

    assert not result.success and result.error is not None and "未启用" in result.error
    assert result.result is not None and result.result.enabled is False
    assert fake_sr == []


@pytest.mark.asyncio(loop_scope="function")
async def test_scope_and_limit(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_sr: list[Path]
) -> None:
    lib_a, root_a = await _setup(repo, tmp_path)
    other_root = tmp_path / "lib2"
    other = await repo.create_library(name="lib2", path=str(other_root))
    assert other.id is not None
    await _film(repo, lib_a, root_a, "A-001", await _poster(resource_store, "p1", _SMALL))
    await _film(repo, lib_a, root_a, "A-002", await _poster(resource_store, "p2", _SMALL))
    await _film(repo, other.id, other_root, "B-001", await _poster(resource_store, "p3", _SMALL))
    handler = PosterUpscaleHandler(repo, resource_store, _cfg())

    scoped = await handler.handle(PosterUpscalePayload(library_id=other.id))
    assert scoped.result is not None and scoped.result.upscaled == 1
    limited = await handler.handle(PosterUpscalePayload(limit=1))
    assert limited.result is not None and (limited.result.candidates, limited.result.upscaled) == (2, 1)


@pytest.mark.asyncio(loop_scope="function")
async def test_organized_library_poster_updated_unorganized_untouched(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_sr: list[Path]
) -> None:
    lib_id, root = await _setup(repo, tmp_path)
    await _film(repo, lib_id, root, "A-001", await _poster(resource_store, "p1", _SMALL), organized=True)
    await _film(repo, lib_id, root, "A-002", await _poster(resource_store, "p2", _SMALL), organized=False)

    result = await PosterUpscaleHandler(repo, resource_store, _cfg()).handle(PosterUpscalePayload())

    assert result.success and result.result is not None
    assert (result.result.upscaled, result.result.placed, result.result.place_failed) == (2, 1, 0)
    with Image.open(root / "S" / "A-001" / "poster.jpg") as img:
        assert img.size == _SR_SIZE
    assert not (root / "S" / "A-002" / "poster.jpg").exists()  # 未整理: 只更新资源


@pytest.mark.asyncio(loop_scope="function")
async def test_library_poster_update_is_recorded_in_outputs_manifest_with_owner(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_sr: list[Path]
) -> None:
    """库内海报被替换时, 成果清单记一行 poster, 归属是这部片 (番号、元数据、媒体文件)."""
    from amane.library.outputs import OutputQuery, OutputsStore, set_outputs

    store = OutputsStore(tmp_path / "_data" / "outputs.db")
    store.version_source = lambda: "test-version"
    previous = set_outputs(store)
    try:
        lib_id, root = await _setup(repo, tmp_path)
        await _film(repo, lib_id, root, "A-001", await _poster(resource_store, "p1", _SMALL), organized=True)
        await _film(repo, lib_id, root, "A-002", await _poster(resource_store, "p2", _SMALL), organized=False)
        result = await PosterUpscaleHandler(repo, resource_store, _cfg()).handle(PosterUpscalePayload())
        assert result.result is not None and result.result.placed == 1
        rows, _ = store.list_rows(OutputQuery(), limit=20)
        (row,) = [r for r in rows if r["kind"] == "poster"]
        assert row["path"] == str(root / "S" / "A-001" / "poster.jpg") and row["action"] in {"create", "replace"}
        assert row["number"] == "A-001" and row["metadata_id"] is not None and row["media_file_id"] is not None
        assert row["library_id"] == lib_id
    finally:
        set_outputs(previous)
        store.close()


@pytest.mark.asyncio(loop_scope="function")
async def test_library_poster_update_is_journaled_in_test_mode(
    repo: Repository,
    resource_store: ResourceStore,
    tmp_path: Path,
    fake_sr: list[Path],
    test_mode_journal: ChangeJournal,
) -> None:
    lib_id, root = await _setup(repo, tmp_path)
    await _film(repo, lib_id, root, "A-001", await _poster(resource_store, "p1", _SMALL))

    result = await PosterUpscaleHandler(repo, resource_store, _cfg()).handle(PosterUpscalePayload())

    assert result.result is not None and result.result.placed == 1
    assert test_mode_journal.effective_entries()  # 写盘经 fsops 记账, 可一键还原


class _FakeOllama:
    """替身 Ollama: ``models`` 是显存里的模型, ``None`` 表示不是 Ollama."""

    def __init__(self, models: list[str] | None) -> None:
        self.models = models
        self.unloaded: list[str] = []

    async def loaded_models(self) -> list[str] | None:
        return None if self.models is None else [m for m in self.models if m not in self.unloaded]

    async def unload(self, model: str) -> None:
        self.unloaded.append(model)


class _Clock:
    """可拨动的本机时钟; 替身超分每做一张拨快 ``step``."""

    def __init__(self, t0: datetime, step: timedelta = timedelta(0)) -> None:
        self.now, self.step = t0, step

    def __call__(self) -> datetime:
        return self.now


def _llm_cfg(enabled: bool = True) -> HotSettings:
    cfg = _cfg()
    cfg.llm.enabled = enabled
    cfg.llm.base_url = "http://127.0.0.1:11434/v1"
    return cfg


async def _many(repo: Repository, store: ResourceStore, tmp_path: Path, n: int) -> None:
    lib_id, root = await _setup(repo, tmp_path)
    for i in range(n):
        await _film(repo, lib_id, root, f"A-{i:03d}", await _poster(store, f"p{i}", _SMALL))


@pytest.mark.asyncio(loop_scope="function")
async def test_window_end_stops_after_current_and_next_run_continues(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _many(repo, resource_store, tmp_path, 5)
    t0 = datetime(2026, 12, 9, 2, 0).astimezone()
    clock = _Clock(t0, step=timedelta(hours=3))  # 每张 3 小时: 02:00 → 05:00 → 08:00

    async def run(inp: Path, out: Path, cfg: object, data_dir: Path, **kwargs: object) -> SrResult:
        clock.now += clock.step
        out.write_bytes(_jpeg(_SR_SIZE, "green"))
        return SrResult(success=True, output=out)

    monkeypatch.setattr(mod, "run_SR", run)
    handler = PosterUpscaleHandler(repo, resource_store, _cfg(), clock=clock)

    first = await handler.handle(PosterUpscalePayload(window_start="00:00", window_end="08:00"))
    clock.now = t0  # 次日 02:00 再开
    second = await handler.handle(PosterUpscalePayload(window_start="00:00", window_end="08:00"))

    assert first.result is not None
    assert (first.result.upscaled, first.result.remaining, first.result.stop_reason) == (2, 3, "deadline")
    assert second.result is not None
    assert (second.result.candidates, second.result.upscaled, second.result.stop_reason) == (3, 2, "deadline")
    assert second.result.remaining == 1  # 判定来自数据: 剩下的天然续做


@pytest.mark.asyncio(loop_scope="function")
async def test_absolute_deadline_and_earliest_wins(repo: Repository, resource_store: ResourceStore) -> None:
    t0 = datetime(2026, 12, 9, 2, 0).astimezone()
    handler = PosterUpscaleHandler(repo, resource_store, _cfg(), clock=_Clock(t0))

    assert handler._deadline(PosterUpscalePayload()) is None
    assert handler._deadline(PosterUpscalePayload(window_start="00:00", window_end="08:00")) == t0.replace(hour=8)
    assert handler._deadline(PosterUpscalePayload(window_start="00:00", window_end="01:00")) == (
        t0 + timedelta(days=1)
    ).replace(hour=1)
    early = t0 + timedelta(minutes=30)
    assert handler._deadline(PosterUpscalePayload(window_start="00:00", window_end="08:00", deadline=early)) == early
    with pytest.raises(ValueError, match="window_end"):
        PosterUpscalePayload(window_end="8am")


@pytest.mark.asyncio(loop_scope="function")
async def test_loaded_ollama_model_is_unloaded_when_no_translation_work(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_sr: list[Path]
) -> None:
    await _many(repo, resource_store, tmp_path, 2)
    ollama = _FakeOllama(["qwen3:14b"])
    handler = PosterUpscaleHandler(repo, resource_store, _llm_cfg(), ollama_factory=lambda url: ollama)

    result = await handler.handle(PosterUpscalePayload())

    assert result.result is not None and result.result.upscaled == 2
    assert ollama.unloaded == ["qwen3:14b"] and result.result.unloaded == ["qwen3:14b"]


@pytest.mark.asyncio(loop_scope="function")
async def test_waits_while_translation_task_queued_until_window_end(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_sr: list[Path]
) -> None:
    await _many(repo, resource_store, tmp_path, 1)
    await repo.create_task(TaskType.SCRAPE, ScrapePayload(number="A-000", media_file_id=1))  # 排队中的翻译类任务
    ollama = _FakeOllama(["m"])
    clock = _Clock(datetime(2026, 12, 9, 7, 0).astimezone())
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock.now += timedelta(minutes=30)  # 窗口 08:00 截止: 等两轮后到点

    handler = PosterUpscaleHandler(
        repo, resource_store, _llm_cfg(), ollama_factory=lambda url: ollama, clock=clock, sleep=sleep
    )

    waited = await handler.handle(PosterUpscalePayload(window_start="00:00", window_end="08:00"))
    no_window = await handler.handle(PosterUpscalePayload())

    assert waited.result is not None
    assert (waited.result.upscaled, waited.result.stop_reason) == (0, "deadline")
    assert sleeps == [60.0, 60.0] and ollama.unloaded == []  # 有翻译任务不卸载, 只等
    assert no_window.result is not None and no_window.result.stop_reason == "gpu_busy"  # 没给窗口不死等
    assert len(fake_sr) == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_continues_once_translation_work_clears(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_sr: list[Path]
) -> None:
    await _many(repo, resource_store, tmp_path, 1)
    ollama = _FakeOllama(["m"])
    answers = iter([True, False])
    clock = _Clock(datetime(2026, 12, 9, 2, 0).astimezone())

    async def sleep(seconds: float) -> None:
        clock.now += timedelta(seconds=seconds)

    handler = PosterUpscaleHandler(
        repo, resource_store, _llm_cfg(), ollama_factory=lambda url: ollama, clock=clock, sleep=sleep
    )

    async def busy() -> bool:
        return next(answers)

    handler._gate.translation_busy = busy  # type: ignore[method-assign]
    result = await handler.handle(PosterUpscalePayload(window_start="00:00", window_end="08:00"))

    assert result.result is not None and result.result.upscaled == 1
    assert ollama.unloaded == ["m"]


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("llm_enabled", "models"),
    [
        pytest.param(False, ["m"], id="翻译未启用"),
        pytest.param(True, None, id="不是 Ollama"),
        pytest.param(True, [], id="显存空"),
    ],
)
async def test_gpu_check_skipped(
    repo: Repository,
    resource_store: ResourceStore,
    tmp_path: Path,
    fake_sr: list[Path],
    llm_enabled: bool,
    models: list[str] | None,
) -> None:
    await _many(repo, resource_store, tmp_path, 1)
    ollama = _FakeOllama(models)
    handler = PosterUpscaleHandler(repo, resource_store, _llm_cfg(llm_enabled), ollama_factory=lambda url: ollama)

    result = await handler.handle(PosterUpscalePayload())

    assert result.result is not None and result.result.upscaled == 1
    assert ollama.unloaded == []


# --- 旧资源修复: 全部旧标记资源 (封面、海报、裁切) 取回原图, 随之重新裁切 ---


async def _mark_legacy(store: ResourceStore, url: str, data: bytes, *, scale: int = 2) -> None:
    """把资源文件写成放大后的字节并打上旧标记 (有 sr、没有成品路径)."""
    record = await store.get_by_url(url)
    assert record is not None
    store.full_path(record).write_bytes(data)
    async with AsyncSession(store._engine, expire_on_commit=False) as session:
        row = (await session.exec(select(Resource).where(Resource.url == url))).one()
        row.size, row.content_hash = len(data), ResourceStore._hash_file(store.full_path(record))
        row.meta = {**(row.meta or {}), "sr": {"preset": "x", "scale": scale}}
        session.add(row)
        await session.commit()


async def _thumb_with_crop(
    repo: Repository, store: ResourceStore, tmp_path: Path, *, crop_own_marker: bool, args: str = "0.7000"
) -> tuple[str, str]:
    """封面 (旧标记, 放大过) 与从它裁出的海报 (按放大后的封面裁的); 返回 (封面 locator, 海报内部 URL)."""
    lib_id, root = await _setup(repo, tmp_path)
    thumb = "https://s/t.jpg"
    assert await store.acquire(thumb, _Client()) is not None  # type: ignore[arg-type]
    await _mark_legacy(store, thumb, _jpeg(_SR_SIZE, "green"))
    big_crop = _jpeg((753, 1076), "green")

    async def producer(dest: Path) -> bool:
        dest.write_bytes(big_crop)
        return True

    crop = await store.acquire_derived(thumb, "crop", args, producer)
    assert crop is not None
    if crop_own_marker:
        await _mark_legacy(store, crop.url, big_crop)
    poster = f"/api/resources/{store.url_hash(crop.url)}"
    await _film(repo, lib_id, root, "A-001", poster, organized=False)
    return thumb, poster


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("crop_own_marker", [True, False], ids=["裁切自带旧标记", "裁切只是从放大封面裁的"])
async def test_legacy_thumb_restored_and_crop_rebuilt_from_original(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_sr: list[Path], crop_own_marker: bool
) -> None:
    thumb, _poster_url = await _thumb_with_crop(repo, resource_store, tmp_path, crop_own_marker=crop_own_marker)
    crop_url = derived_locator(thumb, "crop", "0.7000")
    before = await resource_store.get_by_url(crop_url)
    assert before is not None
    cfg, client = _cfg(), _Client()

    result = await PosterUpscaleHandler(repo, resource_store, cfg, web_client=client).handle(  # type: ignore[arg-type]
        PosterUpscalePayload()
    )

    assert result.result is not None
    # 封面只写回原图、清标记, 不超分; 裁切按原图重新裁, 然后作为海报正常超分.
    assert (result.result.repaired, result.result.recropped, result.result.upscaled) == (1, 1, 1)
    thumb_rec = await resource_store.get_by_url(thumb)
    assert thumb_rec is not None and "sr" not in thumb_rec.meta
    assert Image.open(resource_store.full_path(thumb_rec)).size == _SMALL
    after = await resource_store.get_by_url(crop_url)
    assert after is not None
    assert (after.url, after.file_path) == (before.url, before.file_path)  # 位置不变: 读取路径不会 404
    assert await resource_store.get_by_url_hash(resource_store.url_hash(after.url)) is not None
    assert after.content_hash != before.content_hash
    assert Image.open(resource_store.full_path(after)).size == (376, 538)  # 按 800x538 的原图裁
    assert resource_store.is_upscaled(after) and "sr_recrop" not in after.meta
    assert fake_sr == [resource_store.full_path(after)]  # 超分的是重新裁出来的原图, 封面没被超分


@pytest.mark.asyncio(loop_scope="function")
async def test_manual_crop_of_restored_thumb_is_not_rebuilt_and_noted(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_sr: list[Path]
) -> None:
    await _thumb_with_crop(repo, resource_store, tmp_path, crop_own_marker=False, args="10,20,300,400")

    result = await PosterUpscaleHandler(repo, resource_store, _cfg(), web_client=_Client()).handle(  # type: ignore[arg-type]
        PosterUpscalePayload()
    )

    assert result.result is not None and (result.result.repaired, result.result.recrop_failed) == (1, 1)
    assert any("手动裁切" in n for n in result.result.notes)


@pytest.mark.asyncio(loop_scope="function")
async def test_derived_legacy_without_restored_source_is_skipped(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_sr: list[Path]
) -> None:
    cfg = _cfg()
    await _legacy_overwritten(repo, resource_store, tmp_path, _Client(), cfg, remote=False)

    result = await PosterUpscaleHandler(repo, resource_store, cfg, web_client=_Client()).handle(  # type: ignore[arg-type]
        PosterUpscalePayload()
    )

    assert result.result is not None and (result.result.recropped, result.result.recrop_failed) == (0, 1)
    assert fake_sr == []


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("year", [2026, 2031])  # 只认处理器时钟, 与真实日期无关 (Q134)
async def test_failed_restore_backs_off_for_seven_days(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_sr: list[Path], year: int
) -> None:
    cfg = _cfg()
    await _legacy_overwritten(repo, resource_store, tmp_path, _Client(), cfg, remote=True)
    failing = _Client(placeholder=True)  # 确定性失败才退避
    now = datetime(year, 12, 9, 2, 0).astimezone()
    handler = PosterUpscaleHandler(repo, resource_store, cfg, web_client=failing, clock=lambda: now)  # type: ignore[arg-type]

    first = await handler.handle(PosterUpscalePayload())
    second = await handler.handle(PosterUpscalePayload())  # 退避期内不重试
    later = datetime(year, 12, 17, 2, 0).astimezone()
    handler_later = PosterUpscaleHandler(repo, resource_store, cfg, web_client=failing, clock=lambda: later)  # type: ignore[arg-type]
    third = await handler_later.handle(PosterUpscalePayload())

    assert first.result is not None and first.result.repair_failed == 1
    assert second.result is not None and (second.result.repair_backoff, second.result.repair_failed) == (1, 0)
    assert failing.downloads == 2  # 第一次与过了 7 天的那次
    assert third.result is not None and third.result.repair_failed == 1
    record = await resource_store.get_by_url("https://s/p.jpg")
    assert record is not None and record.meta["sr_restore_fail"]["count"] == 2


@pytest.mark.asyncio(loop_scope="function")
async def test_restore_write_back_failure_keeps_disk(
    repo: Repository,
    resource_store: ResourceStore,
    tmp_path: Path,
    fake_sr: list[Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from amane.media import resource_store as rs

    cfg = _cfg()
    await _legacy_overwritten(repo, resource_store, tmp_path, _Client(), cfg, remote=True)
    before = _snapshot(resource_store)

    async def boom(src: Path, dst: Path) -> None:
        raise PermissionError("locked")

    monkeypatch.setattr(rs, "_replace_with_retry", boom)
    result = await PosterUpscaleHandler(repo, resource_store, cfg, web_client=_Client()).handle(  # type: ignore[arg-type]
        PosterUpscalePayload()
    )

    assert result.result is not None and result.result.repair_failed == 1
    assert "写回原图失败" in result.result.notes[0]
    assert _snapshot(resource_store) == before
    record = await resource_store.get_by_url("https://s/p.jpg")
    assert record is not None and resource_store.has_legacy_marker(record)  # 记录仍是旧标记, 没有半截


@pytest.mark.asyncio(loop_scope="function")
async def test_one_item_crash_does_not_stop_the_batch(
    repo: Repository,
    resource_store: ResourceStore,
    tmp_path: Path,
    fake_sr: list[Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib_id, root = await _setup(repo, tmp_path)
    await _film(repo, lib_id, root, "A-001", await _poster(resource_store, "p1", _SMALL))
    await _film(repo, lib_id, root, "A-002", await _poster(resource_store, "p2", _SMALL))
    real = resource_store.upscale_in_place
    seen: list[str] = []

    async def flaky(resource: Resource, *args: object, **kwargs: object):
        seen.append(resource.url)
        if len(seen) == 1:
            raise RuntimeError("disk exploded")
        return await real(resource, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(resource_store, "upscale_in_place", flaky)
    result = await PosterUpscaleHandler(repo, resource_store, _cfg()).handle(PosterUpscalePayload())

    assert result.result is not None and (result.result.failed, result.result.upscaled) == (1, 1)
    assert "disk exploded" in result.result.notes[0]


# --- 时间窗口: window_start / 夏令时 ---


def _handler_at(repo: Repository, store: ResourceStore, when: datetime, **kw: object) -> PosterUpscaleHandler:
    return PosterUpscaleHandler(repo, store, _cfg(), clock=lambda: when, **kw)  # type: ignore[arg-type]


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("hour", "inside"),
    [(1, False), (2, True), (7, True), (8, False), (14, False)],
)
async def test_window_start_outside_window_stops_before_any_work(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_sr: list[Path], hour: int, inside: bool
) -> None:
    lib_id, root = await _setup(repo, tmp_path)
    await _film(repo, lib_id, root, "A-001", await _poster(resource_store, "p", _SMALL))
    handler = _handler_at(repo, resource_store, datetime(2026, 12, 9, hour, 30).astimezone())

    result = await handler.handle(PosterUpscalePayload(window_start="02:00", window_end="08:00"))

    assert result.success and result.result is not None
    assert (result.result.stop_reason is None, result.result.upscaled == 1) == (inside, inside)
    assert inside or result.result.stop_reason == "outside_window"
    assert len(fake_sr) == (1 if inside else 0)


@pytest.mark.asyncio(loop_scope="function")
async def test_window_stops_between_items_when_it_closes(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib_id, root = await _setup(repo, tmp_path)
    for i in range(3):
        await _film(repo, lib_id, root, f"A-{i:03d}", await _poster(resource_store, f"p{i}", _SMALL))
    clock = _Clock(datetime(2026, 12, 9, 7, 0).astimezone(), step=timedelta(minutes=40))

    async def run(inp: Path, out: Path, cfg: object, data_dir: Path, **kwargs: object) -> SrResult:
        clock.now += clock.step  # 07:40, 08:20
        out.write_bytes(_jpeg(_SR_SIZE, "green"))
        return SrResult(success=True, output=out)

    monkeypatch.setattr(mod, "run_SR", run)
    result = await PosterUpscaleHandler(repo, resource_store, _cfg(), clock=clock).handle(
        PosterUpscalePayload(window_start="02:00", window_end="08:00")
    )

    assert result.result is not None
    assert (result.result.upscaled, result.result.remaining, result.result.stop_reason) == (2, 1, "deadline")


def test_window_start_and_end_must_be_given_together() -> None:
    with pytest.raises(ValueError, match="成对"):
        PosterUpscalePayload(window_start="02:00")
    with pytest.raises(ValueError, match="成对"):
        PosterUpscalePayload(window_end="08:00")
    assert PosterUpscalePayload(window_start="22:00", window_end="06:00").window_start == "22:00"


@pytest.mark.asyncio(loop_scope="function")
async def test_overnight_window_and_dst_day_use_local_calendar(repo: Repository, resource_store: ResourceStore) -> None:
    from zoneinfo import ZoneInfo

    ny_tz = ZoneInfo("America/New_York")
    payload = PosterUpscalePayload(window_start="22:00", window_end="06:00")
    for hour, inside in ((23, True), (3, True), (6, False), (12, False), (22, True)):
        h = _handler_at(repo, resource_store, datetime(2026, 12, 9, hour, 0, tzinfo=ny_tz), tz=ny_tz)
        assert h._in_window(payload) is inside, hour
    # 2026-03-08 02:00 本机 EST 跳到 03:00 EDT: 08:00 截止是 EDT (UTC-4) = 12:00 UTC, 不是按开跑时偏移算出的 13:00 UTC.
    before = datetime(2026, 3, 8, 1, 30, tzinfo=ny_tz)
    dst = _handler_at(repo, resource_store, before, tz=ny_tz)
    end = dst._deadline(PosterUpscalePayload(window_start="01:00", window_end="08:00"))
    assert end is not None and end.astimezone(ZoneInfo("UTC")).hour == 12
    # 次日 (本机时间 08:00) 的下一个出现也按日期换算.
    after_close = _handler_at(repo, resource_store, datetime(2026, 3, 8, 9, 0, tzinfo=ny_tz), tz=ny_tz)
    nxt = after_close._deadline(PosterUpscalePayload(window_start="01:00", window_end="08:00"))
    assert nxt is not None and nxt.astimezone(ny_tz).day == 9 and nxt.astimezone(ny_tz).hour == 8


# --- 放图: 链接模板 / 库锁内复核 / 水印分辨率 / keep / 失败重试 / 回收批次 ---


@pytest.mark.asyncio(loop_scope="function")
async def test_library_with_link_template_is_not_touched(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_sr: list[Path]
) -> None:
    lib_id, root = await _setup(repo, tmp_path)
    await _film(repo, lib_id, root, "A-001", await _poster(resource_store, "p", _SMALL))
    await repo.update_library(lib_id, link_template="{studio}/{number}")

    result = await PosterUpscaleHandler(repo, resource_store, _cfg()).handle(PosterUpscalePayload())

    assert result.result is not None and (result.result.upscaled, result.result.placed) == (1, 0)
    assert (root / "S" / "A-001" / "poster.jpg").read_bytes() == b"old-poster"
    assert any("链接模板" in n for n in result.result.notes)


@pytest.mark.asyncio(loop_scope="function")
async def test_poster_swapped_during_upscale_is_not_placed(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib_id, root = await _setup(repo, tmp_path)
    media_id = await _film(repo, lib_id, root, "A-001", await _poster(resource_store, "p", _SMALL))
    other = await _poster(resource_store, "other", _SMALL)

    async def run(inp: Path, out: Path, cfg: object, data_dir: Path, **kwargs: object) -> SrResult:
        media = await repo.get_media_file(media_id)
        assert media is not None and media.metadata_id is not None
        await repo.update_metadata(media.metadata_id, poster_urls=[other])  # 超分期间影片换了海报
        out.write_bytes(_jpeg(_SR_SIZE, "green"))
        return SrResult(success=True, output=out)

    monkeypatch.setattr(mod, "run_SR", run)
    result = await PosterUpscaleHandler(repo, resource_store, _cfg()).handle(
        PosterUpscalePayload(media_file_ids=[media_id])
    )

    assert result.result is not None and (result.result.upscaled, result.result.placed) == (1, 0)
    assert (root / "S" / "A-001" / "poster.jpg").read_bytes() == b"old-poster"
    assert any("换成别的图" in n for n in result.result.notes)


@pytest.mark.asyncio(loop_scope="function")
async def test_watermark_uses_effective_definition(
    repo: Repository,
    resource_store: ResourceStore,
    tmp_path: Path,
    fake_sr: list[Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib_id, root = await _setup(repo, tmp_path)
    media_id = await _film(repo, lib_id, root, "A-001", await _poster(resource_store, "p", _SMALL))
    await repo.update_media_file(media_id, video_width=3840, video_height=2160)
    seen: list[object] = []
    real = mod._place_poster

    def spy(source: Path, target: Path, **kwargs: Any):
        seen.append(kwargs["file_info"].definition)
        return real(source, target, **kwargs)

    monkeypatch.setattr(mod, "_place_poster", spy)
    await PosterUpscaleHandler(repo, resource_store, _cfg()).handle(PosterUpscalePayload())

    media = await repo.get_media_file(media_id)
    assert media is not None and media.definition is not None
    assert seen == [media.definition]  # 取实测宽高换算的有效分辨率, 不是文件名里的


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("targets", "stamped"),
    [(None, True), ([WatermarkTarget.POSTER], True), ([WatermarkTarget.THUMB], False), ([], False)],
    ids=["default", "poster", "thumb_only", "none"],
)
async def test_upscaled_poster_stamped_as_poster_target(
    repo: Repository,
    resource_store: ResourceStore,
    tmp_path: Path,
    fake_sr: list[Path],
    monkeypatch: pytest.MonkeyPatch,
    targets: list[WatermarkTarget] | None,
    stamped: bool,
) -> None:
    """海报超分写出的海报按 POSTER 打角标: 默认与含 poster 时打, 只选 thumb 或空时不打."""
    lib_id, root = await _setup(repo, tmp_path)
    await _film(repo, lib_id, root, "A-001", await _poster(resource_store, "p", _SMALL))
    cfg = _cfg()
    cfg.watermark.enabled = True
    if targets is not None:
        cfg.watermark.targets = targets
    calls: list[Path] = []
    monkeypatch.setattr(
        "amane.handlers.file.LibraryImagePlacer._apply_watermark", lambda self, path: calls.append(path)
    )
    result = await PosterUpscaleHandler(repo, resource_store, cfg).handle(PosterUpscalePayload())
    assert result.result is not None and result.result.placed == 1
    assert bool(calls) is stamped


@pytest.mark.asyncio(loop_scope="function")
async def test_keep_existing_images_keeps_library_poster(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_sr: list[Path]
) -> None:
    lib_id, root = await _setup(repo, tmp_path)
    await _film(repo, lib_id, root, "A-001", await _poster(resource_store, "p", _SMALL))
    cfg = _cfg()
    cfg.scraping.keep_existing_images = True

    result = await PosterUpscaleHandler(repo, resource_store, cfg).handle(PosterUpscalePayload())

    assert result.result is not None and (result.result.upscaled, result.result.placed, result.result.place_kept) == (
        1,
        0,
        1,
    )
    assert (root / "S" / "A-001" / "poster.jpg").read_bytes() == b"old-poster"


@pytest.mark.asyncio(loop_scope="function")
async def test_failed_placement_is_retried_next_run_without_upscaling_again(
    repo: Repository,
    resource_store: ResourceStore,
    tmp_path: Path,
    fake_sr: list[Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib_id, root = await _setup(repo, tmp_path)
    await _film(repo, lib_id, root, "A-001", await _poster(resource_store, "p", _SMALL))
    real = mod._place_poster
    state = {"fail": True}

    def flaky(*args: Any, **kwargs: Any):
        if state["fail"]:
            raise OSError("share offline")
        return real(*args, **kwargs)

    monkeypatch.setattr(mod, "_place_poster", flaky)
    handler = PosterUpscaleHandler(repo, resource_store, _cfg())

    first = await handler.handle(PosterUpscalePayload())
    pending = await find_pending_posters(repo, resource_store, _cfg().sr)
    state["fail"] = False
    second = await handler.handle(PosterUpscalePayload())
    third = await handler.handle(PosterUpscalePayload())

    assert first.result is not None and (
        first.result.upscaled,
        first.result.place_failed,
        first.result.place_pending,
    ) == (1, 1, 1)
    assert [c.place_only for c in pending] == [True]  # 成品已有, 只差放图: 仍算待做
    assert second.result is not None and (second.result.upscaled, second.result.placed) == (0, 1)
    assert len(fake_sr) == 1  # 第二次没有重新超分
    assert third.result is not None and third.result.candidates == 0
    assert (root / "S" / "A-001" / "poster.jpg").read_bytes() != b"old-poster"


@pytest.mark.asyncio(loop_scope="function")
async def test_library_poster_goes_into_poster_upscale_trash_batch(
    repo: Repository,
    resource_store: ResourceStore,
    tmp_path: Path,
    fake_sr: list[Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from amane.library import TrashBatch, TrashBatchKind

    lib_id, root = await _setup(repo, tmp_path)
    await _film(repo, lib_id, root, "A-001", await _poster(resource_store, "p", _SMALL))
    kinds: list[TrashBatchKind] = []
    real = TrashBatch.start

    def spy(kind: TrashBatchKind, *a: object, **k: object):
        kinds.append(kind)
        return real(kind, *a, **k)  # type: ignore[arg-type]

    monkeypatch.setattr(mod.TrashBatch, "start", staticmethod(spy))
    await PosterUpscaleHandler(repo, resource_store, _cfg()).handle(PosterUpscalePayload())

    assert kinds == [TrashBatchKind.POSTER_UPSCALE] and TrashBatchKind.POSTER_UPSCALE.value == "poster_upscale"


@pytest.mark.asyncio(loop_scope="function")
async def test_gpu_busy_with_single_worker_stops_instead_of_waiting(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_sr: list[Path]
) -> None:
    await _many(repo, resource_store, tmp_path, 1)
    await repo.create_task(TaskType.SCRAPE, ScrapePayload(number="A-000", media_file_id=1))
    cfg = _llm_cfg()
    cfg.worker.concurrency = 1
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    handler = PosterUpscaleHandler(
        repo,
        resource_store,
        cfg,
        ollama_factory=lambda url: _FakeOllama(["m"]),
        sleep=sleep,
        clock=_Clock(datetime(2026, 12, 9, 3, 0).astimezone()),
    )

    result = await handler.handle(
        PosterUpscalePayload(window_start="00:00", window_end="08:00")
    )  # 给了窗口也不空占唯一的 worker

    assert result.result is not None and (result.result.stop_reason, result.result.upscaled) == ("gpu_busy", 0)
    assert sleeps == [] and result.result.remaining == 1


# --- Q148: 超分关着也取回原图; 写回前另存旧超分结果, 原图与超分结果各存一份 ---


@pytest.mark.asyncio(loop_scope="function")
async def test_disabled_sr_still_restores_originals_and_archives_legacy_product(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_sr: list[Path]
) -> None:
    client, cfg = _Client(), _cfg()
    await _legacy_overwritten(repo, resource_store, tmp_path, client, cfg, remote=True)
    cfg.sr.enabled = False

    result = await PosterUpscaleHandler(repo, resource_store, cfg, web_client=client).handle(  # type: ignore[arg-type]
        PosterUpscalePayload()
    )

    assert result.result is not None and result.result.enabled is False
    assert (result.result.legacy_total, result.result.repaired, result.result.repair_failed) == (1, 1, 0)
    assert result.success and result.error is None
    assert "已取回 1 张原图" in result.result.notes[-1]
    assert fake_sr == []  # 超分关着: 只取回原图, 不超分
    record = await resource_store.get_by_url("https://s/p.jpg")
    assert record is not None and "sr" not in record.meta
    assert resource_store.full_path(record).read_bytes() == _jpeg(_SMALL, "blue")  # 原图写回原位
    legacy = record.meta["sr_legacy"]
    archived = resource_store.sr_dir / legacy["file"]["path"]
    assert archived.read_bytes() == _jpeg(_SR_SIZE, "green")  # 旧超分结果另存一份
    assert legacy["params"]["scale"] == 2 and legacy["file"]["width"] == _SR_SIZE[0] and legacy["verified"] is True
    assert resource_store.served(record)[0] == resource_store.full_path(record)  # 另存的只留存, 不对外提供


@pytest.mark.asyncio(loop_scope="function")
async def test_archived_legacy_product_survives_orphan_purge_and_goes_with_record(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_sr: list[Path]
) -> None:
    client, cfg = _Client(), _cfg(enabled=False)
    await _legacy_overwritten(repo, resource_store, tmp_path, client, cfg, remote=True)
    await PosterUpscaleHandler(repo, resource_store, cfg, web_client=client).handle(  # type: ignore[arg-type]
        PosterUpscalePayload()
    )
    record = await resource_store.get_by_url("https://s/p.jpg")
    assert record is not None
    archived = resource_store.sr_dir / record.meta["sr_legacy"]["file"]["path"]

    assert await resource_store.purge_orphan_products(min_age_seconds=0) == (0, 0)
    assert archived.exists()

    await resource_store.invalidate("https://s/p.jpg")
    assert not archived.exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_restore_keeps_disk_when_archive_fails(
    repo: Repository,
    resource_store: ResourceStore,
    tmp_path: Path,
    fake_sr: list[Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, cfg = _Client(), _cfg(enabled=False)
    await _legacy_overwritten(repo, resource_store, tmp_path, client, cfg, remote=True)
    before = _snapshot(resource_store)

    def boom(*_a: object, **_k: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("amane.media.resource_store.shutil.copyfile", boom)
    result = await PosterUpscaleHandler(repo, resource_store, cfg, web_client=client).handle(  # type: ignore[arg-type]
        PosterUpscalePayload()
    )

    assert result.result is not None and (result.result.repaired, result.result.repair_failed) == (0, 1)
    assert "另存旧超分结果失败" in result.result.notes[0]
    assert _snapshot(resource_store) == before  # 没另存成功就不覆盖盘上那份
    record = await resource_store.get_by_url("https://s/p.jpg")
    assert record is not None and resource_store.has_legacy_marker(record)


@pytest.mark.asyncio(loop_scope="function")
async def test_unreferenced_purge_keeps_row_with_archived_legacy_product(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_sr: list[Path]
) -> None:
    client, cfg = _Client(), _cfg(enabled=False)
    await _legacy_overwritten(repo, resource_store, tmp_path, client, cfg, remote=True)
    await PosterUpscaleHandler(repo, resource_store, cfg, web_client=client).handle(  # type: ignore[arg-type]
        PosterUpscalePayload()
    )

    await resource_store.purge_unreferenced(set(), set())

    record = await resource_store.get_by_url("https://s/p.jpg")
    assert record is not None  # 带另存旧超分结果的行算有出处: 只删本机文件, 记录与另存那份保留
    assert record.meta["local"]["state"] == "offloaded"
    assert (resource_store.sr_dir / record.meta["sr_legacy"]["file"]["path"]).exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_unverified_legacy_bytes_are_archived_before_overwrite(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_sr: list[Path]
) -> None:
    client, cfg = _Client(), _cfg(enabled=False)
    await _legacy_overwritten(repo, resource_store, tmp_path, client, cfg, remote=True)
    record = await resource_store.get_by_url("https://s/p.jpg")
    assert record is not None
    odd = _jpeg(_SR_SIZE, "red")  # 盘上字节已与记录对不上
    resource_store.full_path(record).write_bytes(odd)

    await PosterUpscaleHandler(repo, resource_store, cfg, web_client=client).handle(  # type: ignore[arg-type]
        PosterUpscalePayload()
    )

    after = await resource_store.get_by_url("https://s/p.jpg")
    assert after is not None and after.meta["sr_legacy"]["verified"] is False
    assert (resource_store.sr_dir / after.meta["sr_legacy"]["file"]["path"]).read_bytes() == odd


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("path", ["restore", "rebuild"])
@pytest.mark.parametrize("registered", [True, False])
async def test_bytes_matching_neither_record_nor_backup_are_kept_before_overwrite(
    repo: Repository,
    resource_store: ResourceStore,
    tmp_path: Path,
    fake_sr: list[Path],
    path: str,
    registered: bool,
) -> None:
    """(fork) 已有另存件, 盘上那份和它、和记录、和要写上去的内容都不同: 覆盖前另存盘上那份, 已有那份不动."""
    url = "https://s/p.jpg"
    client, cfg = _Client(), _cfg(enabled=False)
    await _legacy_overwritten(repo, resource_store, tmp_path, client, cfg, remote=True)
    record = await resource_store.get_by_url(url)
    assert record is not None
    backup = resource_store._archive_legacy_product(record, resource_store.full_path(record), tmp_path / "nothing")[
        "sr_legacy"
    ]
    if registered:
        await resource_store.patch_meta(url, set_={"sr_legacy": backup})
    odd = _jpeg(_SR_SIZE, "black")
    resource_store.full_path(record).write_bytes(odd)

    if path == "rebuild":

        async def produce(tmp: Path) -> bool:
            tmp.write_bytes(_jpeg(_SMALL, "red"))
            return True

        assert await resource_store.rebuild_derived(url, produce) is None
    else:
        fresh = await resource_store.get_by_url(url)
        assert fresh is not None
        assert await resource_store.restore_original(fresh, client) is None  # type: ignore[arg-type]

    after = await resource_store.get_by_url(url)
    assert after is not None
    extra = resource_store.sr_dir / after.meta["sr_legacy_extra"]["file"]["path"]
    assert extra.read_bytes() == odd
    assert (resource_store.sr_dir / after.meta["sr_legacy"]["file"]["path"]).read_bytes() == _jpeg(_SR_SIZE, "green")
    assert await resource_store.purge_orphan_products(min_age_seconds=0) == (0, 0)  # 记录指着, 不当孤儿
    assert extra.exists()


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("case", ["extra_kept", "backup_gone"])
async def test_rerun_keeps_the_first_extra_and_survives_a_missing_backup(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_sr: list[Path], case: str
) -> None:
    """(fork) 重跑不把指向从先前另存的那份换走; 登记着的另存件文件没了也不报错, 盘上那份照样另存."""
    url = "https://s/p.jpg"
    await _legacy_overwritten(repo, resource_store, tmp_path, _Client(), _cfg(enabled=False), remote=True)
    record = await resource_store.get_by_url(url)
    assert record is not None
    disk = resource_store.full_path(record)
    archived = resource_store._archive_legacy_product(record, disk, tmp_path / "nothing")
    await resource_store.patch_meta(url, set_=archived)
    odd, later = _jpeg(_SR_SIZE, "black"), _jpeg(_SR_SIZE, "blue")
    disk.write_bytes(odd)
    record = await resource_store.get_by_url(url)
    assert record is not None

    if case == "extra_kept":
        await resource_store.patch_meta(url, set_=resource_store._archive_legacy_product(record, disk, tmp_path / "n"))
        disk.write_bytes(later)
        record = await resource_store.get_by_url(url)
        assert record is not None
        assert "sr_legacy_extra" not in resource_store._archive_legacy_product(record, disk, tmp_path / "n")
        assert (resource_store.sr_dir / record.meta["sr_legacy_extra"]["file"]["path"]).read_bytes() == odd
    else:
        (resource_store.sr_dir / archived["sr_legacy"]["file"]["path"]).unlink()
        kept = resource_store._archive_legacy_product(record, disk, tmp_path / "n")
        assert (resource_store.sr_dir / kept["sr_legacy_extra"]["file"]["path"]).read_bytes() == odd


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("path", ["restore", "rebuild"])
@pytest.mark.parametrize("registered", [True, False])
async def test_kill_between_replace_and_commit_keeps_the_legacy_product(
    repo: Repository,
    resource_store: ResourceStore,
    tmp_path: Path,
    fake_sr: list[Path],
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    registered: bool,
) -> None:
    """(fork) 原文件换上去之后、提交之前被杀, 重跑: 另存的仍是超分结果, 不被换上去的新内容盖掉.
    ``registered=False``: 旧代码留下的现场 (另存件在盘上、记录里没登记)."""
    url = "https://s/p.jpg"
    client, cfg = _Client(), _cfg(enabled=False)
    await _legacy_overwritten(repo, resource_store, tmp_path, client, cfg, remote=True)
    replaced = _jpeg(_SMALL, "blue" if path == "restore" else "red")

    async def produce(tmp: Path) -> bool:
        tmp.write_bytes(replaced)
        return True

    async def run() -> object:
        if path == "rebuild":
            return await resource_store.rebuild_derived(url, produce)
        record = await resource_store.get_by_url(url)
        assert record is not None
        return await resource_store.restore_original(record, client)  # type: ignore[arg-type]

    class Killed(BaseException):
        pass

    real = resource_store_module._replace_with_retry

    async def replace_then_die(source: Path, dest: Path) -> None:
        await real(source, dest)
        raise Killed

    with monkeypatch.context() as patch, pytest.raises(Killed):
        patch.setattr(resource_store_module, "_replace_with_retry", replace_then_die)
        await run()
    record = await resource_store.get_by_url(url)
    assert record is not None and resource_store.has_legacy_marker(record)  # 事务回滚了
    assert resource_store.full_path(record).read_bytes() == replaced
    if not registered:
        await resource_store.patch_meta(url, remove=["sr_legacy"])
    else:
        assert await resource_store.purge_orphan_products(min_age_seconds=0) == (0, 0)  # 有记录指着, 不当孤儿

    assert await run() is None

    record = await resource_store.get_by_url(url)
    assert record is not None and "sr" not in record.meta
    assert resource_store.full_path(record).read_bytes() == replaced
    archived = resource_store.sr_dir / record.meta["sr_legacy"]["file"]["path"]
    assert archived.read_bytes() == _jpeg(_SR_SIZE, "green")
    assert record.meta["sr_legacy"]["verified"] is True
