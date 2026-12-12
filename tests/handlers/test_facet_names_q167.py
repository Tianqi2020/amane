"""片商 / 厂牌显示名 Q167 / Q169 与 imported_at: 厂牌显示名取库里 DMM 的写法, 名字级规则也核对原始快照, 导入时间记得上. r18dev 一律用假数据."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from sqlmodel import col, select

from amane.db.models import FacetKind, FacetRule
from amane.handlers.facet_names_sync import imported_at
from tests.handlers.test_facet_names_by_film import _evidence, video
from tests.handlers.test_facet_names_sync import FakeR18, _handler, _names, _rules, _run

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio

LABELS = [
    (10, "ももいろ家族", "Peach Family"),
    (11, "SOD star", "SOD star"),
    (12, "monroe", "monroe"),
    (13, "MONROE", "MONROE"),  # 同一个牌子在 r18dev 里写了两遍 (大小写不同): 并成一个牌子
    (20, "縛激", "SHIGEKI"),
    (21, "職業女子", None),
    (30, "ナンパJAPAN", "Nanpa JAPAN"),
]


async def _dmm_film(repo: Repository, number: str, publisher: str, *, dmm: str | None = None, **raw: Any) -> None:
    """走真实写库路径 (规则会改写入的值, 原始快照里留着 DMM 的写法)."""
    snapshots: dict[str, Any] = {"dmm": {"publisher": dmm or publisher}, **raw}
    await repo.upsert_metadata(number, publisher=publisher, raw=snapshots, release="2020-06-01")


# --- Q167 ---


async def test_publisher_display_name_follows_the_dmm_spelling_in_the_library(repo: Repository, tmp_path: Path) -> None:
    """r18dev 只用来认牌子: 厂牌显示名取库里 DMM 快照里的写法 (SODSTAR / MONROE / 桃色かぞく), 不取 r18dev 的名字."""
    videos = []
    for i in range(1, 4):
        await _dmm_film(repo, f"SOD-00{i}", "SODSTAR")
        videos.append(video(f"SOD-00{i}", label=11))
        await _dmm_film(repo, f"MON-00{i}", "MONROE")
        videos.append(video(f"MON-00{i}", label=12))
        await _dmm_film(repo, f"MOMO-00{i}", "桃色かぞく")
        videos.append(video(f"MOMO-00{i}", label=10))
    handler = _handler(repo, FakeR18([], LABELS, videos), tmp_path)

    result = await _run(handler)

    assert await _names(repo, FacetKind.PUBLISHER) == {"SODSTAR": 3, "MONROE": 3, "桃色かぞく": 3}
    rules = await _rules(repo, FacetKind.PUBLISHER)
    assert rules["SOD star"] == ("SODSTAR", "r18dev")
    assert rules["monroe"] == ("MONROE", "r18dev") and "MONROE" not in rules
    assert rules["ももいろ家族"] == ("桃色かぞく", "r18dev") and rules["Peach Family"] == ("桃色かぞく", "r18dev")
    evidence = await _evidence(repo, FacetKind.PUBLISHER, "SOD star")
    assert evidence["display_basis"] == "dmm" and evidence["display_votes"] == {"SODSTAR": 3}
    assert result.publisher.entities_renamed + result.publisher.entities_merged == 0  # 库里本来就是 DMM 的写法


async def test_most_common_dmm_spelling_wins_and_ties_break_by_count_then_dictionary_order(
    repo: Repository, tmp_path: Path
) -> None:
    for i in range(1, 4):
        await _dmm_film(repo, f"MIX-00{i}", "S-Cute")
    for i in range(4, 6):
        await _dmm_film(repo, f"MIX-00{i}", "S-CUTE")
    videos = [video(f"MIX-00{i}", label=10) for i in range(1, 6)]
    await _run(_handler(repo, FakeR18([], LABELS, videos), tmp_path))
    assert (await _rules(repo, FacetKind.PUBLISHER))["ももいろ家族"] == ("S-Cute", "r18dev")


async def test_brand_without_dmm_snapshot_falls_back_to_the_r18dev_japanese_name(
    repo: Repository, tmp_path: Path
) -> None:
    await repo.upsert_metadata("NP-001", publisher="Nanpa JAPAN", raw={"javlibrary": {"publisher": "Nanpa JAPAN"}})
    handler = _handler(repo, FakeR18([], LABELS, [video("NP-001", label=30)]), tmp_path)
    await _run(handler)
    assert await _names(repo, FacetKind.PUBLISHER) == {"ナンパJAPAN": 1}


async def test_studio_order_can_use_the_dmm_source_too(repo: Repository, tmp_path: Path) -> None:
    """DMM 写法是按分类配置的来源: 把 dmm 写进 studio_order 片商也取它, 默认的片商顺序不变 (仍是英文名)."""
    from amane.config import HotSettings

    makers = [(1, "ワンズファクトリー", "WANZ FACTORY")]
    for i in range(1, 3):
        await repo.upsert_metadata(
            f"WZ-00{i}", studio="WANZ FACTORY", raw={"dmm": {"studio": "ワンズ"}}, release="2020-06-01"
        )
    videos = [video(f"WZ-00{i}", maker=1) for i in range(1, 3)]
    default = _handler(repo, FakeR18(makers, [], videos), tmp_path)
    await _run(default)
    assert await _names(repo, FacetKind.STUDIO) == {"WANZ FACTORY": 2}

    hot = HotSettings.model_validate({"facet_names": {"studio_order": ["manual", "dmm", "en", "ja"]}})
    await _run(_handler(repo, FakeR18(makers, [], videos), tmp_path, hot=hot))
    assert await _names(repo, FacetKind.STUDIO) == {"ワンズ": 2}


async def test_display_name_does_not_flip_back_and_forth_when_the_majority_shifts_a_little(
    repo: Repository, tmp_path: Path
) -> None:
    """显示名定下来后, 多数写法小幅翻转 (没超过 2/3) 不换; 明显占多数 (超过 2/3 且至少 3 部) 才换, 并在结果里报出来."""
    for i in range(1, 6):
        await _dmm_film(repo, f"FLIP-{i:03d}", "AAA")
    videos = [video(f"FLIP-{i:03d}", label=10) for i in range(1, 6)]
    handler = _handler(repo, FakeR18([], LABELS, videos), tmp_path)
    first = await _run(handler)
    assert (await _rules(repo, FacetKind.PUBLISHER))["ももいろ家族"][0] == "AAA"
    assert first.publisher.display_changes == []

    # B 写法有 6 部, 比 A (5 部) 多, 但只占 6/11: 不换, 结果里记「保持」.
    for i in range(1, 7):
        await _dmm_film(repo, f"FLIP-{100 + i:03d}", "BBB")
        videos.append(video(f"FLIP-{100 + i:03d}", label=10))
    handler = _handler(repo, FakeR18([], LABELS, videos), tmp_path)
    second = await _run(handler)
    assert (await _rules(repo, FacetKind.PUBLISHER))["ももいろ家族"][0] == "AAA"
    assert [(c.old, c.new, c.leader, c.held) for c in second.publisher.display_changes] == [("AAA", "AAA", "BBB", True)]

    # B 涨到 20 部 (20/25 = 80%), 明显占多数: 换.
    for i in range(7, 21):
        await _dmm_film(repo, f"FLIP-{100 + i:03d}", "BBB")
        videos.append(video(f"FLIP-{100 + i:03d}", label=10))
    handler = _handler(repo, FakeR18([], LABELS, videos), tmp_path)
    third = await _run(handler)
    assert (await _rules(repo, FacetKind.PUBLISHER))["ももいろ家族"][0] == "BBB"
    assert [(c.old, c.new, c.held) for c in third.publisher.display_changes] == [("AAA", "BBB", False)]
    # 换了之后再跑一次零变化.
    fourth = await _run(handler)
    assert fourth.publisher.display_changes == [] and fourth.publisher.rules_changed == 0


# --- Q169 ---


async def test_name_level_rule_is_not_written_when_a_raw_snapshot_says_another_brand_used_that_name(
    repo: Repository, tmp_path: Path
) -> None:
    """SHIGEKI→縛激 是按名字直接匹配写的; 可库里有一部片 (属于職業女子) 的旧 NFO 厂牌写的就是 SHIGEKI: 不写名字级规则, 只逐片改, 并列进结果."""
    await repo.upsert_metadata("SGKI-001", publisher="SHIGEKI", release="2020-06-01")
    await repo.upsert_metadata(
        "SGKI-010",
        publisher="SHIGEKI",
        raw={"local_nfo": {"publisher": "SHIGEKI"}},
        field_sources={"publisher": "local_nfo"},
        release="2020-06-01",
    )
    r18 = FakeR18([], LABELS, [video("SGKI-001", label=20), video("SGKI-010", label=21)])
    handler = _handler(repo, r18, tmp_path)

    result = await _run(handler)

    rules = await _rules(repo, FacetKind.PUBLISHER)
    assert "SHIGEKI" not in rules
    # SGKI-010 的值取自旧 NFO (field_sources 是 local_nfo), 它写着 SHIGEKI 而 r18dev 说属于職業女子: 规则不写; 名字本身属于縛激、片却指向别家 -> 不猜不改.
    assert await _names(repo, FacetKind.PUBLISHER) == {"SHIGEKI": 2}
    assert result.publisher.unmapped_owner_mismatch == 1
    assert [(g.name, g.target, g.others) for g in result.publisher.raw_guarded] == [("SHIGEKI", "縛激", ["職業女子"])]
    assert result.publisher.raw_guarded_total == 1
    # 以后刮到厂牌写 SHIGEKI 的片不会被并进縛激.
    created = await repo.upsert_metadata("SGKI-020", publisher="SHIGEKI", release="2020-06-01")
    assert created.publisher == "SHIGEKI"
    # 重跑零变化 (结果仍列出, 规则不会又写出来).
    again = await _run(handler)
    assert "SHIGEKI" not in await _rules(repo, FacetKind.PUBLISHER)
    assert again.publisher.rules_added == 0 and again.publisher.raw_guarded_total == 1


async def test_existing_name_level_rule_is_deleted_and_the_other_brands_film_is_moved_back(
    repo: Repository, tmp_path: Path
) -> None:
    """已经按名字写过 SHIGEKI→縛激 (旧版): 现在核对出这条规则不能用, 规则删掉, 被它并进縛激的職業女子的片改回自己牌子的名字."""
    await repo.upsert_metadata("SGKI-001", publisher="SHIGEKI", release="2020-06-01")
    await repo.upsert_metadata(
        "SGKI-010",
        publisher="SHIGEKI",
        raw={"local_nfo": {"publisher": "SHIGEKI"}},
        field_sources={"publisher": "local_nfo"},
        release="2020-06-01",
    )
    # 旧版留下的状态: 規則 SHIGEKI→縛激 (名字级, 无 by_film), 两部片都被并成了縛激.
    async with repo._write_session() as session:
        from amane.db.models import FacetRuleAction, FacetRuleOrigin

        session.add(
            FacetRule(
                kind=FacetKind.PUBLISHER,
                source_name="SHIGEKI",
                action=FacetRuleAction.ALIAS,
                target_name="縛激",
                origin=FacetRuleOrigin.R18DEV,
                evidence={"source": "r18dev", "table": "derived_label", "ids": [20]},
                source_key="shigeki",
            )
        )
        await session.commit()
    from tests.handlers.test_facet_names_by_film import _set_raw

    await _set_raw(repo, "SGKI-001", "publisher", "縛激")
    await _set_raw(repo, "SGKI-010", "publisher", "縛激")
    r18 = FakeR18([], LABELS, [video("SGKI-001", label=20), video("SGKI-010", label=21)])

    result = await _run(_handler(repo, r18, tmp_path))

    assert "SHIGEKI" not in await _rules(repo, FacetKind.PUBLISHER)
    assert await _names(repo, FacetKind.PUBLISHER) == {"縛激": 1, "職業女子": 1}
    assert result.publisher.raw_guarded_total == 1 and result.publisher.raw_guarded[0].moved == 1


# --- imported_at ---


async def test_imported_at_is_recorded_for_a_manually_imported_dump(repo: Repository, tmp_path: Path) -> None:
    """手工导入的数据包没有 r18_import.json: 取 r18dev 库指纹第一次见到的时间 (记在数据目录里), 规则依据里不再是 null."""
    await repo.upsert_metadata("SGKI-001", publisher="SHIGEKI", release="2020-06-01")
    r18 = FakeR18([], LABELS, [video("SGKI-001", label=20)])
    r18.db_oid = 4242
    assert not (tmp_path / "r18_import.json").exists()

    await _run(_handler(repo, r18, tmp_path))

    evidence = await _evidence(repo, FacetKind.PUBLISHER, "SHIGEKI")
    assert evidence["imported_at"] is not None and evidence["imported_at_basis"] == "first_seen"
    seen = json.loads((tmp_path / "r18_seen.json").read_text(encoding="utf-8"))
    assert seen["fingerprint"] == "4242" and seen["first_seen"] == evidence["imported_at"]


async def test_imported_at_prefers_the_import_state_file(repo: Repository, tmp_path: Path) -> None:
    (tmp_path / "r18_import.json").write_text("{}", encoding="utf-8")
    stamp = imported_at(tmp_path)
    assert stamp is not None
    await repo.upsert_metadata("SGKI-001", publisher="SHIGEKI", release="2020-06-01")
    r18 = FakeR18([], LABELS, [video("SGKI-001", label=20)])
    r18.db_oid = 4242
    await _run(_handler(repo, r18, tmp_path))
    evidence = await _evidence(repo, FacetKind.PUBLISHER, "SHIGEKI")
    assert evidence["imported_at"] == stamp and evidence["imported_at_basis"] == "state_file"
    assert not (tmp_path / "r18_seen.json").exists()


async def test_existing_rules_without_imported_at_are_stamped_on_the_next_sync(
    repo: Repository, tmp_path: Path
) -> None:
    """已有的规则 (导入时间是 null) 下次同步时补上, 不算规则「变了」."""
    await repo.upsert_metadata("SGKI-001", publisher="SHIGEKI", release="2020-06-01")
    r18 = FakeR18([], LABELS, [video("SGKI-001", label=20)])
    handler = _handler(repo, r18, tmp_path)
    await _run(handler)  # 没有指纹也没有状态文件: 取不到, 记 null
    assert (await _evidence(repo, FacetKind.PUBLISHER, "SHIGEKI"))["imported_at"] is None

    r18.db_oid = 4242
    result = await _run(handler)
    evidence = await _evidence(repo, FacetKind.PUBLISHER, "SHIGEKI")
    assert evidence["imported_at"] is not None
    assert result.publisher.rules_changed == 0 and result.publisher.rules_stamped >= 1
    third = await _run(handler)
    assert third.publisher.rules_stamped == 0


async def test_dry_run_does_not_write_the_first_seen_file(repo: Repository, tmp_path: Path) -> None:
    await repo.upsert_metadata("SGKI-001", publisher="SHIGEKI", release="2020-06-01")
    r18 = FakeR18([], LABELS, [video("SGKI-001", label=20)])
    r18.db_oid = 4242
    await _run(_handler(repo, r18, tmp_path), dry_run=True)
    assert not (tmp_path / "r18_seen.json").exists()
    async with repo._session() as session:
        assert (await session.exec(select(FacetRule).where(col(FacetRule.kind) == FacetKind.PUBLISHER))).all() == []
