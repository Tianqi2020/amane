"""FACET_NAMES_SYNC: 片商 / 厂牌显示名映射. r18dev 一律用假数据, 不联网."""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest
from sqlmodel import col, select

from amane.config import HotSettings
from amane.crawlers.r18dev import R18Database
from amane.db.facet_names import NameSource, UnmappedReason
from amane.db.facet_rules import RuleEntry
from amane.db.models import FacetKind, FacetRule, FacetRuleAction, Task, TaskType
from amane.handlers import FacetNamesSyncHandler, FacetNamesSyncPayload, R18ImportHandler, R18ImportPayload
from amane.handlers.facet_names_sync import unmapped_names

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio

STUDIO_ORDER = [NameSource.MANUAL, NameSource.EN, NameSource.JA]
PUBLISHER_ORDER = [NameSource.MANUAL, NameSource.JA]


class _Rows:
    def __init__(self, rows: Sequence[tuple[int, str | None, str | None]]) -> None:
        self._rows = rows

    def all(self) -> Sequence[tuple[int, str | None, str | None]]:
        return self._rows


class _Session:
    def __init__(self, tables: dict[str, Sequence[tuple[int, str | None, str | None]]]) -> None:
        self._tables = tables

    async def execute(self, stmt: object) -> _Rows:
        sql = str(stmt)
        table = "derived_maker" if "derived_maker" in sql else "derived_label"
        return _Rows(self._tables[table])


class FakeR18:
    """``R18Database`` 的替身: 只有 ``session()``, 按表名返回 (id, name_ja, name_en)."""

    def __init__(
        self, makers: Sequence[tuple[int, str | None, str | None]], labels: Sequence[tuple[int, str | None, str | None]]
    ):
        self.tables = {"derived_maker": makers, "derived_label": labels}

    @asynccontextmanager
    async def session(self):
        yield _Session(self.tables)


def _handler(repo: Repository, r18: FakeR18 | None, state_dir: Path | None = None, hot: HotSettings | None = None):
    return FacetNamesSyncHandler(
        repo, hot or HotSettings(), r18_db=cast("R18Database | None", r18), state_dir=state_dir
    )


async def _run(handler: FacetNamesSyncHandler, *, dry_run: bool = False):
    outcome = await handler.handle(FacetNamesSyncPayload(dry_run=dry_run))
    assert outcome.success, outcome.error
    assert outcome.result is not None
    return outcome.result


async def _rules(repo: Repository, kind: FacetKind) -> dict[str, tuple[str | None, str]]:
    async with repo._session() as session:
        rows = (await session.exec(select(FacetRule).where(col(FacetRule.kind) == kind))).all()
    return {r.source_name: (r.target_name, str(r.origin)) for r in rows}


async def _names(repo: Repository, kind: FacetKind) -> dict[str, int]:
    return await repo.in_use_scalar_names(kind)


MAKERS = [
    (40046, "マックスエー", "Max A"),
    (100, "ケイエムピー", "K.M.P"),
    (101, "KMP", "K.M.P"),
    (200, "ダブり", "Twin A"),
    (201, "ダブり", "Twin B"),
    (300, "エスワン", "S1 NO.1 STYLE"),
]
LABELS = [
    (1, "みんなのキカタン", "Everyone's Porn Star"),
    (2, "MOODYZ DIVA", "MOODYZ Diva"),
    (3, "SODSTAR", None),
]


async def test_existing_films_are_renamed_and_new_ones_follow_alias(repo: Repository, tmp_path: Path) -> None:
    await repo.upsert_metadata("MAX-1", studio="マックスエー")
    await repo.upsert_metadata("MAX-2", studio="マックスエー")
    await repo.upsert_metadata("MAX-3", studio="Max A")
    result = await _run(_handler(repo, FakeR18(MAKERS, LABELS), tmp_path))

    assert await _names(repo, FacetKind.STUDIO) == {"Max A": 3}
    assert result.studio.entities_merged == 1 and result.studio.films_changed == 2
    assert (await _rules(repo, FacetKind.STUDIO))["マックスエー"] == ("Max A", "r18dev")

    created = await repo.upsert_metadata("MAX-4", studio="マックスエー")  # 新刮出来的
    assert created.studio == "Max A"
    assert await _names(repo, FacetKind.STUDIO) == {"Max A": 4}


async def test_rename_when_display_name_has_no_entity_yet(repo: Repository, tmp_path: Path) -> None:
    await repo.upsert_metadata("MAX-1", studio="マックスエー")
    result = await _run(_handler(repo, FakeR18(MAKERS, LABELS), tmp_path))
    assert await _names(repo, FacetKind.STUDIO) == {"Max A": 1}
    assert result.studio.entities_renamed == 1 and result.studio.entities_merged == 0


async def test_same_english_name_for_two_brands_creates_no_alias(repo: Repository) -> None:
    await repo.upsert_metadata("KMP-1", studio="K.M.P")
    await repo.upsert_metadata("KMP-2", studio="ケイエムピー")
    result = await _run(_handler(repo, FakeR18(MAKERS, LABELS)))
    rules = await _rules(repo, FacetKind.STUDIO)
    assert not {"K.M.P", "ケイエムピー", "KMP"} & set(rules)
    assert await _names(repo, FacetKind.STUDIO) == {"K.M.P": 1, "ケイエムピー": 1}
    assert result.studio.unmapped >= 1


async def test_same_japanese_name_with_different_english_is_unmapped(repo: Repository) -> None:
    await repo.upsert_metadata("TW-1", studio="ダブり")
    result = await _run(_handler(repo, FakeR18(MAKERS, LABELS)))
    assert "ダブり" not in await _rules(repo, FacetKind.STUDIO)
    assert await _names(repo, FacetKind.STUDIO) == {"ダブり": 1}
    assert result.studio.unmapped_multiple == 1
    listed = await unmapped_names(repo, cast("R18Database", FakeR18(MAKERS, LABELS)), FacetKind.STUDIO, STUDIO_ORDER)
    assert listed == [("ダブり", 1, UnmappedReason.MULTIPLE)]


async def test_unknown_name_is_listed_without_match(repo: Repository) -> None:
    await repo.upsert_metadata("NEW-1", studio="どこにもない")
    listed = await unmapped_names(repo, cast("R18Database", FakeR18(MAKERS, LABELS)), FacetKind.STUDIO, STUDIO_ORDER)
    assert listed == [("どこにもない", 1, UnmappedReason.NONE)]


async def test_manual_name_wins_and_manual_rows_stay(repo: Repository) -> None:
    await repo.upsert_metadata("MAX-1", studio="Max A")
    await repo.upsert_metadata("MAX-2", studio="マックスエー")
    # 用户把 Max A 手动改成中文名: 手动 alias「Max A → 麦克斯A」.
    item = (await repo.list_facets(FacetKind.STUDIO, search="Max A"))[0][0]
    await repo.rename_facet(FacetKind.STUDIO, item.id, "麦克斯A")
    manual_before = {n: v for n, v in (await _rules(repo, FacetKind.STUDIO)).items() if v[1] == "manual"}
    assert manual_before == {"Max A": ("麦克斯A", "manual")}

    await _run(_handler(repo, FakeR18(MAKERS, LABELS)))
    rules = await _rules(repo, FacetKind.STUDIO)
    assert rules["マックスエー"] == ("麦克斯A", "r18dev")
    assert rules["Max A"] == ("麦克斯A", "manual")
    assert await _names(repo, FacetKind.STUDIO) == {"麦克斯A": 2}


async def test_publisher_keeps_japanese_and_latin_names_as_they_are(repo: Repository) -> None:
    await repo.upsert_metadata("KI-1", publisher="Everyone's Porn Star")
    await repo.upsert_metadata("KI-2", publisher="みんなのキカタン")
    await repo.upsert_metadata("MD-1", publisher="MOODYZ DIVA")
    await repo.upsert_metadata("SS-1", publisher="SODSTAR")
    await _run(_handler(repo, FakeR18(MAKERS, LABELS)))
    rules = await _rules(repo, FacetKind.PUBLISHER)
    assert rules["Everyone's Porn Star"] == ("みんなのキカタン", "r18dev")
    assert rules["MOODYZ Diva"] == ("MOODYZ DIVA", "r18dev")
    assert "みんなのキカタン" not in rules and "MOODYZ DIVA" not in rules and "SODSTAR" not in rules
    assert await _names(repo, FacetKind.PUBLISHER) == {"みんなのキカタン": 2, "MOODYZ DIVA": 1, "SODSTAR": 1}


async def test_rerun_changes_nothing_and_removed_brand_only_drops_its_auto_rules(repo: Repository) -> None:
    await repo.upsert_metadata("MAX-1", studio="マックスエー")
    await repo.upsert_metadata("S1-1", studio="エスワン")
    r18 = FakeR18(MAKERS, LABELS)
    handler = _handler(repo, r18)
    first = await _run(handler)
    assert first.studio.rules_added >= 2
    manual = RuleEntry(action=FacetRuleAction.ALIAS, target_name="手动目标")
    async with repo._write_session() as session:
        session.add(
            FacetRule(kind=FacetKind.STUDIO, source_name="手动来源", action=manual.action, target_name="手动目标")
        )
        await session.commit()

    second = await _run(handler)
    for kind_result in (second.studio, second.publisher):
        assert kind_result.rules_added == kind_result.rules_changed == kind_result.rules_removed == 0
        assert kind_result.entities_renamed == kind_result.entities_merged == 0 and kind_result.changes == []

    r18.tables["derived_maker"] = [row for row in MAKERS if row[0] != 40046]  # r18dev 删了一个牌子
    third = await _run(handler)
    assert third.studio.rules_removed == 1 and third.studio.rules_added == 0
    rules = await _rules(repo, FacetKind.STUDIO)
    assert "マックスエー" not in rules and rules["エスワン"] == ("S1 NO.1 STYLE", "r18dev")
    assert rules["手动来源"] == ("手动目标", "manual")


async def test_dry_run_reports_without_writing(repo: Repository, tmp_path: Path) -> None:
    await repo.upsert_metadata("MAX-1", studio="マックスエー")
    await repo.upsert_metadata("MAX-2", studio="マックスエー")
    result = await _run(_handler(repo, FakeR18(MAKERS, LABELS), tmp_path), dry_run=True)
    assert result.dry_run and result.studio.rules_added >= 1
    assert result.studio.entities_renamed == 1 and result.studio.films_changed == 2
    assert [(c.old, c.new, c.films, c.action) for c in result.studio.changes] == [
        ("マックスエー", "Max A", 2, "rename")
    ]
    assert await _rules(repo, FacetKind.STUDIO) == {}
    assert await _names(repo, FacetKind.STUDIO) == {"マックスエー": 2}
    # 预演与真跑用同一份计算.
    real = await _run(_handler(repo, FakeR18(MAKERS, LABELS), tmp_path))
    assert real.studio.model_dump(exclude={"changes"}) == result.studio.model_dump(exclude={"changes"})
    assert real.studio.changes == result.studio.changes


async def test_no_nfo_sync_or_organize_tasks_are_submitted(repo: Repository, tmp_path: Path) -> None:
    await repo.upsert_metadata("MAX-1", studio="マックスエー")
    await repo.upsert_metadata("MAX-2", studio="Max A")
    await _run(_handler(repo, FakeR18(MAKERS, LABELS), tmp_path))
    async with repo._session() as session:
        assert (await session.exec(select(Task))).all() == []


async def test_backup_is_taken_before_changing_names(repo: Repository, tmp_path: Path) -> None:
    await repo.upsert_metadata("MAX-1", studio="マックスエー")
    await _run(_handler(repo, FakeR18(MAKERS, LABELS), tmp_path))
    assert list((tmp_path / "backups").glob("amane.db.pre-migrate-facet-names-*.bak"))


async def test_unconfigured_r18_does_nothing(repo: Repository) -> None:
    await repo.upsert_metadata("MAX-1", studio="マックスエー")
    result = await _run(_handler(repo, None))
    assert result.skipped == "r18_unavailable"
    assert await _rules(repo, FacetKind.STUDIO) == {}
    assert await _names(repo, FacetKind.STUDIO) == {"マックスエー": 1}


async def test_enabled_setting_gates_the_task(repo: Repository) -> None:
    await repo.upsert_metadata("MAX-1", studio="マックスエー")
    off = HotSettings.model_validate({"facet_names": {"enabled": False}})
    result = await _run(_handler(repo, FakeR18(MAKERS, LABELS), hot=off))
    assert result.skipped == "disabled"
    assert await _names(repo, FacetKind.STUDIO) == {"マックスエー": 1}

    on = HotSettings.model_validate({"facet_names": {"enabled": True}})
    result = await _run(_handler(repo, FakeR18(MAKERS, LABELS), hot=on))
    assert result.skipped is None
    assert await _names(repo, FacetKind.STUDIO) == {"Max A": 1}


async def test_studio_order_changes_display_name(repo: Repository) -> None:
    await repo.upsert_metadata("MAX-1", studio="Max A")
    default = _handler(repo, FakeR18(MAKERS, LABELS))
    await _run(default)
    assert (await _rules(repo, FacetKind.STUDIO))["マックスエー"] == ("Max A", "r18dev")

    hot = HotSettings.model_validate({"facet_names": {"studio_order": ["manual", "ja", "en"]}})
    await _run(_handler(repo, FakeR18(MAKERS, LABELS), hot=hot))
    assert (await _rules(repo, FacetKind.STUDIO))["Max A"] == ("マックスエー", "r18dev")
    assert "マックスエー" not in await _rules(repo, FacetKind.STUDIO)
    assert await _names(repo, FacetKind.STUDIO) == {"マックスエー": 1}


async def test_publisher_order_changes_display_name(repo: Repository) -> None:
    await repo.upsert_metadata("KI-1", publisher="みんなのキカタン")
    await _run(_handler(repo, FakeR18(MAKERS, LABELS)))
    assert await _names(repo, FacetKind.PUBLISHER) == {"みんなのキカタン": 1}

    hot = HotSettings.model_validate({"facet_names": {"publisher_order": ["manual", "en", "ja"]}})
    await _run(_handler(repo, FakeR18(MAKERS, LABELS), hot=hot))
    assert await _names(repo, FacetKind.PUBLISHER) == {"Everyone's Porn Star": 1}


async def test_manual_edit_takes_over_an_auto_rule(repo: Repository) -> None:
    await repo.upsert_metadata("MAX-1", studio="マックスエー")
    handler = _handler(repo, FakeR18(MAKERS, LABELS))
    await _run(handler)
    item = (await repo.list_facets(FacetKind.STUDIO, search="Max A"))[0][0]
    await repo.rename_facet(FacetKind.STUDIO, item.id, "Max-A")  # 人把显示名又改了
    rules = await _rules(repo, FacetKind.STUDIO)
    assert rules["Max A"] == ("Max-A", "manual")
    assert rules["マックスエー"][0] == "Max-A"  # 入边压缩


async def test_r18_import_followup_follows_setting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import AsyncMock

    from amane.config import R18Config
    from amane.crawlers.r18dev import RemoteMeta

    async def _run_import(self: Any, current_meta: Any = None) -> tuple[bool, str, RemoteMeta]:
        return True, "", RemoteMeta(filename="d.gz", size=1, etag="e", file_url="https://x/d.gz")

    monkeypatch.setattr("amane.handlers.r18_import.R18Importer.run", _run_import)

    class _Source:
        def __init__(self, hot: HotSettings) -> None:
            self._hot = hot

        def hot(self) -> HotSettings:
            return self._hot

    cfg = R18Config(dsn="postgresql://u@h/postgres", download_url="https://x/d.gz")
    on = R18ImportHandler(cfg, AsyncMock(), tmp_path, hot_source=cast(Any, _Source(HotSettings())))
    outcome = await on.handle(R18ImportPayload())
    assert [f.task_type for f in outcome.followups] == [TaskType.FACET_NAMES_SYNC]

    for change in ({"sync_after_r18_import": False}, {"enabled": False}):
        hot = HotSettings.model_validate({"facet_names": change})
        off = R18ImportHandler(cfg, AsyncMock(), tmp_path, hot_source=cast(Any, _Source(hot)))
        assert (await off.handle(R18ImportPayload(force=True))).followups == []
