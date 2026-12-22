"""视频画面大小与帧率读取: 各容器的真实样例 (ffmpeg 生成, 几 KB), 测试本身不依赖 ffmpeg."""

import io
from pathlib import Path
from typing import Any

import pytest
from pymediainfo import MediaInfo
from structlog.testing import capture_logs

from amane.media.video_probe import _duration_seconds, _HeadReader, media_report, probe_video_size
from amane.parsing import VideoSize

SAMPLES = Path(__file__).parent / "video_samples"


@pytest.mark.parametrize(
    ("name", "width", "height", "frame_rate"),
    [
        pytest.param("mp4_tail_3840x2160.mp4", 3840, 2160, 23.976, id="mp4_moov在尾部"),
        pytest.param("mp4_faststart_1920x1080.mp4", 1920, 1080, 29.97, id="mp4_faststart"),
        pytest.param("mp4_portrait_1080x1920.mp4", 1080, 1920, 59.94, id="mp4竖屏"),
        pytest.param("mkv_1280x720.mkv", 1280, 720, 25.0, id="mkv"),
        pytest.param("avi_640x480.avi", 640, 480, 30.0, id="avi"),
        pytest.param("wmv_854x480.wmv", 854, 480, None, id="wmv_无标称帧率"),
        pytest.param("ts_1920x1080.ts", 1920, 1080, 25.0, id="ts"),
    ],
)
@pytest.mark.asyncio
async def test_probe_samples(name: str, width: int, height: int, frame_rate: float | None) -> None:
    size = await probe_video_size(SAMPLES / name)
    assert size is not None
    assert (size.width, size.height) == (width, height)
    if frame_rate is None:
        assert size.frame_rate is None
    else:
        assert size.frame_rate == pytest.approx(frame_rate, abs=0.001)


@pytest.mark.asyncio
async def test_probe_returns_none_when_unreadable(tmp_path: Path) -> None:
    empty = tmp_path / "empty.mp4"
    empty.touch()
    text = tmp_path / "not-video.mkv"
    text.write_text("hello, not a video", encoding="utf-8")
    audio_only = tmp_path / "noise.mp4"
    audio_only.write_bytes(b"\x00" * 4096)
    pointer = tmp_path / "cloud.strm"
    # 指针文件内容是视频地址, 即使内容是合法视频字节也不读取.
    pointer.write_bytes((SAMPLES / "mkv_1280x720.mkv").read_bytes())
    directory = tmp_path / "dir.mp4"
    directory.mkdir()
    cases: list[Path] = [empty, text, audio_only, pointer, directory, tmp_path / "missing.mp4"]
    for case in cases:
        assert await probe_video_size(case) is None, case


@pytest.mark.asyncio
async def test_probe_survives_library_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("libmediainfo failure")

    monkeypatch.setattr("amane.media.video_probe.MediaInfo.parse", boom)
    assert await probe_video_size(SAMPLES / "mkv_1280x720.mkv") is None


def test_video_size_defaults() -> None:
    assert VideoSize(width=1, height=2).frame_rate is None


@pytest.mark.asyncio
async def test_transport_stream_reads_only_head(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """TS 没有容器头, MediaInfo 会读完整个文件; 只给它看前段, 末尾追加的字节不可见."""
    sample = (SAMPLES / "ts_1920x1080.ts").read_bytes()
    big = tmp_path / "big.ts"
    big.write_bytes(sample + bytes([0xFF]) * (len(sample) * 4))
    monkeypatch.setattr("amane.media.video_probe._TRANSPORT_STREAM_READ_CAP", len(sample))
    visible: list[int] = []
    original = MediaInfo.parse

    def spy(source: object, **kwargs: Any) -> MediaInfo:
        assert isinstance(source, io.RawIOBase)
        visible.append(source.seek(0, io.SEEK_END))
        source.seek(0)
        assert len(source.read()) == len(sample)
        source.seek(0)
        return original(source, **kwargs)

    monkeypatch.setattr("amane.media.video_probe.MediaInfo.parse", spy)
    size = await probe_video_size(big)
    assert size is not None
    assert (size.width, size.height) == (1920, 1080)
    assert visible == [len(sample)]


@pytest.mark.parametrize(
    ("size", "cap", "expected_end"),
    [
        pytest.param(100, 1000, 100, id="文件比上限小: 末尾是实际大小"),
        pytest.param(1000, 100, 100, id="文件比上限大: 末尾是上限"),
        pytest.param(100, 100, 100, id="恰等于上限"),
        pytest.param(0, 100, 0, id="空文件"),
    ],
)
def test_head_reader_end_is_min_of_cap_and_actual_size(size: int, cap: int, expected_end: int) -> None:
    reader = _HeadReader(io.BytesIO(b"x" * size), cap)
    assert reader.seek(0, io.SEEK_END) == expected_end
    assert reader.seek(-1, io.SEEK_END) == max(expected_end - 1, 0)
    assert reader.seek(10_000) == expected_end  # 越过末尾的定位被夹住
    reader.seek(0)
    assert len(reader.read()) == expected_end


@pytest.mark.asyncio
async def test_probe_logs_warning_for_library_errors_but_not_for_unreadable_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """读不出文件是常态 (debug); libmediainfo 本身出错会让所有视频读不出, 要记 warning."""
    with capture_logs() as quiet:
        assert await probe_video_size(tmp_path / "missing.mp4") is None
    assert [e for e in quiet if e["log_level"] == "warning"] == []

    def boom(*_args: object, **_kwargs: object) -> None:
        raise OSError("cannot load libmediainfo")

    monkeypatch.setattr("amane.media.video_probe.MediaInfo.parse", boom)
    with capture_logs() as loud:
        assert await probe_video_size(SAMPLES / "mkv_1280x720.mkv") is None
    warnings = [e for e in loud if e["log_level"] == "warning"]
    assert [e["event"] for e in warnings] == ["video probe failed"]


@pytest.mark.parametrize(
    ("name", "minimum", "maximum"),
    [
        pytest.param("mp4_tail_3840x2160.mp4", 0.1, 0.15, id="mp4_moov在尾部"),
        pytest.param("mp4_faststart_1920x1080.mp4", 0.09, 0.12, id="mp4_faststart"),
        pytest.param("mkv_1280x720.mkv", 0.1, 0.15, id="mkv"),
        pytest.param("avi_640x480.avi", 0.09, 0.12, id="avi"),
        pytest.param("wmv_854x480.wmv", 0.15, 0.25, id="wmv"),
    ],
)
@pytest.mark.asyncio
async def test_probe_reads_duration_in_seconds(name: str, minimum: float, maximum: float) -> None:
    size = await probe_video_size(SAMPLES / name)
    assert size is not None and size.duration is not None
    assert minimum <= size.duration <= maximum


@pytest.mark.asyncio
async def test_probe_does_not_trust_duration_of_transport_stream() -> None:
    """MPEG-TS 只读了开头一段, 片长不代表整段: 不取."""
    size = await probe_video_size(SAMPLES / "ts_1920x1080.ts")
    assert size is not None
    assert size.duration is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param(5_400_000, 5400.0, id="整数毫秒"),
        pytest.param("5400000.000000", 5400.0, id="数字字符串"),
        pytest.param(None, None, id="缺失"),
        pytest.param("n/a", None, id="不可解析"),
        pytest.param(0, None, id="零"),
        pytest.param(-5, None, id="负数"),
    ],
)
def test_duration_seconds(raw: object, expected: float | None) -> None:
    assert _duration_seconds(raw) == expected


@pytest.mark.parametrize(
    ("sample", "has", "lacks"),
    [
        ("mp4_tail_3840x2160.mp4", ["3 840 pixels", "23.976", "AVC", "File size", "Overall bit rate"], []),
        ("mkv_1280x720.mkv", ["1 280 pixels", "25.000", "Matroska"], []),
        # 只读开头一段: 大小与时长都不是整个文件的, 不写
        ("ts_1920x1080.ts", ["1 920 pixels", "25.000", "MPEG-TS"], ["File size", "Duration", "Overall bit rate"]),
    ],
)
def test_media_report(sample: str, has: list[str], lacks: list[str]) -> None:
    report = media_report(SAMPLES / sample, "图/示例.mp4")
    assert report is not None and "图/示例.mp4" in report
    assert str(SAMPLES) not in report and sample not in report
    assert [text for text in has if text not in report] == [] and [text for text in lacks if text in report] == []


def test_media_report_unreadable(tmp_path: Path) -> None:
    assert media_report(tmp_path / "没有.mp4", "没有.mp4") is None
    empty = tmp_path / "空.mp4"
    empty.write_bytes(b"")
    report = media_report(empty, "空.mp4")
    assert report is None or "Video" not in report
