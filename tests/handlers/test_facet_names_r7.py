"""第 7 轮 (第 3 轮审核后的修补): 守卫挡下的名字不写指向别家的名字级规则 (R1)、``raw_kept`` 只在原始快照是唯一拦截原因时记 (R2)、
手动写入删逐片结论记第二层 (S1)、别家牌子没有显示名的片改回原写法 (S2)、防翻转第 2 种情形 (S3). r18dev 一律假数据."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.models import FacetKind
from tests.handlers.test_facet_names_by_film import MAKERS as BF_MAKERS
from tests.handlers.test_facet_names_by_film import video
from tests.handlers.test_facet_names_q167 import LABELS  # 20 縛激/SHIGEKI, 21 職業女子
from tests.handlers.test_facet_names_revert import lineage  # noqa: F401
from tests.handlers.test_facet_names_sync import FakeR18, _handler, _names, _rules, _run

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("lineage", "javdb_always_requested")]


async def _pub(repo: Repository, number: str, value: str, raw: dict[str, dict[str, object]], taken: str) -> str | None:
    return (
        await repo.upsert_metadata(
            number, publisher=value, raw=raw, field_sources={"publisher": taken}, release="2020-06-01"
        )
    ).publisher


FOREIGN_RAW: dict[str, dict[str, object]] = {
    "javlibrary": {"publisher": "SHIGEKI"},
    "r18dev:jp": {"publisher": "職業女子", "label_id": 21},
}


# --- R1 ---


@pytest.mark.parametrize("own_site", ["javlibrary", "dmm"])
async def test_r1_guarded_name_keeps_its_rule_when_two_or_more_foreign_films_share_the_name(
    repo: Repository, tmp_path: Path, own_site: str
) -> None:
    """守卫挡下的名字下有 2 部同一家别家的片 (占一半以上): 名字级规则每次同步后都还是 SHIGEKI→縛激, 自家新片落在縛激, 不来回翻."""
    for i in range(1, 4):
        if own_site == "javlibrary":
            await _pub(repo, f"SGKI-00{i}", "SHIGEKI", {"javlibrary": {"publisher": "SHIGEKI"}}, "javlibrary")
        else:
            await _pub(repo, f"SGKI-00{i}", "縛激", {"dmm": {"publisher": "縛激"}}, "dmm")
    videos = [video(f"SGKI-00{i}", label=20) for i in range(1, 9)] + [
        video("PRED-001", label=21),
        video("PRED-002", label=21),
    ]
    handler = _handler(repo, FakeR18([], LABELS, videos), tmp_path)

    await _run(handler)
    assert (await _rules(repo, FacetKind.PUBLISHER))["SHIGEKI"][0] == "縛激"

    await _pub(repo, "PRED-001", "SHIGEKI", FOREIGN_RAW, "javlibrary")  # 刮削核对保留原名
    await _pub(repo, "PRED-002", "SHIGEKI", FOREIGN_RAW, "javlibrary")
    await _run(handler)
    assert (await _rules(repo, FacetKind.PUBLISHER))["SHIGEKI"][0] == "縛激"

    created = await _pub(repo, "SGKI-007", "SHIGEKI", {"javlibrary": {"publisher": "SHIGEKI"}}, "javlibrary")
    assert created == "縛激"  # 自家新片落在縛激
    await _run(handler)
    assert (await _rules(repo, FacetKind.PUBLISHER))["SHIGEKI"][0] == "縛激"
    assert await _names(repo, FacetKind.PUBLISHER) == {"縛激": 4, "職業女子": 2}

    await _run(handler)  # 再跑一次: 稳定
    assert (await _rules(repo, FacetKind.PUBLISHER))["SHIGEKI"][0] == "縛激"
    assert await _names(repo, FacetKind.PUBLISHER) == {"縛激": 4, "職業女子": 2}


# --- R2 ---


@pytest.mark.parametrize("with_foreign_film", [True, False])
async def test_r2_by_film_rule_whose_source_name_went_to_another_brand_is_removed_not_kept(
    repo: Repository, tmp_path: Path, with_foreign_film: bool
) -> None:
    """按片规则 WANZ→WANZ FACTORY; 新数据包出了牌子 9 (WANZ 成了它的显示名): 不管库里有没有牌子 9 的片作证, 规则都删掉, 不留两跳."""
    for n in ("WANZ-001", "WANZ-002", "WANZ-003"):
        await repo.upsert_metadata(n, studio="WANZ", release="2020-06-01")
    r18 = FakeR18(BF_MAKERS, [], [video(f"WANZ-00{i}", maker=1) for i in range(1, 4)])
    handler = _handler(repo, r18, tmp_path)
    await _run(handler)
    assert (await _rules(repo, FacetKind.STUDIO))["WANZ"][0] == "WANZ FACTORY"
    if with_foreign_film:
        await repo.upsert_metadata(
            "WZX-001",
            studio="WANZ",
            raw={"javlibrary": {"studio": "WANZ"}},
            field_sources={"studio": "javlibrary"},
            release="2020-06-01",
        )
    r18.tables["derived_maker"] = [*BF_MAKERS, (9, "ワンズ", "WANZ")]
    r18.videos.append(video("WZX-001", maker=9))

    result = await _run(handler)

    rules = await _rules(repo, FacetKind.STUDIO)
    assert "WANZ" not in rules  # 规则删掉 (WANZ 现在是牌子 9 的显示名), 不是留着
    assert result.studio.rules_removed >= 1
    assert rules["ワンズ"][0] == "WANZ"
    assert not [s for s, (t, _e) in rules.items() if t in rules and t != s]  # 没有两跳
    if with_foreign_film:
        assert await _names(repo, FacetKind.STUDIO) == {"WANZ FACTORY": 3, "WANZ": 1}
    again = await _run(handler)  # 再跑零变化
    assert again.studio.rules_added == again.studio.rules_removed == again.studio.rules_changed == 0
    assert await _rules(repo, FacetKind.STUDIO) == rules
