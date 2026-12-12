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
from amane.db.models import FacetKind, FacetRule, Metadata, Publisher, Studio, Task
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
    (7, "重複社", "Dup Brand"),
    (8, "別社", "Dup Brand"),  # 同一个英文名配不同日文名: 两个牌子的显示名撞了, 整个不处理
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
    assert (await _rules(repo, FacetKind.STUDIO))["アパッチ"] == ("Apache A", "r18dev")
    assert await _names(repo, FacetKind.STUDIO) == {"Apache A": 2}
    _quiet(await _run(handler))


async def test_year_picks_the_reused_dvd_id_row(repo: Repository, tmp_path: Path) -> None:
    """需求: 同 dvd_id 被复用的片 (pick_rows 按年份 / content_id 选行) → 按选中的行认牌子."""
    await _film(repo, "OLD-100", "旧い名前")  # 库里这部是 2020 年的
    old = video("OLD-100", maker=1, year=2005, content_id="old00100")  # content_id 精确命中, 但是 2005 年的另一部
    new = video("OLD-100", maker=2, year=2020, content_id="h_100old00100")
    r18 = FakeR18(MAKERS, LABELS, [old, new])
    await _run(_handler(repo, r18, tmp_path))
    assert (await _rules(repo, FacetKind.STUDIO))["旧い名前"] == ("NANPA JAPAN", "r18dev")


async def test_mono_partner_fills_a_missing_brand_id_only_for_the_same_film(repo: Repository, tmp_path: Path) -> None:
    """主行没有牌子编号时, pick_rows 配对的同一部片的通販行可以补 (只补空位)."""
    await _film(repo, "MONO-001", "モノ社")
    digital = video("MONO-001", maker=None)
    mono = video("MONO-001", maker=2, service="mono", content_id="1mono00001")
    mono["title_ja"] = digital["title_ja"]
    await _run(_handler(repo, FakeR18(MAKERS, LABELS, [digital, mono]), tmp_path))
    assert (await _rules(repo, FacetKind.STUDIO))["モノ社"] == ("NANPA JAPAN", "r18dev")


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
    r18 = FakeR18(MAKERS, LABELS, [video("WANZ-001", maker=1)])
    handler = _handler(repo, r18, tmp_path)
    await _run(handler)
    assert await _names(repo, FacetKind.STUDIO) == {"WANZ FACTORY": 1}

    kept = await _run(handler)  # "WANZ" 已不在库里
    assert kept.studio.rules_removed == kept.studio.rules_changed == 0
    assert (await _rules(repo, FacetKind.STUDIO))["WANZ"] == ("WANZ FACTORY", "r18dev")
    assert (await _evidence(repo, FacetKind.STUDIO, "WANZ"))["by_film"]["films"] == 1

    r18.tables["derived_maker"] = [(1, "ワンズファクトリー", "WANZ Factory"), *MAKERS[1:]]  # r18dev 改了英文名
    renamed = await _run(handler)
    assert renamed.studio.rules_changed >= 1
    assert (await _rules(repo, FacetKind.STUDIO))["WANZ"] == ("WANZ Factory", "r18dev")
    assert await _names(repo, FacetKind.STUDIO) == {"WANZ Factory": 1}  # 库里的显示名实体也跟着改

    r18.tables["derived_maker"] = list(MAKERS[1:])  # 牌子没了
    gone = await _run(handler)
    assert gone.studio.rules_removed >= 1 and "WANZ" not in await _rules(repo, FacetKind.STUDIO)


async def test_new_film_pointing_to_another_brand_keeps_the_rule_and_lists_a_conflict(
    repo: Repository, tmp_path: Path
) -> None:
    """需求: 来源名又出现在库里且有片指向别的牌子 → 规则保留不删, 列为 by_film_conflicts, 那部片不动."""
    await _film(repo, "WANZ-001", "WANZ")
    r18 = FakeR18(MAKERS, LABELS, [video("WANZ-001", maker=1), video("WANZ-009", maker=2)])
    handler = _handler(repo, r18, tmp_path)
    await _run(handler)
    await _film(repo, "WANZ-009", "x")
    await _set_raw(repo, "WANZ-009", "studio", "WANZ")  # 新刮进来、绕开规则

    result = await _run(handler)

    assert (await _rules(repo, FacetKind.STUDIO))["WANZ"] == ("WANZ FACTORY", "r18dev")
    assert result.studio.rules_removed == 0 and result.studio.entities_renamed + result.studio.entities_merged == 0
    assert [(c.name, c.target, c.others) for c in result.studio.by_film_conflicts] == [
        ("WANZ", "WANZ FACTORY", ["NANPA JAPAN"])
    ]
    assert result.studio.by_film_conflicts_total == 1
    assert await _names(repo, FacetKind.STUDIO) == {"WANZ FACTORY": 1, "WANZ": 1}


async def test_new_film_pointing_to_the_same_brand_follows_the_existing_rule(repo: Repository, tmp_path: Path) -> None:
    await _film(repo, "WANZ-001", "WANZ")
    r18 = FakeR18(MAKERS, LABELS, [video("WANZ-001", maker=1), video("WANZ-002", maker=1)])
    handler = _handler(repo, r18, tmp_path)
    await _run(handler)
    await _film(repo, "WANZ-002", "x")
    await _set_raw(repo, "WANZ-002", "studio", "WANZ")
    result = await _run(handler)
    assert await _names(repo, FacetKind.STUDIO) == {"WANZ FACTORY": 2}
    assert result.studio.by_film_conflicts == []


# --- 预演 / 备份 / 任务 / 失败 ---


async def test_dry_run_matches_the_real_run_and_writes_nothing(repo: Repository, tmp_path: Path) -> None:
    """需求: 预演与真跑数字一致; 预演不写库; 预演列出按片写的规则数、片级改动数 (含样例: 番号、旧名、新名)."""
    for number, name in (("WANZ-001", "WANZ"), ("KMP-001", "K.M.P"), ("REAL-924", "K.M.P"), ("GHO-001", "幽霊社")):
        await _film(repo, number, name)
    videos = [video("WANZ-001", maker=1), video("KMP-001", maker=3), video("REAL-924", maker=4)]
    r18 = FakeR18(MAKERS, LABELS, videos)

    dry = await _run(_handler(repo, r18, tmp_path), dry_run=True)

    assert dry.studio.by_film_rules == 1 and dry.studio.film_changes == 2
    assert sorted((c.number, c.old, c.new) for c in dry.studio.film_change_items) == [
        ("KMP-001", "K.M.P", "K M Produce"),
        ("REAL-924", "K.M.P", "Real Works"),
    ]
    assert await _rules(repo, FacetKind.STUDIO) == {}
    assert await _names(repo, FacetKind.STUDIO) == {"WANZ": 1, "K.M.P": 2, "幽霊社": 1}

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
    await _film(repo, "PUB-002", None, "ヨナカ旧")
    r18 = FakeR18(MAKERS, LABELS, [video("PUB-001", label=2), video("PUB-002", label=None, maker=1)])
    result = await _run(_handler(repo, r18, tmp_path))
    assert (await _rules(repo, FacetKind.PUBLISHER))["ミナミ旧"] == ("ミナミ", "r18dev")
    assert result.publisher.by_film_rules == 1
    assert result.publisher.unmapped_no_brand_in_r18 == 1


# --- 争用只看库里在的牌子 ---

CONTEST_MAKERS = [
    (10, "アパッチ", "Apache"),
    (11, "アパッチ（北）", "Apache\n"),  # r18dev 的名字带换行: 比对与显示名都按 strip 后处理; 与 10 号争用同一个英文名
    (12, "ロイヤル", "Royal"),
    (13, "ROYAL", None),  # 日文名 ROYAL 的比对键与 12 号的英文名相同
    (20, "ホシ", "Star X"),
    (21, "ホシ（北）", "Star X"),
]


async def test_contested_brand_is_usable_when_the_other_brand_is_not_in_the_library(
    repo: Repository, tmp_path: Path
) -> None:
    """争用牌子在库里都不存在 → 按片认回、写规则 (依据带 contested_with); 争用牌子没被占的日文名也一并写; 重跑零变化."""
    await _film(repo, "APCH-001", "アパッチ")
    await _film(repo, "APCH-002", "旧アパッチ")
    r18 = FakeR18(CONTEST_MAKERS, LABELS, [video("APCH-001", maker=10), video("APCH-002", maker=10)])
    handler = _handler(repo, r18, tmp_path)

    first = await _run(handler)

    rules = await _rules(repo, FacetKind.STUDIO)
    assert rules["旧アパッチ"] == ("Apache", "r18dev") and rules["アパッチ"] == ("Apache", "r18dev")
    evidence = await _evidence(repo, FacetKind.STUDIO, "旧アパッチ")
    assert evidence["contested_with"] == [11] and evidence["ids"] == [10] and "\n" not in (rules["旧アパッチ"][0] or "")
    assert (await _evidence(repo, FacetKind.STUDIO, "アパッチ"))["contested_with"] == [11]
    assert await _names(repo, FacetKind.STUDIO) == {"Apache": 2}
    assert first.studio.unmapped == 0

    second = await _run(handler)  # 显示名「Apache」本身也是争用的名字, 不能被当成未映射
    _quiet(second)
    assert second.studio.unmapped == 0


async def test_contested_names_without_any_film_get_rules_of_their_own_when_the_brand_is_used(
    repo: Repository, tmp_path: Path
) -> None:
    await _film(repo, "APCH-002", "旧アパッチ")
    r18 = FakeR18(CONTEST_MAKERS, LABELS, [video("APCH-002", maker=10)])
    handler = _handler(repo, r18, tmp_path)
    await _run(handler)
    assert (await _rules(repo, FacetKind.STUDIO))["アパッチ"] == ("Apache", "r18dev")  # 库里没有这个名字, 也先写好
    _quiet(await _run(handler))  # 用到牌子的片已改名, 重跑规则仍在 (靠依据里的 contested_with)
    assert (await _rules(repo, FacetKind.STUDIO))["アパッチ"] == ("Apache", "r18dev")


async def test_both_contesting_brands_in_the_library_are_not_guessed(repo: Repository, tmp_path: Path) -> None:
    """争用牌子也在库里 → contested_in_library, 不写不改, 附各牌子和片数."""
    await _film(repo, "ROY-001", "ロイヤル")
    await _film(repo, "ROY-002", "ROYAL")
    r18 = FakeR18(CONTEST_MAKERS, LABELS, [video("ROY-001", maker=12), video("ROY-002", maker=13)])
    result = await _run(_handler(repo, r18, tmp_path))
    assert not {"ロイヤル", "ROYAL"} & set(await _rules(repo, FacetKind.STUDIO))
    assert await _names(repo, FacetKind.STUDIO) == {"ロイヤル": 1, "ROYAL": 1}
    assert result.studio.unmapped == 2 and result.studio.unmapped_contested_in_library == 2
    report = await unmapped_report(repo, cast("R18Database", r18), FacetKind.STUDIO, STUDIO_ORDER)
    assert {i.name: i.reason for i in report} == {
        "ロイヤル": UnmappedReason.CONTESTED_IN_LIBRARY,
        "ROYAL": UnmappedReason.CONTESTED_IN_LIBRARY,
    }
    stats = report[0].by_film
    assert stats is not None and [(b.films, b.usable) for b in stats.brands] == [(1, False)]


async def test_films_pointing_to_the_same_brand_resolve_a_contested_pair(repo: Repository, tmp_path: Path) -> None:
    """按 pick_rows 选行后争用的两个牌子其实只有一个被指向 → 按「争用牌子不在库里」处理."""
    await _film(repo, "ROY-001", "ロイヤル")
    await _film(repo, "ROY-002", "ROYAL")
    r18 = FakeR18(CONTEST_MAKERS, LABELS, [video("ROY-001", maker=12), video("ROY-002", maker=12)])
    await _run(_handler(repo, r18, tmp_path))
    assert await _names(repo, FacetKind.STUDIO) == {"Royal": 2}
    assert (await _evidence(repo, FacetKind.STUDIO, "ROYAL"))["contested_with"] == [13]


async def test_contesting_brand_showing_up_later_keeps_the_rule_and_lists_a_conflict(
    repo: Repository, tmp_path: Path
) -> None:
    """已写规则后争用牌子的片刮进来 → 规则保留、列进 by_film_conflicts (原因争用), 那部片不动."""
    await _film(repo, "APCH-001", "旧アパッチ")
    r18 = FakeR18(CONTEST_MAKERS, LABELS, [video("APCH-001", maker=10), video("APCH-009", maker=11)])
    handler = _handler(repo, r18, tmp_path)
    await _run(handler)
    await _film(repo, "APCH-009", "x")
    await _set_raw(repo, "APCH-009", "studio", "旧アパッチ")

    result = await _run(handler)

    rules = await _rules(repo, FacetKind.STUDIO)
    assert rules["旧アパッチ"] == ("Apache", "r18dev") and rules["アパッチ"] == ("Apache", "r18dev")
    assert result.studio.rules_removed == 0 and result.studio.entities_renamed + result.studio.entities_merged == 0
    [conflict] = result.studio.by_film_conflicts
    assert (conflict.name, conflict.target, conflict.contested) == ("旧アパッチ", "Apache", True)
    assert await _names(repo, FacetKind.STUDIO) == {"Apache": 1, "旧アパッチ": 1}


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
