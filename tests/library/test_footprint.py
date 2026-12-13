"""显式来源展开: 由选中项求作品的完整足迹."""

from __future__ import annotations

import os
import sys
import unicodedata
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from amane.library import FootprintNotice, FootprintNoticeKind, InventoryEntryKind, InventoryReason, build_footprint
from amane.library.cleanup import footprint as footprint_module
from amane.library.cleanup.tree_check import SnapshotUnreadable
from tests.helpers import make_junction, requires_symlink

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
    @pytest.mark.parametrize(
        ("fact", "chinese", "suffix"),
        [
            pytest.param(True, False, "", id="有日文字幕文件但判为非中文: 不带 -C"),
            pytest.param(True, True, "-C", id="判为中文: 带 -C"),
            pytest.param(True, None, "-C", id="未判定: 沿用有字幕文件的事实"),
            pytest.param(False, None, "", id="没有字幕"),
        ],
    )
    async def test_products_follow_the_effective_subtitle_value(
        self, repo: Repository, tmp_path: Path, fact: bool, chinese: bool | None, suffix: str
    ) -> None:
        """足迹按生效值 (has_subtitle) 渲染 {sub?}, 与整理落盘同口径, 不直接读 has_external_subtitle."""
        from amane.db.models import MediaFileStatus

        root = tmp_path / "lib"
        root.mkdir()
        video = root / "NSFS-039.mp4"
        video.write_bytes(b"v")
        lib = await repo.create_library(name="t", path=str(root), poster_template="{video_dir}/{number}[-{sub?}].jpg")
        assert lib.id is not None
        meta = await repo.upsert_metadata(number="NSFS-039", studio="Studio")
        assert meta.id is not None
        item = await repo.create_media_file(
            lib.id,
            path=str(video),
            number="NSFS-039",
            status=MediaFileStatus.SCRAPED,
            metadata_id=meta.id,
            has_external_subtitle=fact,
            chinese_subtitle=chinese,
        )

        products, notice = footprint_module._render_products(lib, item, {meta.id: meta})

        assert notice is None
        assert [p.name for p in products if p.suffix == ".jpg" and p.name.startswith("NSFS-039")] == [
            f"NSFS-039{suffix}.jpg"
        ]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_actress_template_uses_actor_genders(self, repo: Repository, tmp_path: Path) -> None:
        """模板里的 {actress} 按传入的性别表跳过男优; 不传时第一位演员就是男优, 认的是男优名的那张图."""
        from amane.db.models import MediaFileStatus
        from amane.enums import ActorGender

        root = tmp_path / "lib"
        video_dir = root / "NSFS-039"
        video_dir.mkdir(parents=True)
        video = video_dir / "NSFS-039.mp4"
        video.write_bytes(b"v")
        # 产物按视频当前位置渲染; 这个目录只有本片, 模板说的位置上的文件都归本片.
        (video_dir / "FemaleName.jpg").write_bytes(b"p")
        (video_dir / "MaleName.jpg").write_bytes(b"p")
        lib = await repo.create_library(name="t", path=str(root), poster_template="{video_dir}/{actress}.jpg")
        assert lib.id is not None
        meta = await repo.upsert_metadata(number="NSFS-039", actors=["MaleName", "FemaleName"])
        assert meta.id is not None
        item = await repo.create_media_file(
            lib.id, path=str(video), number="NSFS-039", status=MediaFileStatus.SCRAPED, metadata_id=meta.id
        )

        meta_id = meta.id

        def names(genders: dict[int, dict[str, ActorGender]] | None = None) -> list[str]:
            outcome = build_footprint.sync(
                library=lib,
                items=[item],
                indexed=[item],
                metas={meta_id: meta},
                include_work_dir=False,
                actor_genders=genders,
            )
            return sorted(entry.path.name for entry in outcome.inventory.entries)

        assert "FemaleName.jpg" not in names()
        assert "MaleName.jpg" in names()
        with_genders = names({meta_id: {"MaleName": ActorGender.MALE}})
        assert "FemaleName.jpg" in with_genders
        assert "MaleName.jpg" not in with_genders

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

    @pytest.mark.asyncio(loop_scope="function")
    @pytest.mark.parametrize("other", ["indexed", "unindexed", "none"])
    async def test_unorganized_video_at_library_root(self, repo: Repository, tmp_path: Path, other: str) -> None:
        """实测 H: 未整理的视频直接在库根 (别的片在 S1/XYZ-001/, 或库里只有它): 库根按共用, 只收带本片名字的文件."""
        lib, root = await self._lib(repo, tmp_path)
        assert lib.id is not None
        meta, a = await self._file(repo, lib.id, root / "ABC-123.mp4", "ABC-123")
        metas = {meta.id or 0: meta}
        indexed = [a]
        other_video = root / "S1" / "XYZ-001" / "XYZ-001.mp4"
        if other == "indexed":
            meta_b, b = await self._file(repo, lib.id, other_video, "XYZ-001")
            metas[meta_b.id or 0] = meta_b
            indexed.append(b)
        elif other == "unindexed":
            other_video.parent.mkdir(parents=True)
            other_video.write_bytes(b"v")
        for name in ("poster.jpg", "fanart.jpg", "thumb.jpg", "ABC-123.nfo"):
            (root / name).write_bytes(b"x")
        (root / "extrafanart").mkdir()
        (root / "extrafanart" / "1.jpg").write_bytes(b"x")
        outcome = build_footprint.sync(library=lib, items=[a], indexed=indexed, metas=metas, include_work_dir=False)
        assert self._names(outcome, root) == ["ABC-123.mp4", "ABC-123.nfo"]

    @pytest.mark.asyncio(loop_scope="function")
    @pytest.mark.parametrize("indexed_other", [True, False])
    async def test_video_directly_in_studio_folder(self, repo: Repository, tmp_path: Path, indexed_other: bool) -> None:
        """实测 I: S1/ABC-123.mp4 直接在片商目录, S1/XYZ-001/XYZ-001.mp4 在子目录: 片商目录按共用 (整棵子树判断)."""
        lib, root = await self._lib(repo, tmp_path)
        assert lib.id is not None
        meta, a = await self._file(repo, lib.id, root / "S1" / "ABC-123.mp4", "ABC-123")
        indexed = [a]
        other_video = root / "S1" / "XYZ-001" / "XYZ-001.mp4"
        if indexed_other:
            _meta_b, b = await self._file(repo, lib.id, other_video, "XYZ-001")
            indexed.append(b)
        else:
            other_video.parent.mkdir(parents=True)
            other_video.write_bytes(b"v")
        studio = root / "S1"
        for name in ("poster.jpg", "fanart.jpg", "thumb.jpg", "ABC-123.nfo"):
            (studio / name).write_bytes(b"x")
        (studio / "extrafanart").mkdir()
        (studio / "extrafanart" / "1.jpg").write_bytes(b"x")
        (other_video.parent / "poster.jpg").write_bytes(b"x")
        metas = {meta.id or 0: meta}
        outcome = build_footprint.sync(library=lib, items=[a], indexed=indexed, metas=metas, include_work_dir=False)
        assert self._names(outcome, root) == ["S1/ABC-123.mp4", "S1/ABC-123.nfo"]

        # 整目录删除同样不能把片商目录 (连同子目录里的别的片) 整个删掉.
        whole = build_footprint.sync(library=lib, items=[a], indexed=indexed, metas=metas, include_work_dir=True)
        assert self._names(whole, root) == ["S1/ABC-123.mp4", "S1/ABC-123.nfo"]
        expected = (
            FootprintNotice(FootprintNoticeKind.WORK_DIR_MULTIPLE, path=studio, count=2)
            if indexed_other
            else FootprintNotice(FootprintNoticeKind.WORK_DIR_SHARED, path=studio)
        )
        assert [replace(n, detail=None) for n in whole.notices] == [expected]

    @pytest.mark.asyncio(loop_scope="function")
    @pytest.mark.parametrize(
        ("other_name", "configured"),
        [
            ("XYZ-001.m4v", ()),
            ("XYZ-001.RMVB", ()),
            ("XYZ-001.webm", ()),
            ("XYZ-001.m2ts", ()),
            ("XYZ-001.abc", (".abc",)),
        ],
    )
    async def test_unindexed_video_with_uncommon_extension_counts(
        self, repo: Repository, tmp_path: Path, other_name: str, configured: tuple[str, ...]
    ) -> None:
        """实测 J: 同目录没进索引的 .m4v (默认扫描扩展名之外) 也是别的影片; 设置里加的扩展名同样认."""
        lib, root = await self._lib(repo, tmp_path)
        assert lib.id is not None
        meta, a = await self._file(repo, lib.id, root / "inbox" / "ABC-123.mp4", "ABC-123")
        inbox = root / "inbox"
        (inbox / other_name).write_bytes(b"v")
        for name in ("poster.jpg", "fanart.jpg", "ABC-123.nfo"):
            (inbox / name).write_bytes(b"x")
        outcome = build_footprint.sync(
            library=lib,
            items=[a],
            indexed=[a],
            metas={meta.id or 0: meta},
            include_work_dir=False,
            media_extensions=configured,
        )
        assert self._names(outcome, root) == ["inbox/ABC-123.mp4", "inbox/ABC-123.nfo"]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_extrafanart_holding_uncommon_video_is_not_listed(self, repo: Repository, tmp_path: Path) -> None:
        """剧照目录里有 .m4v (默认扫描扩展名之外): 不能整树删除, 它也让整个视频目录按共用处理."""
        lib, root = await self._lib(repo, tmp_path)
        assert lib.id is not None
        meta, a = await self._file(repo, lib.id, root / "S1" / "ABC-123" / "ABC-123.mp4", "ABC-123")
        folder = root / "S1" / "ABC-123"
        (folder / "ABC-123.nfo").write_bytes(b"x")
        (folder / "poster.jpg").write_bytes(b"x")
        (folder / "extrafanart").mkdir()
        (folder / "extrafanart" / "XYZ-001.m4v").write_bytes(b"v")
        outcome = build_footprint.sync(
            library=lib, items=[a], indexed=[a], metas={meta.id or 0: meta}, include_work_dir=False
        )
        assert self._names(outcome, root) == ["S1/ABC-123/ABC-123.mp4", "S1/ABC-123/ABC-123.nfo"]

    @pytest.mark.asyncio(loop_scope="function")
    @pytest.mark.parametrize("other", ["indexed", "unindexed", "none"])
    async def test_product_in_subfolder_holding_another_film(
        self, repo: Repository, tmp_path: Path, other: str
    ) -> None:
        """实测 L: 模板 {link_dir}/art/poster.jpg, art/ 里放着别的片: art/poster.jpg 不收; art/ 里没有别的片时照收."""
        lib, root = await self._lib(repo, tmp_path, poster_template="{link_dir}/art/poster.jpg")
        assert lib.id is not None
        meta, a = await self._file(repo, lib.id, root / "S1" / "ABC-123" / "ABC-123.mp4", "ABC-123")
        art = root / "S1" / "ABC-123" / "art"
        art.mkdir()
        (art / "poster.jpg").write_bytes(b"x")
        indexed = [a]
        if other == "indexed":
            _meta_b, b = await self._file(repo, lib.id, art / "XYZ-001.mp4", "XYZ-001")
            indexed.append(b)
        elif other == "unindexed":
            (art / "XYZ-001.mp4").write_bytes(b"v")
        outcome = build_footprint.sync(
            library=lib, items=[a], indexed=indexed, metas={meta.id or 0: meta}, include_work_dir=False
        )
        expected = ["S1/ABC-123/ABC-123.mp4"] + (["S1/ABC-123/art/poster.jpg"] if other == "none" else [])
        assert self._names(outcome, root) == expected


class TestFootprintLayouts:
    """归属口径的其余布局: 多段、同名不同扩展名、名字前缀、预告片、目录链接、写法差异."""

    async def _lib(self, repo: Repository, tmp_path: Path, **templates: Any):
        root = tmp_path / "lib"
        root.mkdir()
        lib = await repo.create_library(name="t", path=str(root), write_nfo=True, **templates)
        assert lib.id is not None
        return lib, root

    async def _file(self, repo: Repository, lib_id: int, video: Path, number: str, *, variant: str = "", path=None):
        from amane.db.models import MediaFileStatus

        video.parent.mkdir(parents=True, exist_ok=True)
        video.write_bytes(b"v")
        meta = await repo.upsert_metadata(number=number, variant=variant)
        assert meta.id is not None
        media = await repo.create_media_file(
            lib_id, path=path or str(video), number=number, status=MediaFileStatus.SCRAPED, metadata_id=meta.id
        )
        return meta, media

    def _names(self, outcome, root: Path) -> list[str]:
        return sorted(entry.path.relative_to(root).as_posix() for entry in outcome.inventory.entries)

    @pytest.mark.asyncio(loop_scope="function")
    @pytest.mark.parametrize("both_selected", [True, False])
    async def test_multi_part_film(self, repo: Repository, tmp_path: Path, both_selected: bool) -> None:
        """同一部片的 CD1 / CD2 一起删时不算共用, poster 跟着删; 只删 CD1 时 CD2 还在用 poster, 留下."""
        from amane.db.models import MediaFileStatus

        lib, root = await self._lib(repo, tmp_path)
        assert lib.id is not None
        folder = root / "S1" / "ABC-123"
        meta, cd1 = await self._file(repo, lib.id, folder / "ABC-123-CD1.mp4", "ABC-123")
        (folder / "ABC-123-CD2.mp4").write_bytes(b"v")
        cd2 = await repo.create_media_file(
            lib.id,
            path=str(folder / "ABC-123-CD2.mp4"),
            number="ABC-123",
            status=MediaFileStatus.SCRAPED,
            metadata_id=meta.id,
        )
        for name in ("ABC-123-CD1.nfo", "ABC-123-CD2.nfo", "poster.jpg", "fanart.jpg"):
            (folder / name).write_bytes(b"x")
        items = [cd1, cd2] if both_selected else [cd1]
        outcome = build_footprint.sync(
            library=lib, items=items, indexed=[cd1, cd2], metas={meta.id or 0: meta}, include_work_dir=False
        )
        if both_selected:
            expected = ["ABC-123-CD1.mp4", "ABC-123-CD1.nfo", "ABC-123-CD2.mp4", "ABC-123-CD2.nfo"]
            expected += ["fanart.jpg", "poster.jpg"]
        else:
            expected = ["ABC-123-CD1.mp4", "ABC-123-CD1.nfo"]
        assert self._names(outcome, root) == sorted(f"S1/ABC-123/{name}" for name in expected)

    @pytest.mark.asyncio(loop_scope="function")
    @pytest.mark.parametrize("other_indexed", [True, False])
    async def test_same_stem_other_extension_is_ambiguous(
        self, repo: Repository, tmp_path: Path, other_indexed: bool
    ) -> None:
        """同号两部片在收件夹里同名不同扩展名 (ABC-123.mp4 / ABC-123.mkv): ABC-123.nfo 与 ABC-123.srt 说不清是谁的, 不收."""
        lib, root = await self._lib(repo, tmp_path)
        assert lib.id is not None
        inbox = root / "inbox"
        meta, a = await self._file(repo, lib.id, inbox / "ABC-123.mp4", "ABC-123")
        indexed = [a]
        if other_indexed:
            _sibling, b = await self._file(repo, lib.id, inbox / "ABC-123.mkv", "ABC-123", variant="2009")
            indexed.append(b)
        else:
            (inbox / "ABC-123.mkv").write_bytes(b"v")
        for name in ("ABC-123.nfo", "ABC-123.srt", "ABC-123.zh.srt"):
            (inbox / name).write_bytes(b"x")
        outcome = build_footprint.sync(
            library=lib, items=[a], indexed=indexed, metas={meta.id or 0: meta}, include_work_dir=False
        )
        assert self._names(outcome, root) == ["inbox/ABC-123.mp4"]

    @pytest.mark.asyncio(loop_scope="function")
    @pytest.mark.parametrize("same_stem_rival", [True, False])
    async def test_named_product_in_subfolder_checks_rivals_beside_the_video(
        self, repo: Repository, tmp_path: Path, same_stem_rival: bool
    ) -> None:
        """产物在视频目录的子目录且带 {video_name}: 视频目录里有同名别片 (ABC-123.mkv) 时 art/ABC-123-poster.jpg 说不清是谁的, 不收;
        没有同名别片时照名字认领, 别的片 (XYZ-001) 的海报不收."""
        lib, root = await self._lib(repo, tmp_path, poster_template="{link_dir}/art/{video_name}-poster.jpg")
        assert lib.id is not None
        inbox = root / "inbox"
        meta, a = await self._file(repo, lib.id, inbox / "ABC-123.mp4", "ABC-123")
        (inbox / "XYZ-001.mp4").write_bytes(b"v")
        if same_stem_rival:
            (inbox / "ABC-123.mkv").write_bytes(b"v")
        (inbox / "art").mkdir()
        for name in ("ABC-123-poster.jpg", "XYZ-001-poster.jpg"):
            (inbox / "art" / name).write_bytes(b"x")
        outcome = build_footprint.sync(
            library=lib, items=[a], indexed=[a], metas={meta.id or 0: meta}, include_work_dir=False
        )
        expected = ["inbox/ABC-123.mp4"] if same_stem_rival else ["inbox/ABC-123.mp4", "inbox/art/ABC-123-poster.jpg"]
        assert self._names(outcome, root) == expected

    @pytest.mark.asyncio(loop_scope="function")
    async def test_longer_name_of_another_film_keeps_its_subtitle(self, repo: Repository, tmp_path: Path) -> None:
        """别的片 ABC-123.5.mp4 与本片 ABC-123.mp4 并排: ABC-123.5.srt 是它的, 不随本片删除."""
        lib, root = await self._lib(repo, tmp_path)
        assert lib.id is not None
        inbox = root / "inbox"
        meta, a = await self._file(repo, lib.id, inbox / "ABC-123.mp4", "ABC-123")
        (inbox / "ABC-123.5.mp4").write_bytes(b"v")
        for name in ("ABC-123.5.srt", "ABC-123.zh.srt"):
            (inbox / name).write_bytes(b"x")
        outcome = build_footprint.sync(
            library=lib, items=[a], indexed=[a], metas={meta.id or 0: meta}, include_work_dir=False
        )
        assert self._names(outcome, root) == ["inbox/ABC-123.mp4", "inbox/ABC-123.zh.srt"]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_name_prefix_needs_a_separator(self, repo: Repository, tmp_path: Path) -> None:
        """名字归属要求片名后紧接分隔符: 本片 fan.mp4 不认领共用目录里的 fanart.jpg, 但 fan.nfo 是它的."""
        lib, root = await self._lib(repo, tmp_path, fanart_template="{link_dir}/fanart.jpg")
        assert lib.id is not None
        inbox = root / "inbox"
        meta, a = await self._file(repo, lib.id, inbox / "fan.mp4", "FAN-001")
        _other, b = await self._file(repo, lib.id, inbox / "XYZ-001.mp4", "XYZ-001")
        for name in ("fan.nfo", "fanart.jpg"):
            (inbox / name).write_bytes(b"x")
        outcome = build_footprint.sync(
            library=lib, items=[a], indexed=[a, b], metas={meta.id or 0: meta}, include_work_dir=False
        )
        assert self._names(outcome, root) == ["inbox/fan.mp4", "inbox/fan.nfo"]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_own_trailer_does_not_make_the_folder_shared(self, repo: Repository, tmp_path: Path) -> None:
        """模板渲染出的 trailer.mp4 是本片产物, 不是别的影片: 作品目录照样独占, poster / 预告片 / 整目录都收."""
        lib, root = await self._lib(repo, tmp_path)
        assert lib.id is not None
        folder = root / "S1" / "ABC-123"
        meta, a = await self._file(repo, lib.id, folder / "ABC-123.mp4", "ABC-123")
        for name in ("trailer.mp4", "poster.jpg", "ABC-123.nfo"):
            (folder / name).write_bytes(b"x")
        metas = {meta.id or 0: meta}
        outcome = build_footprint.sync(library=lib, items=[a], indexed=[a], metas=metas, include_work_dir=False)
        assert self._names(outcome, root) == sorted(
            f"S1/ABC-123/{name}" for name in ("ABC-123.mp4", "ABC-123.nfo", "poster.jpg", "trailer.mp4")
        )
        whole = build_footprint.sync(library=lib, items=[a], indexed=[a], metas=metas, include_work_dir=True)
        assert whole.notices == []

    @pytest.mark.asyncio(loop_scope="function")
    async def test_product_that_is_another_films_video_is_dropped(self, repo: Repository, tmp_path: Path) -> None:
        """预告片模板 {link_dir}/{video_name}-C.mp4 撞上同目录别的片 (同号的另一部 ABC-123-C.mp4): 索引里的视频不当产物."""
        lib, root = await self._lib(repo, tmp_path, trailer_template="{link_dir}/{video_name}-C.mp4")
        assert lib.id is not None
        inbox = root / "inbox"
        meta, a = await self._file(repo, lib.id, inbox / "ABC-123.mp4", "ABC-123")
        _other, b = await self._file(repo, lib.id, inbox / "ABC-123-C.mp4", "ABC-123", variant="2009")
        outcome = build_footprint.sync(
            library=lib, items=[a], indexed=[a, b], metas={meta.id or 0: meta}, include_work_dir=False
        )
        assert self._names(outcome, root) == ["inbox/ABC-123.mp4"]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_directory_link_inside_makes_folder_shared(
        self, repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """作品目录里有目录链接 (看不透): 按共用处理, poster 不收, 也不提供整目录删除."""
        lib, root = await self._lib(repo, tmp_path)
        assert lib.id is not None
        folder = root / "S1" / "ABC-123"
        meta, a = await self._file(repo, lib.id, folder / "ABC-123.mp4", "ABC-123")
        (folder / "linked").mkdir()
        (folder / "poster.jpg").write_bytes(b"x")
        monkeypatch.setattr(footprint_module, "is_name_surrogate_dir", lambda path: Path(path).name == "linked")
        metas = {meta.id or 0: meta}
        outcome = build_footprint.sync(library=lib, items=[a], indexed=[a], metas=metas, include_work_dir=False)
        assert self._names(outcome, root) == ["S1/ABC-123/ABC-123.mp4"]
        whole = build_footprint.sync(library=lib, items=[a], indexed=[a], metas=metas, include_work_dir=True)
        assert [replace(n, detail=None) for n in whole.notices] == [
            FootprintNotice(FootprintNoticeKind.WORK_DIR_SHARED, path=folder)
        ]
        assert self._names(whole, root) == ["S1/ABC-123/ABC-123.mp4"]

    @pytest.mark.skipif(sys.platform != "win32", reason="junction 是 Windows 专有")
    @pytest.mark.asyncio(loop_scope="function")
    async def test_junction_to_another_films_folder(self, repo: Repository, tmp_path: Path) -> None:
        """作品目录里的 junction 指向别的片的目录; 海报模板经过它 ({link_dir}/linked/poster.jpg) 会删到别的片的海报."""
        lib, root = await self._lib(repo, tmp_path, poster_template="{link_dir}/linked/poster.jpg")
        assert lib.id is not None
        folder = root / "S1" / "ABC-123"
        meta, a = await self._file(repo, lib.id, folder / "ABC-123.mp4", "ABC-123")
        other_folder = root / "S1" / "XYZ-001"
        _other, b = await self._file(repo, lib.id, other_folder / "XYZ-001.mp4", "XYZ-001")
        (other_folder / "poster.jpg").write_bytes(b"x")
        (folder / "fanart.jpg").write_bytes(b"x")
        make_junction(folder / "linked", other_folder)
        metas = {meta.id or 0: meta}
        outcome = build_footprint.sync(library=lib, items=[a], indexed=[a, b], metas=metas, include_work_dir=False)
        assert self._names(outcome, root) == ["S1/ABC-123/ABC-123.mp4"]
        whole = build_footprint.sync(library=lib, items=[a], indexed=[a, b], metas=metas, include_work_dir=True)
        assert [replace(n, detail=None) for n in whole.notices] == [
            FootprintNotice(FootprintNoticeKind.WORK_DIR_SHARED, path=folder)
        ]
        assert (other_folder / "poster.jpg").exists()

    @pytest.mark.asyncio(loop_scope="function")
    async def test_index_spelling_differs_from_disk(self, repo: Repository, tmp_path: Path) -> None:
        """索引写成 `/` 分隔的 NFC, 磁盘上是 NFD: 仍认得出这是本片自己的视频, 作品目录照样独占."""
        lib, root = await self._lib(repo, tmp_path)
        assert lib.id is not None
        folder = root / "S1" / "ABC-123"
        nfc_name = unicodedata.normalize("NFC", "ABC-123 Café.mp4")
        disk_video = folder / unicodedata.normalize("NFD", nfc_name)
        meta, a = await self._file(
            repo, lib.id, disk_video, "ABC-123", path=unicodedata.normalize("NFC", (folder / nfc_name).as_posix())
        )
        (folder / "poster.jpg").write_bytes(b"x")
        outcome = build_footprint.sync(
            library=lib, items=[a], indexed=[a], metas={meta.id or 0: meta}, include_work_dir=False
        )
        assert sorted(unicodedata.normalize("NFC", name) for name in self._names(outcome, root)) == [
            f"S1/ABC-123/{nfc_name}",
            "S1/ABC-123/poster.jpg",
        ]

    @pytest.mark.skipif(sys.platform != "win32", reason="大小写不敏感的文件系统才有这种写法差异")
    @pytest.mark.asyncio(loop_scope="function")
    async def test_index_case_differs_from_disk(self, repo: Repository, tmp_path: Path) -> None:
        """索引里别的片的目录名大小写与磁盘不同: 仍算在本片目录的子树里, 片商目录按共用."""
        lib, root = await self._lib(repo, tmp_path)
        assert lib.id is not None
        meta, a = await self._file(repo, lib.id, root / "S1" / "ABC-123.mp4", "ABC-123")
        other = root / "S1" / "XYZ-001" / "XYZ-001.mp4"
        other.parent.mkdir(parents=True)
        other.write_bytes(b"v")
        _meta_b, b = await self._file(
            repo, lib.id, other, "XYZ-001", path=str(root / "s1" / "xyz-001" / "XYZ-001.MP4").replace("\\", "/")
        )
        (root / "S1" / "poster.jpg").write_bytes(b"x")
        outcome = build_footprint.sync(
            library=lib, items=[a], indexed=[a, b], metas={meta.id or 0: meta}, include_work_dir=False
        )
        assert self._names(outcome, root) == ["S1/ABC-123.mp4"]


class TestForeignContentGuard:
    """扩展名清单不可能穷尽: 下载进行中的文件与体积很大的未识别文件, 都让作品目录判为共用 (整目录删除会带走别人的内容)."""

    async def _seed(self, repo: Repository, tmp_path: Path, *, min_file_size: int = 0):
        from amane.db.models import MediaFileStatus

        root = tmp_path / "lib"
        video_dir = root / "Studio" / "NSFS-039"
        video_dir.mkdir(parents=True)
        video = video_dir / "NSFS-039.mp4"
        video.write_bytes(b"v" * 100)
        (video_dir / "NSFS-039.nfo").write_text("nfo")
        (video_dir / "cover.jpg").write_bytes(b"cover")
        lib = await repo.create_library(name="t", path=str(root), write_nfo=True, min_file_size=min_file_size)
        assert lib.id is not None
        meta = await repo.upsert_metadata(number="NSFS-039", studio="Studio")
        assert meta.id is not None
        item = await repo.create_media_file(
            lib.id, path=str(video), number="NSFS-039", status=MediaFileStatus.SCRAPED, metadata_id=meta.id
        )
        return lib, {meta.id: meta}, item, video_dir

    @staticmethod
    def _expand(lib: Any, metas: Any, item: Any):
        return build_footprint.sync(library=lib, items=[item], indexed=[item], metas=metas, include_work_dir=True)

    @pytest.mark.asyncio(loop_scope="function")
    @pytest.mark.parametrize(
        "name",
        [
            "X-001.mp4.part",
            "X-001.mkv.!qB",
            "x.!ut",
            "y.crdownload",
            "z.tmp",
            "w.mp4.aria2",
            "v.bc!",
            "u.td",
            "U.PART",
            "t.mp4.download",
            "s.!sync",
            "r.mp4.jc!",
            "q.dctmp",
        ],
    )
    @pytest.mark.parametrize("nested", [False, True])
    async def test_download_in_progress_makes_directory_shared(
        self, repo: Repository, tmp_path: Path, name: str, nested: bool
    ) -> None:
        lib, metas, item, video_dir = await self._seed(repo, tmp_path)
        where = video_dir / "extras" if nested else video_dir
        where.mkdir(exist_ok=True)
        # 0 字节也算: 下载工具先建空文件占位.
        (where / name).write_bytes(b"")

        outcome = self._expand(lib, metas, item)

        (notice,) = outcome.notices
        assert notice.kind is FootprintNoticeKind.WORK_DIR_SHARED
        assert notice.path == video_dir
        assert notice.detail is not None
        assert name in notice.detail
        assert "下载" in notice.detail
        # 不提供整目录删除, 只收本片文件与产物.
        assert sorted(e.path.name for e in outcome.inventory.entries) == ["NSFS-039.mp4", "NSFS-039.nfo"]
        assert (where / name).exists()

    @pytest.mark.asyncio(loop_scope="function")
    @pytest.mark.parametrize(
        "name", ["bundle.rar", "bundle.ZIP", "bundle.7z", "bundle.7z.001", "bundle.r00", "bundle.z01"]
    )
    @pytest.mark.parametrize("nested", [False, True])
    async def test_archive_makes_directory_shared_whatever_its_size(
        self, repo: Repository, tmp_path: Path, name: str, nested: bool
    ) -> None:
        lib, metas, item, video_dir = await self._seed(repo, tmp_path)
        where = video_dir / "extras" if nested else video_dir
        where.mkdir(exist_ok=True)
        (where / name).write_bytes(b"tiny")

        outcome = self._expand(lib, metas, item)

        (notice,) = outcome.notices
        assert notice.kind is FootprintNoticeKind.WORK_DIR_SHARED
        assert notice.detail is not None
        assert name in notice.detail
        assert "压缩包" in notice.detail
        assert (where / name).exists()

    @pytest.mark.asyncio(loop_scope="function")
    async def test_unreadable_directory_snapshot_refuses_instead_of_skipping_the_check(
        self, repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lib, metas, item, _video_dir = await self._seed(repo, tmp_path)
        real_entry = footprint_module._entry

        def entry(disk: Path):
            if disk.name == "cover.jpg":
                raise SnapshotUnreadable("目录读不到: x")
            return real_entry(disk)

        monkeypatch.setattr(footprint_module, "_entry", entry)

        outcome = self._expand(lib, metas, item)

        refused = [n for n in outcome.notices if n.detail is not None and "读不到" in n.detail]
        assert [n.kind for n in refused] == [FootprintNoticeKind.SNAPSHOT_UNREADABLE]
        assert "cover.jpg" not in [e.path.name for e in outcome.inventory.entries]

    @pytest.mark.asyncio(loop_scope="function")
    @pytest.mark.parametrize(
        ("min_file_size", "size", "shared"),
        [
            (0, 51 * 1024 * 1024, True),
            (0, 49 * 1024 * 1024, False),
            (10 * 1024 * 1024, 11 * 1024 * 1024, True),
            (10 * 1024 * 1024, 9 * 1024 * 1024, False),
            # 库的最小视频大小很小时, 判线不低于 8 MiB: 海报、字幕不会触线.
            (1, 7 * 1024 * 1024, False),
            (1, 9 * 1024 * 1024, True),
            # 库的最小视频大小比 50 MB 大时, 取 50 MB.
            (500 * 1024 * 1024, 51 * 1024 * 1024, True),
        ],
    )
    @pytest.mark.parametrize("name", ["other.xyz", "Other-Film.RMVB.bak"])
    async def test_large_unrecognized_file_counts_as_another_film(
        self, repo: Repository, tmp_path: Path, min_file_size: int, size: int, shared: bool, name: str
    ) -> None:
        lib, metas, item, video_dir = await self._seed(repo, tmp_path, min_file_size=min_file_size)
        with (video_dir / name).open("wb") as f:
            f.seek(size - 1)
            f.write(b"\0")

        outcome = self._expand(lib, metas, item)

        if shared:
            (notice,) = outcome.notices
            assert notice.kind is FootprintNoticeKind.WORK_DIR_SHARED
            assert notice.detail is not None
            assert name in notice.detail
            assert name not in [e.path.name for e in outcome.inventory.entries]
        else:
            assert outcome.notices == []
            assert name in [e.path.name for e in outcome.inventory.entries]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_own_files_never_trip_the_size_guard(self, repo: Repository, tmp_path: Path) -> None:
        """本片自己的文件 (再大也是本片) 与小文件不触发兜底."""
        lib, metas, item, video_dir = await self._seed(repo, tmp_path)
        with (video_dir / "NSFS-039.mp4").open("wb") as f:
            f.seek(80 * 1024 * 1024 - 1)
            f.write(b"\0")
        (video_dir / "readme.txt").write_text("notes")

        outcome = self._expand(lib, metas, item)

        assert outcome.notices == []
        assert sorted(e.path.name for e in outcome.inventory.entries) == [
            "NSFS-039.mp4",
            "NSFS-039.nfo",
            "cover.jpg",
            "readme.txt",
        ]
