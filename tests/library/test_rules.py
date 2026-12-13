"""跳过与文件黑名单正则, 以及 `.amane_trash` 保留目录: 匹配文件名 (含扩展名)."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from amane.db.models import Library
from amane.library.rules import (
    compile_skip_patterns,
    foreign_file_size_floor,
    has_companion_subtitle,
    is_archive,
    is_download_in_progress,
    is_in_reserved_dir,
    is_skipped_media,
    is_undersized_video,
    is_video_media,
    judge_companion_subtitles,
    judge_subtitle_file,
    normalize_subtitle_extensions,
    validate_blacklist_pattern,
    validate_subtitle_extension,
    validate_trailer_pattern,
)
from amane.parsing import is_subtitle_of
from amane.parsing.subtitle_language import SUBTITLE_READ_LIMIT_BYTES, SubtitleVerdict
from tests.helpers import requires_symlink

SKIP_CASES = [
    ("(?i)trailer", "trailer.mp4", True),
    ("(?i)trailer", "MIDV-123-trailer.mkv", True),
    ("(?i)trailer", "TRAILER.MP4", True),
    ("(?i)trailer", "MIDV-123.mp4", False),
    ("预告", "中文预告片.mp4", True),
    ("预告", "MIDV-123.mp4", False),
    ("", "trailer.mp4", False),
    ("(?i)trailer", "sample.mp4", False),
]


@pytest.mark.parametrize(("pattern", "name", "skipped"), SKIP_CASES)
def test_is_skipped_media(pattern: str, name: str, skipped: bool):
    assert is_skipped_media(Path("/lib") / name, pattern) is skipped


def test_validate_trailer_pattern_rejects_invalid():
    with pytest.raises(ValueError, match="invalid trailer_pattern"):
        validate_trailer_pattern("[unclosed")


def test_library_rejects_invalid_trailer_pattern():
    with pytest.raises(ValidationError):
        Library.model_validate({"name": "x", "path": "/m", "trailer_pattern": "[unclosed"})


def test_validate_blacklist_pattern_rejects_invalid():
    with pytest.raises(ValueError, match="invalid blacklist_pattern"):
        validate_blacklist_pattern("(ads")


def test_validate_blacklist_pattern_allows_empty():
    assert validate_blacklist_pattern("") == ""


def test_library_rejects_invalid_blacklist_item():
    with pytest.raises(ValidationError):
        Library.model_validate({"name": "x", "path": "/m", "blacklist_patterns": ["广告", "(ads"]})


def test_compile_skip_patterns_combined():
    """多正则合并编译: 任一命中即匹配, 空项忽略."""
    compiled = compile_skip_patterns(["广告", "(?i)ads", ""])
    assert compiled is not None
    assert any(r.search("新片广告.mp4") for r in compiled)
    assert any(r.search("ADS_01.mkv") for r in compiled)
    assert not any(r.search("MIDV-123.mp4") for r in compiled)
    assert not any(r.search("trailer.mp4") for r in compiled)


def test_compile_skip_patterns_empty_or_invalid_returns_none():
    assert compile_skip_patterns([]) is None
    assert compile_skip_patterns(["", "   "]) is None
    assert compile_skip_patterns(None) is None
    # 写入时已校验, 此处仅为防御
    assert compile_skip_patterns(["[unclosed"]) is None


TRASH_CASES = [
    ("/lib/.amane_trash/ad.mp4", True),
    ("/lib/sub/.amane_trash/other/ad.mp4", True),
    ("/lib/.amane_trash", True),
    ("/lib/.amane_undo/3/Studio/ad.mp4", True),
    ("/lib/sub/.amane_undo", True),
    ("/lib/ad.mp4", False),
    ("/lib/not-trash/ad.mp4", False),
]


@pytest.mark.parametrize(("path", "in_trash"), TRASH_CASES)
def test_is_in_reserved_dir(path: str, in_trash: bool):
    assert is_in_reserved_dir(Path(path)) is in_trash


EXT_CASES = [
    (".srt", ".srt"),
    ("SRT", ".srt"),
    (" .Ass ", ".ass"),
]


@pytest.mark.parametrize(("raw", "expected"), EXT_CASES)
def test_validate_subtitle_extension(raw: str, expected: str):
    assert validate_subtitle_extension(raw) == expected


@pytest.mark.parametrize("raw", ["", ".", ".srt.ass", "../srt", "s r t", ".srt/x"])
def test_validate_subtitle_extension_rejects(raw: str):
    with pytest.raises(ValueError, match="subtitle extension"):
        validate_subtitle_extension(raw)


def test_normalize_subtitle_extensions_dedupes_and_allows_empty():
    assert normalize_subtitle_extensions(["SRT", ".srt", "ass"]) == [".srt", ".ass"]
    assert normalize_subtitle_extensions([]) == []


def test_library_rejects_invalid_subtitle_extension():
    with pytest.raises(ValidationError):
        Library.model_validate({"name": "x", "path": "/m", "subtitle_extensions": [".srt", "bad ext"]})


def test_library_rejects_negative_min_file_size():
    with pytest.raises(ValidationError):
        Library.model_validate({"name": "x", "path": "/m", "min_file_size": -1})


def test_is_video_media_uses_scan_extensions(tmp_path: Path):
    assert is_video_media(tmp_path / "a.mp4") is True
    assert is_video_media(tmp_path / "a.nfo") is False
    assert is_video_media(tmp_path / "a.srt") is False
    assert is_video_media(tmp_path / "a.jpg") is False
    assert is_video_media(tmp_path / "a.strm") is True
    assert is_video_media(tmp_path / "a.m2ts", media_extensions=frozenset({".m2ts"})) is True
    assert is_video_media(tmp_path / "a.mp4", media_extensions=frozenset({".m2ts"})) is False


SIZE_CASES = [
    ("a.mp4", 0, 50, True, "empty regular file has a known size"),
    ("a.mp4", 10, 50, True, "below threshold"),
    ("a.mp4", 50, 50, False, "equal to threshold stays"),
    ("a.mp4", 51, 50, False, "above threshold"),
    ("a.mp4", 10, 0, False, "threshold 0 disables"),
    ("a.nfo", 10, 50, False, "nfo is not video"),
    ("a.srt", 10, 50, False, "subtitle is not video"),
    ("a.jpg", 10, 50, False, "image is not video"),
    ("a.strm", 10, 50, False, "strm pointer is not sized"),
]


@pytest.mark.parametrize(("name", "size", "min_size", "undersized", "_"), SIZE_CASES)
def test_is_undersized_video(tmp_path: Path, name: str, size: int, min_size: int, undersized: bool, _: str):
    path = tmp_path / name
    path.write_bytes(b"x" * size)
    assert is_undersized_video(path, min_size) is undersized


@requires_symlink
def test_is_undersized_video_follows_symlink_target(tmp_path: Path):
    large = tmp_path / "real.mp4"
    large.write_bytes(b"x" * 100)
    link = tmp_path / "link.mp4"
    link.symlink_to("real.mp4")
    assert link.lstat().st_size < 50
    assert is_undersized_video(link, 50) is False


@requires_symlink
def test_is_undersized_video_symlink_to_small_target(tmp_path: Path):
    small = tmp_path / "ad.mp4"
    small.write_bytes(b"x" * 10)
    link = tmp_path / "link.mp4"
    link.symlink_to(small)
    assert is_undersized_video(link, 50) is True


@requires_symlink
def test_is_undersized_video_broken_symlink_is_not_undersized(tmp_path: Path):
    link = tmp_path / "broken.mp4"
    link.symlink_to(tmp_path / "missing.mp4")
    assert is_undersized_video(link, 50) is False


@pytest.mark.parametrize("exists", [False, True])
def test_is_undersized_video_requires_a_regular_file(tmp_path: Path, exists: bool) -> None:
    path = tmp_path / "directory.mp4"
    if exists:
        path.mkdir()
    assert not is_undersized_video(path, 1_000_000)


COMPANION_SUBTITLE_CASES = [
    (["video.mp4", "video.srt"], [".srt"], "video.mp4", True),
    (["video.mp4", "video.chs.ass"], [".srt", ".ass"], "video.mp4", True),
    (["video.mp4", "video.ass"], [".SRT", ".ASS"], "video.mp4", True),
    (["video.mp4", "sub.SRT"], [".srt"], "video.mp4", False),
    (["video.mp4", "video.txt"], [".srt"], "video.mp4", False),
    (["video.mp4", "video.srt"], [], "video.mp4", False),
    (["video.mp4", "video.srt"], ["srt"], "video.mp4", True),
    (["MIDV-123.mp4", "MIDV-123.chs.srt"], [".srt"], "MIDV-123.mp4", True),
    (["MIDV-123.mp4", "[字幕组] MIDV-123 [中字].srt"], [".srt"], "MIDV-123.mp4", True),
    (["MIDV-123.mp4", "SSIS-001.srt"], [".srt"], "MIDV-123.mp4", False),
    (["MIDV-123.mp4", "chs.srt"], [".srt"], "MIDV-123.mp4", False),
    (["MIDV-123-CD1.mp4", "MIDV-123-CD2.srt"], [".srt"], "MIDV-123-CD1.mp4", False),
    (["MIDV-123-CD1.mp4", "MIDV-123.srt"], [".srt"], "MIDV-123-CD1.mp4", True),
    (["MIDV-123.mp4", "MIDV-123.mkv"], [".srt"], "MIDV-123.mp4", False),
]


@pytest.mark.parametrize(("names", "extensions", "video", "found"), COMPANION_SUBTITLE_CASES)
def test_has_companion_subtitle(tmp_path: Path, names: list[str], extensions: list[str], video: str, found: bool):
    for name in names:
        (tmp_path / name).touch()
    assert has_companion_subtitle.sync(tmp_path / video, extensions) is found


def test_has_companion_subtitle_ignores_directories(tmp_path: Path):
    (tmp_path / "video.mp4").touch()
    (tmp_path / "nested.srt").mkdir()
    assert has_companion_subtitle.sync(tmp_path / "video.mp4", [".srt"]) is False


def test_has_companion_subtitle_missing_directory_is_false(tmp_path: Path):
    assert has_companion_subtitle.sync(tmp_path / "gone" / "video.mp4", [".srt"]) is False


SUBTITLE_ASSOCIATION_CASES = [
    ("MIDV-123.mp4", "MIDV-123.chs.srt", True),
    ("MIDV-123.mp4", "MIDV-123.zh-CN.srt", True),
    ("hhd800.com@MIDV-123.mp4", "MIDV-123.srt", True),
    ("数字番号.mp4", "数字番号.srt", True),
    ("MIDV-123.mp4", "SSIS-001.srt", False),
    ("MIDV-123.mp4", "MIDV-1234.srt", False),
    ("MIDV-123.mp4", "chs.srt", False),
    ("MIDV-123.mp4", "012.ass", False),
    ("MIDV-123-CD1.mp4", "MIDV-123.srt", True),
    ("MIDV-123-CD2.mp4", "MIDV-123.srt", False),
    ("FC2-PPV-1234567.mp4", "FC2-PPV-7654321.srt", False),
    ("foo.bar.baz.mkv", "foo.xyz.srt", False),
    ("[Group] abc.mp4", "[Other] xyz.srt", False),
    ("[Group] abc.mp4", "[Group] xyz.srt", False),
    ("foo.mp4", "foo MIDV-123.srt", False),
    ("MIDV-123.mp4", "MIDV-123.1080p.mp4", True),
    ("CD2/MIDV-123.mp4", "MIDV-123-CD2.srt", True),
    ("CD2/MIDV-123.mp4", "MIDV-123.srt", False),
    ("CD1/MIDV-123.mp4", "MIDV-123.srt", True),
]


@pytest.mark.parametrize(("video", "subtitle", "associated"), SUBTITLE_ASSOCIATION_CASES)
def test_subtitle_association(video: str, subtitle: str, associated: bool):
    """番号对上, 或两侧都解析不出番号时同名, 且分集对得上.

    主名只剥首尾各一段标签: 多剥会把番号或组名本身吃掉, 不同影片因此错配.
    传路径时直接父目录的 `CDn` 参与分集判定.
    """
    assert is_subtitle_of(video, subtitle) is associated


@pytest.mark.parametrize(
    ("min_file_size", "expected"),
    [
        (0, 50 * 1024**2),
        (1, 8 * 1024**2),
        (8 * 1024**2, 8 * 1024**2),
        (20 * 1024**2, 20 * 1024**2),
        (100 * 1024**2, 50 * 1024**2),
    ],
)
def test_foreign_file_size_floor(min_file_size: int, expected: int) -> None:
    """取库的最小视频大小与 50 MB 中较小的一个, 未设置按 50 MB, 且不低于 8 MiB."""
    assert foreign_file_size_floor(min_file_size) == expected


@pytest.mark.parametrize(
    ("name", "downloading"),
    [
        ("a.mp4.part", True),
        ("a.mkv.!qB", True),
        ("a.!ut", True),
        ("a.crdownload", True),
        ("a.tmp", True),
        ("a.mp4.aria2", True),
        ("a.bc!", True),
        ("a.td", True),
        ("A.PART", True),
        ("a.mp4.download", True),
        ("a.!sync", True),
        ("a.mp4.jc!", True),
        ("a.dctmp", True),
        ("a.mp4", False),
        ("a.part.mp4", False),
        ("part", False),
        ("a.nfo", False),
    ],
)
def test_is_download_in_progress(name: str, downloading: bool) -> None:
    assert is_download_in_progress(Path(name)) is downloading


@pytest.mark.parametrize(
    ("name", "archive"),
    [
        ("a.rar", True),
        ("A.ZIP", True),
        ("a.7z", True),
        ("a.7z.001", True),
        ("a.part1.rar", True),
        ("a.r00", True),
        ("a.R17", True),
        ("a.z01", True),
        ("a.0001", False),
        ("a.mp4", False),
        ("a.nfo", False),
        ("rar", False),
        ("a.zipper", False),
        ("a.r0", False),
    ],
)
def test_is_archive(name: str, archive: bool) -> None:
    """压缩包与分卷一律判为共用: 里面装的是什么看不到."""
    assert is_archive(Path(name)) is archive


_ZH = "今天的天气真不错,我们一起去公园散步吧。\n"
_JA = "今日は天気がいいから、公園へ散歩に行きましょう。\n"
_EN = "The weather is really nice today, let us go for a walk.\n"


def _srt(text: str, count: int = 3) -> bytes:
    return "".join(f"{i}\n00:00:0{i},000 --> 00:00:0{i},900\n{text}\n" for i in range(1, count + 1)).encode("utf-8")


def test_judge_companion_subtitles_reports_each_file(tmp_path: Path):
    (tmp_path / "MIDV-123.mp4").touch()
    (tmp_path / "MIDV-123.ja.srt").write_bytes(_srt(_JA))
    (tmp_path / "MIDV-123.zh.srt").write_bytes(_srt(_ZH))
    (tmp_path / "MIDV-123.bin.srt").write_bytes(b"\x00\xff\x81\x00" * 200)
    (tmp_path / "SSIS-001.srt").write_bytes(_srt(_ZH))  # 别部片的字幕不算

    report = judge_companion_subtitles.sync(tmp_path / "MIDV-123.mp4", [".srt"])
    verdicts = {path.name: judgement.verdict for path, judgement in report.files}
    assert verdicts == {
        "MIDV-123.bin.srt": SubtitleVerdict.UNREADABLE,
        "MIDV-123.ja.srt": SubtitleVerdict.JAPANESE,
        "MIDV-123.zh.srt": SubtitleVerdict.CHINESE,
    }
    assert report.has_chinese is True
    assert [path.name for path, _ in report.unreadable] == ["MIDV-123.bin.srt"]


@pytest.mark.parametrize(
    ("files", "extensions", "has_chinese"),
    [
        pytest.param({"MIDV-123.srt": _srt(_EN)}, [".srt"], False, id="english-only"),
        pytest.param({"MIDV-123.srt": _srt(_JA)}, [".srt"], False, id="japanese-only"),
        pytest.param({"MIDV-123.srt": _srt(_ZH)}, [], False, id="discovery-disabled"),
        pytest.param({"MIDV-123.srt": _srt(_ZH)}, [".ass"], False, id="extension-not-listed"),
        pytest.param({"MIDV-123-C.srt": _srt(_ZH)}, [".srt"], True, id="name-marker-and-chinese"),
        pytest.param({}, [".srt"], False, id="no-subtitle-file"),
    ],
)
def test_judge_companion_subtitles_has_chinese(
    tmp_path: Path, files: dict[str, bytes], extensions: list[str], has_chinese: bool
):
    (tmp_path / "MIDV-123.mp4").touch()
    for name, content in files.items():
        (tmp_path / name).write_bytes(content)
    report = judge_companion_subtitles.sync(tmp_path / "MIDV-123.mp4", extensions)
    assert report.has_chinese is has_chinese


def test_judge_companion_subtitles_missing_directory_is_empty(tmp_path: Path):
    report = judge_companion_subtitles.sync(tmp_path / "gone" / "MIDV-123.mp4", [".srt"])
    assert report.files == ()
    assert report.has_chinese is False


def test_judge_subtitle_file_reads_only_the_prefix(tmp_path: Path):
    big = tmp_path / "big.srt"
    # 开头是中文, 总长远超读取上限, 且上限边界落在多字节字符中间.
    big.write_bytes(_srt(_ZH, count=3) + b"\n" + ("字" * SUBTITLE_READ_LIMIT_BYTES).encode("utf-8"))
    assert big.stat().st_size > SUBTITLE_READ_LIMIT_BYTES * 2
    before = big.read_bytes()
    assert judge_subtitle_file(big).verdict is SubtitleVerdict.CHINESE
    assert big.read_bytes() == before  # 只读


def test_judge_subtitle_file_unreadable_path_is_reported_not_raised(tmp_path: Path):
    judgement = judge_subtitle_file(tmp_path / "gone.srt")
    assert judgement.verdict is SubtitleVerdict.UNREADABLE
    assert "读取失败" in judgement.reason
