"""拼 ffmpeg 的命令行 (纯函数).

- 各段单独编码, 再首尾相接并与原档的声音、字幕、章节合并. 每段的第一帧与帧数由 ``probe.Frames`` 定.
- 编码参数由样片实测选定: 空间 AQ、超高画质模式、更多 B 帧、多遍编码在相同画质下都更大或没有差别, 不开.
"""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from .probe import Frames, MediaFacts, VideoFacts

    type EncoderArgs = Callable[[VideoFacts, float], list[str]]

_QUIET = ("-hide_banner", "-nostdin", "-v", "error")
_PROGRESS = ("-nostats", "-progress", "pipe:1")
_KEYFRAME_SECONDS = 5
LARGE = 1920 * 1200
_FAST = 45
_TIMESCALE = 90_000
"""帧率不固定时的时间单位, 每秒这么多格."""
MP4_AUDIO = frozenset({"aac", "ac3", "eac3", "mp3", "alac"})
MP4_SUBTITLES = frozenset({"mov_text"})
LIST_NAME = "chunks.txt"
SCORES_NAME = "scores.json"


@dataclass(frozen=True, slots=True)
class Tools:
    ffmpeg: Path
    ffprobe: Path


def nvenc(video: VideoFacts, cq: float) -> list[str]:
    """NVIDIA 显卡的 10 bit H265, 固定画质."""
    limit = 200 if video.pixels > LARGE else 60
    return [
        *("-c:v", "hevc_nvenc", "-preset", "p7", "-tune", "hq", "-profile:v", "main10", "-pix_fmt", "p010le"),
        *("-rc", "vbr", "-b:v", "0", "-cq", f"{cq:g}", "-temporal-aq", "1"),
        # 不写上限时编码器自己限制码率, 复杂的画面达不到要求的画质.
        *("-maxrate", f"{limit}M", "-bufsize", f"{limit * 2}M"),
        *("-g", str(round(video.fps * _KEYFRAME_SECONDS))),
    ]


def _seek(at: Fraction) -> list[str]:
    return ["-ss", f"{float(at):.6f}"] if at > 0 else []


def _timing(frames: Frames, first: int, count: int) -> list[str]:
    """只留这几帧, 每段的第一帧从 0 开始.

    - 按时间截止, 不用 ``-frames:v``: 有解不出的帧时数目会对不上, 不会拿后面的帧来凑. ``-t`` 从第一帧算起, 边界上的帧不可靠.
    - 固定帧率的按帧号重排时间, 没有舍入误差; 不固定的保留每一帧原来的间隔.
    """
    end = float(frames.cut(first + count) - frames.cut(first))
    trim = f"trim=end={end:.6f}," if first + count < frames.total else ""
    if frames.rate is not None:
        scale = str(frames.rate.numerator)
        return ["-vf", f"{trim}settb={1 / frames.rate},setpts=N", "-video_track_timescale", scale]
    # 不写编码器的时间单位时它按平均帧率取, 帧的时间会被改到平均的位置上.
    keep = ("-vf", f"{trim}settb=1/{_TIMESCALE},setpts=PTS-STARTPTS", "-enc_time_base", f"1:{_TIMESCALE}")
    return [*keep, "-video_track_timescale", str(_TIMESCALE)]


def encode(
    tools: Tools,
    source: Path,
    target: Path,
    facts: MediaFacts,
    frames: Frames,
    span: tuple[int, int],
    settings: Sequence[str],
    *,
    hardware_decode: bool,
) -> list[str | Path]:
    """``span`` = (第一帧, 帧数) 编成一段, 只有画面."""
    return [
        *(tools.ffmpeg, *_QUIET, *_PROGRESS, "-y"),
        *(("-hwaccel", "cuda") if hardware_decode else ()),  # 显卡解不了的格式, ffmpeg 自己改用处理器
        *_seek(frames.cut(span[0])),
        *("-i", source, "-map", f"0:{facts.video.index}", "-map_metadata", "-1", "-map_chapters", "-1"),
        *("-an", "-sn", "-dn", *_timing(frames, *span), "-fps_mode", "passthrough"),
        *settings,
        *("-f", "mp4", target),
    ]


def chunk_list(names: Sequence[str], spans: Sequence[tuple[int, int]], frames: Frames) -> str:
    """ffmpeg 的 concat 清单. 每段的长度取两头累计时间之差, 舍入误差不累积."""
    lines = ["ffconcat version 1.0"]
    for name, (first, count) in zip(names, spans, strict=True):
        length = frames.played(first + count) - frames.played(first)
        lines += [f"file '{name}'", "inpoint 0", f"duration {float(length):.6f}"]
    return "\n".join(lines) + "\n"


def container_for(facts: MediaFacts) -> str:
    """MP4 放不下原来的音轨、字幕或字体时用 MKV."""
    fits = set(facts.audio) <= MP4_AUDIO and set(facts.subtitles) <= MP4_SUBTITLES and not facts.attachments
    return ".mp4" if fits else ".mkv"


def mux(
    tools: Tools, listing: str, source: Path, target: Path, facts: MediaFacts, frames: Frames, comment: str
) -> list[str | Path]:
    """各段接起来, 声音、字幕、章节、封面与文件信息从原档原样复制."""
    mp4 = container_for(facts) == ".mp4"
    late = ["-itsoffset", f"{float(frames.offset):.6f}"] if frames.offset else []  # 原档里画面比声音晚开始时照样晚
    covers = [part for index in facts.covers for part in ("-map", f"1:{index}")]
    marks = [part for order, _ in enumerate(facts.covers, 1) for part in (f"-disposition:v:{order}", "attached_pic")]
    scale = ("-video_track_timescale", str(frames.rate.numerator if frames.rate is not None else _TIMESCALE))
    return [
        *(tools.ffmpeg, *_QUIET, "-y", *late, "-f", "concat", "-safe", "0", "-i", listing, "-i", source),
        *("-map", "0:v:0", *covers, "-map", "1:a?", "-map", "1:s?", *(() if mp4 else ("-map", "1:t?"))),
        *("-map_metadata", "1", "-map_chapters", "1", "-metadata", f"comment={comment}", "-c", "copy", *marks),
        *(("-tag:v:0", "hvc1", *scale, "-movflags", "+faststart", "-f", "mp4") if mp4 else ("-f", "matroska")),
        target,
    ]


def model_for(video: VideoFacts) -> str:
    """打分用的模型: 1080p 按三倍画面高的观看距离, 更大的画面按一倍半, 两者每度视角的像素一样多.

    更大的画面不用三倍距离的那一个: 坐得远, 细节没了也看不出来, 分数能超过 100, 同样的分数要求会低很多.
    """
    kind = "hdr_vmaf_v1.1.8" if video.hdr else "vmaf_v1.0.16"
    fast = "_hfr" if video.fps > _FAST else ""
    return f"{kind}{fast}_{'1d5h_2160' if video.pixels > LARGE else '3d0h'}"


@dataclass(frozen=True, slots=True)
class Scene:
    """打分时从一个文件里取的一段."""

    path: Path | str
    stream: int
    at: Fraction
    """从哪一刻开始读."""


def every(video: VideoFacts) -> int:
    """高帧率的隔一帧算一次分, 相邻两帧差别很小."""
    return 2 if video.fps > _FAST else 1


def _screen(video: VideoFacts) -> tuple[int, int]:
    """打分时的画面大小. 模型按 1080p 或 2160p 的屏幕标定, 更小的画面放大到屏幕高度再比, 与播放时一样."""
    if video.width >= 1920 or video.height >= 1080:
        return video.width, video.height
    return round(video.width * 1080 / video.height / 2) * 2, 1080


def score(
    tools: Tools,
    tested: Scene,
    original: Scene,
    video: VideoFacts,
    count: int,
    threads: int,
    *,
    shape: tuple[int, int] | None = None,
    report: str = SCORES_NAME,
) -> list[str | Path]:
    """两边各取 ``count`` 帧逐帧比, 结果写进当前文件夹的 ``report`` (路径里的冒号在滤镜参数里要转义, 因此只写文件名).

    ``shape``: 被比的那一份画面大小与原档 (``video``) 不同时给出.
    """
    width, height = _screen(video)

    def side(stream: str, size: tuple[int, int], name: str) -> str:
        scale = "" if size == (width, height) else f"scale={width}:{height}:flags=bicubic,"
        return f"[{stream}]settb=1/60,setpts=N,trim=end_frame={count},{scale}setsar=1,format=yuv420p10le[{name}]"

    own = (video.width, video.height)
    options = f"model=version={model_for(video)}:n_threads={threads}:n_subsample={every(video)}"
    graph = ";".join(
        (
            side(f"0:{tested.stream}", shape or own, "tested"),
            side(f"1:{original.stream}", own, "original"),
            f"[tested][original]libvmaf={options}:log_fmt=json:log_path={report}:shortest=1",
        )
    )
    return [
        *(tools.ffmpeg, *_QUIET),
        *(*_seek(tested.at), "-i", tested.path, *_seek(original.at), "-i", original.path),
        *("-lavfi", graph, "-f", "null", "-"),
    ]


def decode(tools: Tools, path: Path, *, hardware_decode: bool, mp4: bool) -> list[str | Path]:
    """把画面从头解到尾."""
    # ffmpeg 9.1 对同时有章节和 mov_text 字幕的 MP4 报章节的告警, 章节另外核对. 这个选项只有 MP4 的读取器认.
    chapters = ("-ignore_chapters", "1") if mp4 else ()
    fast = ("-hwaccel", "cuda") if hardware_decode else ()
    # 时间全部重排: 输出端对时间的抱怨会和解码错误混在一起.
    timing = ("-vf", "settb=1/1000,setpts=N", "-enc_time_base", "1:1000", "-fps_mode", "passthrough")
    read = (*fast, *chapters, "-i", path)
    return [*(tools.ffmpeg, *_QUIET, *_PROGRESS, *read, "-map", "0:v:0", *timing), "-f", "null", "-"]


def frame_in(line: str) -> int | None:
    """``-progress`` 的一行里已处理的帧数."""
    name, _, value = line.partition("=")
    return int(value) if name == "frame" and value.isdigit() else None
