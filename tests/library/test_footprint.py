"""显式来源展开: 由选中项求作品的完整足迹."""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from amane.library import FootprintNotice, FootprintNoticeKind, InventoryEntryKind, InventoryReason, build_footprint
from amane.library.cleanup import footprint as footprint_module
from tests.helpers import requires_symlink

if TYPE_CHECKING:
    from amane.db.repository import Repository


class TestFootprint:
    async def _seed(self, repo: Repository, tmp_path: Path, *, video_dir_rel: str = "Studio/NSFS-039"):
        from amane.db.models import MediaFileStatus

        root = tmp_path / "lib"
        video_dir = root / video_dir_rel if video_dir_rel else root
        video_dir.mkdir(parents=True, exist_ok=True)
        video = video_dir / "NSFS-039.mp4"
        video.write_bytes(b"v" * 100)
        (video_dir / "NSFS-039.nfo").write_text("nfo")
        (video_dir / "NSFS-039.zh.srt").write_text("sub")
        (video_dir / "cover.jpg").write_bytes(b"cover")
        lib = await repo.create_library(name="t", path=str(root), write_nfo=True)
        assert lib.id is not None
        meta = await repo.upsert_metadata(number="NSFS-039", studio="Studio")
        assert meta.id is not None
        item = await repo.create_media_file(
            lib.id, path=str(video), number="NSFS-039", status=MediaFileStatus.SCRAPED, metadata_id=meta.id
        )
        return lib, {meta.id: meta}, item, video

    @pytest.mark.asyncio(loop_scope="function")
    async def test_file_only_lists_products_and_subtitles(self, repo: Repository, tmp_path: Path) -> None:
        lib, metas, item, video = await self._seed(repo, tmp_path)

        outcome = build_footprint.sync(
            library=lib,
            items=[item],
            indexed=[item],
            metas=metas,
            include_work_dir=False,
        )

        names = sorted(entry.path.name for entry in outcome.inventory.entries)
        assert names == ["NSFS-039.mp4", "NSFS-039.nfo", "NSFS-039.zh.srt"]
        assert outcome.notices == []
        assert all(entry.reason is InventoryReason.EXPLICIT for entry in outcome.inventory.entries)
        assert video.exists()

    @pytest.mark.asyncio(loop_scope="function")
    async def test_work_dir_lists_everything_inside(self, repo: Repository, tmp_path: Path) -> None:
        """整目录删除按内容展开: 未被索引的同目录文件也在清单里, 用户看得到."""
        lib, metas, item, _video = await self._seed(repo, tmp_path)

        outcome = build_footprint.sync(
            library=lib,
            items=[item],
            indexed=[item],
            metas=metas,
            include_work_dir=True,
        )

        names = sorted(entry.path.name for entry in outcome.inventory.entries)
        assert names == ["NSFS-039.mp4", "NSFS-039.nfo", "NSFS-039.zh.srt", "cover.jpg"]
        assert outcome.notices == []

    @pytest.mark.asyncio(loop_scope="function")
    async def test_work_dir_includes_empty_subdirectory(self, repo: Repository, tmp_path: Path) -> None:
        """空子目录自身也是条目: 否则「删除所在目录」会因为残留的空目录而不成立."""
        lib, metas, item, video = await self._seed(repo, tmp_path)
        (video.parent / "empty").mkdir()

        outcome = build_footprint.sync(
            library=lib,
            items=[item],
            indexed=[item],
            metas=metas,
            include_work_dir=True,
        )

        kinds = {entry.path.name: entry.kind for entry in outcome.inventory.entries}
        assert kinds["empty"] is InventoryEntryKind.DIR

    @pytest.mark.asyncio(loop_scope="function")
    async def test_truncation_is_visible(self, repo: Repository, tmp_path: Path) -> None:
        """选中项触顶要标记已截断并说明还有多少没纳入, 否则用户以为整份足迹都在清单里."""
        lib, metas, item, _video = await self._seed(repo, tmp_path)

        outcome = build_footprint.sync(
            library=lib,
            items=[item],
            indexed=[item],
            metas=metas,
            include_work_dir=True,
            limit=1,
        )

        assert len(outcome.inventory.entries) == 1
        assert outcome.inventory.truncated is True
        assert outcome.inventory.dropped == 3
        # 截断不另发提示: 面板按 truncated / dropped 自己给出文案.
        assert outcome.notices == []

    @pytest.mark.asyncio(loop_scope="function")
    async def test_work_dir_refused_when_sibling_indexed(self, repo: Repository, tmp_path: Path) -> None:
        """目录里还有另一条媒体索引时拒绝整目录删除, 并给出原因."""
        from amane.db.models import MediaFileStatus

        lib, metas, item, video = await self._seed(repo, tmp_path)
        assert lib.id is not None
        sibling = video.parent / "NSFS-040.mp4"
        sibling.write_bytes(b"v" * 100)
        metadata_id = next(iter(metas))
        other = await repo.create_media_file(
            lib.id, path=str(sibling), number="NSFS-040", status=MediaFileStatus.SCRAPED, metadata_id=metadata_id
        )

        outcome = build_footprint.sync(
            library=lib,
            items=[item],
            indexed=[item, other],
            metas=metas,
            include_work_dir=True,
        )

        assert outcome.notices == [FootprintNotice(FootprintNoticeKind.WORK_DIR_MULTIPLE, path=video.parent, count=2)]
        names = sorted(entry.path.name for entry in outcome.inventory.entries)
        assert "cover.jpg" not in names

    @pytest.mark.asyncio(loop_scope="function")
    async def test_work_dir_refused_at_library_root(self, repo: Repository, tmp_path: Path) -> None:
        lib, metas, item, _video = await self._seed(repo, tmp_path, video_dir_rel="")

        outcome = build_footprint.sync(
            library=lib,
            items=[item],
            indexed=[item],
            metas=metas,
            include_work_dir=True,
        )

        assert outcome.notices == [FootprintNotice(FootprintNoticeKind.WORK_DIR_IS_ROOT)]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_missing_video_is_notice(self, repo: Repository, tmp_path: Path) -> None:
        """选中的目标缺失要提示; 模板产物本来就可能没写过, 不提示."""
        lib, metas, item, video = await self._seed(repo, tmp_path)
        (video.parent / "NSFS-039.nfo").unlink()
        video.unlink()

        outcome = build_footprint.sync(
            library=lib,
            items=[item],
            indexed=[item],
            metas=metas,
            include_work_dir=False,
        )

        assert [entry.path.name for entry in outcome.inventory.entries] == ["NSFS-039.zh.srt"]
        assert any(notice.kind is FootprintNoticeKind.MISSING for notice in outcome.notices)

    @pytest.mark.asyncio(loop_scope="function")
    async def test_unstattable_video_is_notice(
        self, repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """存在性检查与 stat 之间文件消失 (或挂载盘掉线) 只记一条提示, 不让整次展开失败."""
        lib, metas, item, video = await self._seed(repo, tmp_path)
        lstat = Path.lstat

        def statless(self: Path) -> os.stat_result:
            if self == video:
                raise OSError("mount gone")
            return lstat(self)

        monkeypatch.setattr(Path, "lstat", statless)

        outcome = build_footprint.sync(
            library=lib,
            items=[item],
            indexed=[item],
            metas=metas,
            include_work_dir=False,
        )

        assert [entry.path.name for entry in outcome.inventory.entries] == ["NSFS-039.nfo", "NSFS-039.zh.srt"]
        assert any(notice.kind is FootprintNoticeKind.MISSING for notice in outcome.notices)

    @pytest.mark.asyncio(loop_scope="function")
    async def test_outside_products_left_alone(self, repo: Repository, tmp_path: Path) -> None:
        """链接模式: 面向媒体服务器的那一份写在库外链接树, 清单只收库根内的路径."""
        from amane.db.models import MediaFileStatus

        root = tmp_path / "lib"
        video_dir = root / "Studio" / "NSFS-039"
        video_dir.mkdir(parents=True)
        video = video_dir / "NSFS-039.mp4"
        video.write_bytes(b"v" * 100)
        link_tree = tmp_path / "linktree" / "NSFS-039"
        link_tree.mkdir(parents=True)
        (link_tree / "NSFS-039.nfo").write_text("nfo")
        (link_tree / "poster.jpg").write_bytes(b"poster")
        lib = await repo.create_library(
            name="t", path=str(root), link_template=str(tmp_path / "linktree" / "{number}" / "{number}")
        )
        assert lib.id is not None
        meta = await repo.upsert_metadata(number="NSFS-039", studio="Studio")
        assert meta.id is not None
        item = await repo.create_media_file(
            lib.id, path=str(video), number="NSFS-039", status=MediaFileStatus.SCRAPED, metadata_id=meta.id
        )

        outcome = build_footprint.sync(
            library=lib,
            items=[item],
            indexed=[item],
            metas={meta.id: meta},
            include_work_dir=False,
        )

        assert [entry.path for entry in outcome.inventory.entries] == [video]
        assert outcome.notices == []

    @pytest.mark.asyncio(loop_scope="function")
    async def test_truncation_ignores_paths_outside_root(self, repo: Repository, tmp_path: Path) -> None:
        """库外产物不进清单, 因此也不算「未纳入」: 提示里的数字只数真会进清单的路径."""
        from amane.db.models import MediaFileStatus

        root = tmp_path / "lib"
        video_dir = root / "Studio" / "NSFS-039"
        video_dir.mkdir(parents=True)
        video = video_dir / "NSFS-039.mp4"
        video.write_bytes(b"v" * 100)
        link_tree = tmp_path / "linktree" / "NSFS-039"
        link_tree.mkdir(parents=True)
        (link_tree / "NSFS-039.nfo").write_text("nfo")
        (link_tree / "poster.jpg").write_bytes(b"poster")
        lib = await repo.create_library(
            name="t", path=str(root), link_template=str(tmp_path / "linktree" / "{number}" / "{number}")
        )
        assert lib.id is not None
        meta = await repo.upsert_metadata(number="NSFS-039", studio="Studio")
        assert meta.id is not None
        item = await repo.create_media_file(
            lib.id, path=str(video), number="NSFS-039", status=MediaFileStatus.SCRAPED, metadata_id=meta.id
        )

        outcome = build_footprint.sync(
            library=lib, items=[item], indexed=[item], metas={meta.id: meta}, include_work_dir=False, limit=1
        )

        assert [entry.path for entry in outcome.inventory.entries] == [video]
        assert outcome.inventory.truncated is False
        assert outcome.inventory.dropped == 0

    @requires_symlink
    @pytest.mark.asyncio(loop_scope="function")
    async def test_alias_index_path_is_notice(self, repo: Repository, tmp_path: Path) -> None:
        """库根与索引写法不一致 (旧库的符号链接别名) 时给出可操作的提示, 而不是静默什么都不删."""
        from amane.db.models import MediaFileStatus

        root = tmp_path / "lib"
        video_dir = root / "Studio" / "NSFS-039"
        video_dir.mkdir(parents=True)
        video = video_dir / "NSFS-039.mp4"
        video.write_bytes(b"v" * 100)
        alias = tmp_path / "alias"
        alias.symlink_to(root, target_is_directory=True)
        lib = await repo.create_library(name="t", path=str(root))
        assert lib.id is not None
        meta = await repo.upsert_metadata(number="NSFS-039", studio="Studio")
        assert meta.id is not None
        item = await repo.create_media_file(
            lib.id,
            path=str(alias / "Studio" / "NSFS-039" / "NSFS-039.mp4"),
            number="NSFS-039",
            status=MediaFileStatus.SCRAPED,
            metadata_id=meta.id,
        )

        outcome = build_footprint.sync(
            library=lib, items=[item], indexed=[item], metas={meta.id: meta}, include_work_dir=False
        )

        assert outcome.inventory.entries == []
        assert any(notice.kind is FootprintNoticeKind.OUTSIDE_ROOT for notice in outcome.notices)

    @pytest.mark.asyncio(loop_scope="function")
    async def test_work_dir_surrogate_is_not_expanded(
        self, repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """工作目录里的目录链接 (Windows 的 junction) 不展开: 库外内容不进删除集合."""
        from amane.db.models import MediaFileStatus

        root = tmp_path / "lib"
        video_dir = root / "Studio" / "NSFS-039"
        outside = tmp_path / "outside"
        (video_dir / "linked").mkdir(parents=True)
        outside.mkdir()
        (outside / "secret.nfo").write_bytes(b"secret")
        video = video_dir / "NSFS-039.mp4"
        video.write_bytes(b"v" * 100)
        lib = await repo.create_library(name="t", path=str(root))
        assert lib.id is not None
        item = await repo.create_media_file(lib.id, path=str(video), number="NSFS-039", status=MediaFileStatus.SCRAPED)
        monkeypatch.setattr(footprint_module, "is_name_surrogate_dir", lambda path: path.name == "linked")

        outcome = build_footprint.sync(library=lib, items=[item], indexed=[item], metas={}, include_work_dir=True)

        paths = {entry.path for entry in outcome.inventory.entries}
        assert video in paths
        assert not any(path.name == "secret.nfo" for path in paths)


class TestSiblingFootprint:
    """同号两部片各在各的目录: 删哪一部, 清单只含它自己的视频、NFO 与图片."""

    async def _seed(self, repo: Repository, tmp_path: Path):
        from amane.db.models import MediaFileStatus

        root = tmp_path / "lib"
        lib = await repo.create_library(name="t", path=str(root), write_nfo=True)
        assert lib.id is not None
        main = await repo.upsert_metadata(number="ABC-123", studio="S1")
        other = await repo.upsert_metadata(number="ABC-123", variant="2009", studio="S1")
        assert main.id is not None and other.id is not None
        files = {}
        for key, meta, folder in (("main", main, "S1/ABC-123"), ("other", other, "S1/ABC-123 (2009)")):
            directory = root / folder
            directory.mkdir(parents=True)
            video = directory / "ABC-123.mp4"
            video.write_bytes(b"v")
            for name in ("ABC-123.nfo", "poster.jpg", "fanart.jpg"):
                (directory / name).write_bytes(b"x")
            files[key] = await repo.create_media_file(
                lib.id, path=str(video), number="ABC-123", status=MediaFileStatus.SCRAPED, metadata_id=meta.id
            )
        return lib, {main.id: main, other.id: other}, files, root

    @pytest.mark.asyncio(loop_scope="function")
    @pytest.mark.parametrize("target", ["main", "other"])
    async def test_only_own_directory_files(self, repo: Repository, tmp_path: Path, target: str) -> None:
        lib, metas, files, root = await self._seed(repo, tmp_path)
        outcome = build_footprint.sync(
            library=lib,
            items=[files[target]],
            indexed=[files["main"], files["other"]],
            metas=metas,
            include_work_dir=False,
        )
        folder = "ABC-123" if target == "main" else "ABC-123 (2009)"
        listed = sorted(entry.path.relative_to(root).as_posix() for entry in outcome.inventory.entries)
        assert listed == sorted(
            f"S1/{folder}/{name}" for name in ("ABC-123.mp4", "ABC-123.nfo", "fanart.jpg", "poster.jpg")
        )
        assert outcome.notices == []

    @pytest.mark.asyncio(loop_scope="function")
    async def test_product_in_other_films_directory_is_dropped(self, repo: Repository, tmp_path: Path) -> None:
        """模板把附属文件指到别的影片的视频目录 (绝对写法) 时, 那些文件不进清单."""
        lib, metas, files, root = await self._seed(repo, tmp_path)
        updated = await repo.update_library(lib.id or 0, nfo_template=str(root / "S1" / "ABC-123" / "shared.nfo"))
        assert updated is not None
        lib = updated
        (root / "S1" / "ABC-123" / "shared.nfo").write_bytes(b"x")
        outcome = build_footprint.sync(
            library=lib,
            items=[files["other"]],
            indexed=[files["main"], files["other"]],
            metas=metas,
            include_work_dir=False,
        )
        assert all("shared.nfo" not in entry.path.name for entry in outcome.inventory.entries)


class TestSharedDirectoryFootprint:
    """本片视频目录之外、或与别的影片共用的目录里的产物, 宁可留下也不进清单."""

    async def _lib(self, repo: Repository, tmp_path: Path, **templates: Any):
        root = tmp_path / "lib"
        root.mkdir()
        lib = await repo.create_library(name="t", path=str(root), write_nfo=True, **templates)
        assert lib.id is not None
        return lib, root

    async def _file(self, repo: Repository, lib_id: int, video: Path, number: str):
        from amane.db.models import MediaFileStatus

        video.parent.mkdir(parents=True, exist_ok=True)
        video.write_bytes(b"v")
        meta = await repo.upsert_metadata(number=number)
        assert meta.id is not None
        media = await repo.create_media_file(
            lib_id, path=str(video), number=number, status=MediaFileStatus.SCRAPED, metadata_id=meta.id
        )
        return meta, media

    def _names(self, outcome, root: Path) -> list[str]:
        return sorted(entry.path.relative_to(root).as_posix() for entry in outcome.inventory.entries)

    @pytest.mark.asyncio(loop_scope="function")
    async def test_unorganized_inbox_with_two_films_keeps_shared_names(self, repo: Repository, tmp_path: Path) -> None:
        """实测 A: 收件夹里两部片并排, poster / fanart / thumb / extrafanart 不知属于谁, 一概不收."""
        lib, root = await self._lib(repo, tmp_path)
        assert lib.id is not None
        meta_a, a = await self._file(repo, lib.id, root / "inbox" / "ABC-123.mp4", "ABC-123")
        meta_b, b = await self._file(repo, lib.id, root / "inbox" / "XYZ-001.mp4", "XYZ-001")
        inbox = root / "inbox"
        for name in ("poster.jpg", "fanart.jpg", "thumb.jpg", "ABC-123.nfo", "XYZ-001.nfo"):
            (inbox / name).write_bytes(b"x")
        (inbox / "extrafanart").mkdir()
        (inbox / "extrafanart" / "1.jpg").write_bytes(b"x")
        outcome = build_footprint.sync(
            library=lib,
            items=[a],
            indexed=[a, b],
            metas={meta_a.id: meta_a, meta_b.id: meta_b},  # type: ignore[dict-item]
            include_work_dir=False,
        )
        assert self._names(outcome, root) == ["inbox/ABC-123.mp4", "inbox/ABC-123.nfo"]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_unindexed_video_beside_also_counts_as_crowded(self, repo: Repository, tmp_path: Path) -> None:
        lib, root = await self._lib(repo, tmp_path)
        assert lib.id is not None
        meta, a = await self._file(repo, lib.id, root / "inbox" / "ABC-123.mp4", "ABC-123")
        (root / "inbox" / "OTHER.mkv").write_bytes(b"v")
        (root / "inbox" / "poster.jpg").write_bytes(b"x")
        outcome = build_footprint.sync(
            library=lib,
            items=[a],
            indexed=[a],
            metas={meta.id or 0: meta},
            include_work_dir=False,  # type: ignore[dict-item]
        )
        assert self._names(outcome, root) == ["inbox/ABC-123.mp4"]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_product_above_video_directory_is_not_listed(self, repo: Repository, tmp_path: Path) -> None:
        """实测 B: 海报模板指到片商目录下共用的 poster.jpg, 在本片目录之外, 不收."""
        lib, root = await self._lib(repo, tmp_path, poster_template="{video_dir}/../poster.jpg")
        assert lib.id is not None
        meta, a = await self._file(repo, lib.id, root / "S1" / "ABC-123" / "ABC-123.mp4", "ABC-123")
        (root / "S1" / "poster.jpg").write_bytes(b"x")
        (root / "S1" / "ABC-123" / "ABC-123.nfo").write_bytes(b"x")
        outcome = build_footprint.sync(
            library=lib,
            items=[a],
            indexed=[a],
            metas={meta.id or 0: meta},
            include_work_dir=False,  # type: ignore[dict-item]
        )
        assert self._names(outcome, root) == ["S1/ABC-123/ABC-123.mp4", "S1/ABC-123/ABC-123.nfo"]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_extrafanart_equal_to_video_directory_is_not_listed(self, repo: Repository, tmp_path: Path) -> None:
        """实测 G: 剧照目录模板落成视频目录本身, 整树删除会连别的影片一起删, 不收."""
        lib, root = await self._lib(repo, tmp_path, extrafanart_template="{link_dir}")
        assert lib.id is not None
        meta, a = await self._file(repo, lib.id, root / "S1" / "ABC-123" / "ABC-123.mp4", "ABC-123")
        (root / "S1" / "ABC-123" / "other.mkv").write_bytes(b"v")
        outcome = build_footprint.sync(
            library=lib,
            items=[a],
            indexed=[a],
            metas={meta.id or 0: meta},
            include_work_dir=False,  # type: ignore[dict-item]
        )
        assert self._names(outcome, root) == ["S1/ABC-123/ABC-123.mp4"]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_own_directory_products_are_listed(self, repo: Repository, tmp_path: Path) -> None:
        lib, root = await self._lib(repo, tmp_path)
        assert lib.id is not None
        meta, a = await self._file(repo, lib.id, root / "S1" / "ABC-123" / "ABC-123.mp4", "ABC-123")
        folder = root / "S1" / "ABC-123"
        for name in ("ABC-123.nfo", "poster.jpg", "fanart.jpg", "thumb.jpg"):
            (folder / name).write_bytes(b"x")
        (folder / "extrafanart").mkdir()
        (folder / "extrafanart" / "1.jpg").write_bytes(b"x")
        outcome = build_footprint.sync(
            library=lib,
            items=[a],
            indexed=[a],
            metas={meta.id or 0: meta},
            include_work_dir=False,  # type: ignore[dict-item]
        )
        assert self._names(outcome, root) == sorted(
            f"S1/ABC-123/{n}"
            for n in ("ABC-123.mp4", "ABC-123.nfo", "poster.jpg", "fanart.jpg", "thumb.jpg", "extrafanart")
        )
