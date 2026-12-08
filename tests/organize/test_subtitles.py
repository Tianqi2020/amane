"""同目录字幕发现: 番号匹配, 番号解析不出时按同名, 两者都受分集约束."""

from pathlib import Path
from typing import NamedTuple

import pytest

from amane.library import DEFAULT_SUBTITLE_EXTENSIONS
from amane.organize import discover_subtitles


def _touch(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    return path


class _Case(NamedTuple):
    id: str
    files: tuple[str, ...]
    video: str
    extensions: tuple[str, ...]
    expected: tuple[str, ...]


_NUMBER_CD_FILES: tuple[str, ...] = (
    "ABC-123-CD1.mp4",
    "ABC-123-CD2.mp4",
    "DEF-456-CD1.mp4",
    "DEF-456-CD2.mp4",
    "ABC-123-CD1.chs.srt",
    "ABC-123-CD1.en.srt",
    "ABC-123-CD2.chs.srt",
    "ABC-123-CD2.en.srt",
    "DEF-456-CD1.srt",
    "DEF-456-CD2.ass",
)


CASES: tuple[_Case, ...] = (
    _Case(
        "same-number-with-language-suffix",
        ("MIDV-123.mp4", "MIDV-123.zh.ass", "MIDV-123.chs.srt", "notes.txt"),
        "MIDV-123.mp4",
        DEFAULT_SUBTITLE_EXTENSIONS,
        ("MIDV-123.chs.srt", "MIDV-123.zh.ass"),
    ),
    _Case(
        "unparsed-sibling-names-are-not-subtitles",
        ("MIDV-123.mp4", "chs.srt", "简体中文.srt", "chs.ass"),
        "MIDV-123.mp4",
        DEFAULT_SUBTITLE_EXTENSIONS,
        (),
    ),
    _Case(
        "empty-extensions-discovers-none",
        ("MIDV-123.mp4", "MIDV-123.chs.srt"),
        "MIDV-123.mp4",
        (),
        (),
    ),
    _Case(
        "filters-by-configured-ext",
        ("MIDV-123.mp4", "MIDV-123.a.srt", "MIDV-123.b.ass", "MIDV-123.c.vtt"),
        "MIDV-123.mp4",
        (".srt",),
        ("MIDV-123.a.srt",),
    ),
    _Case(
        "suffix-case-insensitive",
        ("MIDV-123.mp4", "MIDV-123.SRT"),
        "MIDV-123.mp4",
        (".srt",),
        ("MIDV-123.SRT",),
    ),
    _Case(
        "does-not-recurse",
        ("MIDV-123.mp4", "subs/MIDV-123.srt"),
        "MIDV-123.mp4",
        DEFAULT_SUBTITLE_EXTENSIONS,
        (),
    ),
    _Case(
        "cd1-takes-own-cd-only",
        ("MIDV-123-CD1.mp4", "MIDV-123-CD2.mp4", "MIDV-123-CD1.srt", "MIDV-123-CD2.ass"),
        "MIDV-123-CD1.mp4",
        DEFAULT_SUBTITLE_EXTENSIONS,
        ("MIDV-123-CD1.srt",),
    ),
    _Case(
        "cd2-takes-own-cd-only",
        ("MIDV-123-CD1.mp4", "MIDV-123-CD2.mp4", "MIDV-123-CD1.srt", "MIDV-123-CD2.ass"),
        "MIDV-123-CD2.mp4",
        DEFAULT_SUBTITLE_EXTENSIONS,
        ("MIDV-123-CD2.ass",),
    ),
    _Case(
        "unnumbered-video-takes-only-same-cd",
        ("MIDV-123.mp4", "MIDV-123-CD2.mp4", "MIDV-123.srt", "MIDV-123-CD2.ass"),
        "MIDV-123.mp4",
        DEFAULT_SUBTITLE_EXTENSIONS,
        ("MIDV-123.srt",),
    ),
    _Case(
        "cd1-ignores-sibling-trailer",
        ("MIDV-123-CD1.mp4", "trailer.mp4", "MIDV-123-CD1.srt", "MIDV-123.srt"),
        "MIDV-123-CD1.mp4",
        DEFAULT_SUBTITLE_EXTENSIONS,
        ("MIDV-123-CD1.srt", "MIDV-123.srt"),
    ),
    _Case(
        "flat-takes-only-same-number",
        ("ABC-123.mp4", "ABC-123.srt", "DEF-456.mp4", "DEF-456.srt"),
        "ABC-123.mp4",
        DEFAULT_SUBTITLE_EXTENSIONS,
        ("ABC-123.srt",),
    ),
    _Case(
        "rejects-other-catalog-number",
        ("MIDV-123.mp4", "SSIS-001.srt"),
        "MIDV-123.mp4",
        DEFAULT_SUBTITLE_EXTENSIONS,
        (),
    ),
    _Case(
        "rejects-shorter-catalog-prefix",
        ("MIDV-123.mp4", "MIDV-12.ass"),
        "MIDV-123.mp4",
        DEFAULT_SUBTITLE_EXTENSIONS,
        (),
    ),
    _Case(
        "same-number-wrong-cd-rejected",
        ("MIDV-123-CD1.mp4", "MIDV-123-CD2.srt"),
        "MIDV-123-CD1.mp4",
        DEFAULT_SUBTITLE_EXTENSIONS,
        (),
    ),
    _Case(
        "same-number-same-cd-rejects-other",
        ("MIDV-123-CD1.mp4", "MIDV-123-CD1.srt", "SSIS-001-CD1.srt"),
        "MIDV-123-CD1.mp4",
        DEFAULT_SUBTITLE_EXTENSIONS,
        ("MIDV-123-CD1.srt",),
    ),
    _Case(
        "number-match-is-case-insensitive",
        ("MIDV-123.mp4", "midv-123.srt"),
        "MIDV-123.mp4",
        DEFAULT_SUBTITLE_EXTENSIONS,
        ("midv-123.srt",),
    ),
    _Case(
        "space-normalized-number-matches",
        ("MIDV-123.mp4", "MIDV 123.ass"),
        "MIDV-123.mp4",
        DEFAULT_SUBTITLE_EXTENSIONS,
        ("MIDV 123.ass",),
    ),
    _Case(
        "bracketed-release-name-matches-by-number",
        ("MIDV-123.mp4", "[Group] MIDV-123 [1080p].srt"),
        "MIDV-123.mp4",
        DEFAULT_SUBTITLE_EXTENSIONS,
        ("[Group] MIDV-123 [1080p].srt",),
    ),
    _Case(
        "digits-only-name-is-not-associated",
        ("MIDV-123.mp4", "012.ass"),
        "MIDV-123.mp4",
        DEFAULT_SUBTITLE_EXTENSIONS,
        (),
    ),
    _Case(
        "unnumbered-video-takes-only-same-name",
        ("abc.mp4", "abc.srt", "chs.srt"),
        "abc.mp4",
        DEFAULT_SUBTITLE_EXTENSIONS,
        ("abc.srt",),
    ),
    _Case(
        "number1-cd1-takes-own-langs-not-other-number-or-cd",
        _NUMBER_CD_FILES,
        "ABC-123-CD1.mp4",
        DEFAULT_SUBTITLE_EXTENSIONS,
        ("ABC-123-CD1.chs.srt", "ABC-123-CD1.en.srt"),
    ),
    _Case(
        "number1-cd2-takes-own-langs-not-cd1",
        _NUMBER_CD_FILES,
        "ABC-123-CD2.mp4",
        DEFAULT_SUBTITLE_EXTENSIONS,
        ("ABC-123-CD2.chs.srt", "ABC-123-CD2.en.srt"),
    ),
    _Case(
        "number2-cd1-takes-own-not-number1",
        _NUMBER_CD_FILES,
        "DEF-456-CD1.mp4",
        DEFAULT_SUBTITLE_EXTENSIONS,
        ("DEF-456-CD1.srt",),
    ),
    _Case(
        "number2-cd2-takes-own-not-number1",
        _NUMBER_CD_FILES,
        "DEF-456-CD2.mp4",
        DEFAULT_SUBTITLE_EXTENSIONS,
        ("DEF-456-CD2.ass",),
    ),
    _Case(
        "same-number-unmarked-follows-cd1-not-cd2-or-other-number",
        (
            *_NUMBER_CD_FILES,
            "ABC-123.srt",
        ),
        "ABC-123-CD1.mp4",
        DEFAULT_SUBTITLE_EXTENSIONS,
        ("ABC-123-CD1.chs.srt", "ABC-123-CD1.en.srt", "ABC-123.srt"),
    ),
    _Case(
        "same-number-unmarked-rejected-by-cd2",
        (
            *_NUMBER_CD_FILES,
            "ABC-123.srt",
        ),
        "ABC-123-CD2.mp4",
        DEFAULT_SUBTITLE_EXTENSIONS,
        ("ABC-123-CD2.chs.srt", "ABC-123-CD2.en.srt"),
    ),
)


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
def test_discover_subtitles(case: _Case, tmp_path: Path) -> None:
    folder = tmp_path / "inbox"
    for rel in case.files:
        _touch(folder / rel)
    video = folder / case.video
    found = discover_subtitles.sync(video, case.extensions)
    assert [p.name for p in found] == list(case.expected)


@pytest.mark.asyncio(loop_scope="function")
async def test_place_subtitles_follow_renamed_video_without_collision(tmp_path: Path) -> None:
    """视频带 -C 改名: 各字幕跟随新视频名并保留各自语言后缀, 互不撞名."""
    from amane.db.models import Library, Metadata
    from amane.enums import MoveMode
    from amane.organize import place_subtitles
    from amane.parsing import parse_file_info

    lib_root = tmp_path / "lib"
    src_dir = tmp_path / "in"
    src_dir.mkdir()
    video = _touch(src_dir / "XVSR-807.mp4")
    subs = [_touch(src_dir / name) for name in ("XVSR-807.chs.srt", "XVSR-807.cht.srt", "XVSR-807.srt")]
    dest_dir = lib_root / "XVSR-807"
    dest = dest_dir / "XVSR-807-C.mp4"
    library = Library(name="t", path=str(lib_root), video_template="{number}/{number}[-{sub?}].{ext}")

    conflicts = await place_subtitles(
        subs,
        video,
        dest,
        library,
        Metadata(number="XVSR-807"),
        parse_file_info(path=video, has_external_subtitle=True),
        MoveMode.COPY,
        (),
    )

    assert conflicts == []
    assert sorted(p.name for p in dest_dir.iterdir()) == ["XVSR-807-C.chs.srt", "XVSR-807-C.cht.srt", "XVSR-807-C.srt"]


@pytest.mark.asyncio(loop_scope="function")
async def test_place_subtitles_collision_falls_back_to_source_name(tmp_path: Path) -> None:
    """新模板下撞名的字幕 (排序靠后) 退回保留源文件名; 退回后仍撞才记冲突."""
    from amane.db.models import Library, Metadata
    from amane.enums import MoveMode
    from amane.organize import place_subtitles
    from amane.parsing import parse_file_info

    lib_root = tmp_path / "lib"
    src_dir = tmp_path / "in"
    src_dir.mkdir()
    video = _touch(src_dir / "NSFS-039-CD1.mp4")
    subs = [_touch(src_dir / name) for name in ("NSFS-039-CD1.srt", "NSFS-039.srt")]
    dest_dir = lib_root / "NSFS-039"
    dest = dest_dir / "NSFS-039-CD1.mp4"
    library = Library(name="t", path=str(lib_root))
    args = (video, dest, library, Metadata(number="NSFS-039"), parse_file_info(path=video), MoveMode.COPY, ())

    conflicts = await place_subtitles(subs, *args)

    assert conflicts == []
    assert sorted(p.name for p in dest_dir.iterdir()) == ["NSFS-039-CD1.srt", "NSFS-039.srt"]

    # 再整理一次: 两个目标都已占用, 走现有冲突处理
    conflicts = await place_subtitles(subs, *args)
    assert sorted(c.source.name for c in conflicts) == ["NSFS-039-CD1.srt", "NSFS-039.srt"]
