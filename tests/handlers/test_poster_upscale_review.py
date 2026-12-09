"""Q35 复核补修: 退避只对确定性失败、修复阶段熔断与范围、尺寸校验、只替换 amane 写出的库内海报、显存守卫口径等."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from PIL import Image

from amane.config import HotSettings
from amane.db.models import TaskType
from amane.handlers import PosterUpscaleHandler, PosterUpscalePayload
from amane.handlers import poster_upscale as mod
from amane.media import ResourceStore
from amane.media.resource_store import IMAGE_FETCH_EGRESS, IMAGE_FETCH_MAX_BYTES, META_PLACE_PENDING
from amane.sr.gpu_guard import GpuGate
from amane.sr.run import SrResult
from tests.handlers.test_poster_upscale import (
    _SMALL,
    _SR_SIZE,
    _cfg,
    _Client,
    _Clock,
    _FakeOllama,
    _film,
    _jpeg,
    _legacy_overwritten,
    _llm_cfg,
    _many,
    _mark_legacy,
    _poster,
    _setup,
    _thumb_with_crop,
)

if TYPE_CHECKING:
    from amane.db.repository import Repository


@pytest.fixture
def fake_sr(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    calls: list[Path] = []

    async def run(inp: Path, out: Path, cfg: object, data_dir: Path, **kwargs: object) -> SrResult:
        calls.append(inp)
        out.write_bytes(_jpeg(_SR_SIZE, "green"))
        return SrResult(success=True, output=out)

    monkeypatch.setattr(mod, "run_SR", run)
    return calls


# --- M4 显存守卫: 列出「不用 LLM」的类型, 其余在跑都算忙; 模型 60 秒内用过也算忙 ---


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("task_type", "busy"),
    [
        (TaskType.TAG_TRANSLATION_REPAIR, True),
        (TaskType.FACET_DEDUP, True),
        (TaskType.ACTOR_PUSH, True),
        (TaskType.REFRESH, True),  # 扫描时的 NFO 导入裁决会调 LLM
        (TaskType.SCRAPE, True),
        (TaskType.CLEANUP, False),
        (TaskType.UPSCALE, False),
        (TaskType.POSTER_UPSCALE, False),
    ],
)
async def test_gate_busy_for_every_llm_task_type(repo: Repository, task_type: TaskType, busy: bool) -> None:
    await repo.create_task(task_type, {})
    assert await GpuGate(HotSettings(), repo).translation_busy() is busy


class _UsedOllama(_FakeOllama):
    def __init__(self, models: list[str], expires: dict[str, datetime]) -> None:
        super().__init__(models)
        self.expires = expires


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("seconds_left", "unloaded"),
    [pytest.param(280, False, id="刚用过(离到期还有 280 秒)"), pytest.param(90, True, id="闲置一阵")],
)
async def test_recently_used_model_counts_as_busy(
    repo: Repository,
    resource_store: ResourceStore,
    tmp_path: Path,
    fake_sr: list[Path],
    seconds_left: int,
    unloaded: bool,
) -> None:
    await _many(repo, resource_store, tmp_path, 1)
    now = datetime(2026, 12, 9, 2, 0).astimezone()
    ollama = _UsedOllama(["m"], {"m": now + timedelta(seconds=seconds_left)})
    handler = PosterUpscaleHandler(
        repo, resource_store, _llm_cfg(), ollama_factory=lambda url: ollama, clock=_Clock(now)
    )

    result = await handler.handle(PosterUpscalePayload())

    assert result.result is not None
    if unloaded:
        assert (result.result.upscaled, ollama.unloaded) == (1, ["m"])
    else:
        assert (result.result.upscaled, result.result.stop_reason, ollama.unloaded) == (0, "gpu_busy", [])


def test_expiry_pushed_later_between_polls_counts_as_used(repo: Repository) -> None:
    now = datetime(2026, 12, 9, 2, 0).astimezone()
    gate = GpuGate(HotSettings(), repo, clock=_Clock(now))
    api = _UsedOllama(["m"], {"m": now + timedelta(seconds=3000)})  # 自定义 keep_alive: 单看剩余时间判断不出
    assert gate.recently_used(api, ["m"]) is False
    api.expires = {"m": now + timedelta(seconds=3030)}  # 第二次观察到期时刻被往后续了: 其间被用过
    assert gate.recently_used(api, ["m"]) is True


# --- M5 退避只对确定性失败; 修复阶段连续下载失败熔断 ---


@pytest.mark.asyncio(loop_scope="function")
async def test_transient_download_failure_is_not_backed_off(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_sr: list[Path]
) -> None:
    cfg = _cfg()
    await _legacy_overwritten(repo, resource_store, tmp_path, _Client(), cfg, remote=True)
    failing = _Client(ok=False)
    handler = PosterUpscaleHandler(repo, resource_store, cfg, web_client=failing)  # type: ignore[arg-type]

    first = await handler.handle(PosterUpscalePayload())
    second = await handler.handle(PosterUpscalePayload())

    assert first.result is not None and second.result is not None
    assert (first.result.repair_failed, second.result.repair_failed, second.result.repair_backoff) == (1, 1, 0)
    assert failing.downloads == 2
    record = await resource_store.get_by_url("https://s/p.jpg")
    assert record is not None and "sr_restore_fail" not in record.meta


@pytest.mark.asyncio(loop_scope="function")
async def test_http_404_is_deterministic_and_backed_off(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_sr: list[Path]
) -> None:
    cfg = _cfg()
    await _legacy_overwritten(repo, resource_store, tmp_path, _Client(), cfg, remote=True)
    gone = _Client(status=404)
    handler = PosterUpscaleHandler(repo, resource_store, cfg, web_client=gone)  # type: ignore[arg-type]

    await handler.handle(PosterUpscalePayload())
    second = await handler.handle(PosterUpscalePayload())

    assert gone.downloads == 1 and second.result is not None and second.result.repair_backoff == 1
    record = await resource_store.get_by_url("https://s/p.jpg")
    assert record is not None and record.meta["sr_restore_fail"]["count"] == 1


async def _many_legacy(
    repo: Repository, store: ResourceStore, tmp_path: Path, n: int, *, libraries: int = 1
) -> list[int]:
    """n 张旧标记的远端海报 (各一部影片), 轮流放在 ``libraries`` 个库里; 返回库 id."""
    lib_ids: list[int] = []
    for k in range(libraries):
        library = await repo.create_library(name=f"lib{k}", path=str(tmp_path / f"lib{k}"))
        assert library.id is not None
        lib_ids.append(library.id)
    for i in range(n):
        url = f"https://s/{i}.jpg"
        assert await store.acquire(url, _Client()) is not None  # type: ignore[arg-type]
        await _mark_legacy(store, url, _jpeg(_SR_SIZE, "green"))
        k = i % libraries
        await _film(repo, lib_ids[k], tmp_path / f"lib{k}", f"A-{i:03d}", url, organized=False)
    return lib_ids


@pytest.mark.asyncio(loop_scope="function")
async def test_ten_consecutive_download_failures_trip_the_breaker(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_sr: list[Path]
) -> None:
    await _many_legacy(repo, resource_store, tmp_path, 14)
    down = _Client(ok=False)

    result = await PosterUpscaleHandler(repo, resource_store, _cfg(), web_client=down).handle(  # type: ignore[arg-type]
        PosterUpscalePayload()
    )

    assert result.result is not None
    assert (result.result.stop_reason, result.result.repair_failed, down.downloads) == ("repair_aborted", 10, 10)
    assert fake_sr == []


@pytest.mark.asyncio(loop_scope="function")
async def test_success_or_deterministic_failure_resets_the_breaker_count(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_sr: list[Path]
) -> None:
    await _many_legacy(repo, resource_store, tmp_path, 12)

    class Flaky(_Client):
        async def download(self, url: str, dest: Path, **kwargs: object) -> bool:
            self.ok = int(url.split("/")[-1].split(".")[0]) % 6 != 5  # 每 6 个里坏 1 个: 永远不会连续 10 个
            return await super().download(url, dest, **kwargs)

    result = await PosterUpscaleHandler(repo, resource_store, _cfg(), web_client=Flaky()).handle(  # type: ignore[arg-type]
        PosterUpscalePayload()
    )

    assert result.result is not None and result.result.stop_reason is None
    assert (result.result.repaired, result.result.repair_failed) == (10, 2)


# --- L4 修复阶段的范围 / limit / 进度 ---


@pytest.mark.asyncio(loop_scope="function")
async def test_repair_follows_payload_scope(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_sr: list[Path]
) -> None:
    lib_a, _lib_b = await _many_legacy(repo, resource_store, tmp_path, 4, libraries=2)
    client = _Client()

    result = await PosterUpscaleHandler(repo, resource_store, _cfg(), web_client=client).handle(  # type: ignore[arg-type]
        PosterUpscalePayload(library_id=lib_a)
    )

    assert result.result is not None
    assert (result.result.legacy_total, result.result.repaired, client.downloads) == (2, 2, 2)  # 只修 lib_a 的 2 张
    others = [await resource_store.get_by_url(f"https://s/{i}.jpg") for i in (1, 3)]
    assert all(r is not None and resource_store.has_legacy_marker(r) for r in others)


@pytest.mark.asyncio(loop_scope="function")
async def test_limit_also_bounds_repair_and_progress_is_reported(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_sr: list[Path]
) -> None:
    await _many_legacy(repo, resource_store, tmp_path, 3)
    client = _Client()
    handler = PosterUpscaleHandler(repo, resource_store, _cfg(), web_client=client)  # type: ignore[arg-type]
    seen: list[str | None] = []

    async def spy(current: int, total: int, label: str | None = None) -> None:
        seen.append(label)

    handler.report_progress = spy  # type: ignore[method-assign]

    result = await handler.handle(PosterUpscalePayload(limit=2))

    assert result.result is not None
    assert (result.result.repaired, client.downloads, result.result.upscaled) == (2, 2, 0)  # 预算用在修复上
    assert any(label and label.startswith("repair") for label in seen)


# --- L6 手动裁切: 记「无法重建」, 以后不再重试、不重复备注 ---


@pytest.mark.asyncio(loop_scope="function")
async def test_manual_crop_marked_unrebuildable_and_not_noted_again(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_sr: list[Path]
) -> None:
    thumb, _poster_url = await _thumb_with_crop(
        repo, resource_store, tmp_path, crop_own_marker=True, args="10,20,300,400"
    )
    handler = PosterUpscaleHandler(repo, resource_store, _cfg(), web_client=_Client())  # type: ignore[arg-type]

    first = await handler.handle(PosterUpscalePayload())
    second = await handler.handle(PosterUpscalePayload())

    assert first.result is not None and second.result is not None
    assert first.result.recrop_failed == 1 and any("手动裁切" in n for n in first.result.notes)
    assert second.result.recrop_failed == 0 and not any("手动裁切" in n for n in second.result.notes)
    from amane.media import derived_locator

    crop = await resource_store.get_by_url(derived_locator(thumb, "crop", "10,20,300,400"))
    assert crop is not None and "手动裁切" in crop.meta["sr_recrop_failed"]


# --- L1 尺寸校验 / L8 下载沿用图片代理的出口检查与大小上限 ---


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("size", "ok"),
    [
        pytest.param((1000, 672), True, id="比例一致且更大"),
        pytest.param((800, 538), True, id="恰好是期望尺寸"),
        pytest.param((700, 470), False, id="比期望小"),
        pytest.param((800, 800), False, id="长宽比不同"),
    ],
)
async def test_restore_size_check_is_aspect_and_not_smaller(
    repo: Repository,
    resource_store: ResourceStore,
    tmp_path: Path,
    fake_sr: list[Path],
    size: tuple[int, int],
    ok: bool,
) -> None:
    cfg = _cfg()
    await _legacy_overwritten(repo, resource_store, tmp_path, _Client(), cfg, remote=True)

    result = await PosterUpscaleHandler(repo, resource_store, cfg, web_client=_Client(size=size)).handle(  # type: ignore[arg-type]
        PosterUpscalePayload()
    )

    assert result.result is not None and result.result.repaired == (1 if ok else 0)


@pytest.mark.asyncio(loop_scope="function")
async def test_no_expected_size_when_disk_bytes_do_not_match_record(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_sr: list[Path]
) -> None:
    cfg = _cfg()
    await _legacy_overwritten(repo, resource_store, tmp_path, _Client(), cfg, remote=True)
    record = await resource_store.get_by_url("https://s/p.jpg")
    assert record is not None
    resource_store.full_path(record).write_bytes(_jpeg((123, 45), "red"))  # 盘上字节与记录对不上

    result = await PosterUpscaleHandler(repo, resource_store, cfg, web_client=_Client(size=(500, 300))).handle(  # type: ignore[arg-type]
        PosterUpscalePayload()
    )

    assert result.result is not None and result.result.repaired == 1  # 不按倍率硬推期望尺寸


@pytest.mark.asyncio(loop_scope="function")
async def test_restore_uses_image_proxy_egress_and_size_cap(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_sr: list[Path]
) -> None:
    cfg, client = _cfg(), _Client()
    await _legacy_overwritten(repo, resource_store, tmp_path, client, cfg, remote=True)

    await PosterUpscaleHandler(repo, resource_store, cfg, web_client=client).handle(PosterUpscalePayload())  # type: ignore[arg-type]

    assert client.kwargs[-1]["egress"] is IMAGE_FETCH_EGRESS
    assert client.kwargs[-1]["max_bytes"] == IMAGE_FETCH_MAX_BYTES


# --- L3 确实要做才过显存守卫 ---


@pytest.mark.asyncio(loop_scope="function")
async def test_gate_not_consulted_when_poster_no_longer_needs_upscaling(
    repo: Repository,
    resource_store: ResourceStore,
    tmp_path: Path,
    fake_sr: list[Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _many(repo, resource_store, tmp_path, 1)
    handler = PosterUpscaleHandler(repo, resource_store, _llm_cfg(), ollama_factory=lambda url: _FakeOllama(["m"]))
    assert (await handler.handle(PosterUpscalePayload())).result.upscaled == 1  # type: ignore[union-attr]
    stale = await mod.find_pending_posters(repo, resource_store, _cfg().sr, force=False)
    assert stale == []
    # 判定快照过期: 候选里还留着已经做完的那张
    done = await resource_store.get_by_url(next(iter([r.url for r in await resource_store.list_all()])))
    assert done is not None
    calls: list[int] = []

    async def stale_candidates(*args: object, **kwargs: object) -> list[mod.PosterCandidate]:
        return [mod.PosterCandidate(done, resource_store.full_path(done))]

    async def spy_wait(deadline: object, unloaded: list[str]) -> None:
        calls.append(1)

    monkeypatch.setattr(mod, "find_pending_posters", stale_candidates)
    handler._gate.wait = spy_wait  # type: ignore[method-assign]

    result = await handler.handle(PosterUpscalePayload())

    assert result.result is not None and (result.result.skipped, result.result.upscaled) == (1, 0)
    assert calls == []


# --- L5 放图成功一律清「待放图」; M6 只替换有整理记录的库内海报 ---


@pytest.mark.asyncio(loop_scope="function")
async def test_successful_placement_clears_pending_flag_on_a_fresh_candidate(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_sr: list[Path]
) -> None:
    lib_id, root = await _setup(repo, tmp_path)
    url = await _poster(resource_store, "p", _SMALL)
    await _film(repo, lib_id, root, "A-001", url)
    from amane.media import derived_locator

    locator = derived_locator("https://s/p.jpg", "crop", "0.7")
    await resource_store.patch_meta(locator, set_={META_PLACE_PENDING: True})  # 残留的旧标记 (没有成品, 仍要超分)

    result = await PosterUpscaleHandler(repo, resource_store, _cfg()).handle(PosterUpscalePayload())

    assert result.result is not None and (result.result.upscaled, result.result.placed) == (1, 1)
    record = await resource_store.get_by_url(locator)
    assert record is not None and META_PLACE_PENDING not in record.meta


@pytest.mark.asyncio(loop_scope="function")
async def test_library_poster_not_written_by_amane_is_left_alone(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_sr: list[Path]
) -> None:
    lib_id, root = await _setup(repo, tmp_path)
    await _film(repo, lib_id, root, "A-001", await _poster(resource_store, "p1", _SMALL), amane_wrote=False)
    await _film(repo, lib_id, root, "A-002", await _poster(resource_store, "p2", _SMALL), amane_wrote=True)

    result = await PosterUpscaleHandler(repo, resource_store, _cfg()).handle(PosterUpscalePayload())

    assert result.result is not None and (result.result.upscaled, result.result.placed) == (2, 1)
    assert (root / "S" / "A-001" / "poster.jpg").read_bytes() == b"old-poster"  # 没有整理记录: 不碰
    assert any("未经 amane 整理, 库内海报不动" in n for n in result.result.notes)
    with Image.open(root / "S" / "A-002" / "poster.jpg") as img:
        assert img.size == _SR_SIZE
