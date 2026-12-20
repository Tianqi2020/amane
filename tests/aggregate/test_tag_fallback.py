"""(fork) 标签退路: 选中的站收敛后一个不剩时, 按字段链顺序列出可换用的快照; 旧 NFO、兜底、被排除、过期的不列."""

from collections.abc import Mapping, Sequence

import pytest

from amane.aggregate.rescue import RESCUE_MARK
from amane.aggregate.stale import IDENTITY_MARK, STALE_MARK
from amane.aggregate.tag_fallback import fallback_tag_sources
from amane.crawlers.site_roles import RESCUE_SOURCE_IDS

RESCUE_SITE = min(RESCUE_SOURCE_IDS)
GENRE = ["拉拉队"]
ATTRS = ["高清", "4K"]


@pytest.mark.parametrize(
    ("raw", "chain", "current", "expected"),
    [
        # 按字段链的顺序, 不按 raw 的顺序; 当前那份跳过
        (
            {"official": {"tags": ATTRS}, "javbus": {"tags": GENRE}, "dmm": {"tags": ["巨乳"]}},
            ["official", "dmm", "javbus"],
            "official",
            [("dmm", ["巨乳"]), ("javbus", GENRE)],
        ),
        # 同一站的几个语言快照按 raw 的顺序排在该站的位置上, 当前那份语言快照跳过
        (
            {"r18dev:zh_cn": {"tags": ATTRS}, "r18dev:jp": {"tags": GENRE}, "javbus": {"tags": ["巨乳"]}},
            ["r18dev", "javbus"],
            "r18dev:zh_cn",
            [("r18dev:jp", GENRE), ("javbus", ["巨乳"])],
        ),
        # 链上没有的站不列; 链上重复的站只列一次
        ({"official": {"tags": ATTRS}, "javdb": {"tags": GENRE}}, ["official", "official"], "official", []),
        # 旧 NFO 不当退路
        ({"official": {"tags": ATTRS}, "local_nfo": {"tags": GENRE}}, ["official", "local_nfo"], "official", []),
        # 过期快照、被身份核对排除 / 未定的快照不当退路
        (
            {
                "official": {"tags": ATTRS},
                "dmm": {"tags": GENRE, STALE_MARK: {"reason": "not_fetched"}},
                "javbus": {"tags": GENRE, IDENTITY_MARK: {"state": "excluded"}},
                "javdb": {"tags": GENRE, IDENTITY_MARK: {"state": "held"}},
            },
            ["official", "dmm", "javbus", "javdb"],
            "official",
            [],
        ),
        # 身份标记只是记录 (放行 / 降级 / 存疑) 的照常当退路
        (
            {
                "official": {"tags": ATTRS},
                "dmm": {"tags": GENRE, IDENTITY_MARK: {"state": "released"}},
                "javbus": {"tags": ["巨乳"], IDENTITY_MARK: {"state": "disputed"}},
            },
            ["official", "dmm", "javbus"],
            "official",
            [("dmm", GENRE), ("javbus", ["巨乳"])],
        ),
        # 兜底来源 (带标记, 或站名在内置兜底站里) 不当退路
        (
            {"official": {"tags": ATTRS}, "javbus": {"tags": GENRE, RESCUE_MARK: True}, RESCUE_SITE: {"tags": GENRE}},
            ["official", "javbus", RESCUE_SITE],
            "official",
            [],
        ),
        # 标签为空、全是空白、不是列表、混着非字符串的: 空的不列, 非字符串与空白项去掉
        (
            {
                "official": {"tags": ATTRS},
                "dmm": {"tags": []},
                "javbus": {"tags": ["  ", ""]},
                "javdb": {"tags": "拉拉队"},
                "mgstage": {},
                "javlibrary": {"tags": [None, 3, " ", "拉拉队"]},
            },
            ["official", "dmm", "javbus", "javdb", "mgstage", "javlibrary"],
            "official",
            [("javlibrary", ["拉拉队"])],
        ),
        # 没有当前来源 (字段来源没记) 时链上每个站都列; 空链、空 raw 什么也不列
        ({"dmm": {"tags": GENRE}}, ["dmm"], None, [("dmm", GENRE)]),
        ({"dmm": {"tags": GENRE}}, [], "official", []),
        ({}, ["dmm"], "official", []),
    ],
)
def test_fallback_tag_sources(
    raw: Mapping[str, Mapping[str, object]],
    chain: Sequence[str],
    current: str | None,
    expected: list[tuple[str, list[str]]],
) -> None:
    assert fallback_tag_sources(raw, chain, current) == expected
