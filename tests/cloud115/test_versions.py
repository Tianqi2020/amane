"""版本文件夹: 按文件名、文件夹规则与识别词认来源; 「来源」页的逐级统计."""

from __future__ import annotations

from collections import Counter

import pytest
from pydantic import ValidationError

from amane.cloud115.plan import locate
from amane.cloud115.scope import Scope
from amane.cloud115.source_folders import source_folders
from amane.cloud115.versions import UNKNOWN_LEVEL, Versions, generation_label, generation_of, unnumbered_pack
from amane.config.manager import Cloud115Config
from amane.db.repos.cloud115 import FileMark

from .fake import file_row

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
        # 同一个论坛的原版与去水印的分开; 光碟转成的不是光碟原档.
        ("/片/原版 - 馒头论坛合集/ABC-001.rar", "馒头论坛-原版"),
        ("/片/无广告水印版 - 馒头论坛/ABC-001.rar", "馒头论坛-无水印版"),
        ("/片/原版 - ISO/ABC-001.rar", "ISO-原版"),
        ("/片/原版 - ISO转MP4 (H264)/ABC-001.rar", "ISO转MP4"),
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
        # 来源待定的转码后文件: 不当原版, 也不猜来源.
        ("/Amane/系列/DMM 之夜/ABC-001/NAS版/ABC-001.rar", None),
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


def test_picking_a_source_keeps_a_waiting_transcoded_file_transcoded() -> None:
    version = VERSIONS.resolve("/Amane/未分类/ABC/ABC-001/NAS版/ABC-001.rar", "DMM")
    assert version is not None and version.folder == "DMM-NAS版"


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


@pytest.mark.parametrize(
    ("settings", "path", "folder"),
    [
        ({}, "/片/甲站/ABC-001.rar", None),
        ({"sources": [{"name": "甲", "label": "正片", "words": ["甲站"]}]}, "/片/甲站/ABC-001.rar", "甲-正片"),
        ({"sources": [{"name": "甲", "label": "", "words": ["甲站"]}]}, "/片/甲站/ABC-001.rar", "甲"),
        ({}, "/片/DMM/ABC-001-模型乙.mp4", "DMM-原版"),
        ({"crack_models": [{"name": "模型乙"}]}, "/片/DMM/ABC-001-模型乙.mp4", "AI破解-模型乙版"),
        ({"folder_rules": [{"path": "/片/DMM", "version": "R18"}]}, "/片/DMM/ABC-001.rar", "R18-原版"),
        ({"folder_rules": [{"path": "/片", "transcoded": True}]}, "/片/DMM/ABC-001.rar", None),
    ],
)
def test_version_follows_the_settings(settings: dict[str, object], path: str, folder: str | None) -> None:
    version = Versions.from_config(Cloud115Config.model_validate(settings)).resolve(path)
    assert (version.folder if version is not None else None) == folder


def test_choices_follow_the_registry() -> None:
    names = VERSIONS.names
    assert names[0] == "DMM" and names[-3:] == ["AI破解-L2DX", "AI破解-LADA", "破解"]
    assert VERSIONS.named("没有") is None


def test_source_folders_count_by_the_place_before_archiving() -> None:
    scope = Scope.from_config(CONFIG)
    marks = {"5": FileMark(origin="/片/甲/ABC-005.rar")}
    rows = [
        file_row("1", "/片/甲/DMM/ABC-001.rar"),
        file_row("2", "/片/甲/ABC-002.rar"),
        file_row("3", "/片/ABC-003.rar"),
        file_row("4", "/片/甲/ABC-004.rar", hold=True),
        file_row("5", "/Amane/未分类/ABC/ABC-005/DMM-原版/ABC-005.rar"),
        file_row("6", "/另/ABC-006.rar"),
        file_row("7", "/Amane/未分类/ABC/ABC-007/ABC-007.rar"),
        file_row("8", "/片/甲/没有番号.mp4", number=None, match_key=None),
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


def _source(name: str, **fields: object) -> dict[str, object]:
    return {"name": name, "words": [name], **fields}


def test_levels_run_from_official_to_cracked() -> None:
    sources = [
        _source("去水印", label="无水印版"),
        _source("分享", grade="shared"),
        _source("转成的", grade="converted"),
        _source("官方"),
        _source("写明的", label="无水印版", grade="official"),
    ]
    versions = Versions.from_config(
        Cloud115Config.model_validate({"sources": sources, "crack_models": [{"name": "L2DX"}]})
    )

    # 没写级别的按后缀; 写了的以写的为准. 登记次序不影响级别.
    assert versions.levels == {"官方": 0, "写明的": 0, "分享": 1, "去水印": 2, "转成的": 3, "AI破解-L2DX": 4, "破解": 4}
    assert max(versions.levels.values()) < UNKNOWN_LEVEL
    # 由原档转码来的, 不管原来是什么来源.
    transcoded = versions.named("官方", transcoded=True)
    assert transcoded is not None and transcoded.level == versions.levels["转成的"]


def test_unknown_grade_is_refused() -> None:
    with pytest.raises(ValidationError, match="official"):
        Cloud115Config.model_validate({"sources": [_source("甲", grade="best")]})


@pytest.mark.parametrize(
    ("name", "folder", "number", "renamed"),
    [
        ("ABC-123-DMM-NAS版-1080P-30fps.rar", "DMM-NAS版", "ABC-123", "ABC-123-DMM-NAS版-v00-1080P-30fps.rar"),
        ("ABC-123-NAS版.rar", "NAS版", "ABC-123", "ABC-123-NAS版-v00.rar"),
        ("abc-123-CD2-NAS版-2-4K.rar", "NAS版", "ABC-123", "abc-123-CD2-NAS版-v00-2-4K.rar"),
        ("ABC-123 [乙]-CD1-DMM-NAS版-4K.rar", "DMM-NAS版", "ABC-123", "ABC-123 [乙]-CD1-DMM-NAS版-v00-4K.rar"),
        # 来源名自己带 v01 的不当成版本号.
        ("ABC-123-站v01-NAS版-4K.rar", "站v01-NAS版", "ABC-123", "ABC-123-站v01-NAS版-v00-4K.rar"),
        ("ABC-123-DMM-NAS版-v00-1080P.rar", "DMM-NAS版", "ABC-123", None),
        ("ABC-123-DMM-NAS版-v12.rar", "DMM-NAS版", "ABC-123", None),
        # 认不出是我们的包名的: 别的番号、文件夹名对不上、不紧跟番号、不是 rar.
        ("ABC-124-DMM-NAS版-4K.rar", "DMM-NAS版", "ABC-123", None),
        ("ABC-123-DMM-NAS版-4K.rar", "NAS版", "ABC-123", None),
        ("ABC-123-高清-DMM-NAS版.rar", "DMM-NAS版", "ABC-123", None),
        ("ABC-123-DMM-NAS版合集.rar", "DMM-NAS版", "ABC-123", None),
        ("ABC-123.rar", "DMM-NAS版", "ABC-123", None),
        ("ABC-123-DMM-NAS版.mp4", "DMM-NAS版", "ABC-123", None),
        ("ABC-123-DMM-原版-4K.rar", "DMM-原版", "ABC-123", None),
    ],
)
def test_only_our_packs_without_a_number_get_one(name: str, folder: str, number: str, renamed: str | None) -> None:
    assert unnumbered_pack(name, folder, number) == renamed


def test_a_name_that_would_be_too_long_is_not_renumbered() -> None:
    folder = "长" * 78
    name = f"ABC-123-{folder}-NAS版.rar"
    assert len(name.encode()) <= 255 < len(name.encode()) + len("-v00")
    assert unnumbered_pack(name, f"{folder}-NAS版", "ABC-123") is None
    assert unnumbered_pack("ABC-123-SP1-FIX-NAS版.rar", "NAS版", "ABC-123") == "ABC-123-SP1-FIX-NAS版-v00.rar"


def test_the_version_number_is_read_from_the_name() -> None:
    assert generation_label("DMM-NAS版", 3) == "DMM-NAS版-v03"
    names = ["A-1-NAS版-v00.rar", "A-1-DMM-NAS版-v07-4K.rar", "A-1-NAS版-v100-2.rar", "A-1-v05-NAS版.rar", "A-1.rar"]
    assert [generation_of(name) for name in names] == [0, 7, 100, 0, 0]
