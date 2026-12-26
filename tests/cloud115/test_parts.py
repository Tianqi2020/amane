"""115 这一侧的分集与特典写法."""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING

import pytest

from amane.cloud115.classify import Classifier, derive
from amane.cloud115.jobs.local import film_files
from amane.cloud115.parts import Named, folder_parts, part_label
from amane.cloud115.repack.originals import pack_name
from amane.cloud115.scan import Scanner
from amane.cloud115.scope import Scope
from amane.config.manager import Cloud115Config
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
