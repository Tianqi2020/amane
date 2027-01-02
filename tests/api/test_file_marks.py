"""POST /media/batch/update-file-marks: 重新检测文件相位, 就地更新 NFO 标签与 poster / thumb 角标水印."""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio
from PIL import Image, ImageChops

from amane.api.models import FileMarksImageCounts, FileMarksNfoCounts
from amane.config import HotSettings, WatermarkConfig
from amane.enums import WatermarkCorner, WatermarkKind, WatermarkTarget
from amane.handlers import LibraryTaskLocks, TestModeUndoHandler, TestModeUndoPayload, file_marks
from amane.handlers.file_marks import FileMarksImageOutcome, _ImageOutcome, _ImageReport, summarize_images
from amane.library import TRASH_DIRNAME
from amane.library.journal import ChangeJournal, set_journal
from amane.library.rules import UNDO_DIRNAME
from amane.media import apply_cover_watermarks
from amane.media.watermarks import user_watermark_dir
from amane.parsing import ContentType, Mosaic, VideoSize, shows_uncensored
from amane.sources.resource_context import current_context
from tests.api.conftest import make_app
from tests.helpers import tree_snapshot

if TYPE_CHECKING:
    from collections.abc import Callable

    from fastapi import FastAPI
    from httpx2 import AsyncClient

    from amane.app.runtime import AppRuntime
    from amane.db.repository import Repository

THUMB_URL = "https://s/ABC-123/thumb.jpg"
POSTER_URL = "https://s/ABC-123/poster.jpg"
OLD = b"old-mdcx-image"
ZH_SRT = "1\n00:00:01,000 --> 00:00:03,000\n今天的天气真不错,我们一起去公园散步吧。\n\n2\n00:00:04,000 --> 00:00:06,000\n好的,我马上就来,请你稍等一下。\n"
JA_SRT = "1\n00:00:01,000 --> 00:00:03,000\n今日は天気がいいから、公園へ散歩に行きましょう。\n\n2\n00:00:04,000 --> 00:00:06,000\nはい、すぐに行きますので、少し待ってください。\n"
ZH_JA_SRT = "1\n00:00:01,000 --> 00:00:03,000\n今天的天气真不错,我们一起去公园散步吧。\n今日は天気がいいから、公園へ散歩に行きましょう。\n\n2\n00:00:04,000 --> 00:00:06,000\n好的,我马上就来,请你稍等一下。\nはい、すぐに行きますので、少し待ってください。\n"
# 中日双语: 中文行占对白行一半 (>= ZH_LINE_SHARE_CHINESE), 判中文; 重复几遍让样例像一份真字幕.
ZH_JA_SRT = ZH_JA_SRT * 6
NFO = "<movie>\n  <title>T</title>\n</movie>\n"


class FakeClient:
    """下载写出纯色图: thumb 为蓝色横图, poster 为绿色竖图; 记录下载次数."""

    def __init__(self) -> None:
        self.downloads: list[str] = []

    async def download(self, url: str, dest: Path, **kwargs: object) -> bool:
        self.downloads.append(url)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if "poster" in url:
            Image.new("RGB", (379, 538), "green").save(dest)
        else:
            Image.new("RGB", (800, 538), "blue").save(dest)
        return True

    async def close(self) -> None:
        """应用退出时会关闭 web_client."""


@pytest.fixture
def app(tmp_path: Path) -> FastAPI:
    """水印总开关打开的应用 (默认关闭会让图片整段跳过)."""
    hot = HotSettings(watermark=WatermarkConfig(enabled=True, targets=list(WatermarkTarget)))
    return make_app(hot, tmp_path / "data", tmp_path / "logs", tmp_path / "files")


@pytest.fixture
def runtime(app: FastAPI, client: AsyncClient) -> AppRuntime:
    return app.state.runtime


@pytest.fixture
def fake_client(runtime: AppRuntime) -> FakeClient:
    client = FakeClient()
    runtime.web_client = client  # pyright: ignore[reportAttributeAccessIssue]
    return client


@pytest.fixture
def probe(monkeypatch: pytest.MonkeyPatch) -> dict[str, VideoSize]:
    """文件名 → 视频实测大小; 没有登记的文件读不出 (与假视频文件的真实行为一致)."""
    sizes: dict[str, VideoSize] = {}

    async def fake_probe(path: Path) -> VideoSize | None:
        return sizes.get(path.name)

    monkeypatch.setattr("amane.handlers._common.probe_video_size", fake_probe)
    return sizes


@dataclass
class Case:
    """一个已整理好的视频: 库、目录与现有产物 (图片是别的工具写的旧图)."""

    media_id: int
    library_id: int
    library_root: Path
    folder: Path
    video: Path

    @property
    def thumb(self) -> Path:
        return self.folder / "thumb.jpg"

    @property
    def poster(self) -> Path:
        return self.folder / "poster.jpg"

    @property
    def nfo(self) -> Path:
        return self.video.with_suffix(".nfo")


@pytest_asyncio.fixture
async def make_case(
    seed_library: Repository, safe_path: Path, fake_client: FakeClient, probe: dict[str, VideoSize]
) -> Callable[..., Any]:
    counter = 0

    async def make(
        video_name: str = "ABC-123.mp4",
        *,
        thumb_urls: list[str] | None = None,
        poster_urls: list[str] | None = None,
        tags: list[str] | None = None,
        content_type: ContentType = ContentType.CENSORED,
        bound: bool = True,
        nfo: bool = True,
        video: bool = True,
        **library: Any,
    ) -> Case:
        nonlocal counter
        counter += 1
        root = safe_path / f"lib{counter}"
        folder = root / "ABC-123"
        folder.mkdir(parents=True)
        lib = await seed_library.create_library(name=f"lib{counter}", path=str(root), **library)
        assert lib.id is not None
        video_path = folder / video_name
        if video:
            video_path.write_bytes(b"video")
        if nfo:
            video_path.with_suffix(".nfo").write_text(NFO, encoding="utf-8")
        for name in ("thumb.jpg", "poster.jpg", "fanart.jpg", "trailer.mp4"):
            (folder / name).write_bytes(OLD)
        (folder / "extrafanart").mkdir()
        (folder / "extrafanart" / "1.jpg").write_bytes(OLD + b"-extra")
        metadata_id: int | None = None
        if bound:
            metadata = await seed_library.upsert_metadata(
                number=f"ABC-{counter}23",
                content_type=content_type,
                thumb_urls=[THUMB_URL] if thumb_urls is None else thumb_urls,
                poster_urls=[] if poster_urls is None else poster_urls,
                tags=tags or [],
            )
            metadata_id = metadata.id
        # 视频名带 -C / -UC 的用例代表「同目录有中文外挂字幕」: 文件名标记本身不再产生中字.
        zh_subtitle = re.search(r"-U?C(?![A-Za-z0-9])", video_name) is not None
        if zh_subtitle:
            video_path.with_suffix(".srt").write_text(ZH_SRT, encoding="utf-8")
        media = await seed_library.create_media_file(
            library_id=lib.id, path=str(video_path), metadata_id=metadata_id, has_external_subtitle=zh_subtitle
        )
        assert media.id is not None
        return Case(media.id, lib.id, root, folder, video_path)

    return make


def _snapshot(folder: Path) -> dict[str, tuple[bytes, int]]:
    """内容与 mtime; 不含 NFO 备份 (.nfo.bak, 补丁 NFO 前按「只备份一次」留下的原件)."""
    return {
        p.relative_to(folder).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns)
        for p in folder.rglob("*")
        if p.is_file() and p.suffix != ".bak"
    }


async def _expected(
    runtime: AppRuntime,
    source_url: str,
    tmp: Path,
    *,
    subtitle: bool = False,
    mosaic: Mosaic | None = None,
    definition: str | None = None,
    content_type: ContentType = ContentType.CENSORED,
) -> bytes:
    """用 Resource 里的无水印原图, 按期望相位直接打水印得到的字节."""
    hot = runtime.config.hot
    original = await runtime.resource_store.resolve(source_url)
    assert original is not None, "Resource 里没有源图"
    work = tmp / "expected" / f"{abs(hash((source_url, subtitle, mosaic, definition, content_type)))}.jpg"
    work.parent.mkdir(exist_ok=True)
    shutil.copyfile(original, work)
    apply_cover_watermarks(
        work,
        has_subtitle=subtitle,
        uncensored=shows_uncensored(mosaic, content_type),
        mosaic=mosaic,
        definition=definition,
        jpeg_quality=hot.scraping.jpeg_quality,
        watermark_dir=user_watermark_dir(runtime.config.cold.data_dir),
        scale=hot.watermark.scale,
        corners=hot.watermark.corners,
    )
    return work.read_bytes()


async def _run(client: AsyncClient, *ids: int) -> dict[str, Any]:
    resp = await client.post("media/batch/update-file-marks", json={"ids": list(ids)})
    assert resp.status_code == 200, resp.text
    return resp.json()


# ---------------------------------------------------------------- 汇总规则


@pytest.mark.parametrize(
    ("outcomes", "expected"),
    [
        (["written", "unchanged"], FileMarksImageOutcome.UPDATED),
        (["unchanged", "unchanged"], FileMarksImageOutcome.UNCHANGED),
        (["unchanged", "no_source"], FileMarksImageOutcome.UNCHANGED),
        (["written", "no_source"], FileMarksImageOutcome.UPDATED),
        (["no_source", "no_source"], FileMarksImageOutcome.SKIPPED_NO_SOURCE),
        (["no_target", "no_target"], FileMarksImageOutcome.SKIPPED_NO_TARGET),
        (["no_target", "no_source"], FileMarksImageOutcome.SKIPPED_NO_SOURCE),
        (["no_target", "unchanged"], FileMarksImageOutcome.UNCHANGED),
        (["no_target", "written"], FileMarksImageOutcome.UPDATED),
        (["written", "failed"], FileMarksImageOutcome.FAILED),
        (["no_source", "failed"], FileMarksImageOutcome.FAILED),
    ],
)
def test_summarize_images(outcomes: list[str], expected: FileMarksImageOutcome) -> None:
    reports = [_ImageReport(outcome=_ImageOutcome(o)) for o in outcomes]
    assert summarize_images(reports) is expected


# ---------------------------------------------------------------- 只动 poster / thumb


@pytest.mark.asyncio(loop_scope="function")
async def test_only_poster_and_thumb_change(
    client: AsyncClient, runtime: AppRuntime, make_case: Callable[..., Any], tmp_path: Path, seed_library: Repository
) -> None:
    """fanart、剧照、预告片的字节与 mtime 不变; 视频与 NFO 文件名不变, MediaFile.path 不变."""
    case = await make_case("ABC-123-C.mp4", poster_urls=[POSTER_URL])
    before = _snapshot(case.folder)

    body = await _run(client, case.media_id)

    after = _snapshot(case.folder)
    assert set(after) == set(before)  # 文件名都没变, 也没有新文件
    for name in ("fanart.jpg", "trailer.mp4", "extrafanart/1.jpg", "ABC-123-C.mp4"):
        assert after[name] == before[name], name
    assert after["thumb.jpg"][0] == await _expected(runtime, THUMB_URL, tmp_path, subtitle=True)
    assert after["poster.jpg"][0] == await _expected(runtime, POSTER_URL, tmp_path, subtitle=True)
    (item,) = body["results"]
    assert item["images"] == "updated"
    assert (await seed_library.get_media_file(case.media_id)).path == str(case.video)  # type: ignore[union-attr]
    # 旧图原样进了回收批次, 不在库内旧图上叠加水印.
    trashed = {p.name: p.read_bytes() for p in (case.library_root / TRASH_DIRNAME).rglob("*.jpg")}
    assert trashed == {"thumb.jpg": OLD, "poster.jpg": OLD}


@pytest.mark.asyncio(loop_scope="function")
async def test_source_images_are_fetched_inside_a_resource_context(
    client: AsyncClient, make_case: Callable[..., Any], monkeypatch: pytest.MonkeyPatch, seed_library: Repository
) -> None:
    """第 2 轮建议 6: 更新角标补取源图 (``acquire_first_local``) 也带 resource_context (对象 / metadata_id / 站键), 下载记录才有归属."""
    case = await make_case("ABC-123-C.mp4", poster_urls=[POSTER_URL])
    seen: list[tuple[list[str], Any]] = []
    real = file_marks.acquire_first_local

    async def spy(urls: list[str], *args: Any, **kwargs: Any) -> Any:
        seen.append((urls, current_context()))
        return await real(urls, *args, **kwargs)

    monkeypatch.setattr(file_marks, "acquire_first_local", spy)
    await _run(client, case.media_id)
    assert {tuple(urls) for urls, _ in seen} == {(POSTER_URL,), (THUMB_URL,)}
    media = await seed_library.get_media_file(case.media_id)
    assert media is not None and media.metadata_id is not None
    for _, ctx in seen:
        assert ctx is not None and ctx.subject_kind == "movie" and ctx.subject_key == "ABC-123"
        assert ctx.metadata_id == media.metadata_id


# ---------------------------------------------------------------- 角标随相位增减


PHASE_CASES: list[tuple[str, dict[str, Any], str, dict[str, Any]]] = [
    ("plain", {}, "ABC-123.mp4", {}),
    ("subtitle-in-name", {}, "ABC-123-C.mp4", {"subtitle": True}),
    ("cracked", {}, "ABC-123-U.mp4", {"mosaic": Mosaic.CRACKED}),
    ("leaked", {}, "ABC-123-流出.mp4", {"mosaic": Mosaic.LEAKED}),
    ("uncensored-name-on-censored", {}, "ABC-123-无码.mp4", {"mosaic": Mosaic.CRACKED}),
    ("uncensored-cracked-subtitle", {}, "ABC-123-UC.mp4", {"mosaic": Mosaic.CRACKED, "subtitle": True}),
    ("definition-from-name", {}, "ABC-123-1080p.mp4", {"definition": "1080p"}),
    ("uncensored-content", {"content_type": ContentType.UNCENSORED}, "ABC-123.mp4", {}),
]


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(("name", "kwargs", "video_name", "expect"), PHASE_CASES, ids=[c[0] for c in PHASE_CASES])
async def test_watermark_follows_file_phase(
    client: AsyncClient,
    runtime: AppRuntime,
    make_case: Callable[..., Any],
    tmp_path: Path,
    name: str,
    kwargs: dict[str, Any],
    video_name: str,
    expect: dict[str, Any],
) -> None:
    case = await make_case(video_name, **kwargs)
    await _run(client, case.media_id)
    expected = await _expected(
        runtime, THUMB_URL, tmp_path, content_type=kwargs.get("content_type", ContentType.CENSORED), **expect
    )
    assert case.thumb.read_bytes() == expected
    plain = await _expected(runtime, THUMB_URL, tmp_path)
    assert (expected != plain) is (name != "plain")  # 有标记的和无标记的产物确实不同


@pytest.mark.asyncio(loop_scope="function")
async def test_watermark_uses_the_stored_version_when_the_name_has_no_mark(
    client: AsyncClient,
    runtime: AppRuntime,
    make_case: Callable[..., Any],
    tmp_path: Path,
    seed_library: Repository,
) -> None:
    """(fork) 整理改名后文件名不带版本标记: 重写角标按库里记的版本打, 不丢."""
    case = await make_case("ABC-123.mp4")
    await seed_library.update_media_file(case.media_id, mosaic=Mosaic.CRACKED)

    await _run(client, case.media_id)

    assert case.thumb.read_bytes() == await _expected(runtime, THUMB_URL, tmp_path, mosaic=Mosaic.CRACKED)


@pytest.mark.asyncio(loop_scope="function")
async def test_targets_remove_thumb_watermark(
    client: AsyncClient, runtime: AppRuntime, make_case: Callable[..., Any], tmp_path: Path
) -> None:
    """targets 含封面时 thumb 带角标; 改成只打海报后再更新, 库里 thumb 重做成干净原图, 海报仍带角标."""
    case = await make_case("ABC-123-C.mp4")
    await _run(client, case.media_id)
    original = await runtime.resource_store.resolve(THUMB_URL)
    assert original is not None
    stamped = await _expected(runtime, THUMB_URL, tmp_path, subtitle=True)
    assert stamped != original.read_bytes()
    assert case.thumb.read_bytes() == stamped
    poster_stamped = case.poster.read_bytes()

    runtime.config.update({"watermark": {"targets": ["poster"]}})
    (item,) = (await _run(client, case.media_id))["results"]

    assert item["images"] == "updated"
    assert case.thumb.read_bytes() == original.read_bytes()
    assert case.poster.read_bytes() == poster_stamped  # 海报照旧打角标


@pytest.mark.asyncio(loop_scope="function")
async def test_targets_thumb_only_leaves_poster_clean(
    client: AsyncClient, runtime: AppRuntime, make_case: Callable[..., Any], tmp_path: Path
) -> None:
    case = await make_case("ABC-123-C.mp4", poster_urls=["https://s/poster.jpg"])
    runtime.config.update({"watermark": {"targets": ["thumb"]}})
    await _run(client, case.media_id)
    poster_original = await runtime.resource_store.resolve("https://s/poster.jpg")
    assert poster_original is not None
    assert case.thumb.read_bytes() == await _expected(runtime, THUMB_URL, tmp_path, subtitle=True)
    assert case.poster.read_bytes() == poster_original.read_bytes()


@pytest.mark.asyncio(loop_scope="function")
async def test_measured_definition_changes_watermark(
    client: AsyncClient,
    runtime: AppRuntime,
    make_case: Callable[..., Any],
    probe: dict[str, VideoSize],
    tmp_path: Path,
) -> None:
    """分辨率取实测: 文件名没标记也按实测画面打档位角标, 换了版本 (实测变了) 角标随之变."""
    case = await make_case()
    probe["ABC-123.mp4"] = VideoSize(width=3840, height=2160, frame_rate=59.94)
    first = await _run(client, case.media_id)
    assert first["results"][0]["definition"] == "4K"
    assert case.thumb.read_bytes() == await _expected(runtime, THUMB_URL, tmp_path, definition="4K")

    probe["ABC-123.mp4"] = VideoSize(width=1280, height=720)
    second = await _run(client, case.media_id)
    assert second["results"][0]["definition"] == "720p"
    assert second["results"][0]["images"] == "updated"
    assert case.thumb.read_bytes() == await _expected(runtime, THUMB_URL, tmp_path, definition="720p")


@pytest.mark.asyncio(loop_scope="function")
async def test_adding_and_removing_subtitle(
    client: AsyncClient, runtime: AppRuntime, make_case: Callable[..., Any], tmp_path: Path
) -> None:
    """同目录加了外挂字幕: NFO 补中文字幕, 图片补中字角标; 删掉字幕后再执行, 两处都撤掉."""
    case = await make_case()
    first = await _run(client, case.media_id)
    assert first["results"][0]["has_subtitle"] is False
    assert "中文字幕" not in case.nfo.read_text(encoding="utf-8")
    plain = case.thumb.read_bytes()
    assert plain == await _expected(runtime, THUMB_URL, tmp_path)

    srt = case.folder / "ABC-123.srt"
    srt.write_text(ZH_SRT, encoding="utf-8")
    added = (await _run(client, case.media_id))["results"][0]
    assert (added["has_subtitle"], added["nfo"], added["images"]) == (True, "changed", "updated")
    assert "中文字幕" in added["nfo_added"]
    assert "<tag>中文字幕</tag>" in case.nfo.read_text(encoding="utf-8")
    assert case.thumb.read_bytes() == await _expected(runtime, THUMB_URL, tmp_path, subtitle=True)

    srt.unlink()
    removed = (await _run(client, case.media_id))["results"][0]
    assert (removed["has_subtitle"], removed["nfo"], removed["images"]) == (False, "changed", "updated")
    assert removed["nfo_removed"] == ["中文字幕"]
    assert case.nfo.read_text(encoding="utf-8") == NFO
    assert case.thumb.read_bytes() == plain


@pytest.mark.asyncio(loop_scope="function")
async def test_japanese_subtitle_gives_no_mark(
    client: AsyncClient, runtime: AppRuntime, make_case: Callable[..., Any], tmp_path: Path
) -> None:
    """同目录只有日文外挂字幕: 文件在 (事实真) 但不是中文, NFO 与封面都不打中字; 换成中日双语后才打."""
    case = await make_case()
    srt = case.folder / "ABC-123.srt"
    srt.write_text(JA_SRT, encoding="utf-8")

    (item,) = (await _run(client, case.media_id))["results"]

    assert item["has_subtitle"] is False
    assert "中文字幕" not in case.nfo.read_text(encoding="utf-8")
    assert case.thumb.read_bytes() == await _expected(runtime, THUMB_URL, tmp_path)

    srt.write_text(ZH_JA_SRT, encoding="utf-8")
    (item,) = (await _run(client, case.media_id))["results"]
    assert item["has_subtitle"] is True
    assert "<tag>中文字幕</tag>" in case.nfo.read_text(encoding="utf-8")
    assert case.thumb.read_bytes() == await _expected(runtime, THUMB_URL, tmp_path, subtitle=True)


# ---------------------------------------------------------------- NFO


@pytest.mark.asyncio(loop_scope="function")
async def test_nfo_gets_measured_marks(
    client: AsyncClient, make_case: Callable[..., Any], probe: dict[str, VideoSize]
) -> None:
    """NFO 写入中字、实测分辨率标签与帧率标签; 程序推断的 3D 格式只在响应里给, 不写进 NFO."""
    case = await make_case("ABC-123-C.mp4", tags=["VR"])
    probe["ABC-123-C.mp4"] = VideoSize(width=7680, height=3840, frame_rate=59.94)

    (item,) = (await _run(client, case.media_id))["results"]

    text = case.nfo.read_text(encoding="utf-8")
    for expected in (
        "<tag>中文字幕</tag>",
        "<tag>分辨率:8K</tag>",
        "<tag>帧率:60fps</tag>",
    ):
        assert expected in text
    assert "format3d" not in text
    assert (item["has_subtitle"], item["definition"], item["frame_rate"], item["stereo_format"]) == (
        True,
        "8K",
        60,
        "FSBS",
    )
    assert item["nfo"] == "changed"
    assert set(item["nfo_added"]) == {"中文字幕", "分辨率:8K", "帧率:60fps"}
    assert item["nfo_removed"] == []


@pytest.mark.asyncio(loop_scope="function")
async def test_nfo_not_found(client: AsyncClient, make_case: Callable[..., Any]) -> None:
    case = await make_case("ABC-123-C.mp4", nfo=False)
    (item,) = (await _run(client, case.media_id))["results"]
    assert item["nfo"] == "no_nfo"
    assert item["images"] == "updated"  # 没有 NFO 不影响图片


# ---------------------------------------------------------------- 水印开关 / 无源 / 裁切 / 未绑定 / 链接 / 视频不存在


@pytest.mark.asyncio(loop_scope="function")
async def test_watermark_switch_off_skips_images(
    client: AsyncClient, runtime: AppRuntime, make_case: Callable[..., Any]
) -> None:
    case = await make_case("ABC-123-C.mp4")
    runtime.config.update({"watermark": {"enabled": False}})
    before = _snapshot(case.folder)

    (item,) = (await _run(client, case.media_id))["results"]

    assert item["images"] == "skipped_watermark_off"
    assert item["nfo"] == "changed"  # NFO 照常更新
    after = _snapshot(case.folder)
    assert {k: v for k, v in after.items() if k != case.nfo.name} == {
        k: v for k, v in before.items() if k != case.nfo.name
    }
    assert not (case.library_root / TRASH_DIRNAME).exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_no_source_leaves_images_alone(client: AsyncClient, make_case: Callable[..., Any]) -> None:
    """Resource 没有源图: 现有图片不变, 不在库内旧图上叠加水印."""
    case = await make_case("ABC-123-C.mp4", thumb_urls=[], poster_urls=[])
    before = _snapshot(case.folder)

    (item,) = (await _run(client, case.media_id))["results"]

    assert item["images"] == "skipped_no_source"
    assert len(item["notes"]) == 2
    assert case.thumb.read_bytes() == OLD
    assert case.poster.read_bytes() == OLD
    assert {k: v for k, v in _snapshot(case.folder).items() if k != case.nfo.name} == {
        k: v for k, v in before.items() if k != case.nfo.name
    }


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("content_type", "poster_written"),
    [(ContentType.CENSORED, True), (ContentType.WESTERN, False)],
    ids=["censored-crops", "western-cannot-crop"],
)
async def test_poster_without_source_is_cropped_from_thumb(
    client: AsyncClient,
    runtime: AppRuntime,
    make_case: Callable[..., Any],
    tmp_path: Path,
    content_type: ContentType,
    poster_written: bool,
) -> None:
    case = await make_case("ABC-123-C.mp4", content_type=content_type, poster_urls=[])

    (item,) = (await _run(client, case.media_id))["results"]

    assert case.thumb.read_bytes() == await _expected(
        runtime, THUMB_URL, tmp_path, subtitle=True, content_type=content_type
    )
    assert item["images"] == "updated"  # thumb 写入了
    if poster_written:
        with Image.open(case.poster) as img:
            assert img.width < img.height  # 从横版封面裁出的竖版海报
        assert item["notes"] == []
    else:
        assert case.poster.read_bytes() == OLD
        assert len(item["notes"]) == 1  # 说明海报为什么没动


@pytest.mark.asyncio(loop_scope="function")
async def test_missing_targets_are_not_created(
    client: AsyncClient, runtime: AppRuntime, make_case: Callable[..., Any], fake_client: FakeClient, tmp_path: Path
) -> None:
    """库里没有的 poster / thumb 不新建: 都没有 → skipped_no_target 且不联网; 只缺一张 → 只更新另一张."""
    case = await make_case("ABC-123-C.mp4", poster_urls=[POSTER_URL])
    case.thumb.unlink()
    case.poster.unlink()
    before = _snapshot(case.folder)

    (item,) = (await _run(client, case.media_id))["results"]

    assert item["images"] == "skipped_no_target"
    assert len(item["notes"]) == 2
    assert "库里没有缩略图 (thumb.jpg)" in item["notes"][0]
    assert {k: v for k, v in _snapshot(case.folder).items() if k != case.nfo.name} == {
        k: v for k, v in before.items() if k != case.nfo.name
    }
    assert fake_client.downloads == []

    case.poster.write_bytes(OLD)  # 只有海报在
    (item,) = (await _run(client, case.media_id))["results"]
    assert item["images"] == "updated"
    assert case.poster.read_bytes() == await _expected(runtime, POSTER_URL, tmp_path, subtitle=True)
    assert not case.thumb.exists()
    assert len(item["notes"]) == 1
    assert fake_client.downloads == [POSTER_URL]  # 封面不需要, 不取


@pytest.mark.asyncio(loop_scope="function")
async def test_unbound_media_only_patches_nfo(client: AsyncClient, make_case: Callable[..., Any]) -> None:
    case = await make_case("ABC-123-C.mp4", bound=False)
    (item,) = (await _run(client, case.media_id))["results"]
    assert (item["nfo"], item["images"]) == ("changed", "skipped_unbound")
    assert case.thumb.read_bytes() == OLD
    assert "<tag>中文字幕</tag>" in case.nfo.read_text(encoding="utf-8")


@pytest.mark.asyncio(loop_scope="function")
async def test_link_template_skips_images(client: AsyncClient, make_case: Callable[..., Any], tmp_path: Path) -> None:
    case = await make_case("ABC-123-C.mp4", link_template=str(tmp_path / "links" / "{number}.strm"))
    (item,) = (await _run(client, case.media_id))["results"]
    assert (item["nfo"], item["images"]) == ("skipped_link", "skipped_link")
    assert case.nfo.read_text(encoding="utf-8") == NFO
    assert case.thumb.read_bytes() == OLD


@pytest.mark.asyncio(loop_scope="function")
async def test_missing_video_fails_both(client: AsyncClient, make_case: Callable[..., Any]) -> None:
    case = await make_case("ABC-123-C.mp4", video=False)
    (item,) = (await _run(client, case.media_id))["results"]
    assert (item["nfo"], item["images"]) == ("failed", "failed")
    assert item["notes"] == ["视频不存在"]
    assert case.nfo.read_text(encoding="utf-8") == NFO
    assert case.thumb.read_bytes() == OLD


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("video_name", ["ABC-123.mp4", "ABC-123-C.mp4"])
async def test_targets_follow_current_file_name(
    client: AsyncClient, runtime: AppRuntime, make_case: Callable[..., Any], tmp_path: Path, video_name: str
) -> None:
    """图片模板含 {video_name}: 目标名跟随视频当前文件名 (含 / 不含 -C), 不按视频模板重算."""
    stem = Path(video_name).stem
    case = await make_case(
        video_name,
        video_template="{number}/{number}[-{sub?}].{ext}",
        thumb_template="{link_dir}/{video_name}-thumb.jpg",
        poster_template="{link_dir}/{video_name}-poster.jpg",
    )
    (folder_thumb, folder_poster) = (case.folder / f"{stem}-thumb.jpg", case.folder / f"{stem}-poster.jpg")
    folder_thumb.write_bytes(OLD)  # 库里已有这两张 (别的工具按文件名写的旧图), 本操作只更新已有的
    folder_poster.write_bytes(OLD)
    (item,) = (await _run(client, case.media_id))["results"]
    assert item["images"] == "updated"
    subtitle = stem.endswith("-C")
    assert (case.folder / f"{stem}-thumb.jpg").read_bytes() == await _expected(
        runtime, THUMB_URL, tmp_path, subtitle=subtitle
    )
    assert {p.name for p in case.folder.glob("*-thumb.jpg")} == {f"{stem}-thumb.jpg"}
    assert case.thumb.read_bytes() == OLD  # 默认名的旧图没被动


# ---------------------------------------------------------------- 幂等 / 回收 / 还原


@pytest.mark.asyncio(loop_scope="function")
async def test_second_run_is_unchanged(
    client: AsyncClient, make_case: Callable[..., Any], fake_client: FakeClient
) -> None:
    case = await make_case("ABC-123-C.mp4", poster_urls=[POSTER_URL])
    await _run(client, case.media_id)
    trash_before = sorted(
        p.relative_to(case.library_root).as_posix() for p in (case.library_root / TRASH_DIRNAME).rglob("*")
    )
    files_before = _snapshot(case.folder)
    downloads = len(fake_client.downloads)

    body = await _run(client, case.media_id)

    (item,) = body["results"]
    assert (item["nfo"], item["images"]) == ("unchanged", "unchanged")
    assert (body["nfo_counts"]["unchanged"], body["image_counts"]["unchanged"]) == (1, 1)
    assert _snapshot(case.folder) == files_before  # 内容与 mtime 都不动
    trash_after = sorted(
        p.relative_to(case.library_root).as_posix() for p in (case.library_root / TRASH_DIRNAME).rglob("*")
    )
    assert trash_after == trash_before  # 回收站没有新文件
    assert len(fake_client.downloads) == downloads  # Resource 本地有就不联网


@pytest.mark.asyncio(loop_scope="function")
async def test_replaced_images_are_restorable_from_trash(client: AsyncClient, make_case: Callable[..., Any]) -> None:
    case = await make_case("ABC-123-C.mp4", poster_urls=[POSTER_URL])
    await _run(client, case.media_id)

    listing = (await client.get(f"libraries/{case.library_id}/image-trash")).json()
    (batch,) = listing["batches"]
    assert batch["manifest"]["kind"] == "file_marks"
    entries = {e["path"] for e in batch["entries"]}
    assert entries == {"ABC-123/thumb.jpg", "ABC-123/poster.jpg"}

    resp = await client.post(
        f"libraries/{case.library_id}/image-trash/restore",
        json={"items": [{"batch": batch["name"], "path": path} for path in sorted(entries)]},
    )
    assert resp.status_code == 200
    assert resp.json()["restored"] == 2
    assert case.thumb.read_bytes() == OLD
    assert case.poster.read_bytes() == OLD


# ---------------------------------------------------------------- 锁 / 请求校验 / 批量


@pytest.mark.asyncio(loop_scope="function")
async def test_library_lock_held_returns_409_and_changes_nothing(
    client: AsyncClient, runtime: AppRuntime, make_case: Callable[..., Any]
) -> None:
    case = await make_case("ABC-123-C.mp4")
    other = await make_case("ABC-123-C.mp4")
    before = _snapshot(case.folder)
    lock = await runtime.library_locks.get(other.library_id)

    async with lock:
        resp = await client.post("media/batch/update-file-marks", json={"ids": [case.media_id, other.media_id]})

    assert resp.status_code == 409
    assert resp.json()["detail"] == "该库有整理或删除任务正在执行, 请稍后重试"
    assert _snapshot(case.folder) == before
    assert not (case.library_root / TRASH_DIRNAME).exists()
    assert not lock.locked()


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("ids", [[], list(range(1001))], ids=["empty", "over-limit"])
async def test_rejects_invalid_id_lists(client: AsyncClient, ids: list[int]) -> None:
    resp = await client.post("media/batch/update-file-marks", json={"ids": ids})
    assert resp.status_code == 422


@pytest.mark.asyncio(loop_scope="function")
async def test_batch_counts_missing_and_order(client: AsyncClient, make_case: Callable[..., Any]) -> None:
    """多个视频 (跨库) 按请求顺序返回; 重复 id 只处理一次; 不存在的 id 进 missing; 各桶计数一致."""
    plain = await make_case("ABC-123.mp4")
    subtitled = await make_case("ABC-123-C.mp4", bound=False)
    gone = await make_case("ABC-123-C.mp4", video=False)

    body = await _run(client, subtitled.media_id, 999_999, plain.media_id, subtitled.media_id, gone.media_id)

    assert [r["id"] for r in body["results"]] == [subtitled.media_id, plain.media_id, gone.media_id]
    assert body["missing"] == [999_999]
    assert FileMarksNfoCounts.model_validate(body["nfo_counts"]).model_dump() == {
        "changed": 1,  # subtitled: 补中文字幕
        "unchanged": 1,  # plain: 无字幕无标记, NFO 不需要改
        "no_nfo": 0,
        "ambiguous": 0,
        "skipped_link": 0,
        "failed": 1,
    }
    assert FileMarksImageCounts.model_validate(body["image_counts"]).model_dump() == {
        "updated": 1,  # plain: 旧图换成无水印源图
        "unchanged": 0,
        "skipped_no_source": 0,
        "skipped_no_target": 0,
        "skipped_watermark_off": 0,
        "skipped_link": 0,
        "skipped_unbound": 1,
        "failed": 1,
    }


# ---------------------------------------------------------------- NFO 定位 / 整批容错 / 现算分辨率


@pytest.mark.asyncio(loop_scope="function")
async def test_bound_nfo_follows_template_not_neighbours(client: AsyncClient, make_case: Callable[..., Any]) -> None:
    """已绑定: 优先取整理模板算出的路径. 平铺目录里别的视频的 NFO 不会被改, 模板路径的 NFO 不存在时退回视频旁口径, 只剩别人的 NFO 就是 ambiguous."""
    case = await make_case("ABC-123-C.mp4")
    other_video = case.folder / "OTHER-1.mp4"
    other_video.write_bytes(b"v")
    other_nfo = case.folder / "OTHER-1.nfo"
    other_nfo.write_text(NFO, encoding="utf-8")

    (item,) = (await _run(client, case.media_id))["results"]
    assert item["nfo"] == "changed"
    assert "<tag>中文字幕</tag>" in case.nfo.read_text(encoding="utf-8")
    assert other_nfo.read_text(encoding="utf-8") == NFO

    case.nfo.unlink()
    (item,) = (await _run(client, case.media_id))["results"]
    assert item["nfo"] == "ambiguous"
    assert other_nfo.read_text(encoding="utf-8") == NFO


@pytest.mark.asyncio(loop_scope="function")
async def test_unbound_with_several_videos_is_ambiguous(client: AsyncClient, make_case: Callable[..., Any]) -> None:
    """未绑定: 目录里还有别的视频时, 不把唯一的非同名 NFO 当成自己的."""
    case = await make_case("ABC-123-C.mp4", bound=False, nfo=False)
    (case.folder / "movie.nfo").write_text(NFO, encoding="utf-8")
    (case.folder / "OTHER-1.mp4").write_bytes(b"v")

    (item,) = (await _run(client, case.media_id))["results"]

    assert item["nfo"] == "ambiguous"
    assert (case.folder / "movie.nfo").read_text(encoding="utf-8") == NFO


@pytest.mark.asyncio(loop_scope="function")
async def test_template_render_failure_falls_back_for_nfo_and_reports_once(
    client: AsyncClient, make_case: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """已绑定条目的模板渲染失败: NFO 退回视频旁口径照常更新, 图片记失败, 错误原因只出现一次."""
    case = await make_case("ABC-123-C.mp4")

    async def broken(*args: Any, **kwargs: Any) -> Any:
        raise ValueError("bad template")

    monkeypatch.setattr(file_marks, "render_companion_paths", broken)

    (item,) = (await _run(client, case.media_id))["results"]

    assert item["nfo"] == "changed"
    assert "<tag>中文字幕</tag>" in case.nfo.read_text(encoding="utf-8")
    assert item["images"] == "failed"
    assert [note for note in item["notes"] if "bad template" in note] == [item["notes"][0]]
    assert len(item["notes"]) == 1
    assert "附属文件路径渲染失败" in item["notes"][0]


@pytest.mark.asyncio(loop_scope="function")
async def test_one_failing_video_does_not_stop_the_batch(
    client: AsyncClient, make_case: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """第二个视频处理时抛出 PermissionError: 只有它记 failed 并带原因, 第一个的结果与已写的 NFO 保留, 第三个照常."""
    first = await make_case("ABC-123-C.mp4")
    second = await make_case("ABC-123-C.mp4")
    third = await make_case("ABC-123-C.mp4")
    real = file_marks.patch_nfo_file_marks

    async def flaky(video: Path, **kwargs: Any) -> Any:
        if video == second.video:
            raise PermissionError("denied")
        return await real(video, **kwargs)

    monkeypatch.setattr(file_marks, "patch_nfo_file_marks", flaky)

    body = await _run(client, first.media_id, second.media_id, third.media_id)

    one, two, three = body["results"]
    assert (one["nfo"], three["nfo"]) == ("changed", "changed")
    assert (two["nfo"], two["images"]) == ("failed", "failed")
    assert "denied" in two["notes"][0]
    assert "<tag>中文字幕</tag>" in first.nfo.read_text(encoding="utf-8")
    assert "<tag>中文字幕</tag>" in third.nfo.read_text(encoding="utf-8")
    assert second.nfo.read_text(encoding="utf-8") == NFO
    assert body["nfo_counts"]["failed"] == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_failed_video_still_reports_vr_stereo_format(
    client: AsyncClient,
    make_case: Callable[..., Any],
    probe: dict[str, VideoSize],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """VR 条目处理中整体出错: 结果里的立体排布仍按 VR 状态给出, 不写死非 VR."""
    case = await make_case("ABC-123-C.mp4", tags=["VR"])
    probe["ABC-123-C.mp4"] = VideoSize(width=7680, height=3840)

    async def boom(video: Path, **kwargs: Any) -> Any:
        raise PermissionError("denied")

    monkeypatch.setattr(file_marks, "patch_nfo_file_marks", boom)

    (item,) = (await _run(client, case.media_id))["results"]

    assert item["nfo"] == "failed"
    assert item["stereo_format"] is not None


@pytest.mark.asyncio(loop_scope="function")
async def test_definition_is_recomputed_when_vr_status_changed(
    client: AsyncClient,
    make_case: Callable[..., Any],
    probe: dict[str, VideoSize],
    seed_library: Repository,
) -> None:
    """VR 标签改过但存的分辨率列还是旧的 (标签编辑不重算): 更新文件标记按当前状态现算并写回列."""
    case = await make_case("ABC-123-C.mp4", tags=["VR"])
    probe["ABC-123-C.mp4"] = VideoSize(width=7680, height=3840)
    (item,) = (await _run(client, case.media_id))["results"]
    assert item["definition"] == "8K"
    media = await seed_library.get_media_file(case.media_id)
    assert media is not None
    assert media.metadata_id is not None

    await seed_library.update_metadata(media.metadata_id, tags=[])
    probe.clear()  # 读不出实测值: 列不会被实测写入重算
    stale = await seed_library.get_media_file(case.media_id)
    assert stale is not None
    assert stale.definition == "8K"

    (item,) = (await _run(client, case.media_id))["results"]

    assert item["definition"] == "4K"
    assert "<tag>分辨率:2160P</tag>" in case.nfo.read_text(encoding="utf-8")
    fresh = await seed_library.get_media_file(case.media_id)
    assert fresh is not None
    assert fresh.definition == "4K"


# ---------------------------------------------------------------- 测试模式


@pytest.mark.asyncio(loop_scope="function")
async def test_test_mode_adding_and_removing_subtitle_then_undo(
    client: AsyncClient,
    make_case: Callable[..., Any],
    seed_library: Repository,
    test_mode_journal: ChangeJournal,
) -> None:
    """测试模式下: 加字幕点一次、去字幕再点一次 (NFO 补丁与旧图替换都记账), 撤回后目录树逐字节回到原样."""
    case = await make_case(poster_urls=[POSTER_URL])
    before = tree_snapshot(case.library_root)
    srt = case.folder / "ABC-123.srt"
    srt.write_text(ZH_SRT, encoding="utf-8")

    added = (await _run(client, case.media_id))["results"][0]
    assert (added["nfo"], added["images"]) == ("changed", "updated")
    srt.unlink()
    removed = (await _run(client, case.media_id))["results"][0]
    assert (removed["nfo"], removed["images"]) == ("changed", "updated")

    assert test_mode_journal.effective_entries()
    assert not list(case.folder.glob("*.tmp"))  # 库内没有临时文件残留
    assert tree_snapshot(case.library_root) != before

    srt.write_text(ZH_SRT, encoding="utf-8")  # 撤回只管 amane 的改动, 字幕是用户的文件, 恢复到初始状态
    srt.unlink()
    result = await TestModeUndoHandler(seed_library, library_locks=LibraryTaskLocks()).handle(TestModeUndoPayload())

    assert result.success is True and result.result is not None
    assert (result.result.skipped, result.result.failed) == (0, 0)
    assert tree_snapshot(case.library_root) == before
    assert test_mode_journal.effective_entries() == []


@pytest.mark.asyncio(loop_scope="function")
async def test_test_mode_off_patches_nfo_atomically_without_journal(
    client: AsyncClient, make_case: Callable[..., Any], tmp_path: Path
) -> None:
    """关闭测试模式: 不记账、不产生 .amane_undo, NFO 仍就地补丁."""
    case = await make_case("ABC-123-C.mp4")
    quiet = ChangeJournal(tmp_path / "_journal" / "off.jsonl")
    previous = set_journal(quiet)
    try:
        item = (await _run(client, case.media_id))["results"][0]
    finally:
        set_journal(previous)
    assert item["nfo"] == "changed"
    assert "<tag>中文字幕</tag>" in case.nfo.read_text(encoding="utf-8")
    assert quiet.path is not None and not quiet.path.exists()
    assert not any(case.library_root.rglob(UNDO_DIRNAME))
    assert not list(case.folder.glob("*.tmp"))


@pytest.mark.asyncio(loop_scope="function")
async def test_q188_user_badge_style_top_left_on_poster_only(
    client: AsyncClient, runtime: AppRuntime, make_case: Callable[..., Any]
) -> None:
    """Q188, 用户定的样式: 绿色「字幕」角标左上、高度 0.0625、其余角标不打、只打海报 (thumb、fanart、剧照干净)."""
    corners = dict.fromkeys(WatermarkKind, WatermarkCorner.NONE) | {WatermarkKind.SUBTITLE: WatermarkCorner.TOP_LEFT}
    runtime.config.update({"watermark": {"scale": 0.0625, "corners": corners, "targets": ["poster"]}})
    case = await make_case("ABC-123-C.mp4", poster_urls=[POSTER_URL])
    before = _snapshot(case.folder)

    await _run(client, case.media_id)

    for name in ("fanart.jpg", "extrafanart/1.jpg"):
        assert _snapshot(case.folder)[name] == before[name], name
    thumb_source = await runtime.resource_store.resolve(THUMB_URL)
    poster_source = await runtime.resource_store.resolve(POSTER_URL)
    assert thumb_source is not None and poster_source is not None
    assert case.thumb.read_bytes() == thumb_source.read_bytes()
    with Image.open(poster_source) as source, Image.open(case.poster) as stamped:
        assert stamped.size == source.size
        width, height = source.size
        delta = ImageChops.difference(source.convert("RGB"), stamped.convert("RGB"))
    # 有色差的范围就是角标 (阈值滤掉重压缩噪点)
    red, green, blue = delta.split()
    changed = ImageChops.lighter(ImageChops.lighter(red, green), blue).point([255 if v > 40 else 0 for v in range(256)])
    box = changed.getbbox()
    assert box is not None, "海报上没有角标"
    left, top, right, bottom = box
    target = round(height * 0.0625)
    assert left < target and top < target, box
    assert bottom <= 2 * target and right < width / 2, box
    assert target * 0.6 <= bottom - top <= target + 2, box
    with Image.open(case.poster) as stamped:
        area = stamped.convert("RGB").crop(box)
    colors = area.getcolors(area.width * area.height) or []
    # 角标底色是亮绿 (约 62,190,80), 比测试海报的纯绿亮得多
    rgb = [color for _, color in colors if isinstance(color, tuple)]
    assert any(30 <= r <= 95 and 165 <= g <= 215 and 50 <= b <= 110 for r, g, b, *_ in rgb)
