"""兜底来源 (第三段) 没被采用的字段不当证据: ``evidence_raw`` 与各个「拿各站快照互相印证」的调用方."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from amane.aggregate.reconcile import split_sites_by_nfo
from amane.aggregate.rescue import evidence_raw
from amane.aggregate.unmask import field_sources_text
from amane.aggregate.unmask_tags import source_tags
from amane.crawlers.site_roles import RESCUE_SOURCE_IDS
from amane.enums import MetadataField
from amane.handlers import review_retry

WB = "wayback_dmm"
AVB = "avbase"


def _raw() -> dict[str, dict[str, Any]]:
    return {
        "dmm": {"number": "TST-123", "title": "DMM 标题", "plot": "DMM 简介", "runtime": 100},
        "javdb": {"number": "TST-123", "title": "javdb 标题", "runtime": 100, "actors": [{"name": "甲"}]},
        WB: {
            "number": "TST-123",
            "title": "存档标题",
            "plot": "存档简介",
            "runtime": 100,
            "release": "2018-08-19",
            "release_physical": "2018-08-19",
            "tags": ["ドラマ"],
            "source_url": "https://web.archive.org/web/20200101000000/https://x",
            "actors": [{"name": "甲"}],
        },
        AVB: {"number": "TST-123", "title": "avbase 标题", "actors": [{"name": "乙"}, {"name": "丙"}], "runtime": 100},
    }


def test_builtin_rescue_ids() -> None:
    assert {"wayback_dmm", "wayback_official", "avbase"} <= RESCUE_SOURCE_IDS
    assert "dmm" not in RESCUE_SOURCE_IDS


def test_rescue_snapshot_keeps_only_adopted_fields() -> None:
    sources = {"title": "dmm", "plot": WB, "release": WB, "runtime": "dmm"}
    out = evidence_raw(_raw(), sources)
    # 非兜底站原样; 兜底站只剩被采用的字段 (release 连带实体 / 配信日) 与描述来源本身的键.
    assert out["dmm"] == _raw()["dmm"] and out["javdb"] == _raw()["javdb"]
    assert out[WB] == {
        "number": "TST-123",
        "source_url": "https://web.archive.org/web/20200101000000/https://x",
        "plot": "存档简介",
        "release": "2018-08-19",
        "release_physical": "2018-08-19",
    }
    # 一个字段都没被采用的兜底站只剩番号 (仍在, 但不能当任何字段的证据).
    assert out[AVB] == {"number": "TST-123"}


def test_field_filter_drops_sites_that_did_not_supply_that_field() -> None:
    sources = {"plot": WB}
    assert set(evidence_raw(_raw(), sources, MetadataField.PLOT)) == {"dmm", "javdb", WB}
    assert evidence_raw(_raw(), sources, MetadataField.PLOT)[WB] == {
        "number": "TST-123",
        "plot": "存档简介",
        "source_url": "https://web.archive.org/web/20200101000000/https://x",
    }
    only_title = evidence_raw(_raw(), sources, MetadataField.TITLE)
    assert set(only_title) == {"dmm", "javdb"}  # 兜底站没采用标题: 整站不出现


def test_actors_added_to_the_list_count_as_adopted() -> None:
    # 名单头是 javdb, avbase 只补入了「丙」: 它的快照里只保留被补入的人.
    sources = {"actors": "javdb"}
    out = evidence_raw(_raw(), sources, added_actors={"丙": [AVB]})
    assert out[AVB]["actors"] == [{"name": "丙"}]
    assert "title" not in out[AVB]
    # 演员名单整份取自兜底站时整份保留.
    whole = evidence_raw(_raw(), {"actors": AVB})
    assert whole[AVB]["actors"] == [{"name": "乙"}, {"name": "丙"}]


def test_language_suffixed_keys_are_matched_by_site() -> None:
    raw = {"wayback_dmm:zh_cn": {"number": "TST-123", "plot": "x", "title": "y"}}
    assert evidence_raw(raw, {"plot": "wayback_dmm:zh_cn"})["wayback_dmm:zh_cn"] == {"number": "TST-123", "plot": "x"}


def test_unmask_ignores_rescue_snapshots_as_comparison_text() -> None:
    raw = _raw()
    texts = field_sources_text(raw, MetadataField.TITLE, own="dmm")
    assert set(texts) == {"javdb"}


def test_censored_tag_evidence_ignores_rescue_snapshots() -> None:
    raw = {"dmm": {"tags": ["a"]}, "javdb": {"tags": ["b"]}, WB: {"tags": ["c"]}}
    assert set(source_tags(raw, own="dmm")) == {"javdb"}


def test_rescue_sites_do_not_vote_in_split_sites_by_nfo() -> None:
    nfo = {"title": "同一部影片的标题", "actors": [{"name": "甲"}], "runtime": 100}
    consistent = {"number": "TST-123", **nfo}
    raw = {"dmm": {"title": "别的", "actors": [{"name": "乙"}], "runtime": 900}, "javdb": consistent, WB: consistent}
    # 不过滤时, 兜底站凑够了「两个站与 NFO 一致」(CONSISTENT_MIN_SITES).
    assert split_sites_by_nfo(nfo, raw)[0] == {"javdb", WB}
    # 调用方过滤之后只剩 javdb.
    voters = {k: v for k, v in raw.items() if k.split(":", 1)[0] not in RESCUE_SOURCE_IDS}
    assert split_sites_by_nfo(nfo, voters)[0] == {"javdb"}


@pytest.mark.asyncio
async def test_review_retry_consistent_sites_exclude_rescue_snapshots() -> None:
    nfo = {"title": "同一部影片的标题", "actors": [{"name": "甲"}], "runtime": 100}
    consistent = dict(nfo)
    other = {"title": "别的", "actors": [{"name": "乙"}], "runtime": 900}

    async def ids(names):
        return {}

    repo = SimpleNamespace(actor_ids_by_name=ids)
    with_rescue = {"dmm": other, "javdb": consistent, WB: consistent, "local_nfo": nfo}
    assert not await review_retry._nfo_consistent_sites(repo, with_rescue, None)  # type: ignore[arg-type]
    two_real = {"dmm": other, "javdb": consistent, "javbus": consistent, "local_nfo": nfo}
    assert await review_retry._nfo_consistent_sites(repo, two_real, None)  # type: ignore[arg-type]
