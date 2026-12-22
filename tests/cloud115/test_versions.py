"""版本文件夹: 按文件名、文件夹规则与识别词认来源; 「来源」页的逐级统计."""

from __future__ import annotations

from collections import Counter

import pytest

from amane.cloud115.plan import locate
from amane.cloud115.scope import Scope
from amane.cloud115.source_folders import source_folders
from amane.cloud115.versions import Versions
from amane.config.manager import Cloud115Config
from amane.db.repos.cloud115 import FileMark, FileRow

RULES = [
    {"path": "/片/杂", "version": "IKOA"},
    {"path": "/片/备份", "transcoded": True},
    {"path": "/片/备份/甲", "version": "DMM"},
    {"path": "/片/删掉的来源", "version": "没有这个"},
]
CONFIG = Cloud115Config.model_validate(
    {
        "folder_rules": RULES,
        "crack_models": [{"name": "L2DX"}, {"name": "LADA", "words": ["拉达"]}],
        "include_paths": ["/片", "/另"],
        "trusted_paths": ["/片"],
    }
)
VERSIONS = Versions.from_config(CONFIG)


@pytest.mark.parametrize(
    ("path", "folder"),
    [
        ("/片/原版 - DMM官方(VR)/ABC-001_8K.rar", "DMM-原版"),
        ("/片/JAV MGSTAGE 系列/某系列/月额/ABC-001.rar", "MGSTAGE-原版"),
        ("/片/原版 - 1080官方/ABC-001.rar", "1080-原版"),
        ("/片/无广告水印版 - JavBus磁链/ABC-001.mp4", "JavBus-无水印版"),
        ("/片/外挂字幕 - 简体中文/ABC-001.rar", "字幕"),
        # 最近的文件夹先说了算; 定不了来源的往上看.
        ("/片/DMM/原版 - R18官方/ABC-001.rar", "R18-原版"),
        ("/片/DMM/某系列/ABC-001.rar", "DMM-原版"),
        ("/片/某系列/ABC-001.rar", None),
        # 识别词不匹配更长的英文词; 同一级命中两个来源时不猜, 也不再往上看.
        ("/片/ISOLATED/ABC-001.rar", None),
        ("/片/DMM/IKOA + JavBus R18/ABC-001.rar", "JavBus-无水印版"),
        ("/片/DMM/R18 或 ISO/ABC-001.rar", None),
        # 用户定的文件夹对子文件夹生效, 更近的文件夹名优先; 指向已删来源的规则当没有.
        ("/片/杂/某系列/ABC-001.rar", "IKOA-原版"),
        ("/片/杂/DMM/ABC-001.rar", "DMM-原版"),
        ("/片/删掉的来源/ABC-001.rar", None),
        # 转码后的不看文件夹名里的识别词, 只认用户定的.
        ("/片/备份/02_DMM系列/ABC-001/ABC-001.mkv", None),
        ("/片/备份/甲/ABC-001/ABC-001.mkv", "DMM-NAS版"),
        # 流出与破解说的是内容, 比来源优先.
        ("/片/JAV 无码流出系列/原版 - DMM官方/ABC-001.rar", "无码流出-原版"),
        ("/片/DMM/ABC-001-无码流出.mp4", "无码流出-原版"),
        ("/片/DMM/ABC-001-UC.mp4", "破解版"),
        ("/片/DMM/ABC-001-L2DX-4K.mp4", "AI破解-L2DX版"),
        ("/片/AI破解 拉达/DMM/ABC-001.mp4", "AI破解-LADA版"),
        ("/片/DMM/JAV 破解 R18/ABC-001.mp4", "破解版"),
        ("/片/备份/甲/ABC-001-L2DX.mkv", "AI破解-L2DX-NAS版"),
        # 模型名恰好也是番号前缀.
        ("/片/DMM/LADA-012.mp4", "DMM-原版"),
        # 已归档的按版本文件夹名认.
        ("/Amane/系列/某系列/ABC-001/MGSTAGE-月额-原版/ABC-001.rar", "MGSTAGE-月额-原版"),
        ("/Amane/系列/ISO 之夜/ABC-001/DMM-NAS版/ABC-001.mkv", "DMM-NAS版"),
        ("/ABC-001.mp4", None),
    ],
)
def test_version_of_a_path(path: str, folder: str | None) -> None:
    version = VERSIONS.resolve(path)
    assert (version.folder if version is not None else None) == folder


@pytest.mark.parametrize(
    ("picked", "folder"),
    [("MGSTAGE-非月额", "MGSTAGE-非月额-原版"), ("破解", "破解版"), ("已删掉的来源", "DMM-原版"), (None, "DMM-原版")],
)
def test_picked_version_wins_while_it_is_registered(picked: str | None, folder: str) -> None:
    version = VERSIONS.resolve("/片/DMM/ABC-001.mp4", picked)
    assert version is not None and version.folder == folder


@pytest.mark.parametrize(
    ("path", "seller"),
    [
        ("/片/FC2系列/某卖家/原版 - 1080官方/FC2-1234567.rar", "某卖家"),
        ("/片/FC2系列/某卖家/FC2-1234567.mp4", "某卖家"),
        ("/片/FC2系列/FC2 达人/FC2-1234567.mp4", "FC2 达人"),
        ("/片/FC2系列/原版 - 1080官方/FC2-1234567.rar", None),
        ("/片/FC2系列/FC2-PPV-1234567/1.mp4", None),
        ("/片/FC2-PPV-1234567/x/1.mp4", None),
        ("/片/FC2系列/FC2-1234567.mp4", None),
        ("/Amane/未核实/FC2/某卖家/FC2-1234567/FC2-1234567.mp4", "某卖家"),
        ("/Amane/FC2/未知卖家/FC2-1234567/DMM-原版/FC2-1234567.mp4", None),
    ],
)
def test_seller_comes_from_the_folder_below_the_fc2_one(path: str, seller: str | None) -> None:
    assert VERSIONS.seller(path) == seller


def test_choices_follow_the_registry() -> None:
    names = VERSIONS.names
    assert names[0] == "DMM" and names[-3:] == ["AI破解-L2DX", "AI破解-LADA", "破解"]
    assert VERSIONS.named("没有") is None


def _row(file_id: str, path: str, **changes: object) -> FileRow:
    values: dict[str, object] = {
        "id": file_id,
        "parent_id": "p",
        "is_dir": False,
        "name": path.rsplit("/", 1)[-1],
        "path": path,
        "size": 1,
        "category": "video",
        "number": "ABC-001",
        "number_from": "name",
        "match_key": "abc001",
        "hold": False,
        "excluded": False,
    }
    empty = ("sha1", "pick_code", "duration_s", "definition", "uploaded_at", "cd", "manual_number")
    return FileRow(**{**dict.fromkeys(empty), **values, **changes})  # type: ignore[arg-type]


def test_source_folders_count_by_the_place_before_archiving() -> None:
    scope = Scope.from_config(CONFIG)
    marks = {"5": FileMark(origin="/片/甲/ABC-005.rar")}
    rows = [
        _row("1", "/片/甲/DMM/ABC-001.rar"),
        _row("2", "/片/甲/ABC-002.rar"),
        _row("3", "/片/ABC-003.rar"),
        _row("4", "/片/甲/ABC-004.rar", hold=True),
        _row("5", "/Amane/未分类/ABC/ABC-005/DMM-原版/ABC-005.rar"),
        _row("6", "/另/ABC-006.rar"),
        _row("7", "/Amane/未分类/ABC/ABC-007/ABC-007.rar"),
        _row("8", "/片/甲/没有番号.mp4", number=None, match_key=None),
    ]
    files = [locate(row, marks.get(row.id), scope, VERSIONS) for row in rows]

    def shown(parent: str | None) -> list[tuple[str, int, dict[str, int], int, bool]]:
        folders = source_folders(files, scope.archive, scope.include, parent)
        return [(f.path, f.files, dict(f.versions), f.undecided, f.expandable) for f in folders]

    # 没核实过的、标了不整理的、没认出番号的定不了来源不算待定.
    assert shown(None) == [("/另", 1, {}, 0, False), ("/片", 6, {"DMM-原版": 1}, 3, True)]
    assert shown("/片") == [("/片", 1, {}, 1, False), ("/片/甲", 5, {"DMM-原版": 1}, 2, True)]
    assert shown("/片/甲") == [("/片/甲", 4, {}, 2, False), ("/片/甲/DMM", 1, {"DMM-原版": 1}, 0, False)]
    assert shown("/没有") == []
    assert Counter(shown("/片/甲")[0][2]) == Counter()
