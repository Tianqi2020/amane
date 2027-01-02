"""FACET_NAMES_SYNC 按片反查: 名字比对认不出来的库内写法, 用这部片在 r18dev 里的 maker_id / label_id 认回牌子. r18dev 一律用假数据."""

from __future__ import annotations

import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest
from sqlmodel import col, select

from amane.config import HotSettings
from amane.crawlers.r18dev import R18Database
from amane.db.facet_names import NameSource, UnmappedReason
from amane.db.models import FacetFilmRule, FacetKind, FacetRule, Metadata, Publisher, Studio, Task
from amane.handlers import FacetNamesSyncPayload
from amane.handlers.facet_names_sync import unmapped_names, unmapped_report
from amane.lineage import runtime as lineage_runtime
from amane.lineage.guard import lineage_write
from amane.lineage.store import LineageStore
from amane.utils.name_key import match_key
from tests.handlers.test_facet_names_sync import FakeR18, _handler, _names, _rules, _run

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio

STUDIO_ORDER = [NameSource.MANUAL, NameSource.EN, NameSource.JA]

MAKERS = [
    (1, "ワンズファクトリー", "WANZ FACTORY"),
    (2, "ナンパJAPAN", "NANPA JAPAN"),
    (3, "ケイエムプロデュース", "K M Produce"),
    (4, "リアルワークス", "Real Works"),
    (5, "アパッチ", "Apache A"),
    (6, "アパッチ", "Apache B"),  # 同一个日文名配不同英文名: 名字对应多个牌子
    (7, "Dup Brand", "Dup X"),
    (8, "Dup X", "Dup Brand"),  # 两个牌子的日文名与英文名互相交叉争用: 所有显示名来源都被占, 两个牌子都不处理
]
LABELS = [
    (1, "ヨナカ", None),
    (2, "ミナミ", "Minami"),
]


def video(
    dvd_id: str,
    *,
    maker: int | None = None,
    label: int | None = None,
    year: int = 2020,
    content_id: str | None = None,
    service: str = "digital",
) -> dict[str, Any]:
    prefix, digits = dvd_id.lower().split("-")
    return {
        "content_id": content_id or f"{prefix}{int(digits):05d}",
        "service_code": service,
        "dvd_id": dvd_id,
        "title_ja": f"タイトル{dvd_id}",
        "release_date": datetime.date(year, 6, 1),
        "maker_id": maker,
        "label_id": label,
    }


async def _film(repo: Repository, number: str, studio: str | None = None, publisher: str | None = None) -> None:
    await repo.upsert_metadata(number, studio=studio, publisher=publisher, release="2020-06-01")


async def _set_raw(repo: Repository, number: str, field: str, value: str) -> None:
    """绕开规则直接写片商 (造出规则存在之后仍带着旧写法的片)."""
    async with lineage_write("test"), repo._write_session() as session:
        meta = (await session.exec(select(Metadata).where(col(Metadata.number) == number))).one()
        setattr(meta, field, value)
        session.add(meta)
        entity = Studio if field == "studio" else Publisher
        if (await session.exec(select(entity).where(col(entity.name) == value))).first() is None:
            session.add(entity(name=value))
        await session.commit()


async def _evidence(repo: Repository, kind: FacetKind, name: str) -> dict[str, Any]:
    async with repo._session() as session:
        row = (
            await session.exec(select(FacetRule).where(col(FacetRule.kind) == kind, col(FacetRule.source_name) == name))
        ).one()
    return dict(row.evidence or {})


async def _entities(repo: Repository) -> set[str]:
    async with repo._session() as session:
        return {s.name for s in (await session.exec(select(Studio))).all()}


def _quiet(outcome: Any) -> None:
    for part in (outcome.studio, outcome.publisher):
        assert part.rules_added == part.rules_changed == part.rules_removed == 0
        assert part.entities_renamed == part.entities_merged == 0 and part.changes == []
        assert part.by_film_rules == 0 and part.film_changes == 0 and part.by_film_conflicts == []


# --- 名字级 ---


async def test_none_name_whose_films_all_point_to_one_brand_gets_a_rule_and_is_renamed(
    repo: Repository, tmp_path: Path
) -> None:
    """需求: none 写法按片全指向一个牌子 → 写规则、改名, evidence 带 by_film; 重跑零变化. 片不在 r18dev 的跟着一起改."""
    await _film(repo, "WANZ-001", "WANZ")
    await _film(repo, "WANZ-002", "WANZ")
    await _film(repo, "WANZ-003", "WANZ")  # r18dev 没有这部
    r18 = FakeR18(MAKERS, LABELS, [video("WANZ-001", maker=1), video("WANZ-002", maker=1)])
    handler = _handler(repo, r18, tmp_path)

    first = await _run(handler)

    assert (await _rules(repo, FacetKind.STUDIO))["WANZ"] == ("WANZ FACTORY", "r18dev")
    evidence = await _evidence(repo, FacetKind.STUDIO, "WANZ")
    assert evidence["by_film"] == {"films": 3, "resolved": 2, "not_in_r18": 1, "no_brand": 0}
    assert evidence["table"] == "derived_maker" and evidence["ids"] == [1]
    assert await _names(repo, FacetKind.STUDIO) == {"WANZ FACTORY": 3}
    assert first.studio.by_film_rules == 1 and first.studio.film_changes == 0
    assert [(r.name, r.target, r.films, r.resolved) for r in first.studio.by_film_rule_items] == [
        ("WANZ", "WANZ FACTORY", 3, 2)
    ]
    assert first.studio.unmapped == 0

    _quiet(await _run(handler))


async def test_multiple_name_whose_films_are_unique_is_resolved_the_same_way(repo: Repository, tmp_path: Path) -> None:
    """需求: multiple 名字按片唯一 → 同上."""
    await _film(repo, "APCH-001", "アパッチ")
    await _film(repo, "APCH-002", "アパッチ")
    r18 = FakeR18(MAKERS, LABELS, [video("APCH-001", maker=5), video("APCH-002", maker=5)])
    before = await unmapped_names(repo, cast("R18Database", r18), FacetKind.STUDIO, STUDIO_ORDER)
    assert before == []  # 按片认得, 不再算未映射

    handler = _handler(repo, r18, tmp_path)
    await _run(handler)
    # 「アパッチ」属于两个牌子 (比对键相同): 不写名字级规则, 只逐片改成片指向的牌子 (第 4 轮 M1).
    assert "アパッチ" not in await _rules(repo, FacetKind.STUDIO)
    assert await _names(repo, FacetKind.STUDIO) == {"Apache A": 2}
    _quiet(await _run(handler))


async def test_year_picks_the_reused_dvd_id_row(repo: Repository, tmp_path: Path) -> None:
    """需求: 同 dvd_id 被复用的片 (pick_rows 按年份 / content_id 选行) → 按选中的行认牌子."""
    await _film(repo, "OLD-100", "旧い名前")  # 库里这部是 2020 年的
    old = video("OLD-100", maker=1, year=2005, content_id="old00100")  # content_id 精确命中, 但是 2005 年的另一部
    new = video("OLD-100", maker=2, year=2020, content_id="h_100old00100")
    r18 = FakeR18(MAKERS, LABELS, [old, new])
    await _run(_handler(repo, r18, tmp_path))
    assert await _names(repo, FacetKind.STUDIO) == {"NANPA JAPAN": 1}  # 只有 1 部: 不写名字级规则, 按片改


async def test_mono_partner_fills_a_missing_brand_id_only_for_the_same_film(repo: Repository, tmp_path: Path) -> None:
    """主行没有牌子编号时, pick_rows 配对的同一部片的通販行可以补 (只补空位)."""
    await _film(repo, "MONO-001", "モノ社")
    digital = video("MONO-001", maker=None)
    mono = video("MONO-001", maker=2, service="mono", content_id="1mono00001")
    mono["title_ja"] = digital["title_ja"]
    await _run(_handler(repo, FakeR18(MAKERS, LABELS, [digital, mono]), tmp_path))
    assert await _names(repo, FacetKind.STUDIO) == {"NANPA JAPAN": 1}


# --- 片级 ---


async def test_name_whose_films_split_between_brands_is_fixed_film_by_film(repo: Repository, tmp_path: Path) -> None:
    """需求: 片指向两个牌子 (K.M.P) → 不写规则、按片各自改、lineage 有前后值 (每部片一个范围); 重跑零变化."""
    lineage = LineageStore(tmp_path / "lineage.db")
    lineage_runtime.set_store(lineage)
    try:
        videos = []
        for i in range(1, 5):
            await _film(repo, f"KMP-00{i}", "K.M.P")
            videos.append(video(f"KMP-00{i}", maker=3))
        await _film(repo, "REAL-924", "K.M.P")
        videos.append(video("REAL-924", maker=4))
        await _film(repo, "KMP-099", "K.M.P")  # r18dev 没有这部: 保持原名
        handler = _handler(repo, FakeR18(MAKERS, LABELS, videos), tmp_path)

        first = await _run(handler)

        assert "K.M.P" not in await _rules(repo, FacetKind.STUDIO)
        assert await _names(repo, FacetKind.STUDIO) == {"K M Produce": 4, "Real Works": 1, "K.M.P": 1}
        assert first.studio.film_changes == 5 and first.studio.by_film_rules == 0
        assert first.studio.films_changed == 5
        assert sorted((c.number, c.old, c.new) for c in first.studio.film_change_items) == [
            ("KMP-001", "K.M.P", "K M Produce"),
            ("KMP-002", "K.M.P", "K M Produce"),
            ("KMP-003", "K.M.P", "K M Produce"),
            ("KMP-004", "K.M.P", "K M Produce"),
            ("REAL-924", "K.M.P", "Real Works"),
        ]
        # 片级改完后仍剩认不到的片: 原因 split.
        assert first.studio.unmapped == 1 and first.studio.unmapped_split == 1
        # 每部片一个 lineage 范围, 记前后值.
        for number, shown in (("KMP-001", "K M Produce"), ("REAL-924", "Real Works")):
            [row] = await lineage.rows("field_values", {"number": number, "field": "studio"})
            assert (row["origin"], row["decided_by"], row["value"], row["before_value"]) == (
                "facet_names",
                "system",
                f'"{shown}"',
                '"K.M.P"',
            )
        # 实体: 新名字有实体, 旧名字还有一部片在用所以还在.
        assert {"K M Produce", "Real Works", "K.M.P"} <= await _entities(repo)

        second = await _run(handler)
        _quiet(second)
        assert second.studio.unmapped == 1 and second.studio.unmapped_not_in_r18 == 1  # 剩下的这部 r18dev 没有
        assert await _names(repo, FacetKind.STUDIO) == {"K M Produce": 4, "Real Works": 1, "K.M.P": 1}
    finally:
        lineage_runtime.set_store(None)
        await lineage.close()


async def test_old_entity_is_removed_when_no_film_uses_it_any_more(repo: Repository, tmp_path: Path) -> None:
    await _film(repo, "KMP-001", "K.M.P")
    await _film(repo, "REAL-924", "K.M.P")
    r18 = FakeR18(MAKERS, LABELS, [video("KMP-001", maker=3), video("REAL-924", maker=4)])
    result = await _run(_handler(repo, r18, tmp_path))
    assert await _names(repo, FacetKind.STUDIO) == {"K M Produce": 1, "Real Works": 1}
    assert "K.M.P" not in await _entities(repo)
    assert result.studio.unmapped == 0


async def test_film_level_change_is_skipped_when_the_film_changed_meanwhile(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """备份与改名期间这部片被别处改了: 不覆盖, 记为被拒绝 (保持现状, 重跑会再试)."""
    await _film(repo, "KMP-001", "K.M.P")
    await _film(repo, "REAL-924", "K.M.P")
    r18 = FakeR18(MAKERS, LABELS, [video("KMP-001", maker=3), video("REAL-924", maker=4)])
    handler = _handler(repo, r18, tmp_path)
    real_backup = handler._backup

    async def backup_then_edit() -> Path | bool | None:
        await _set_raw(repo, "KMP-001", "studio", "别的写法")
        return await real_backup()

    monkeypatch.setattr(handler, "_backup", backup_then_edit)
    outcome = await handler.handle(FacetNamesSyncPayload())
    assert not outcome.success and outcome.result is not None
    assert outcome.result.studio.rejected == 1
    assert await _names(repo, FacetKind.STUDIO) == {"别的写法": 1, "Real Works": 1}


# --- 认不回的 ---


async def test_unresolvable_names_are_listed_with_the_new_reasons_and_nothing_changes(
    repo: Repository, tmp_path: Path
) -> None:
    """需求: r18dev 有片没牌子 → no_brand_in_r18; 没片 → not_in_r18; 都不改."""
    await _film(repo, "MYS-001", "ミステリー社")
    await _film(repo, "GHO-001", "幽霊社")
    r18 = FakeR18(MAKERS, LABELS, [video("MYS-001", maker=None)])

    result = await _run(_handler(repo, r18, tmp_path))

    assert not {"ミステリー社", "幽霊社"} & set(await _rules(repo, FacetKind.STUDIO))
    assert await _names(repo, FacetKind.STUDIO) == {"ミステリー社": 1, "幽霊社": 1}
    assert result.studio.unmapped == 2
    assert result.studio.unmapped_no_brand_in_r18 == 1 and result.studio.unmapped_not_in_r18 == 1

    report = await unmapped_report(repo, cast("R18Database", r18), FacetKind.STUDIO, STUDIO_ORDER)
    by_name = {item.name: item for item in report}
    assert by_name["ミステリー社"].reason is UnmappedReason.NO_BRAND_IN_R18
    assert by_name["幽霊社"].reason is UnmappedReason.NOT_IN_R18
    stats = by_name["ミステリー社"].by_film
    assert stats is not None and (stats.films, stats.resolved, stats.no_brand, stats.not_in_r18) == (1, 0, 1, 0)


async def test_japanese_name_without_usable_english_name_is_listed(repo: Repository, tmp_path: Path) -> None:
    """(fork) 片商该用英文名: r18dev 没给英文名、或英文名和别的牌子撞了而保持日文的, 进未映射清单; 有英文名的、厂牌的不列."""
    makers = [
        (1, "ハラスメント", None),
        (2, "アパッチ", "Apache"),
        (3, "別アパッチ", "Apache"),
        (4, "黒い会社", "Black"),
    ]
    await _film(repo, "HAR-001", "ハラスメント", publisher="ヨナカ")
    await _film(repo, "APA-001", "アパッチ")
    await _film(repo, "BLK-001", "黒い会社")
    r18 = FakeR18(makers, LABELS, [])
    preview = await _run(_handler(repo, r18, tmp_path), dry_run=True)
    result = await _run(_handler(repo, r18, tmp_path))

    # 任务结果里另计「保留日文」, 不混进未映射数; 预演与真跑一致; 厂牌不算.
    for run in (preview, result):
        assert (run.studio.kept_japanese, run.studio.unmapped) == (2, 0)
        assert run.publisher.kept_japanese == 0
    assert await _names(repo, FacetKind.STUDIO) == {"ハラスメント": 1, "アパッチ": 1, "Black": 1}
    report = await unmapped_report(repo, cast("R18Database", r18), FacetKind.STUDIO, STUDIO_ORDER)
    assert {(i.name, i.reason) for i in report} == {
        ("ハラスメント", UnmappedReason.NO_EN_NAME),
        ("アパッチ", UnmappedReason.EN_NAME_TAKEN),
    }
    excluded = await unmapped_report(
        repo, cast("R18Database", r18), FacetKind.STUDIO, STUDIO_ORDER, exclude=["ハラスメント"]
    )
    assert [i.name for i in excluded] == ["アパッチ"]
    publisher_order = [NameSource.MANUAL, NameSource.DMM, NameSource.JA]
    assert await unmapped_report(repo, cast("R18Database", r18), FacetKind.PUBLISHER, publisher_order) == []


async def test_skipped_brand_is_neither_written_nor_changed(repo: Repository, tmp_path: Path) -> None:
    """需求: 牌子被跳过 → 不写、不改. 显示名撞了、争用的两个牌子都在库里: 原因 contested_in_library (手动冲突等原因的跳过见纯函数测试)."""
    await _film(repo, "DUP-001", "Dup Alias")
    await _film(repo, "DUP-002", "Dup Alias")
    r18 = FakeR18(MAKERS, LABELS, [video("DUP-001", maker=7), video("DUP-002", maker=8)])
    result = await _run(_handler(repo, r18, tmp_path))
    assert "Dup Alias" not in await _rules(repo, FacetKind.STUDIO)
    assert await _names(repo, FacetKind.STUDIO) == {"Dup Alias": 2}
    assert result.studio.unmapped == 1 and result.studio.film_changes == 0
    report = await unmapped_report(repo, cast("R18Database", r18), FacetKind.STUDIO, STUDIO_ORDER)
    assert [(i.name, i.reason) for i in report] == [("Dup Alias", UnmappedReason.CONTESTED_IN_LIBRARY)]
    assert report[0].by_film is not None and [b.usable for b in report[0].by_film.brands] == [False, False]


async def test_one_skipped_brand_among_usable_ones_leaves_only_its_films(repo: Repository, tmp_path: Path) -> None:
    await _film(repo, "WANZ-001", "混ぜ")
    await _film(repo, "DUP-001", "混ぜ")
    await _film(repo, "DUP-002", "別の名前")  # 争用的 8 号牌子也在库里: 7 号不可用
    r18 = FakeR18(MAKERS, LABELS, [video("WANZ-001", maker=1), video("DUP-001", maker=7), video("DUP-002", maker=8)])
    result = await _run(_handler(repo, r18, tmp_path))
    assert await _names(repo, FacetKind.STUDIO) == {"WANZ FACTORY": 1, "混ぜ": 1, "別の名前": 1}
    assert result.studio.unmapped_split == 1


async def test_excluded_and_manual_names_are_not_looked_up_by_film(repo: Repository, tmp_path: Path) -> None:
    """需求: 排除名单 (按比对键)、手动规则的名字 → 不做按片 (连 r18dev 也不查)."""
    assert match_key("ＷＡＮＺ") == match_key("WANZ")
    await _film(repo, "WANZ-001", "ＷＡＮＺ")
    await _film(repo, "MAN-001", "手动来源")
    async with repo._write_session() as session:
        from amane.db.models import FacetRuleAction

        session.add(
            FacetRule(
                kind=FacetKind.STUDIO, source_name="手动来源", action=FacetRuleAction.ALIAS, target_name="手动目标"
            )
        )
        await session.commit()
    r18 = FakeR18(MAKERS, LABELS, [video("WANZ-001", maker=1), video("MAN-001", maker=2)])
    hot = HotSettings.model_validate({"facet_names": {"exclude": {"studio": ["WANZ"]}}})
    result = await _run(_handler(repo, r18, tmp_path, hot=hot))
    assert r18.video_queries == []
    assert "ＷＡＮＺ" in await _names(repo, FacetKind.STUDIO)
    assert result.studio.by_film_rules == 0 and result.studio.film_changes == 0


# --- 已有的按片规则 ---


async def test_by_film_rule_is_kept_after_its_source_name_is_gone_and_follows_the_display_name(
    repo: Repository, tmp_path: Path
) -> None:
    """需求: 已有 by_film 规则, 来源名不再出现在库里 → 保留 (目标按当前显示名重算, 变了就更新); 牌子没了才删."""
    await _film(repo, "WANZ-001", "WANZ")
    await _film(repo, "WANZ-002", "WANZ")
    r18 = FakeR18(MAKERS, LABELS, [video("WANZ-001", maker=1), video("WANZ-002", maker=1)])
    handler = _handler(repo, r18, tmp_path)
    await _run(handler)
    assert await _names(repo, FacetKind.STUDIO) == {"WANZ FACTORY": 2}

    kept = await _run(handler)  # "WANZ" 已不在库里
    assert kept.studio.rules_removed == kept.studio.rules_changed == 0
    assert (await _rules(repo, FacetKind.STUDIO))["WANZ"] == ("WANZ FACTORY", "r18dev")
    assert (await _evidence(repo, FacetKind.STUDIO, "WANZ"))["by_film"]["films"] == 2

    r18.tables["derived_maker"] = [(1, "ワンズファクトリー", "WANZ Factory"), *MAKERS[1:]]  # r18dev 改了英文名
    renamed = await _run(handler)
    assert renamed.studio.rules_changed >= 1
    assert (await _rules(repo, FacetKind.STUDIO))["WANZ"] == ("WANZ Factory", "r18dev")
    assert await _names(repo, FacetKind.STUDIO) == {"WANZ Factory": 2}  # 库里的显示名实体也跟着改

    r18.tables["derived_maker"] = list(MAKERS[1:])  # 牌子没了
    gone = await _run(handler)
    assert gone.studio.rules_removed >= 1 and "WANZ" not in await _rules(repo, FacetKind.STUDIO)


async def test_new_film_pointing_to_another_brand_keeps_the_rule_and_lists_a_conflict(
    repo: Repository, tmp_path: Path
) -> None:
    """需求: 来源名又出现在库里且有片指向别的牌子 → 规则保留不删, 列为 by_film_conflicts, 那部片不动."""
    await _film(repo, "WANZ-001", "WANZ")
    await _film(repo, "WANZ-002", "WANZ")
    r18 = FakeR18(MAKERS, LABELS, [video("WANZ-001", maker=1), video("WANZ-002", maker=1), video("WANZ-009", maker=2)])
    handler = _handler(repo, r18, tmp_path)
    await _run(handler)
    await _film(repo, "WANZ-009", "x")
    await _set_raw(repo, "WANZ-009", "studio", "WANZ")  # 来源名重新出现在库里 (绕开规则的写入, 例如手工改库)

    result = await _run(handler)

    assert (await _rules(repo, FacetKind.STUDIO))["WANZ"] == ("WANZ FACTORY", "r18dev")
    assert result.studio.rules_removed == 0 and result.studio.entities_renamed + result.studio.entities_merged == 0
    assert [(c.name, c.target, c.others) for c in result.studio.by_film_conflicts] == [
        ("WANZ", "WANZ FACTORY", ["NANPA JAPAN"])
    ]
    assert result.studio.by_film_conflicts_total == 1
    assert not result.studio.by_film_conflicts[0].rule_removed and result.studio.by_film_conflicts[0].moved == 0
    assert result.studio.unmapped_by_film_conflict == 1  # 新原因, 不再显示成「r18dev 里没有」
    assert await _names(repo, FacetKind.STUDIO) == {"WANZ FACTORY": 2, "WANZ": 1}


async def test_new_film_pointing_to_the_same_brand_follows_the_existing_rule(repo: Repository, tmp_path: Path) -> None:
    await _film(repo, "WANZ-001", "WANZ")
    await _film(repo, "WANZ-003", "WANZ")
    r18 = FakeR18(MAKERS, LABELS, [video("WANZ-001", maker=1), video("WANZ-002", maker=1), video("WANZ-003", maker=1)])
    handler = _handler(repo, r18, tmp_path)
    await _run(handler)
    await _film(repo, "WANZ-002", "x")
    await _set_raw(repo, "WANZ-002", "studio", "WANZ")
    result = await _run(handler)
    assert await _names(repo, FacetKind.STUDIO) == {"WANZ FACTORY": 3}
    assert result.studio.by_film_conflicts == []


# --- 预演 / 备份 / 任务 / 失败 ---


async def test_dry_run_matches_the_real_run_and_writes_nothing(repo: Repository, tmp_path: Path) -> None:
    """需求: 预演与真跑数字一致; 预演不写库; 预演列出按片写的规则数、片级改动数 (含样例: 番号、旧名、新名)."""
    for number, name in (
        ("WANZ-001", "WANZ"),
        ("WANZ-002", "WANZ"),
        ("KMP-001", "K.M.P"),
        ("REAL-924", "K.M.P"),
        ("GHO-001", "幽霊社"),
    ):
        await _film(repo, number, name)
    videos = [
        video("WANZ-001", maker=1),
        video("WANZ-002", maker=1),
        video("KMP-001", maker=3),
        video("REAL-924", maker=4),
    ]
    r18 = FakeR18(MAKERS, LABELS, videos)

    dry = await _run(_handler(repo, r18, tmp_path), dry_run=True)

    assert dry.studio.by_film_rules == 1 and dry.studio.film_changes == 2
    assert sorted((c.number, c.old, c.new) for c in dry.studio.film_change_items) == [
        ("KMP-001", "K.M.P", "K M Produce"),
        ("REAL-924", "K.M.P", "Real Works"),
    ]
    assert await _rules(repo, FacetKind.STUDIO) == {}
    assert await _names(repo, FacetKind.STUDIO) == {"WANZ": 2, "K.M.P": 2, "幽霊社": 1}

    real = await _run(_handler(repo, r18, tmp_path))
    assert real.studio.model_dump(exclude={"changes"}) == dry.studio.model_dump(exclude={"changes"})
    assert real.studio.changes == dry.studio.changes


async def test_no_tasks_are_submitted_and_backup_comes_before_film_level_changes(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """需求: 任务表为空 (不排 NFO 同步、不排整理); 备份先于任何改动 (只有片级改动也算要备份)."""
    await _film(repo, "KMP-001", "K.M.P")
    await _film(repo, "REAL-924", "K.M.P")
    r18 = FakeR18(MAKERS, LABELS, [video("KMP-001", maker=3), video("REAL-924", maker=4)])
    handler = _handler(repo, r18, tmp_path)
    seen: list[tuple[dict[str, tuple[str | None, str]], dict[str, int]]] = []
    real_backup = handler._backup

    async def spy() -> Path | bool | None:
        seen.append((await _rules(repo, FacetKind.STUDIO), await _names(repo, FacetKind.STUDIO)))
        return await real_backup()

    monkeypatch.setattr(handler, "_backup", spy)
    await _run(handler)

    assert seen == [({}, {"K.M.P": 2})]
    assert list((tmp_path / "backups" / "facet-names").glob("amane.db.pre-migrate-facet-names-*.bak"))
    assert await _names(repo, FacetKind.STUDIO) == {"K M Produce": 1, "Real Works": 1}
    async with repo._session() as session:
        assert (await session.exec(select(Task))).all() == []


async def test_backup_failure_leaves_film_level_changes_undone(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _film(repo, "KMP-001", "K.M.P")
    await _film(repo, "REAL-924", "K.M.P")
    r18 = FakeR18(MAKERS, LABELS, [video("KMP-001", maker=3), video("REAL-924", maker=4)])
    handler = _handler(repo, r18, tmp_path)

    async def failing() -> bool:
        return False

    monkeypatch.setattr(handler, "_backup", failing)
    outcome = await handler.handle(FacetNamesSyncPayload())
    assert not outcome.success and outcome.result is not None
    assert outcome.result.refused and outcome.result.studio.film_changes == 0
    assert await _names(repo, FacetKind.STUDIO) == {"K.M.P": 2}


async def test_r18_failure_during_film_lookup_changes_nothing(repo: Repository, tmp_path: Path) -> None:
    """需求: r18dev 查询抛错时整个同步按现有降级处理 (任务失败, 规则表和库都不动)."""
    await _film(repo, "MAX-001", "ワンズファクトリー")  # 名字比对就能认的, 也不能改
    await _film(repo, "WANZ-001", "WANZ")
    r18 = FakeR18(MAKERS, LABELS, [video("WANZ-001", maker=1)])
    r18.fail_videos = True
    with pytest.raises(RuntimeError):
        await _handler(repo, r18, tmp_path).handle(FacetNamesSyncPayload())
    assert await _rules(repo, FacetKind.STUDIO) == {}
    assert await _names(repo, FacetKind.STUDIO) == {"ワンズファクトリー": 1, "WANZ": 1}


async def test_same_number_is_looked_up_once_across_names_and_kinds(repo: Repository, tmp_path: Path) -> None:
    """每部片一次 r18dev 查询, 同一番号缓存一次 (片商和厂牌两类共用)."""
    await _film(repo, "WANZ-001", "WANZ", "ヨナカ社")
    r18 = FakeR18(MAKERS, LABELS, [video("WANZ-001", maker=1, label=2)])
    await _run(_handler(repo, r18, tmp_path))
    assert r18.video_queries == ["WANZ-001"]


async def test_publisher_resolves_by_label_id_and_label_without_id_is_no_brand(
    repo: Repository, tmp_path: Path
) -> None:
    await _film(repo, "PUB-001", None, "ミナミ旧")
    await _film(repo, "PUB-003", None, "ミナミ旧")
    await _film(repo, "PUB-002", None, "ヨナカ旧")
    r18 = FakeR18(
        MAKERS, LABELS, [video("PUB-001", label=2), video("PUB-003", label=2), video("PUB-002", label=None, maker=1)]
    )
    result = await _run(_handler(repo, r18, tmp_path))
    assert (await _rules(repo, FacetKind.PUBLISHER))["ミナミ旧"] == ("ミナミ", "r18dev")
    assert result.publisher.by_film_rules == 1
    assert result.publisher.unmapped_no_brand_in_r18 == 1


# --- 显示名退位 / 争用只看库里在的牌子 ---

CONTEST_MAKERS = [
    (10, "Apache", "Apache"),  # 名字集合只有 Apache, 比对键被 11 号的英文名占着: 所有显示名来源都被争用
    (11, "アパッチ（北）", "Apache\n"),  # r18dev 的名字带换行 (strip 后处理); 英文名被占 -> 显示名退到日文名
    (12, "ロイヤル", "Royal"),  # 英文名被 13 号的日文名占着 -> 退到日文名
    (13, "ROYAL", None),  # 只有一个名字 ROYAL, 与 12 号的英文名同键: 所有来源都被争用
    (20, "ホシ", "Star X"),
    (21, "ホシ（北）", "Star X"),
]
CONTEST_LABELS = [
    *LABELS,
    (
        31,
        "ミナミ共有",
        "Own Name",
    ),  # 厂牌只用日文名: 日文名与 32 号争用, 英文名没人占 -> 所有来源都被争用, 英文名另写规则
    (32, "ミナミ共有", "Other Name"),
]


async def test_display_name_falls_back_to_the_next_source_when_its_key_is_taken(
    repo: Repository, tmp_path: Path
) -> None:
    """口径 2: 英文名被别的 (非孪生) 牌子占着 -> 显示名退到日文名, 依据记 display_fallback; 库里的写法并进去, 重跑零变化."""
    await _film(repo, "APCH-001", "アパッチ（北）")
    await _film(repo, "APCH-002", "旧北アパッチ")
    await _film(repo, "APCH-003", "旧北アパッチ")
    r18 = FakeR18(
        [(11, "アパッチ（北）", "Apache\n"), (10, "Apache", "Apache"), (14, "アパッチ", "Apache")],
        LABELS,
        [video("APCH-002", maker=14), video("APCH-003", maker=14)],
    )
    handler = _handler(repo, r18, tmp_path)

    first = await _run(handler)

    rules = await _rules(repo, FacetKind.STUDIO)
    assert rules["旧北アパッチ"] == ("アパッチ", "r18dev")
    evidence = await _evidence(repo, FacetKind.STUDIO, "旧北アパッチ")
    assert evidence["display_fallback"] == {"wanted": "en", "used": "ja", "contested_with": [10, 11]}
    assert "Apache" not in rules  # 被争用的英文名不当来源
    assert [(f.display, f.wanted, f.used, f.wanted_name, f.contested_with) for f in first.studio.display_fallbacks] == [
        ("アパッチ（北）", "en", "ja", "Apache", [10, 14])
    ]
    assert await _names(repo, FacetKind.STUDIO) == {"アパッチ（北）": 1, "アパッチ": 2}
    _quiet(await _run(handler))


async def test_contested_brand_is_usable_when_the_other_brand_is_not_in_the_library(
    repo: Repository, tmp_path: Path
) -> None:
    """所有显示名来源都被争用、争用牌子在库里都不存在 -> 按片认回、写规则 (依据带 contested_with); 重跑零变化."""
    await _film(repo, "APCH-001", "旧アパッチ")
    await _film(repo, "APCH-002", "旧アパッチ")
    r18 = FakeR18(CONTEST_MAKERS, LABELS, [video("APCH-001", maker=10), video("APCH-002", maker=10)])
    handler = _handler(repo, r18, tmp_path)

    first = await _run(handler)

    rules = await _rules(repo, FacetKind.STUDIO)
    assert rules["旧アパッチ"] == ("Apache", "r18dev")
    evidence = await _evidence(repo, FacetKind.STUDIO, "旧アパッチ")
    assert evidence["contested_with"] == [11] and evidence["ids"] == [10] and "\n" not in (rules["旧アパッチ"][0] or "")
    assert await _names(repo, FacetKind.STUDIO) == {"Apache": 2}
    assert first.studio.unmapped == 0
    assert [(r.name, r.contested_with) for r in first.studio.by_film_rule_items] == [("旧アパッチ", [11])]

    second = await _run(handler)  # 显示名「Apache」本身也是争用的名字, 认到牌子的片都指向 10 号: 算处理完
    _quiet(second)
    assert second.studio.unmapped == 0


async def test_contested_names_without_any_film_get_rules_of_their_own_when_the_brand_is_used(
    repo: Repository, tmp_path: Path
) -> None:
    """厂牌只取日文名: 日文名被占、英文名没人占 -> 牌子启用后英文名也补写规则 (单独一组 extra_rule_items, 不维持启用)."""
    await _film(repo, "PUB-001", None, "旧共有")
    await _film(repo, "PUB-002", None, "旧共有")
    r18 = FakeR18(MAKERS, CONTEST_LABELS, [video("PUB-001", label=31), video("PUB-002", label=31)])
    handler = _handler(repo, r18, tmp_path)
    first = await _run(handler)
    assert (await _rules(repo, FacetKind.PUBLISHER))["Own Name"] == (
        "ミナミ共有",
        "r18dev",
    )  # 库里没有这个名字, 也先写好
    assert [(r.name, r.target, r.contested_with) for r in first.publisher.extra_rule_items] == [
        ("Own Name", "ミナミ共有", [32])
    ]
    _quiet(await _run(handler))  # 重跑规则仍在 (靠带 by_film 的那条规则的 contested_with)
    assert (await _rules(repo, FacetKind.PUBLISHER))["Own Name"] == ("ミナミ共有", "r18dev")


async def test_contested_pair_with_both_in_the_library_only_the_all_contested_one_is_not_guessed(
    repo: Repository, tmp_path: Path
) -> None:
    """12 号退位到日文名 (ロイヤル 本身认得); 13 号的所有来源都被占, 12 号又在库里 -> 13 号的片 contested_in_library, 不猜."""
    await _film(repo, "ROY-001", "ロイヤル")
    await _film(repo, "ROY-002", "ROYAL")
    r18 = FakeR18(CONTEST_MAKERS, LABELS, [video("ROY-001", maker=12), video("ROY-002", maker=13)])
    result = await _run(_handler(repo, r18, tmp_path))
    assert "ROYAL" not in await _rules(repo, FacetKind.STUDIO)
    assert await _names(repo, FacetKind.STUDIO) == {"ロイヤル": 1, "ROYAL": 1}
    assert result.studio.unmapped == 1 and result.studio.unmapped_contested_in_library == 1
    report = await unmapped_report(repo, cast("R18Database", r18), FacetKind.STUDIO, STUDIO_ORDER)
    assert {i.name: i.reason for i in report} == {
        "ROYAL": UnmappedReason.CONTESTED_IN_LIBRARY,
        "ロイヤル": UnmappedReason.EN_NAME_TAKEN,  # (fork) 英文名被占而保持日文: 也进清单
    }
    stats = next(i.by_film for i in report if i.name == "ROYAL")
    assert stats is not None and [(b.films, b.usable) for b in stats.brands] == [(1, False)]


async def test_films_pointing_to_the_same_brand_resolve_a_contested_pair(repo: Repository, tmp_path: Path) -> None:
    """两个争用的名字下的片其实都指向 12 号 -> 12 号不被挡, 写法并到它的显示名 (退位后的日文名)."""
    await _film(repo, "ROY-001", "ロイヤル")
    await _film(repo, "ROY-002", "ROYAL")
    r18 = FakeR18(CONTEST_MAKERS, LABELS, [video("ROY-001", maker=12), video("ROY-002", maker=12)])
    await _run(_handler(repo, r18, tmp_path))
    assert await _names(repo, FacetKind.STUDIO) == {"ロイヤル": 2}


async def test_twin_brands_with_overlapping_dvd_ids_are_one_brand(repo: Repository, tmp_path: Path) -> None:
    """口径 1: 12 / 13 号 (ロイヤル / ROYAL) 的 dvd_id 重合够多 -> 并成一个牌子 (配信 / 通販两套编号), 显示名按来源顺序 (英文优先) 再按成员取, 即 12 号的英文名 Royal; 依据记 twins."""
    await _film(repo, "ROY-001", "ロイヤル")
    await _film(repo, "ROY-002", "ROYAL")
    await _film(repo, "ROY-003", "Royal")
    videos = [video(f"ROY-00{i}", maker=12) for i in (1, 2)] + [video(f"ROY-00{i}", maker=13) for i in (1, 2, 3, 4)]
    handler = _handler(repo, FakeR18(CONTEST_MAKERS, LABELS, videos), tmp_path)

    first = await _run(handler)

    rules = await _rules(repo, FacetKind.STUDIO)
    assert rules["ロイヤル"] == (
        "Royal",
        "r18dev",
    )  # 13 号 (4 部) 是主行但没有英文名: 先按来源 (英文) 再按成员 -> 12 号的英文名 Royal
    assert (await _evidence(repo, FacetKind.STUDIO, "ロイヤル"))["twins"] == [12, 13]
    assert await _names(repo, FacetKind.STUDIO) == {"Royal": 3}
    assert [(t.ids, t.display) for t in first.studio.twin_brands] == [([12, 13], "Royal")]
    _quiet(await _run(handler))


async def test_non_twin_contest_without_overlap_is_not_merged(repo: Repository, tmp_path: Path) -> None:
    """dvd_id 没有重合的争用牌子不是孪生, 不并成一个."""
    await _film(repo, "ROY-001", "ロイヤル")
    await _film(repo, "ROY-002", "ROYAL")
    r18 = FakeR18(CONTEST_MAKERS, LABELS, [video("ROY-001", maker=12), video("ROY-009", maker=13)])
    result = await _run(_handler(repo, r18, tmp_path))
    assert result.studio.twin_brands == []
    assert await _names(repo, FacetKind.STUDIO) == {"ロイヤル": 1, "ROYAL": 1}


async def test_brands_skipped_for_manual_reasons_are_not_helped_by_the_contest_rule(
    repo: Repository, tmp_path: Path
) -> None:
    """手动规则 (alias / block) 让显示名不可用的牌子, 与争用无关, 照旧不写不改; 排除名单里的名字也不做."""
    async with repo._write_session() as session:
        from amane.db.models import FacetRuleAction

        session.add(FacetRule(kind=FacetKind.STUDIO, source_name="Star X", action=FacetRuleAction.BLOCK))
        await session.commit()
    await _film(repo, "STAR-001", "旧ホシ")
    await _film(repo, "APCH-001", "除外アパッチ")
    r18 = FakeR18(CONTEST_MAKERS, LABELS, [video("STAR-001", maker=20), video("APCH-001", maker=10)])
    hot = HotSettings.model_validate({"facet_names": {"exclude": {"studio": ["除外アパッチ"]}}})
    result = await _run(_handler(repo, r18, tmp_path, hot=hot))
    rules = await _rules(repo, FacetKind.STUDIO)
    assert "旧ホシ" not in rules and "ホシ" not in rules and "除外アパッチ" not in rules
    assert await _names(repo, FacetKind.STUDIO) == {"旧ホシ": 1, "除外アパッチ": 1}
    assert result.studio.film_changes == 0 and result.studio.by_film_rules == 0


# --- 第 3 轮审核: M1 / M2 / M3 (一律走真实写库路径 upsert_metadata, 不用 _set_raw 绕开规则) ---

ALLCONTEST_MAKERS = [
    (
        40,
        "Gloria",
        "Gloria",
    ),  # 日文名与英文名都是 Gloria (名字集合只有 Gloria), 比对键被 41 号的英文名占着: 所有来源都被争用
    (41, "グロリア", "Gloria"),  # 英文名争用, 但日文名没人占 -> 显示名退到日文名
    (30, "SHIGEKI", "Shigeki"),  # 两个写法同键, 又被 31 号的英文名占着: 所有来源都被争用
    (31, "縛激", "SHIGEKI"),
]


async def test_m1_contesting_brand_landing_in_the_display_name_is_listed_not_hidden(
    repo: Repository, tmp_path: Path
) -> None:
    """M1 (P1): 争用牌子启用之后, 对方的片以显示名刮进来 (真实写库路径) -> 再同步要列冲突, 不能当成已处理."""
    for number in ("GL-001", "GL-003"):
        await repo.upsert_metadata(number, studio="旧Gloria", release="2020-06-01")
    r18 = FakeR18(
        ALLCONTEST_MAKERS, LABELS, [video("GL-001", maker=40), video("GL-003", maker=40), video("GL-002", maker=41)]
    )
    handler = _handler(repo, r18, tmp_path)
    await _run(handler)
    assert await _names(repo, FacetKind.STUDIO) == {"Gloria": 2}
    await repo.upsert_metadata("GL-002", studio="Gloria", release="2020-06-01")

    second = await _run(handler)

    # 第 4 轮 S1: 41 号有可用的显示名 グロリア -> 落进「Gloria」的它的片改成自己的显示名, 冲突照列.
    assert await _names(repo, FacetKind.STUDIO) == {"Gloria": 2, "グロリア": 1}
    assert (await _rules(repo, FacetKind.STUDIO))["旧Gloria"] == ("Gloria", "r18dev")  # 规则保留
    [conflict] = second.studio.by_film_conflicts
    assert (conflict.name, conflict.contested, conflict.films, conflict.others) == ("Gloria", True, 1, ["グロリア"])
    assert conflict.samples == ["GL-002"]
    assert second.studio.unmapped_contested_in_library == 0 and second.studio.film_changes == 1
    assert second.studio.rules_removed == 0 and second.studio.entities_renamed + second.studio.entities_merged == 0


async def test_m1_same_key_write_aligned_into_the_display_name_is_listed_too(repo: Repository, tmp_path: Path) -> None:
    """M1 (P1b): 对方的片写法只是同键 (SHIGEKI), 写库时被 align 进已有的 Shigeki -> 同样要列冲突."""
    for number in ("SGKI-001", "SGKI-002"):
        await repo.upsert_metadata(number, studio="旧縛激", release="2020-06-01")
    r18 = FakeR18(
        ALLCONTEST_MAKERS,
        LABELS,
        [video("SGKI-001", maker=30), video("SGKI-002", maker=30), video("SGKI-010", maker=31)],
    )
    handler = _handler(repo, r18, tmp_path)
    await _run(handler)
    assert await _names(repo, FacetKind.STUDIO) == {"Shigeki": 2}
    await repo.upsert_metadata(
        "SGKI-010", studio="SHIGEKI", release="2020-06-01"
    )  # 与 Shigeki 同键: 写库时落进同一个实体

    second = await _run(handler)

    assert await _names(repo, FacetKind.STUDIO) == {"Shigeki": 2, "縛激": 1}  # 第 4 轮 S1: 对方的片改成它自己的显示名
    [conflict] = second.studio.by_film_conflicts
    assert conflict.contested is True and conflict.films == 1 and conflict.samples == ["SGKI-010"]
    assert second.studio.unmapped_contested_in_library == 0


async def test_m3_name_rule_needs_enough_evidence_and_never_swallows_the_other_owner(
    repo: Repository, tmp_path: Path
) -> None:
    """M3 / S2 (P3): K.M.P 4 部里只有 1 部认到 K M Produce -> 不写名字级规则, 只改认到的那一部; 以后 Real Works 的片刮进来不会被盲改."""
    for number in ("KMP-001", "KMP-002", "KMP-003", "KMP-004"):
        await repo.upsert_metadata(number, studio="K.M.P", release="2020-06-01")
    r18 = FakeR18(MAKERS, LABELS, [video("KMP-001", maker=3), video("REAL-924", maker=4)])
    handler = _handler(repo, r18, tmp_path)

    first = await _run(handler)

    assert "K.M.P" not in await _rules(repo, FacetKind.STUDIO)
    assert await _names(repo, FacetKind.STUDIO) == {"K M Produce": 1, "K.M.P": 3}
    assert first.studio.film_changes == 1 and first.studio.unmapped_split == 1

    await repo.upsert_metadata("REAL-924", studio="K.M.P", release="2020-06-01")
    second = await _run(handler)
    assert await _names(repo, FacetKind.STUDIO) == {"K M Produce": 1, "Real Works": 1, "K.M.P": 3}
    assert second.studio.film_changes == 1
    _quiet(await _run(handler))


async def test_m3_rule_is_checked_against_the_raw_snapshots_of_films_that_arrive_later(
    repo: Repository, tmp_path: Path
) -> None:
    """M3 (规则核对): 名字级规则写进去之后, 旧 NFO 写着同一个来源名的新片 (规则已把它改成目标) 若指向别的牌子 -> 列冲突、按片改成自己牌子的名字."""
    for number in ("WANZ-001", "WANZ-002", "WANZ-003"):
        await repo.upsert_metadata(number, studio="WANZ", release="2020-06-01")
    r18 = FakeR18(MAKERS, LABELS, [video("WANZ-001", maker=1), video("WANZ-002", maker=1), video("WANZ-009", maker=2)])
    handler = _handler(repo, r18, tmp_path)
    await _run(handler)
    assert (await _rules(repo, FacetKind.STUDIO))["WANZ"] == ("WANZ FACTORY", "r18dev")
    await repo.upsert_metadata(
        "WANZ-009",
        studio="WANZ",
        raw={"javbus": {"studio": "WANZ"}},
        field_sources={"studio": "javbus"},
        release="2020-06-01",
    )
    assert (await _names(repo, FacetKind.STUDIO)) == {"WANZ FACTORY": 4}  # 规则把它改成了目标

    second = await _run(handler)

    # 第 4 轮 S2: raw 证明来源名两家共用 -> 不留名字级规则, 只逐片改 (重刮也不会再被并回去, 见 test_facet_names_r4).
    assert "WANZ" in await _rules(repo, FacetKind.STUDIO)  # 规则保留
    [conflict] = second.studio.by_film_conflicts
    assert (conflict.name, conflict.target, conflict.others, conflict.films) == (
        "WANZ",
        "WANZ FACTORY",
        ["NANPA JAPAN"],
        1,
    )
    assert conflict.samples == ["WANZ-009"]
    assert await _names(repo, FacetKind.STUDIO) == {"WANZ FACTORY": 3, "NANPA JAPAN": 1}
    assert second.studio.film_changes == 1
    _quiet(await _run(handler))  # 重跑零变化


# --- 泛称闸 / 选行的年份 / 备份期间已改成新名 ---


async def test_generic_publisher_name_equal_to_a_multi_label_maker_is_fixed_film_by_film(
    repo: Repository, tmp_path: Path
) -> None:
    """M3 (泛称闸): 厂牌「MOODYZ」和 r18dev 里有 >= 2 个厂牌的片商 MOODYZ 同键 -> 不写「MOODYZ → MOODYZ DIVA」, 只把认到的片逐片改."""
    for number in ("MIDV-001", "MIDV-002", "MIDV-003"):
        await repo.upsert_metadata(number, publisher="MOODYZ", release="2020-06-01")
    makers = [*MAKERS, (1509, "ムーディーズ", "MOODYZ")]
    labels = [(4, "MOODYZ Best", None), (5, "MOODYZ DIVA", None)]
    videos = [video(f"MIDV-00{i}", maker=1509, label=5) for i in (1, 2, 3)] + [video("BEST-001", maker=1509, label=4)]
    handler = _handler(repo, FakeR18(makers, labels, videos), tmp_path)

    first = await _run(handler)

    assert "MOODYZ" not in await _rules(repo, FacetKind.PUBLISHER)
    assert await _names(repo, FacetKind.PUBLISHER) == {"MOODYZ DIVA": 3}
    assert first.publisher.film_changes == 3 and first.publisher.by_film_rules == 0
    _quiet(await _run(handler))


async def test_year_that_matches_no_row_with_two_makers_is_treated_as_unresolved(
    repo: Repository, tmp_path: Path
) -> None:
    """S5: 同一个番号被不同年代、不同片商复用, 库里的年份又对不上任何一行 -> 分不清, 按认不到处理 (不猜)."""
    await repo.upsert_metadata("OLD-200", studio="旧い名前", release="2015-01-01")
    old = video("OLD-200", maker=1, year=2005, content_id="old00200")
    new = video("OLD-200", maker=2, year=2010, content_id="h_100old00200")
    result = await _run(_handler(repo, FakeR18(MAKERS, LABELS, [old, new]), tmp_path))
    assert await _names(repo, FacetKind.STUDIO) == {"旧い名前": 1}
    assert result.studio.unmapped_no_brand_in_r18 == 1


async def test_variant_year_is_used_to_pick_the_row_like_scraping_does(repo: Repository, tmp_path: Path) -> None:
    """S5: 年份取法和刮削对齐: variant 是四位年份时优先于发行日."""
    await repo.upsert_metadata("OLD-300", variant="2005", studio="旧い名前", release="2015-01-01")
    old = video("OLD-300", maker=1, year=2005, content_id="old00300")
    new = video("OLD-300", maker=2, year=2010, content_id="h_100old00300")
    await _run(_handler(repo, FakeR18(MAKERS, LABELS, [old, new]), tmp_path))
    assert await _names(repo, FacetKind.STUDIO) == {"WANZ FACTORY": 1}


async def test_film_already_renamed_to_the_new_name_meanwhile_counts_as_done(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """小问题 1: 备份期间这部片已被别处改成了一样的新名 -> 算完成, 不算被拒绝, 任务不失败."""
    await _film(repo, "KMP-001", "K.M.P")
    await _film(repo, "REAL-924", "K.M.P")
    r18 = FakeR18(MAKERS, LABELS, [video("KMP-001", maker=3), video("REAL-924", maker=4)])
    handler = _handler(repo, r18, tmp_path)
    real_backup = handler._backup

    async def backup_then_edit() -> Path | bool | None:
        await _set_raw(repo, "KMP-001", "studio", "K M Produce")
        return await real_backup()

    monkeypatch.setattr(handler, "_backup", backup_then_edit)
    outcome = await handler.handle(FacetNamesSyncPayload())
    assert outcome.success and outcome.result is not None and outcome.result.studio.rejected == 0
    assert await _names(repo, FacetKind.STUDIO) == {"K M Produce": 1, "Real Works": 1}


MAKERS_COMPOSITE = [
    *MAKERS,
    (10, "妄想族", "Mousouzoku"),
    (12, "FALENO TUBE", "FALENO TUBE"),
    (14, "復刻版", "Fukkokuban"),
]
LABELS_COMPOSITE = [
    *LABELS,
    (10, "パコパコ団とゆかいな仲間たち", "Pakopako Gang"),
    (11, "ゴールド", "Gold"),
    (12, ".WorKs", ".WorKs"),
]


async def _hubs(repo: Repository) -> None:
    """库里先有两家以上挂在 妄想族 / FALENO TUBE 之下的牌子 (确认后段是片商), 以及单名的 FALENO TUBE."""
    await _film(repo, "HUB-001", "FALENO TUBE", ".WorKs")
    await _film(repo, "HUB-002", "FALENO TUBE", ".WorKs")
    await _film(repo, "HUB-003", "甲社 Co/妄想族", "甲社 Co")
    await _film(repo, "HUB-004", "乙社 Co/妄想族", "乙社 Co")


async def _dmm_raw(repo: Repository, number: str, **spellings: str) -> None:
    """这部片的 DMM 快照里的原始写法 (库里存的是拆好的值, 快照保留 DMM 的复合写法)."""
    async with lineage_write("test"), repo._write_session() as session:
        meta = (await session.exec(select(Metadata).where(col(Metadata.number) == number))).one()
        meta.raw = {"dmm": dict(spellings)}
        session.add(meta)
        await session.commit()


async def _everything(repo: Repository) -> tuple[dict[str, int], dict[str, int]]:
    return await _names(repo, FacetKind.STUDIO), await _names(repo, FacetKind.PUBLISHER)


async def test_sync_never_writes_composite_targets_for_split_names(repo: Repository, tmp_path: Path) -> None:
    """发行商 パコパコ団 / ゴールド 与 单牌子上级 FALENO TUBE / .WorKs: 同步不把拆好的名字改回复合名 (不写规则、不改名、不写逐片结论)."""
    await _hubs(repo)
    await _film(repo, "PKPD-185", "妄想族", "パコパコ団とゆかいな仲間たち")
    await _film(repo, "GOLD-001", "妄想族", "ゴールド")
    await _film(repo, "GOLD-002", "妄想族", "ゴールド")
    for number, studio, publisher in (
        ("PKPD-185", "パコパコ団とゆかいな仲間たち/妄想族", "パコパコ団とゆかいな仲間たち/妄想族"),
        ("GOLD-001", "ゴールド/妄想族", "ゴールド/妄想族"),
        ("GOLD-002", "ゴールド/妄想族", "ゴールド/妄想族"),
        ("HUB-001", ".WorKs/FALENO TUBE", ".WorKs/FALENO TUBE"),
        ("HUB-002", ".WorKs/FALENO TUBE", ".WorKs/FALENO TUBE"),
    ):
        await _dmm_raw(repo, number, studio=studio, publisher=publisher)
    r18 = FakeR18(
        MAKERS_COMPOSITE,
        LABELS_COMPOSITE,
        [
            video("PKPD-185", maker=10, label=10),
            video("GOLD-001", maker=10, label=11),
            video("GOLD-002", maker=10, label=11),
            video("HUB-001", maker=12, label=12),
            video("HUB-002", maker=12, label=12),
        ],
    )
    handler = _handler(repo, r18, tmp_path)
    for _ in range(2):
        await _run(handler)
        studios, publishers = await _everything(repo)
        assert not [
            n
            for n in (*studios, *publishers)
            if "/" in n
            and ("妄想族" in n and n.split("/")[0] in {"パコパコ団とゆかいな仲間たち", "ゴールド", ".WorKs"})
        ]
        assert publishers.get("パコパコ団とゆかいな仲間たち") == 1 and publishers.get("ゴールド") == 2
        assert publishers.get(".WorKs") == 2 and studios.get("FALENO TUBE") == 2
    async with repo._session() as session:
        rules = (await session.exec(select(FacetRule))).all()
        assert not [
            r for r in rules if r.target_name and "/" in r.target_name and r.target_name.split("/")[0] == r.source_name
        ]


async def test_sync_keeps_normal_english_rules_and_rewrite_is_stable(repo: Repository, tmp_path: Path) -> None:
    """復刻版 → Fukkokuban 这类正常 r18dev 规则同步后仍在; 同步后再写一次同样的复合值, 落库结果不变."""
    await _hubs(repo)
    await _film(repo, "FUKU-001", "復刻版")
    await _film(repo, "FUKU-002", "復刻版")
    r18 = FakeR18(MAKERS_COMPOSITE, LABELS_COMPOSITE, [video("FUKU-001", maker=14), video("FUKU-002", maker=14)])
    handler = _handler(repo, r18, tmp_path)
    await _run(handler)
    assert (await _rules(repo, FacetKind.STUDIO)).get("復刻版") == ("Fukkokuban", "r18dev")
    await _run(handler)
    assert (await _rules(repo, FacetKind.STUDIO)).get("復刻版") == ("Fukkokuban", "r18dev")
    before = await _everything(repo)
    for _ in range(2):  # 同步之后再写一次拆好的值 (重刮的结果): 不被规则改回复合名
        again = await repo.upsert_metadata("HUB-005", studio="妄想族", publisher="丙社 Co", release="2020-06-01")
        assert (again.studio, again.publisher) == ("Mousouzoku", "丙社 Co")
    assert before[0].get("Fukkokuban") == 2


MAKERS_EMMANUELLE = [
    *MAKERS,
    (20, "アクアモール/エマニエル", "Aquamall/Hero"),  # r18dev 给这个牌子的英文上级另起了名字 (开发库 AQSH)
    (21, "KSB企画/エマニエル", "KSB Kikaku/Emmanuelle"),
    (22, "ミセスの素顔/エマニエル", "Misesu no Sugao/Emmanuelle"),
    (23, "B-hole/エマニエル", "B-Hole/Emmanuelle"),
]


async def test_parent_unified_by_japanese_name_is_not_rewritten_to_another_english_parent(
    repo: Repository, tmp_path: Path
) -> None:
    """AQSH: 牌子「アクアモール/エマニエル」的英文显示名是 "Aquamall/Hero", 取值层按日文上级统一成 Emmanuelle.
    同步看这个牌子的全部名字 (日文名拆完再统一也是 Emmanuelle): 不把片逐片改回 "Aquamall/Hero", 不写逐片结论, 重跑不变."""
    films = {
        "AQSH-122": 20,
        "AQSH-124": 20,
        "KSBJ-001": 21,
        "KSBJ-002": 21,
        "MSNS-001": 22,
        "MSNS-002": 22,
        "BHOL-001": 23,
        "BHOL-002": 23,
    }
    ja = {brand_id: name for brand_id, name, _en in MAKERS_EMMANUELLE}
    for number, maker in films.items():
        await _film(repo, number, ja[maker])  # 改前: DMM 复合写法
    handler = _handler(
        repo, FakeR18(MAKERS_EMMANUELLE, LABELS, [video(n, maker=m) for n, m in films.items()]), tmp_path
    )
    await _run(handler)  # 改前的同步: 写出「日文复合名 → 英文复合名」规则, 库内统一写法据此学到 エマニエル → Emmanuelle
    assert (await _rules(repo, FacetKind.STUDIO)).get("アクアモール/エマニエル") == ("Aquamall/Hero", "r18dev")
    assert (await repo.maker_lexicon(fresh=True)).canonical.get(match_key("エマニエル")) == "Emmanuelle"
    for number in films:  # 重新合并后的值 (取值层按日文上级统一)
        await _film(repo, number, "Emmanuelle")
    assert await _names(repo, FacetKind.STUDIO) == {"Emmanuelle": 8}

    for _ in range(2):
        outcome = await _run(handler)
        assert outcome.studio.film_changes == 0 and outcome.studio.changes == []
        assert await _names(repo, FacetKind.STUDIO) == {"Emmanuelle": 8}
    async with repo._session() as session:
        assert (await session.exec(select(FacetFilmRule))).all() == []


async def test_dmm_page_brand_outranks_the_r18dev_brand_id(repo: Repository, tmp_path: Path) -> None:
    """(A-08, AEG-003) DMM 页写的名字认得出是另一个牌子: 按片不改; 以前按 r18dev 编号写下的逐片结论改回 DMM 的牌子."""
    await _film(repo, "KMP-001", "K.M.P")
    await repo.upsert_metadata(
        "AEG-003",
        studio="K.M.P",
        raw={"dmm": {"studio": "ワンズファクトリー"}},
        field_sources={"studio": "dmm"},
        release="2020-06-01",
    )
    videos = [video("KMP-001", maker=3), video("AEG-003", maker=4)]
    r18 = FakeR18(MAKERS, LABELS, videos)
    handler = _handler(repo, r18, tmp_path)

    first = await _run(handler)

    assert sorted(c.number for c in first.studio.film_change_items) == ["KMP-001"]
    assert await _names(repo, FacetKind.STUDIO) == {"K M Produce": 1, "K.M.P": 1}

    # 旧版本写下的错结论: 这部片归到了 r18dev 的牌子
    meta = await repo.get_metadata_by_number("AEG-003", "")
    assert meta is not None and meta.id is not None
    await repo.upsert_film_rules(FacetKind.STUDIO, [(meta.id, "K.M.P", "Real Works")], task_id=None)
    async with lineage_write("test"):
        await repo.set_film_scalar_name(FacetKind.STUDIO, meta.id, "K.M.P", "Real Works")

    await _run(handler)

    meta = await repo.get_metadata_by_number("AEG-003", "")
    assert meta is not None and meta.studio == "WANZ FACTORY"
    again = await _run(handler)
    assert again.studio.film_changes == 0  # 和 r18dev 的分歧只在冲突清单里列着
