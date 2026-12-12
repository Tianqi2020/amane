"""FACET_NAMES_SYNC 第 4 轮审核修补 (M1 / S1~S5 / 小问题 1~3). 涉及刮削落库的一律走 ``upsert_metadata``, r18dev 用假数据."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest

from amane.config import HotSettings
from amane.crawlers.r18dev import R18Database
from amane.db.facet_names import UnmappedReason
from amane.db.models import FacetKind
from amane.handlers.facet_names_sync import unmapped_report
from amane.handlers.models import FacetNamesKindOutcome
from amane.utils.name_key import match_key
from tests.handlers.test_facet_names_by_film import (
    CONTEST_LABELS,
    CONTEST_MAKERS,
    LABELS,
    MAKERS,
    STUDIO_ORDER,
    _film,
    _quiet,
    _set_raw,
    video,
)
from tests.handlers.test_facet_names_sync import FakeR18, _handler, _names, _rules, _run

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio

SHIGEKI_MAKERS = [
    (30, "縛激", "Shigeki"),  # 英文名与 31 号同键: 显示名退到日文名 縛激
    (31, "シゲキ", "SHIGEKI"),
]


async def test_m1_name_shared_by_two_brands_gets_no_name_rule_and_the_other_brands_spelling_is_not_swallowed(
    repo: Repository, tmp_path: Path
) -> None:
    """M1 (P5): 「Shigeki」属于两个 r18dev 牌子 (比对键相同) -> 不写名字级规则, 只逐片改; 对方的片以同键写法 SHIGEKI 刮进来不会被并进去."""
    for number in ("SGKI-001", "SGKI-002"):
        await repo.upsert_metadata(number, studio="Shigeki", release="2020-06-01")
    r18 = FakeR18(
        SHIGEKI_MAKERS,
        LABELS,
        [video("SGKI-001", maker=30), video("SGKI-002", maker=30), video("SGKI-010", maker=31)],
    )
    handler = _handler(repo, r18, tmp_path)

    first = await _run(handler)

    assert not [n for n in await _rules(repo, FacetKind.STUDIO) if match_key(n) == match_key("Shigeki")]
    assert await _names(repo, FacetKind.STUDIO) == {"縛激": 2}
    assert first.studio.film_changes == 2 and first.studio.by_film_rules == 0

    await repo.upsert_metadata(
        "SGKI-010", studio="SHIGEKI", raw={"r18dev": {"studio": "SHIGEKI"}}, release="2020-06-01"
    )
    assert await _names(repo, FacetKind.STUDIO) == {"縛激": 2, "SHIGEKI": 1}  # 刮削时没有规则可以对齐: 不并进縛激

    second = await _run(handler)
    assert await _names(repo, FacetKind.STUDIO) == {"縛激": 2, "シゲキ": 1}
    assert second.studio.film_changes == 1
    _quiet(await _run(handler))


TAMEIKE_MAKERS = [*MAKERS, (50, "タメイケ", "Tameike Goro")]


async def test_m1_raw_check_finds_other_spellings_of_the_source_name_by_match_key(
    repo: Repository, tmp_path: Path
) -> None:
    """M1 (按比对键查 raw): 规则「TAMEIKE」写进去之后, 别家的片以同键写法 Tameike 刮进来 (刮削按键对齐到目标) -> 再同步列冲突、按片改回自己牌子的名字."""
    for number in ("TMK-001", "TMK-002"):
        await repo.upsert_metadata(number, studio="TAMEIKE", release="2020-06-01")
    r18 = FakeR18(
        TAMEIKE_MAKERS, LABELS, [video("TMK-001", maker=50), video("TMK-002", maker=50), video("NPJ-009", maker=2)]
    )
    handler = _handler(repo, r18, tmp_path)
    await _run(handler)
    assert (await _rules(repo, FacetKind.STUDIO))["TAMEIKE"] == ("Tameike Goro", "r18dev")

    await repo.upsert_metadata(
        "NPJ-009",
        studio="Tameike",
        raw={"local_nfo": {"studio": "Tameike"}},
        field_sources={"studio": "local_nfo"},
        release="2020-06-01",
    )
    assert await _names(repo, FacetKind.STUDIO) == {"Tameike Goro": 3}  # 刮削把它并进了目标

    second = await _run(handler)

    assert await _names(repo, FacetKind.STUDIO) == {"Tameike Goro": 2, "NANPA JAPAN": 1}
    [conflict] = second.studio.by_film_conflicts
    assert (conflict.name, conflict.others, conflict.films, conflict.samples) == (
        "TAMEIKE",
        ["NANPA JAPAN"],
        1,
        ["NPJ-009"],
    )
    assert "TAMEIKE" in await _rules(
        repo, FacetKind.STUDIO
    )  # 第 6 轮: 规则保留 (别家的片逐片改回、刮削核对牌子挡在规则外)
    _quiet(await _run(handler))


async def test_s2_name_proven_shared_by_the_raw_snapshots_is_not_merged_again_by_rescraping(
    repo: Repository, tmp_path: Path
) -> None:
    """S2 (P6): raw 证明来源名两家共用 -> 删掉名字级规则、只逐片改; 这部片再刮一次不会又被规则改成对方的名字."""
    for number in ("WANZ-001", "WANZ-002", "WANZ-003"):
        await repo.upsert_metadata(number, studio="WANZ", release="2020-06-01")
    r18 = FakeR18(MAKERS, LABELS, [video("WANZ-001", maker=1), video("WANZ-002", maker=1), video("WANZ-009", maker=2)])
    handler = _handler(repo, r18, tmp_path)
    await _run(handler)
    assert (await _rules(repo, FacetKind.STUDIO))["WANZ"] == ("WANZ FACTORY", "r18dev")
    raw: dict[str, dict[str, object]] = {"local_nfo": {"studio": "WANZ"}}
    await repo.upsert_metadata(
        "WANZ-009", studio="WANZ", raw=raw, field_sources={"studio": "local_nfo"}, release="2020-06-01"
    )

    second = await _run(handler)

    assert "WANZ" in await _rules(repo, FacetKind.STUDIO)  # 规则保留
    assert await _names(repo, FacetKind.STUDIO) == {"WANZ FACTORY": 3, "NANPA JAPAN": 1}
    assert second.studio.film_changes == 1 and len(second.studio.by_film_conflicts) == 1
    [removed] = second.studio.by_film_conflicts
    assert not removed.rule_removed and removed.moved == 1  # 规则保留、1 部已改回自己牌子的名字, 接口要说清

    await repo.upsert_metadata(
        "WANZ-009", studio="WANZ", raw=raw, field_sources={"studio": "local_nfo"}, release="2020-06-01"
    )  # 再刮一次
    assert await _names(repo, FacetKind.STUDIO) == {
        "WANZ FACTORY": 3,
        "NANPA JAPAN": 1,
    }  # 没有名字级规则不会并成一个; 逐片结论让这部片重刮后仍是自己牌子的名字

    third = await _run(handler)
    assert await _names(repo, FacetKind.STUDIO) == {"WANZ FACTORY": 3, "NANPA JAPAN": 1}
    assert third.studio.film_changes == 0  # 逐片结论已让它重刮后就是自己牌子的名字, 无需再改
    _quiet(await _run(handler))


async def test_s2_name_rule_is_not_written_when_raw_snapshots_of_other_films_point_elsewhere(
    repo: Repository, tmp_path: Path
) -> None:
    """S2: 第一次同步时库里的片都指向一家, 但别的片的 raw 里出现过同一个来源名且指向别家 -> 不写名字级规则."""
    for number in ("WANZ-001", "WANZ-002"):
        await repo.upsert_metadata(number, studio="WANZ", release="2020-06-01")
    await repo.upsert_metadata(
        "NPJ-009",
        studio="WANZ",
        raw={"local_nfo": {"studio": "WANZ"}},
        field_sources={"studio": "local_nfo"},
        release="2020-06-01",
    )
    r18 = FakeR18(MAKERS, LABELS, [video("WANZ-001", maker=1), video("WANZ-002", maker=1), video("NPJ-009", maker=2)])
    handler = _handler(repo, r18, tmp_path)

    first = await _run(handler)

    assert "WANZ" not in await _rules(
        repo, FacetKind.STUDIO
    )  # 库里这个名字下本来就有两家的片 (第一次写规则前): 只逐片改, 不写规则
    assert await _names(repo, FacetKind.STUDIO) == {"WANZ FACTORY": 2, "NANPA JAPAN": 1}
    assert first.studio.by_film_rules == 0 and first.studio.film_changes == 3
    _quiet(await _run(handler))


# --- S1: 启用的争用牌子的显示名下, 别家的片逐片改成别家自己的显示名 ---

ALLCONTEST_MAKERS = [(40, "Gloria", "Gloria"), (41, "グロリア", "Gloria")]


async def test_s1_films_of_the_other_brand_in_an_activated_display_name_are_moved_to_its_own_name(
    repo: Repository, tmp_path: Path
) -> None:
    """S1: 41 号有可用的显示名 グロリア -> 落在「Gloria」里的 41 号的片改成 グロリア, 冲突照列; 再同步零变化."""
    for number in ("GL-001", "GL-003"):
        await repo.upsert_metadata(number, studio="旧Gloria", release="2020-06-01")
    r18 = FakeR18(
        ALLCONTEST_MAKERS, LABELS, [video("GL-001", maker=40), video("GL-003", maker=40), video("GL-002", maker=41)]
    )
    handler = _handler(repo, r18, tmp_path)
    await _run(handler)
    await repo.upsert_metadata("GL-002", studio="Gloria", release="2020-06-01")

    second = await _run(handler)

    assert await _names(repo, FacetKind.STUDIO) == {"Gloria": 2, "グロリア": 1}
    [conflict] = second.studio.by_film_conflicts
    assert (conflict.name, conflict.contested, conflict.films, conflict.samples) == ("Gloria", True, 1, ["GL-002"])
    assert conflict.rule_removed and conflict.moved == 1  # r5 S2: 没有规则可保留, 片已改成对方自己的显示名
    assert second.studio.film_changes == 1
    assert (await _rules(repo, FacetKind.STUDIO))["旧Gloria"] == ("Gloria", "r18dev")
    _quiet(await _run(handler))


async def test_s1_films_of_a_brand_without_a_usable_display_name_are_listed_but_not_moved(
    repo: Repository, tmp_path: Path
) -> None:
    """S1: 别家的显示名和本显示名相同 (分不清) -> 只列冲突, 片不动."""
    makers = [(40, "Gloria", "Gloria"), (41, "Gloria", None)]  # 41 号只有一个名字且与 40 号同键: 没有可用显示名
    for number in ("GL-001", "GL-003"):
        await repo.upsert_metadata(number, studio="旧Gloria", release="2020-06-01")
    r18 = FakeR18(makers, LABELS, [video("GL-001", maker=40), video("GL-003", maker=40), video("GL-002", maker=41)])
    handler = _handler(repo, r18, tmp_path)
    await _run(handler)
    await repo.upsert_metadata("GL-002", studio="Gloria", release="2020-06-01")
    second = await _run(handler)
    assert second.studio.film_changes == 0
    assert (await _names(repo, FacetKind.STUDIO)).get("Gloria") == 3


# --- S4 / S5: 孪生 ---


async def test_s5_reused_dvd_id_of_a_different_film_does_not_make_twins(repo: Repository, tmp_path: Path) -> None:
    """S5: 两个同名牌子只靠一个被复用的 dvd_id (年份、标题都不同) 重合 -> 不是孪生."""
    await _film(repo, "ROY-001", "ロイヤル")
    await _film(repo, "ROY-002", "ROYAL")
    old = video("MBR-006", maker=12, year=2004)
    old["title_ja"] = "通販の作品"
    new = video("MBR-006", maker=13, year=2008)
    new["title_ja"] = "全然違う配信の作品"
    r18 = FakeR18(CONTEST_MAKERS, LABELS, [video("ROY-001", maker=12), video("ROY-002", maker=13), old, new])
    result = await _run(_handler(repo, r18, tmp_path))
    assert result.studio.twin_brands == []


async def test_s5_same_film_with_different_titles_but_close_years_still_counts(
    repo: Repository, tmp_path: Path
) -> None:
    """S5: 配信行标题为空、发行年相同 -> 同一部片, 照旧算重合."""
    await _film(repo, "ROY-001", "ロイヤル")
    await _film(repo, "ROY-002", "ROYAL")
    videos = []
    for i in (1, 2, 3):
        a = video(f"ROY-00{i}", maker=12)
        b = video(f"ROY-00{i}", maker=13)
        b["title_ja"] = ""
        videos += [a, b]
    result = await _run(_handler(repo, FakeR18(CONTEST_MAKERS, LABELS, videos), tmp_path))
    assert [t.ids for t in result.studio.twin_brands] == [[12, 13]]


async def test_r5_tiny_brand_is_not_a_twin_on_close_years_alone(repo: Repository, tmp_path: Path) -> None:
    """r5 小问题 2: 较小一方只有 2 个 dvd_id, 另一家同年复用了它们 (标题不同、片商不同) -> 只靠年份不算孪生."""
    await _film(repo, "ROY-001", "ロイヤル")
    await _film(repo, "ROY-002", "ROYAL")
    videos = []
    for i in (1, 2):
        a = video(f"ROY-00{i}", maker=12)
        b = video(f"ROY-00{i}", maker=13)
        b["title_ja"] = "全然違う作品"
        videos += [a, b]
    videos += [video(f"ROY-10{i}", maker=13) for i in range(5)]
    result = await _run(_handler(repo, FakeR18(CONTEST_MAKERS, LABELS, videos), tmp_path))
    assert result.studio.twin_brands == []


# --- 小问题 1: 缓存与泛称一条查询 ---


async def test_twins_and_generic_names_are_cached_by_the_import_time(repo: Repository) -> None:
    await _film(repo, "ROY-001", "ロイヤル")
    await _film(repo, "ROY-002", "旧ロイヤル")
    r18 = FakeR18(
        CONTEST_MAKERS, [*LABELS, (7, "旧ロイヤル", None)], [video("ROY-001", maker=12), video("ROY-002", maker=13)]
    )
    db = cast("R18Database", r18)
    stamp = "2026-12-12T00:00:00+00:00"

    await unmapped_report(repo, db, FacetKind.STUDIO, STUDIO_ORDER, [], stamp=stamp)
    twin_queries, generic_queries = (
        r18.count_sql("dvd_id IS NOT NULL"),
        r18.count_sql("SELECT DISTINCT maker_id, label_id"),
    )
    assert twin_queries == 1 and generic_queries == 1  # 泛称只有一条查询, 与命中几个牌子无关

    await unmapped_report(repo, db, FacetKind.STUDIO, STUDIO_ORDER, [], stamp=stamp)
    assert r18.count_sql("dvd_id IS NOT NULL") == twin_queries
    assert r18.count_sql("SELECT DISTINCT maker_id, label_id") == generic_queries

    await unmapped_report(repo, db, FacetKind.STUDIO, STUDIO_ORDER, [], stamp="2027-01-01T00:00:00+00:00")  # 数据包换了
    assert r18.count_sql("dvd_id IS NOT NULL") == twin_queries + 1


async def test_r5_cache_key_includes_the_r18_database_fingerprint(repo: Repository) -> None:
    """r5 小问题 1: 导入时间没变、但 r18dev 库换了 (pg_database.oid 变了) -> 孪生与泛称重算; 指纹和导入时间都取不到才不缓存."""
    await _film(repo, "ROY-001", "ロイヤル")
    await _film(repo, "ROY-002", "旧ロイヤル")
    r18 = FakeR18(
        CONTEST_MAKERS, [*LABELS, (7, "旧ロイヤル", None)], [video("ROY-001", maker=12), video("ROY-002", maker=13)]
    )
    db = cast("R18Database", r18)
    r18.db_oid = 1001

    async def twin_queries(stamp: str | None) -> int:
        await unmapped_report(repo, db, FacetKind.STUDIO, STUDIO_ORDER, [], stamp=stamp)
        return r18.count_sql("dvd_id IS NOT NULL")

    base = await twin_queries("2026-12-12T00:00:00+00:00")
    assert base == 1
    assert await twin_queries("2026-12-12T00:00:00+00:00") == base  # 都没变: 命中缓存
    r18.db_oid = 1002  # 重新导入: 灌临时库再改名, oid 变了, 导入时间 (状态文件) 没写
    assert await twin_queries("2026-12-12T00:00:00+00:00") == base + 1
    assert await twin_queries("2026-12-12T00:00:00+00:00") == base + 1
    assert await twin_queries(None) == base + 2  # 没有导入时间、只有指纹: 也缓存
    assert await twin_queries(None) == base + 2
    r18.db_oid = None
    assert await twin_queries("2026-12-12T00:00:00+00:00") == base + 3  # 指纹取不到: 退回只看导入时间
    assert await twin_queries("2026-12-12T00:00:00+00:00") == base + 3
    assert await twin_queries(None) == base + 4  # 都取不到: 不缓存
    assert await twin_queries(None) == base + 5


# --- 小问题 2: 启用状态先按排除名单过滤 ---


async def test_excluding_the_source_of_a_by_film_rule_converges_in_one_sync(repo: Repository, tmp_path: Path) -> None:
    await _film(repo, "PUB-001", None, "旧共有")
    await _film(repo, "PUB-002", None, "旧共有")
    r18 = FakeR18(MAKERS, [*CONTEST_LABELS], [video("PUB-001", label=31), video("PUB-002", label=31)])
    await _run(_handler(repo, r18, tmp_path))
    assert "Own Name" in await _rules(repo, FacetKind.PUBLISHER)  # 牌子启用后补写的规则
    for number in ("PUB-001", "PUB-002"):  # 库里不再有这个牌子的显示名在用: 只剩规则自己维持启用
        await _set_raw(repo, number, "publisher", "无关的名字")

    hot = HotSettings.model_validate({"facet_names": {"exclude": {"publisher": ["旧共有"]}}})
    handler = _handler(repo, r18, tmp_path, hot=hot)
    await _run(handler)

    rules = await _rules(repo, FacetKind.PUBLISHER)
    assert "旧共有" not in rules and "Own Name" not in rules  # 一次就收敛
    _quiet(await _run(handler))


async def test_r5_s1_rule_kept_against_a_raw_conflict_keeps_the_contested_brand_activated(
    repo: Repository, tmp_path: Path
) -> None:
    """r5 S1 (P8, 第 7 轮改口径): 别家的片在原始快照里写了这个来源名: 规则保留 (原始快照是唯一拦截原因), 别家的片逐片改回, 规则维持争用牌子的启用,
    补写的规则 (Own Name) 也保留; 之后零变化."""
    for number in ("PUB-001", "PUB-002"):
        await _film(repo, number, None, "旧共有")
    r18 = FakeR18(
        MAKERS, CONTEST_LABELS, [video("PUB-001", label=31), video("PUB-002", label=31), video("PUB-009", label=32)]
    )
    handler = _handler(repo, r18, tmp_path)
    await _run(handler)
    first_rules = await _rules(repo, FacetKind.PUBLISHER)
    assert "旧共有" in first_rules and "Own Name" in first_rules
    raw: dict[str, dict[str, object]] = {"local_nfo": {"publisher": "旧共有"}}
    await repo.upsert_metadata(
        "PUB-009", publisher="旧共有", raw=raw, field_sources={"publisher": "local_nfo"}, release="2020-06-01"
    )

    second = await _run(handler)

    rules = await _rules(repo, FacetKind.PUBLISHER)
    assert "旧共有" in rules and "Own Name" in rules  # 规则保留 (连带补写的规则), 别家的片逐片改回
    assert second.publisher.by_film_conflicts
    assert not any(c.rule_removed for c in second.publisher.by_film_conflicts if c.name == "旧共有")  # 规则保留
    third = await _run(handler)  # 冲突清单每次都列 (交人看), 但库与规则不再有变化
    part = third.publisher
    assert part.rules_added == part.rules_changed == part.rules_removed == 0 and part.film_changes == 0
    assert await _rules(repo, FacetKind.PUBLISHER) == rules


def _changes(part: FacetNamesKindOutcome) -> tuple[int, int, int, int]:
    return (part.rules_added, part.rules_removed, part.rules_changed, part.film_changes)


async def test_r7_contested_brand_whose_display_name_is_in_use_stays_activated_when_its_rule_is_removed_for_another_reason(
    repo: Repository, tmp_path: Path
) -> None:
    """启用争用牌子的规则因别的原因 (来源名在新数据包里成了别的牌子的名字) 删掉, 但这个牌子的片正用着它的显示名 (争用方不在库里):
    牌子照样启用, 补写的规则 (Own Name) 一直保留 -- 不先删、下一次再写回. 第 2 次同步之后零变化."""
    for number in ("PUB-001", "PUB-002"):
        await _film(repo, number, None, "旧共有")
    r18 = FakeR18(MAKERS, CONTEST_LABELS, [video("PUB-001", label=31), video("PUB-002", label=31)])
    handler = _handler(repo, r18, tmp_path)
    await _run(handler)
    first_rules = await _rules(repo, FacetKind.PUBLISHER)
    assert "旧共有" in first_rules and "Own Name" in first_rules
    r18.tables["derived_label"] = [*CONTEST_LABELS, (33, "旧共有", None)]  # 新数据包: 33 号牌子叫「旧共有」

    second = await _run(handler)

    rules = await _rules(repo, FacetKind.PUBLISHER)
    assert rules.get("旧共有", (None,))[0] != "ミナミ共有"  # 不留指向别的牌子的名字级规则
    assert rules["Own Name"][0] == "ミナミ共有"  # 牌子的片用着显示名: 启用不变, 补写的规则保留
    assert _changes(second.publisher) == (0, 1, 0, 0)  # 只删了「旧共有」一条
    for _ in range(3):
        again = await _run(handler)
        assert _changes(again.publisher) == (0, 0, 0, 0)
        assert await _rules(repo, FacetKind.PUBLISHER) == rules
    assert await _names(repo, FacetKind.PUBLISHER) == {"ミナミ共有": 2}


async def test_r7_rule_removed_for_another_reason_takes_the_activation_with_it_when_the_contester_is_in_the_library(
    repo: Repository, tmp_path: Path
) -> None:
    """同上, 但争用方 (32 号) 的片也在库里, 牌子不能靠显示名启用: 启用跟着规则一起没有, 补写的规则同一次同步里就删, 之后零变化."""
    for number in ("PUB-001", "PUB-002"):
        await _film(repo, number, None, "旧共有")
    r18 = FakeR18(
        MAKERS, CONTEST_LABELS, [video("PUB-001", label=31), video("PUB-002", label=31), video("PUB-009", label=32)]
    )
    handler = _handler(repo, r18, tmp_path)
    await _run(handler)
    assert "Own Name" in await _rules(repo, FacetKind.PUBLISHER)
    await _film(repo, "PUB-009", None, "Other Name")  # 争用方的片进了库
    r18.tables["derived_label"] = [*CONTEST_LABELS, (33, "旧共有", None)]

    second = await _run(handler)

    rules = await _rules(repo, FacetKind.PUBLISHER)
    assert rules.get("旧共有", (None,))[0] != "ミナミ共有"
    assert "Own Name" not in rules  # 补写的规则同一次同步里删
    assert second.publisher.rules_removed == 2
    for _ in range(2):
        again = await _run(handler)
        assert _changes(again.publisher) == (0, 0, 0, 0)
        assert await _rules(repo, FacetKind.PUBLISHER) == rules


# --- 小问题 3: 对应多个牌子的名字, 片都不在 r18dev 时保留「几个牌子」 ---


async def test_name_of_several_brands_keeps_the_brand_count_when_no_film_is_in_r18(
    repo: Repository, tmp_path: Path
) -> None:
    await _film(repo, "APCH-001", "アパッチ")
    r18 = FakeR18(MAKERS, LABELS, [])
    report = await unmapped_report(repo, cast("R18Database", r18), FacetKind.STUDIO, STUDIO_ORDER)
    [item] = report
    assert item.reason is UnmappedReason.NOT_IN_R18
    assert item.by_film is not None and item.by_film.name_brands == 2
