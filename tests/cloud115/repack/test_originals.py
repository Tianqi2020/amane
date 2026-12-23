"""挑原档: 分卷合并、缺卷、跳过的几种; 新包的名字与画面大小的说法."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.cloud115.classify import Classifier, derive, match_key
from amane.cloud115.repack.originals import (
    Cloud115Packing,
    Original,
    Skipped,
    pack_name,
    resolution_label,
    select_originals,
)
from amane.cloud115.scope import Scope
from amane.cloud115.versions import Versions
from amane.config.manager import Cloud115Config
from amane.db.holds import HoldListState, ProcessingHoldSnapshot, match_keys
from amane.db.repos.cloud115 import FileMark
from amane.parsing import parse_file_info

from ..fake import file_row

if TYPE_CHECKING:
    from amane.db.repos.cloud115 import FileRow

CONFIG = Cloud115Config.model_validate(
    {
        "include_paths": ["/片", "/另"],
        "trusted_paths": ["/片"],
        "folder_rules": [{"path": "/片/备份", "transcoded": True}],
    }
)
CLASSIFIER = Classifier.from_config(CONFIG)


def _row(path: str, **changes: object) -> FileRow:
    *folders, name = path.strip("/").split("/")
    found = derive(CLASSIFIER, name, 900, is_dir=False, folders=folders)
    return file_row(
        path,
        path,
        **{
            "parent_id": path.rsplit("/", 1)[0],
            "size": 900,
            "category": found.category,
            "number": found.number,
            "cd": found.cd,
            "match_key": match_key(found.number) if found.number else None,
            **changes,
        },
    )


def _select(rows: list[FileRow], *, held: str = "", **kwargs: object) -> tuple[list[Original], dict[Skipped, int]]:
    marks = kwargs.get("marks", {})
    packed = kwargs.get("packed", ())
    assert isinstance(marks, dict)
    assert isinstance(packed, tuple)
    result = select_originals(
        rows,
        scope=Scope.from_config(CONFIG),
        versions=Versions.from_config(CONFIG),
        marks=marks,
        holds=ProcessingHoldSnapshot(HoldListState.READY, frozenset(match_keys(held)) if held else frozenset()),
        packed=packed,
    )
    return result.originals, dict(result.skipped)


@pytest.mark.parametrize(
    ("names", "packing", "order", "missing"),
    [
        (["ABC-001.part2.rar", "ABC-001.part1.rar"], Cloud115Packing.RAR, [1, 0], ()),
        (["ABC-001.part10.rar", "ABC-001.part01.rar"], Cloud115Packing.RAR, [1, 0], tuple(range(2, 10))),
        (["ABC-001.r00", "ABC-001.r01", "ABC-001.rar"], Cloud115Packing.RAR, [2, 0, 1], ()),
        (["ABC-001.r00", "ABC-001.r01"], Cloud115Packing.RAR, [0, 1], (1,)),
        (["ABC-001.rar"], Cloud115Packing.RAR, [0], ()),
        (["ABC-001.zip"], Cloud115Packing.ZIP, [0], ()),
        (["ABC-001.zip", "ABC-001.z01"], Cloud115Packing.UNSUPPORTED, [1, 0], ()),
        (["ABC-001.7z.001", "ABC-001.7z.002"], Cloud115Packing.UNSUPPORTED, [0, 1], ()),
        (["ABC-001.mp4"], Cloud115Packing.BARE, [0], ()),
        (["ABC-001.iso"], Cloud115Packing.BARE, [0], ()),
        # 两种写法的第一卷同在, 分不清哪几个是一份.
        (["ABC-001.part1.rar", "ABC-001.part01.rar"], Cloud115Packing.RAR, [1, 0], (1,)),
    ],
)
def test_volumes_become_one_original(
    names: list[str], packing: Cloud115Packing, order: list[int], missing: tuple[int, ...]
) -> None:
    rows = [_row(f"/片/DMM/{name}") for name in names]
    [original], skipped = _select(rows)
    assert (original.packing, original.missing, skipped) == (packing, missing, {})
    assert [row.name for row in original.files] == [names[index] for index in order]
    assert (original.number, original.version.folder, original.size) == ("ABC-001", "DMM-原版", 900 * len(names))


def test_same_volume_names_in_two_folders_are_two_originals() -> None:
    rows = [_row(f"/片/DMM/{folder}/x.part{n}.rar") for folder in ("ABC-001", "ABC-002") for n in (1, 2)]
    originals, _ = _select(rows)
    assert [(item.number, len(item.files)) for item in originals] == [("ABC-001", 2), ("ABC-002", 2)]


def test_what_is_left_alone() -> None:
    rows = [
        _row("/片/DMM/ABC-001.rar"),
        _row("/片/DMM/没有番号.rar"),
        _row("/片/DMM/ABC-002.rar", hold=True),
        _row("/片/DMM/ABC-003.part1.rar"),
        _row("/片/DMM/ABC-003.part2.rar", manual_number="ABC-777"),
        _row("/片/DMM/ABC-004.rar", manual_number=""),
        _row("/片/没写来源/ABC-005.rar"),
        _row("/另/DMM/ABC-006.rar"),
        _row("/外面/DMM/ABC-007.rar"),
        _row("/片/外挂字幕/ABC-008.rar"),
        _row("/片/DMM/ABC-009.data.rar"),
        _row("/片/DMM/ABC-010.rar"),
        _row("/片/DMM/ABC-011.srt"),
        _row("/Amane/未分类/ABC/ABC-012/DMM-NAS版/ABC-012.mkv"),
        _row("/Amane/未核实/ABC/ABC-013/ABC-013.rar"),
        _row("/Amane/未核实/ABC/ABC-014/ABC-014.rar"),
    ]
    marks = {
        "/Amane/未分类/ABC/ABC-012/DMM-NAS版/ABC-012.mkv": FileMark(version="DMM", origin="/片/备份/ABC-012.mkv"),
        "/Amane/未核实/ABC/ABC-014/ABC-014.rar": FileMark(origin="/片/DMM/ABC-014.rar"),
    }
    originals, skipped = _select(rows, held="ABC-777", marks=marks, packed=("/片/DMM/ABC-010.rar",))
    assert [(item.number, item.first.name) for item in originals] == [
        (None, "没有番号.rar"),
        ("ABC-001", "ABC-001.rar"),
        ("ABC-014", "ABC-014.rar"),
    ]
    assert skipped[Skipped.HOLD] == 1
    assert skipped[Skipped.TRANSCODED] == 1
    assert skipped[Skipped.PAUSED] == 1
    assert skipped[Skipped.UNDECIDED] == 1
    assert skipped[Skipped.UNVERIFIED] == 2
    assert skipped[Skipped.SUBTITLE] == 1


@pytest.mark.parametrize(
    ("cd", "picture", "name"),
    [
        (None, ("4K", "60fps"), "ABC-123-DMM-原版-4K-60fps.rar"),
        (1, ("4K", "24fps"), "ABC-123-CD1-DMM-原版-4K-24fps.rar"),
        (2, ("1080P", None), "ABC-123-CD2-DMM-原版-1080P.rar"),
        (None, (None, None), "ABC-123-DMM-原版.rar"),
    ],
)
def test_pack_name(cd: int | None, picture: tuple[str | None, str | None], name: str) -> None:
    assert pack_name("abc-123", cd, "DMM-原版", picture) == name
    parsed = parse_file_info(text=name.removesuffix(".rar"))
    assert (parsed.number, parsed.cd) == ("ABC-123", cd)  # 盘点时按文件名还认得出是哪一部


def test_pack_name_over_the_limit_is_refused() -> None:
    with pytest.raises(ValueError, match="超过 115 的上限"):
        pack_name("ABC-123", None, "很长的来源" * 20, ("4K", "60fps"))


@pytest.mark.parametrize(
    ("size", "label"),
    [
        ((7680, 4320), "8K"),
        ((8192, 4096), "8K"),
        ((3840, 1920), "4K"),
        ((3840, 1600), "4K"),
        ((2560, 1440), "1440P"),
        ((1920, 800), "1080P"),
        ((1440, 1080), "1080P"),
        ((1080, 1920), "1080P"),
        ((960, 720), "720P"),
        ((720, 480), "480P"),
    ],
)
def test_resolution_label(size: tuple[int, int], label: str) -> None:
    assert resolution_label(*size) == label
