"""tests for amane.handlers._common -- handler 间共享单元."""

import os
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import structlog.testing

from amane.db import MediaFile, MediaFileStatus
from amane.handlers._common import (
    effective_format3d,
    effective_stereo,
    ensure_oshash,
    finalize_media_file,
    judge_external_subtitle,
    refresh_external_subtitle,
    register_media_file,
    scan_library,
)
from amane.library import LibraryFileKind, LibraryHit, LibraryScan, subtitle_judgement
from amane.library.subtitle_judgement import stat_subtitle
from amane.parsing import StereoFormat
from amane.parsing.subtitle_language import SUBTITLE_RULE_VERSION
from amane.utils.path import path_key

if TYPE_CHECKING:
    from amane.db import Library
    from amane.db.repository import Repository


def _names(hits: list[LibraryHit], kind: LibraryFileKind) -> set[str]:
    return {h.path.name for h in hits if h.kind is kind}


class TestScanLibrary:
    """扫库遍历 + 分类."""

    @pytest.fixture
    def tree(self, tmp_path: Path) -> Path:
        (tmp_path / "a.mp4").touch()
        (tmp_path / "b.txt").touch()
        sub = tmp_path / "sub"
        sub.mkdir()
        (sub / "c.mkv").touch()
        (sub / "d.nfo").touch()
        deep = sub / "deep"
        deep.mkdir()
        (deep / "e.avi").touch()
        return tmp_path

    def test_recursive_media(self, tree: Path):
        hits = scan_library.sync(tree, recursive=True, scan=LibraryScan())
        assert _names(hits, LibraryFileKind.MEDIA) == {"a.mp4", "c.mkv", "e.avi"}
        assert _names(hits, LibraryFileKind.SKIP) == set()
        assert _names(hits, LibraryFileKind.UNWANTED) == set()

    def test_non_recursive_top_level(self, tree: Path):
        hits = scan_library.sync(tree, recursive=False, scan=LibraryScan())
        assert _names(hits, LibraryFileKind.MEDIA) == {"a.mp4"}

    def test_patterns_and_blacklist(self, tree: Path):
        (tree / "广告.html").touch()
        (tree / "trailer.mp4").touch()
        hits = scan_library.sync(
            tree,
            recursive=True,
            scan=LibraryScan(patterns=["*.txt", "*.nfo"], trailer_pattern="(?i)trailer", blacklist_patterns=["广告"]),
        )
        assert _names(hits, LibraryFileKind.MEDIA) == {"b.txt", "d.nfo"}
        assert _names(hits, LibraryFileKind.SKIP) == {"trailer.mp4"}
        assert _names(hits, LibraryFileKind.UNWANTED) == {"广告.html"}

    def test_empty_dir(self, tmp_path: Path):
        assert scan_library.sync(tmp_path, recursive=True, scan=LibraryScan()) == []

    def test_directories_and_trash_omitted(self, tree: Path):
        (tree / "fake.mp4").mkdir()
        trash = tree / ".amane_trash"
        trash.mkdir()
        (trash / "ad.mp4").touch()
        hits = scan_library.sync(tree, recursive=True, scan=LibraryScan())
        assert all(h.path.is_file() for h in hits)
        assert {h.path.name for h in hits} == {"a.mp4", "c.mkv", "e.avi"}

    def test_min_file_size(self, tree: Path):
        (tree / "a.mp4").write_bytes(b"x" * 10)
        (tree / "sub" / "c.mkv").write_bytes(b"x" * 100)
        (tree / "sub" / "deep" / "e.avi").write_bytes(b"x" * 100)
        hits = scan_library.sync(tree, recursive=True, scan=LibraryScan(min_file_size=50))
        assert _names(hits, LibraryFileKind.MEDIA) == {"c.mkv", "e.avi"}
        assert _names(hits, LibraryFileKind.UNWANTED) == {"a.mp4"}

    @pytest.mark.asyncio
    async def test_in_thread_matches_sync(self, tree: Path):
        scan = LibraryScan()
        assert await scan_library(tree, recursive=True, scan=scan) == scan_library.sync(tree, recursive=True, scan=scan)


class TestEnsureOshash:
    """按需计算指纹; 已有值不重算, 失败留 None."""

    @pytest.mark.asyncio
    async def test_computes_and_persists(self, repo: Repository, tmp_path):
        video = tmp_path / "MIDV-123.mkv"
        video.write_bytes(bytes(range(256)) * (65536 * 2 // 256))
        media = await repo.create_media_file(library_id=1, path=str(video))
        assert media.id is not None
        assert await ensure_oshash(repo, media) == "a0601fdf9f610000"
        stored = await repo.get_media_file(media.id)
        assert stored is not None
        assert stored.oshash == "a0601fdf9f610000"

    @pytest.mark.asyncio
    async def test_reuses_existing(self, repo: Repository):
        media = await repo.create_media_file(library_id=1, path="/nope.mp4")
        assert media.id is not None
        await repo.update_media_file(media.id, oshash="already")
        media = await repo.get_media_file(media.id)
        assert media is not None
        assert await ensure_oshash(repo, media) == "already"

    @pytest.mark.asyncio
    async def test_tiny_file_stays_none(self, repo: Repository, tmp_path):
        video = tmp_path / "MIDV-123.mp4"
        video.write_bytes(b"tiny")
        media = await repo.create_media_file(library_id=1, path=str(video))
        assert media.id is not None
        assert await ensure_oshash(repo, media) is None
        stored = await repo.get_media_file(media.id)
        assert stored is not None
        assert stored.oshash is None


class TestFinalizeMediaFile:
    """标记 MediaFile 已刮削并关联 Metadata."""

    @pytest.mark.asyncio
    async def test_updates_status_and_metadata(self, repo: Repository):
        media = await repo.create_media_file(library_id=1, path="/m/ABC-123.mp4")
        assert media.id is not None
        await finalize_media_file(repo, media.id, metadata_id=42)

        updated = await repo.get_media_file(media.id)
        assert updated is not None
        assert updated.status == MediaFileStatus.SCRAPED
        assert updated.metadata_id == 42

    @pytest.mark.asyncio
    async def test_none_media_file_id_is_noop(self, repo: Repository):
        # 不应抛异常
        await finalize_media_file(repo, None, metadata_id=42)

    @pytest.mark.asyncio
    async def test_none_metadata_id_still_marks_scraped(self, repo: Repository):
        media = await repo.create_media_file(library_id=1, path="/m/ABC-456.mp4")
        assert media.id is not None
        await finalize_media_file(repo, media.id, metadata_id=None)

        updated = await repo.get_media_file(media.id)
        assert updated is not None
        assert updated.status == MediaFileStatus.SCRAPED


CHINESE_SRT = "1\n00:00:01,000 --> 00:00:03,000\n今天的天气真不错,我们一起去公园散步吧。\n\n2\n00:00:04,000 --> 00:00:06,000\n好的,我马上就来,请你稍等一下。\n"
JAPANESE_SRT = "1\n00:00:01,000 --> 00:00:03,000\n今日は天気がいいから、公園へ散歩に行きましょう。\n\n2\n00:00:04,000 --> 00:00:06,000\nはい、すぐに行きますので、少し待ってください。\n"
ENGLISH_SRT = "1\n00:00:01,000 --> 00:00:03,000\nThe weather is really nice today, let us go for a walk.\n"


def _library_id(library: Library) -> int:
    assert library.id is not None
    return library.id


class TestExternalSubtitle:
    """登记与改 path 时的同目录字幕检查: 事实 (有字幕文件) 与判定 (正文是否中文) 分列, 中字取生效值."""

    @staticmethod
    async def _library(repo: Repository, tmp_path: Path, extensions: list[str] | None = None) -> Library:
        library = await repo.create_library(
            name="t", path=str(tmp_path), subtitle_extensions=[".srt"] if extensions is None else extensions
        )
        assert library.id is not None
        return library

    @pytest.mark.asyncio
    async def test_register_media_file_records_fact_verdict_and_basis(self, repo: Repository, tmp_path: Path):
        (tmp_path / "MIDV-001.mp4").touch()
        (tmp_path / "MIDV-001.chs.srt").write_text(CHINESE_SRT, encoding="utf-8")
        library = await self._library(repo, tmp_path)

        media = await register_media_file(repo, _library_id(library), tmp_path / "MIDV-001.mp4", library=library)
        assert media.id is not None
        stored = await repo.get_media_file(media.id)
        assert stored is not None
        assert (stored.has_external_subtitle, stored.chinese_subtitle, stored.has_subtitle) == (True, True, True)
        record = stored.subtitle_judgement
        assert record is not None
        assert (record["outcome"], record["chinese"], record["rule_version"]) == (
            "chinese",
            True,
            SUBTITLE_RULE_VERSION,
        )
        assert record["code_version"]
        assert record["judged_at"]
        (entry,) = record["files"]
        assert entry["path"] == str(tmp_path / "MIDV-001.chs.srt")
        assert entry["verdict"] == "chinese"
        assert entry["encoding"] == "utf-8"
        assert {"size", "mtime_ns", "han_ratio", "kana_ratio", "zh_only_ratio", "letters", "reason"} <= entry.keys()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("content", "outcome"),
        [
            pytest.param(JAPANESE_SRT.encode("utf-8"), "japanese", id="japanese"),
            pytest.param(ENGLISH_SRT.encode("utf-8"), "other", id="english"),
            pytest.param(b"\x00\xff\x81\x00" * 200, "unreadable", id="binary"),
            pytest.param(b"", "unreadable", id="empty"),
        ],
    )
    async def test_non_chinese_subtitle_keeps_fact_but_gives_no_mark(
        self, repo: Repository, tmp_path: Path, content: bytes, outcome: str
    ):
        (tmp_path / "MIDV-005.mp4").touch()
        (tmp_path / "MIDV-005.srt").write_bytes(content)
        library = await self._library(repo, tmp_path)

        media = await register_media_file(repo, _library_id(library), tmp_path / "MIDV-005.mp4", library=library)
        assert (media.has_external_subtitle, media.chinese_subtitle, media.has_subtitle) == (True, False, False)
        assert media.subtitle_judgement is not None
        assert media.subtitle_judgement["outcome"] == outcome

    @pytest.mark.asyncio
    async def test_scan_hit_subtitles_are_used_without_listing_the_directory(self, repo: Repository, tmp_path: Path):
        video = tmp_path / "MIDV-007.mp4"
        video.touch()
        subtitle = tmp_path / "MIDV-007.srt"
        subtitle.write_text(CHINESE_SRT, encoding="utf-8")
        library = await self._library(repo, tmp_path)
        file = stat_subtitle(subtitle)
        assert file is not None

        # 命中里的字幕为空元组: 以扫描为准, 不再自己列目录.
        empty = LibraryHit(video, LibraryFileKind.MEDIA, subtitles=())
        media = await register_media_file(repo, _library_id(library), video, library=library, scan_hit=empty)
        assert (media.has_external_subtitle, media.chinese_subtitle) == (False, False)
        assert media.subtitle_judgement is not None
        assert media.subtitle_judgement["outcome"] == "none"

        other = tmp_path / "MIDV-008.mp4"
        other.touch()
        hit = LibraryHit(other, LibraryFileKind.MEDIA, subtitles=(file,))
        media = await register_media_file(repo, _library_id(library), other, library=library, scan_hit=hit)
        assert (media.has_external_subtitle, media.chinese_subtitle) == (True, True)

    @pytest.mark.asyncio
    async def test_register_media_file_without_library_leaves_all_unset(self, repo: Repository, tmp_path: Path):
        (tmp_path / "MIDV-002.mp4").touch()
        (tmp_path / "MIDV-002.srt").write_text(CHINESE_SRT, encoding="utf-8")

        media = await register_media_file(repo, 1, tmp_path / "MIDV-002.mp4")
        assert (media.has_external_subtitle, media.chinese_subtitle, media.subtitle_judgement) == (False, None, None)

    @pytest.mark.asyncio
    async def test_refresh_follows_the_subtitle_on_disk(self, repo: Repository, tmp_path: Path):
        video = tmp_path / "MIDV-003.mp4"
        video.touch()
        subtitle = tmp_path / "MIDV-003.srt"
        subtitle.write_text(CHINESE_SRT, encoding="utf-8")
        library = await self._library(repo, tmp_path)

        media = await register_media_file(repo, _library_id(library), video, library=library)
        assert media.id is not None
        assert media.has_subtitle is True

        subtitle.write_text(ENGLISH_SRT, encoding="utf-8")  # 换成英文字幕: 文件仍在, 不再算中字
        await refresh_external_subtitle(repo, media, library)
        assert (media.has_external_subtitle, media.chinese_subtitle, media.has_subtitle) == (True, False, False)

        subtitle.write_text(CHINESE_SRT, encoding="utf-8")
        await refresh_external_subtitle(repo, media, library)
        assert (media.has_external_subtitle, media.chinese_subtitle, media.has_subtitle) == (True, True, True)

        subtitle.unlink()
        await refresh_external_subtitle(repo, media, library)
        assert (media.has_external_subtitle, media.chinese_subtitle, media.has_subtitle) == (False, False, False)
        assert media.subtitle_judgement is not None
        assert media.subtitle_judgement["outcome"] == "none"
        stored = await repo.get_media_file(media.id)
        assert stored is not None
        assert (stored.has_external_subtitle, stored.chinese_subtitle, stored.has_subtitle) == (False, False, False)

    @pytest.mark.asyncio
    async def test_discovery_disabled_records_the_reason(self, repo: Repository, tmp_path: Path):
        video = tmp_path / "MIDV-009.mp4"
        video.touch()
        (tmp_path / "MIDV-009.srt").write_text(CHINESE_SRT, encoding="utf-8")
        library = await self._library(repo, tmp_path, extensions=[])

        media = await register_media_file(repo, _library_id(library), video, library=library)
        assert (media.has_external_subtitle, media.chinese_subtitle, media.has_subtitle) == (False, False, False)
        assert media.subtitle_judgement is not None
        assert media.subtitle_judgement["outcome"] == "disabled"

    @pytest.mark.asyncio
    async def test_unchanged_subtitle_is_not_read_again(
        self, repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        video = tmp_path / "MIDV-010.mp4"
        video.touch()
        subtitle = tmp_path / "MIDV-010.srt"
        subtitle.write_text(CHINESE_SRT, encoding="utf-8")
        library = await self._library(repo, tmp_path)
        media = await register_media_file(repo, _library_id(library), video, library=library)
        first = media.subtitle_judgement
        assert first is not None

        reads: list[Path] = []
        real = subtitle_judgement.judge_subtitle_file

        def counting(path: Path):
            reads.append(path)
            return real(path)

        monkeypatch.setattr(subtitle_judgement, "judge_subtitle_file", counting)

        await refresh_external_subtitle(repo, media, library)
        assert reads == []
        assert media.subtitle_judgement == first  # 沿用旧记录, judged_at 也不变

        subtitle.write_text(ENGLISH_SRT, encoding="utf-8")  # 大小变了: 重读
        await refresh_external_subtitle(repo, media, library)
        assert reads == [subtitle]

        await refresh_external_subtitle(repo, media, library)
        assert reads == [subtitle]

    @pytest.mark.asyncio
    async def test_same_size_but_new_mtime_is_read_again(
        self, repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        video = tmp_path / "MIDV-011.mp4"
        video.touch()
        subtitle = tmp_path / "MIDV-011.srt"
        subtitle.write_text(CHINESE_SRT, encoding="utf-8")
        library = await self._library(repo, tmp_path)
        media = await register_media_file(repo, _library_id(library), video, library=library)
        reads: list[Path] = []
        real = subtitle_judgement.judge_subtitle_file
        monkeypatch.setattr(subtitle_judgement, "judge_subtitle_file", lambda path: (reads.append(path), real(path))[1])

        info = subtitle.stat()
        os.utime(subtitle, ns=(info.st_atime_ns, info.st_mtime_ns + 5_000_000_000))
        await refresh_external_subtitle(repo, media, library)
        assert reads == [subtitle]

    @pytest.mark.asyncio
    async def test_rule_version_change_forces_rejudging(
        self, repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        video = tmp_path / "MIDV-012.mp4"
        video.touch()
        (tmp_path / "MIDV-012.srt").write_text(CHINESE_SRT, encoding="utf-8")
        library = await self._library(repo, tmp_path)
        media = await register_media_file(repo, _library_id(library), video, library=library)
        reads: list[Path] = []
        real = subtitle_judgement.judge_subtitle_file
        monkeypatch.setattr(subtitle_judgement, "judge_subtitle_file", lambda path: (reads.append(path), real(path))[1])
        monkeypatch.setattr(subtitle_judgement, "SUBTITLE_RULE_VERSION", SUBTITLE_RULE_VERSION + 1)

        await refresh_external_subtitle(repo, media, library)
        assert len(reads) == 1
        assert media.subtitle_judgement is not None
        assert media.subtitle_judgement["rule_version"] == SUBTITLE_RULE_VERSION + 1

    @pytest.mark.asyncio
    async def test_code_version_is_not_a_cache_key(
        self, repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        video = tmp_path / "MIDV-013.mp4"
        video.touch()
        (tmp_path / "MIDV-013.srt").write_text(CHINESE_SRT, encoding="utf-8")
        library = await self._library(repo, tmp_path)
        media = await register_media_file(repo, _library_id(library), video, library=library)
        reads: list[Path] = []
        real = subtitle_judgement.judge_subtitle_file
        monkeypatch.setattr(subtitle_judgement, "judge_subtitle_file", lambda path: (reads.append(path), real(path))[1])
        monkeypatch.setattr(subtitle_judgement, "code_version", lambda: "another-build")

        await refresh_external_subtitle(repo, media, library)
        assert reads == []

    @pytest.mark.asyncio
    async def test_library_subtitle_switch_change_invalidates_the_cache(
        self, repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """库的字幕发现开关变了: 字幕文件没变也不沿用旧记录, 关掉记 disabled, 再打开重新读."""
        video = tmp_path / "MIDV-014.mp4"
        video.touch()
        (tmp_path / "MIDV-014.srt").write_text(CHINESE_SRT, encoding="utf-8")
        library = await self._library(repo, tmp_path)
        media = await register_media_file(repo, _library_id(library), video, library=library)
        assert media.has_subtitle is True
        reads: list[Path] = []
        real = subtitle_judgement.judge_subtitle_file
        monkeypatch.setattr(subtitle_judgement, "judge_subtitle_file", lambda path: (reads.append(path), real(path))[1])

        closed = library.model_copy(update={"subtitle_extensions": []})
        await refresh_external_subtitle(repo, media, closed)
        assert (media.has_external_subtitle, media.chinese_subtitle, media.has_subtitle) == (False, False, False)
        assert media.subtitle_judgement is not None
        assert media.subtitle_judgement["outcome"] == "disabled"
        assert reads == []

        await refresh_external_subtitle(repo, media, library)  # 重新打开: 旧的 disabled 记录不能沿用
        assert media.subtitle_judgement["outcome"] == "chinese"
        assert reads == [tmp_path / "MIDV-014.srt"]
        assert media.has_subtitle is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("name", ["MIDV-004-C.mp4", "MIDV-004-UC.mp4", "MIDV-004 中字.mp4", "[简中]MIDV-004.mp4"])
    async def test_name_marker_without_subtitle_file_gives_no_mark(self, repo: Repository, tmp_path: Path, name: str):
        video = tmp_path / name
        video.touch()
        library = await self._library(repo, tmp_path)

        media = await register_media_file(repo, _library_id(library), video, library=library)
        assert (media.has_external_subtitle, media.has_subtitle) == (False, False)
        assert media.subtitle_judgement is not None
        assert media.subtitle_judgement["outcome"] == "none"

    @pytest.mark.asyncio
    async def test_unjudged_row_falls_back_to_the_fact(self, repo: Repository):
        media = await repo.create_media_file(library_id=1, path="/m/ABC-123.mp4", has_external_subtitle=True)
        assert media.chinese_subtitle is None
        assert media.has_subtitle is True
        plain = await repo.create_media_file(library_id=1, path="/m/ABC-124.mp4")
        assert plain.has_subtitle is False

    @pytest.mark.asyncio
    async def test_unreadable_subtitle_is_logged_with_path_and_reason(self, tmp_path: Path):
        video = tmp_path / "MIDV-006.mp4"
        video.touch()
        bad = tmp_path / "MIDV-006.srt"
        bad.write_bytes(b"\x00\xff\x81\x00" * 200)

        with structlog.testing.capture_logs() as logs:
            state = await judge_external_subtitle(video, [".srt"])
        assert (state.has_external_subtitle, state.chinese_subtitle) == (True, False)
        unreadable = [entry for entry in logs if entry["event"] == "external subtitle unreadable"]
        assert len(unreadable) == 1
        assert unreadable[0]["log_level"] == "warning"
        assert unreadable[0]["path"] == str(bad)
        assert unreadable[0]["verdict"] == "unreadable"
        assert unreadable[0]["reason"]


@pytest.mark.parametrize(
    ("manual", "size", "is_vr", "expected"),
    [
        # 具体格式: 手动值优先, 其次 VR 条目按宽高猜
        (StereoFormat.HSBS, None, False, "HSBS"),
        (StereoFormat.HSBS, (1000, 1000), True, "HSBS"),
        (None, (3840, 1920), True, "FSBS"),
        (None, (1920, 1920), True, "FTAB"),
        # 手动设为 NONE: 明确没有, 写 "NONE" (补丁据此删除)
        (StereoFormat.NONE, (3840, 1920), True, "NONE"),
        (StereoFormat.NONE, None, False, "NONE"),
        # 未知: None, 不碰 NFO 里已有的值
        (None, (1920, 1080), True, None),  # VR 但猜不出排布
        (None, None, True, None),  # VR 但没有实测宽高
        (None, (3840, 1920), False, None),  # 非 VR 且没有手动值, 不猜
        (None, None, False, None),
    ],
)
def test_effective_format3d(
    manual: StereoFormat | None, size: tuple[int, int] | None, is_vr: bool, expected: str | None
) -> None:
    media = MediaFile(
        library_id=1,
        path="/v/A-1.mp4",
        path_key=path_key("/v/A-1.mp4"),
        stereo_format=manual,
        video_width=size[0] if size else None,
        video_height=size[1] if size else None,
    )
    assert effective_format3d(media) == (manual.value if manual else None)
    assert effective_stereo(media, is_vr=is_vr) == expected
