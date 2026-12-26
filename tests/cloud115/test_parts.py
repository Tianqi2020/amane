"""115 这一侧的分集与特典写法."""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING

import pytest

from amane.cloud115.classify import Classifier, derive
from amane.cloud115.jobs.local import film_files
from amane.cloud115.jobs.pack_upload import _Parcel
from amane.cloud115.parts import Named, folder_parts, part_label, part_order
from amane.cloud115.repack.originals import pack_name
from amane.cloud115.rules import ensure_current_rules
from amane.cloud115.scan import Scanner
from amane.cloud115.scope import Scope
from amane.config.manager import Cloud115Config
from amane.db.discard import DiscardedArchive, DiscardedMember
from amane.library.discard_pack import pack_stems
from amane.parsing.file_info import parse_file_info

from .fake import FakeCloud115

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository

_SP = -100


def _parts(*names: str) -> list[int | None]:
    files = [Named(str(i), name, parse_file_info(text=name.rsplit(".", 1)[0]).number) for i, name in enumerate(names)]
    found = folder_parts(files)
    return [found[file.id] for file in files]


@pytest.mark.parametrize(
    ("names", "expected"),
    [
        (("NSPS-666_1.mp4", "NSPS-666_2.mp4"), [1, 2]),
        (("OYCVR-025A.mp4", "OYCVR-025B.mp4", "OYCVR-025C.mp4", "OYCVR-025D.mp4"), [1, 2, 3, 4]),
        (("NSPS-666_1.mp4",), [None]),
        (("OYCVR-025A.mp4",), [None]),
        (("NSPS-666_1.mp4", "NSPS-666_3.mp4"), [None, None]),
        (("OYCVR-025B.mp4", "OYCVR-025C.mp4"), [None, None]),
        (("NSPS-666_1.mp4", "NSPS-666_1.mkv", "NSPS-666_2.mp4"), [None, None, None]),
        (("NSPS-666_1.mp4", "NSPS-667_2.mp4"), [None, None]),
        (
            ("FC2-1261799_1.mp4", "FC2-1261799_2.mp4", "FC2-1261799_SP1.mp4", "FC2-1261799_SP2.mp4"),
            [1, 2, -1, -2],
        ),
        (("FC2-1261799_SP.mp4",), [_SP]),
        (("IBW-123Z.mp4", "IBW-124Z.mp4"), [None, None]),
        (("FC2-1261799-SP-DMM-原版-1080P.rar", "FC2-1261799-SP1-NAS版-v00.rar"), [_SP, -1]),
        (("ABC-123-cd1.mp4", "ABC-123-CD2.mp4"), [1, 2]),
        # 做完的分集换成了 CD 包名, 剩下的接着认; 重号不猜.
        (("ABC-123-CD1-DMM-原版.rar", "ABC-123_2.mp4", "ABC-123_3.mp4"), [1, 2, 3]),
        (("ABC-123-CD1.mp4", "ABC-123_1.mp4"), [1, None]),
        (("ABC-123_1.mp4", "ABC-123_2.mp4", "ABC-123A.mp4", "ABC-123B.mp4"), [None, None, None, None]),
        # 分卷算一个.
        (("ABC-123_1.part1.rar", "ABC-123_1.part2.rar", "ABC-123_2.rar"), [1, 1, 2]),
        (("ABC-123.SP.mp4",), [_SP]),
        (("ABC-123 SP (1).mp4",), [_SP]),
        (("ABC-123_SP_4K.mp4",), [_SP]),
        (("ABC-123_SP1080p.mp4",), [_SP]),
        (("ABC-123_SP2160p.mp4",), [_SP]),
        (("ABC-123_SP2_1080p.mp4",), [-2]),
        (("ABC-123 [乙]-SP-DMM-原版.rar",), [_SP]),
        # FIX 不参与连续性与重号.
        (
            ("FC2-1234567_1.mp4", "FC2-1234567_2.mp4", "FC2-1234567_SP.mp4", "FC2-1234567_FIX.mp4"),
            [1, 2, _SP, None],
        ),
        (
            (
                "FC2-1234567_1.mp4",
                "FC2-1234567_2.mp4",
                "FC2-1234567_SP1.mp4",
                "FC2-1234567_SP2.mp4",
                "FC2-1234567_1_FIX.mp4",
            ),
            [1, 2, -1, -2, 1],
        ),
    ],
)
def test_folder_parts(names: tuple[str, ...], expected: list[int | None]) -> None:
    assert _parts(*names) == expected


@pytest.mark.parametrize(
    ("cd", "name"),
    [
        (2, "ABC-001-CD2-DMM-原版.rar"),
        (_SP, "ABC-001-SP-DMM-原版.rar"),
        (-1, "ABC-001-SP1-DMM-原版.rar"),
        (None, "ABC-001-DMM-原版.rar"),
    ],
)
def test_pack_name_keeps_parts_apart(cd: int | None, name: str) -> None:
    assert pack_name("ABC-001", cd, "DMM-原版", ()) == name
    assert _parts(name) == [cd]
    assert part_label(cd) == (name.split("-")[2] if cd else None)


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.usefixtures("holds_ready")
async def test_index_follows_the_folder(repo: Repository) -> None:
    fake = FakeCloud115()
    first = fake.add("/片/NSPS-666/NSPS-666_1.mp4", size=10, sha1="A" * 40)
    cfg = Cloud115Config(include_paths=["/片"])
    scope, classifier = Scope.from_config(cfg), Classifier.from_config(cfg)

    async def scan() -> dict[str, int | None]:
        await Scanner(fake, repo, classifier, scope=scope, page_size=100).run()
        return {row.name: row.cd for row in await repo.cloud115_files()}

    assert await scan() == {"NSPS-666_1.mp4": None}
    fake.add("/片/NSPS-666/NSPS-666_2.mp4", size=11, sha1="B" * 40)
    assert await scan() == {"NSPS-666_1.mp4": 1, "NSPS-666_2.mp4": 2}
    await repo.cloud115_index_remove([first])
    assert [row.cd for row in await repo.cloud115_files()] == [None]
    # 规则指纹变了按整个文件夹重算.
    await scan()
    await repo.cloud115_reclassify(
        lambda row, folders: derive(classifier, row.name, row.size, is_dir=row.is_dir, folders=folders), "别的指纹"
    )
    assert sorted(row.cd or 0 for row in await repo.cloud115_files()) == [1, 2]


@pytest.mark.parametrize(
    ("name", "cd", "expected"),
    [
        ("NSPS-666_1.mp4", 1, "NSPS-666-CD1.mp4"),
        ("OYCVR-025B.mp4", 2, "OYCVR-025-CD2.mp4"),
        ("FC2-1261799_SP.mp4", _SP, "FC2-1261799-SP.mp4"),
        ("ABC-123-cd2.mp4", 2, "ABC-123-cd2.mp4"),
        ("ABC-123.mp4", None, "ABC-123.mp4"),
    ],
)
def test_fetched_parts_get_names_the_library_reads(tmp_path: Path, name: str, cd: int | None, expected: str) -> None:
    (tmp_path / name).write_bytes(b"x")
    number = parse_file_info(text=name.rsplit(".", 1)[0]).number
    assert number is not None
    classifier = Classifier.from_config(Cloud115Config())
    placed = film_files(tmp_path, number, cd, classifier, threading.Event())
    assert [str(item.name) for item in placed] == [expected]


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.usefixtures("holds_ready")
async def test_copies_are_counted_once(repo: Repository) -> None:
    fake = FakeCloud115()
    fake.add("/片/SSIS-001.mp4", size=9, sha1="A" * 40)
    fake.add("/片/SSIS-002.mp4", size=8, sha1="B" * 40)
    fake.add("/Amane/未分类/SSIS/SSIS-001/SSIS-001.mp4", size=9, sha1="A" * 40)
    cfg = Cloud115Config(include_paths=["/片"])
    scope, classifier = Scope.from_config(cfg), Classifier.from_config(cfg)
    await Scanner(fake, repo, classifier, scope=scope, page_size=100).run()
    assert (await repo.cloud115_category_totals())["video"] == (3, 26)
    assert (await repo.cloud115_category_totals(once_under=scope.archive))["video"] == (2, 17)
    assert await repo.cloud115_keys("video", once_under=scope.archive) == {"ssis001": 1, "ssis002": 1}


def test_fix_is_kept_in_the_pack_name() -> None:
    name = pack_name("ABC-001", 1, "NAS版-v00", (), fix=True)
    assert name == "ABC-001-CD1-FIX-NAS版-v00.rar"
    assert _parts(name) == [1]


def test_specials_sort_after_the_parts() -> None:
    assert sorted([-2, _SP, 2, -1, 1, None], key=part_order) == [None, 1, 2, _SP, -1, -2]


@pytest.mark.parametrize(
    ("cds", "taken", "stems"),
    [
        ([1, 2, -1], (), ["ABC-001-CD1", "ABC-001-CD2", "ABC-001-SP1"]),
        ([_SP], (), ["ABC-001-SP"]),
        ([None, _SP], (), ["ABC-001", "ABC-001-SP"]),
        ([_SP, _SP], (), ["ABC-001-SP1", "ABC-001-SP2"]),
        ([-1, -1, 1], ("ABC-001-SP1",), ["ABC-001-SP2", "ABC-001-SP3", "ABC-001-CD1"]),
        ([_SP], ("ABC-001-SP",), ["ABC-001-SP-2"]),
    ],
)
def test_discarded_specials_are_not_named_as_discs(
    cds: list[int | None], taken: tuple[str, ...], stems: list[str]
) -> None:
    assert pack_stems("ABC-001", "", cds, taken) == stems


@pytest.mark.parametrize(
    ("video", "rar", "cd", "fix"),
    [
        ("/lib/ABC-001_SP.mp4", "ABC-001-CD1.rar", _SP, False),  # 老包名顶着分集号, 原文件名写着是特典
        ("/lib/ABC-001-CD2.mp4", "ABC-001-CD2.rar", 2, False),
        ("/lib/ABC-001_1_FIX.mp4", "ABC-001-CD1.rar", 1, True),
    ],
)
def test_uploaded_packs_read_the_original_name(tmp_path: Path, video: str, rar: str, cd: int, fix: bool) -> None:
    archive = DiscardedArchive(library_id=1, archive_path=rar, video=DiscardedMember(path=video, size=1))
    parcel = _Parcel(None, tmp_path / rar, archive)  # pyright: ignore[reportArgumentType]
    assert (parcel.cd, parcel.fix) == (cd, fix)


def test_fetched_single_part_keeps_the_fix_mark(tmp_path: Path) -> None:
    (tmp_path / "ABC-123_1_FIX.mp4").write_bytes(b"x")
    placed = film_files(tmp_path, "ABC-123", 1, Classifier.from_config(Cloud115Config()), threading.Event())
    assert [str(item.name) for item in placed] == ["ABC-123-CD1-FIX.mp4"]


def test_fetched_pack_with_several_videos_gets_disc_names(tmp_path: Path) -> None:
    for name in ("ABC-123_1.mp4", "ABC-123_2.mp4", "花絮.mp4"):
        (tmp_path / name).write_bytes(b"x")
    classifier = Classifier.from_config(Cloud115Config())
    placed = film_files(tmp_path, "ABC-123", None, classifier, threading.Event())
    assert sorted(str(item.name) for item in placed) == ["ABC-123 花絮.mp4", "ABC-123-CD1.mp4", "ABC-123-CD2.mp4"]


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.usefixtures("holds_ready")
async def test_partial_scan_does_not_hide_outdated_rules(repo: Repository) -> None:
    fake = FakeCloud115()
    fake.add("/片/NSPS-666/NSPS-666_1.mp4", size=10, sha1="A" * 40)
    fake.add("/片/别的/ABC-001.mp4", size=11, sha1="B" * 40)  # 部分盘点不会重新列到它
    cfg = Cloud115Config(include_paths=["/片"])
    scope, classifier = Scope.from_config(cfg), Classifier.from_config(cfg)

    async def scan() -> str | None:
        await Scanner(fake, repo, classifier, scope=scope, page_size=100).run()
        latest = await repo.cloud115_latest_scan()
        assert latest is not None
        return latest.rules_fp

    assert await scan() == classifier.fingerprint
    await repo.cloud115_reclassify(
        lambda row, folders: derive(classifier, row.name, row.size, is_dir=row.is_dir, folders=folders), "旧规则"
    )
    assert await repo.cloud115_partial_scan("/片/NSPS-666")
    assert await scan() == "旧规则"
    await ensure_current_rules(repo, cfg)
    latest = await repo.cloud115_latest_scan()
    assert latest is not None and latest.rules_fp == classifier.fingerprint
