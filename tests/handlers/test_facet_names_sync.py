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
from amane.db.models import FacetKind, FacetRule, FacetRuleAction, FacetRuleOrigin, Studio, Task, TaskType
from amane.handlers import FacetNamesSyncHandler, FacetNamesSyncPayload, R18ImportHandler, R18ImportPayload
from amane.handlers.facet_names_sync import unmapped_names
from amane.lineage import runtime as lineage_runtime
from amane.lineage.store import LineageStore
from amane.utils.name_key import match_key

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio

STUDIO_ORDER = [NameSource.MANUAL, NameSource.EN, NameSource.JA]
PUBLISHER_ORDER = [NameSource.MANUAL, NameSource.JA]


class _Rows:
    def __init__(self, rows: Sequence[Any]) -> None:
        self._rows = rows

    def all(self) -> Sequence[Any]:
        return self._rows

    def mappings(self) -> _Rows:
        return self


class _Session:
    def __init__(self, r18: FakeR18) -> None:
        self._r18 = r18

    async def execute(self, stmt: object, params: dict[str, Any] | None = None) -> _Rows:
        sql = str(stmt)
        self._r18.sql_log.append(sql)
        if "pg_database" in sql:  # 数据库指纹: 没设 db_oid 时查不到 (空结果)
            return _Rows([(self._r18.db_oid,)] if self._r18.db_oid is not None else [])
        if "SELECT DISTINCT maker_id, label_id" in sql:  # 泛称判定: 一条查询取全部 (片商, 厂牌) 对
            return _Rows(self._r18.brand_pairs())
        if "dvd_id IS NOT NULL" in sql:  # 孪生判定: 牌子下的 dvd_id 与片的标题 / 年份 / 片商
            return _Rows(self._r18.dvd_ids(sql, params or {}))
        if "derived_video" in sql:
            return _Rows(self._r18.find_videos(params or {}))
        table = "derived_maker" if "derived_maker" in sql else "derived_label"
        return _Rows(self._r18.tables[table])


class FakeR18:
    """``R18Database`` 的替身: 只有 ``session()``. 牌子表按表名返回 (id, name_ja, name_en); ``videos`` 是 derived_video 的行
    (dict, 列同 ``_VIDEO_COLS``), 按 ``find_video_rows`` 的条件 (dvd_id 或 content_id 候选) 过滤."""

    def __init__(
        self,
        makers: Sequence[tuple[int, str | None, str | None]],
        labels: Sequence[tuple[int, str | None, str | None]],
        videos: Sequence[dict[str, Any]] = (),
    ):
        self.tables = {"derived_maker": makers, "derived_label": labels}
        self.videos = list(videos)
        self.video_queries: list[str] = []
        self.sql_log: list[str] = []
        self.fail_videos = False
        self.db_oid: int | None = None

    def count_sql(self, marker: str) -> int:
        """查询日志里含 ``marker`` 的条数 (测缓存与查询次数用)."""
        return sum(1 for sql in self.sql_log if marker in sql)

    def brand_pairs(self) -> list[tuple[int, int]]:
        return sorted(
            {
                (int(r["maker_id"]), int(r["label_id"]))
                for r in self.videos
                if r.get("maker_id") is not None and r.get("label_id") is not None
            }
        )

    def dvd_ids(self, sql: str, params: dict[str, Any]) -> list[tuple[Any, ...]]:
        column = "maker_id" if "SELECT maker_id" in sql else "label_id"
        ids = set(params["ids"])
        return [
            (
                int(r[column]),
                str(r["dvd_id"]).upper(),
                r.get("title_ja"),
                r.get("release_date"),
                r.get("maker_id"),
            )
            for r in self.videos
            if r.get(column) in ids and r.get("dvd_id")
        ]

    def find_videos(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        if self.fail_videos:
            raise RuntimeError("r18dev 连接中断")
        number = str(params["number"])
        self.video_queries.append(number)
        cids = set(params["cids"])
        rows = [
            row
            for row in self.videos
            if str(row.get("dvd_id") or "").upper() == number.upper() or row["content_id"] in cids
        ]
        return sorted(rows, key=lambda r: (r.get("release_date") is None, r.get("release_date"), r["content_id"]))

    @asynccontextmanager
    async def session(self):
        yield _Session(self)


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
    # 名字对应多个牌子, 按片反查时这部片 r18dev 没有 (按片也没结论): 原因细分为 not_in_r18 (按片的情形见 test_facet_names_by_film).
    assert result.studio.unmapped_not_in_r18 == 1 and result.studio.unmapped_multiple == 0
    listed = await unmapped_names(repo, cast("R18Database", FakeR18(MAKERS, LABELS)), FacetKind.STUDIO, STUDIO_ORDER)
    assert listed == [("ダブり", 1, UnmappedReason.NOT_IN_R18)]


async def test_unknown_name_is_listed_without_match(repo: Repository) -> None:
    await repo.upsert_metadata("NEW-1", studio="どこにもない")
    listed = await unmapped_names(repo, cast("R18Database", FakeR18(MAKERS, LABELS)), FacetKind.STUDIO, STUDIO_ORDER)
    assert listed == [("どこにもない", 1, UnmappedReason.NOT_IN_R18)]  # 片 r18dev 没有: 按片反查细分的原因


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


async def test_backup_is_taken_before_rules_or_names_change(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await repo.upsert_metadata("MAX-1", studio="マックスエー")
    handler = _handler(repo, FakeR18(MAKERS, LABELS), tmp_path)
    seen: list[tuple[dict[str, tuple[str | None, str]], dict[str, int]]] = []
    real_backup = handler._backup

    async def spy() -> Path | bool | None:
        seen.append((await _rules(repo, FacetKind.STUDIO), await _names(repo, FacetKind.STUDIO)))
        return await real_backup()

    monkeypatch.setattr(handler, "_backup", spy)
    await _run(handler)
    # 备份发生时规则表是空的、名字还没改; 结束后两者都变了.
    assert seen == [({}, {"マックスエー": 1})]
    assert list((tmp_path / "backups" / "facet-names").glob("amane.db.pre-migrate-facet-names-*.bak"))
    assert (await _rules(repo, FacetKind.STUDIO))["マックスエー"] == ("Max A", "r18dev")
    assert await _names(repo, FacetKind.STUDIO) == {"Max A": 1}


async def test_backup_failure_leaves_rules_and_names_untouched(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await repo.upsert_metadata("MAX-1", studio="マックスエー")
    handler = _handler(repo, FakeR18(MAKERS, LABELS), tmp_path)

    async def failing() -> bool:
        return False

    monkeypatch.setattr(handler, "_backup", failing)
    outcome = await handler.handle(FacetNamesSyncPayload())
    assert not outcome.success and "备份" in (outcome.error or "")
    # r2 小问题 1: 结果里带上原因, 且规则一条也没写 (增改删数为 0).
    assert outcome.result is not None and len(outcome.result.refused) == 1 and "备份" in outcome.result.refused[0]
    assert outcome.result.studio.rules_added == 0
    assert await _rules(repo, FacetKind.STUDIO) == {}
    assert await _rules(repo, FacetKind.PUBLISHER) == {}
    assert await _names(repo, FacetKind.STUDIO) == {"マックスエー": 1}
    # 之后新刮的片也不会掉进一半生效的规则: 仍是日文名, 没有「两个名字」.
    created = await repo.upsert_metadata("MAX-2", studio="マックスエー")
    assert created.studio == "マックスエー"


async def test_backups_of_the_sync_rotate_apart_from_other_backups(repo: Repository, tmp_path: Path) -> None:
    other = tmp_path / "backups"
    other.mkdir()
    for index in range(5):
        (other / f"amane.db.pre-migrate-orphans-2026010{index}T000000Z.bak").write_bytes(b"x")
    await repo.upsert_metadata("MAX-1", studio="マックスエー")
    await _run(_handler(repo, FakeR18(MAKERS, LABELS), tmp_path))
    # 同步的备份在子目录里; (fork) 做备份本身不删别处的备份, 清理归 backup_retention.
    assert len(list(other.glob("amane.db.pre-migrate-orphans-*.bak"))) == 5
    assert len(list((other / "facet-names").glob("*.bak"))) == 1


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

    meta = RemoteMeta(filename="d.gz", size=1, etag="e", file_url="https://x/d.gz")

    async def _run_import(self: Any, current_meta: Any = None, **_: Any) -> tuple[bool, str, RemoteMeta]:
        return True, "", meta

    monkeypatch.setattr("amane.handlers.r18_import.R18Importer.run", _run_import)
    monkeypatch.setattr("amane.handlers.r18_import.R18Importer.fetch_remote_meta", AsyncMock(return_value=meta))
    monkeypatch.setattr("amane.handlers.r18_import.R18Importer.read_meta", AsyncMock(return_value=None))

    class _Source:
        def __init__(self, hot: HotSettings) -> None:
            self._hot = hot

        def hot(self) -> HotSettings:
            return self._hot

    cfg = R18Config(dsn="postgresql://u@h/postgres", download_url="https://x/d.gz")
    on = R18ImportHandler(cfg, AsyncMock(), tmp_path, hot_source=cast(Any, _Source(HotSettings())))
    outcome = await on.handle(R18ImportPayload(import_now=True))
    assert [f.task_type for f in outcome.followups] == [TaskType.FACET_NAMES_SYNC]
    assert outcome.followups[0].payload["dry_run"] is True  # (fork) 只出清单, 不写库

    for change in ({"sync_after_r18_import": False}, {"enabled": False}):
        hot = HotSettings.model_validate({"facet_names": change})
        off = R18ImportHandler(cfg, AsyncMock(), tmp_path, hot_source=cast(Any, _Source(hot)))
        assert (await off.handle(R18ImportPayload(force=True))).followups == []


# --- 审核修补 (r1) ---


async def _seed_unaligned(repo: Repository, monkeypatch: pytest.MonkeyPatch, *films: tuple[str, str]) -> None:
    """写入 (番号, 片商) 但不按比对键归到已有实体: 造出库里早就并存的同键写法."""
    from amane.db.repos import facet_helpers

    async def _noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    with monkeypatch.context() as patch:
        patch.setattr(facet_helpers, "align_facets_to_existing", _noop)
        for number, studio in films:
            await repo.upsert_metadata(number, studio=studio)


async def test_same_key_variants_already_in_the_library_join_the_display_name(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M2(b): 库里早就并存的同键写法 (エスワン / エス・ワン) 同步后并成显示名, 并为该原文写 r18dev 规则; 重跑零变化."""
    assert match_key("エス・ワン") == match_key("エスワン") == match_key("エス ワン")
    await _seed_unaligned(repo, monkeypatch, ("S1-1", "エスワン"), ("S1-2", "エスワン"), ("S1-3", "エス・ワン"))
    assert await _names(repo, FacetKind.STUDIO) == {"エスワン": 2, "エス・ワン": 1}
    handler = _handler(repo, FakeR18(MAKERS, LABELS))
    first = await _run(handler)
    assert await _names(repo, FacetKind.STUDIO) == {"S1 NO.1 STYLE": 3}
    rules = await _rules(repo, FacetKind.STUDIO)
    assert rules["エス・ワン"] == ("S1 NO.1 STYLE", "r18dev") and rules["エスワン"] == ("S1 NO.1 STYLE", "r18dev")
    assert first.studio.entities_renamed == 1 and first.studio.entities_merged == 1
    assert first.studio.unmapped == 0  # 同键且只属于一个牌子的写法算认得

    second = await _run(handler)  # 实体没了, 规则靠「已有自动规则的来源名」保留: 不删, 不变
    part = second.studio
    assert part.rules_added == part.rules_changed == part.rules_removed == 0 and part.changes == []
    assert (await _rules(repo, FacetKind.STUDIO))["エス・ワン"] == ("S1 NO.1 STYLE", "r18dev")


async def test_same_key_variant_scraped_after_the_sync_lands_on_the_display_name(repo: Repository) -> None:
    """M2(a): 日文实体改名后, 同键的其他写法 (库里没有、规则里也没有这个原文) 靠比对键找到自动规则的目标."""
    await repo.upsert_metadata("S1-1", studio="エスワン")
    before = await repo.upsert_metadata("S1-0", studio="エス・ワン")  # 同步前: 归到已有的同键实体
    assert before.studio == "エスワン"
    await _run(_handler(repo, FakeR18(MAKERS, LABELS)))
    assert await _names(repo, FacetKind.STUDIO) == {"S1 NO.1 STYLE": 2}
    rules = await _rules(repo, FacetKind.STUDIO)
    assert "エス ワン" not in rules  # 没见过的写法
    created = await repo.upsert_metadata("S1-2", studio="エス ワン")
    assert created.studio == "S1 NO.1 STYLE"
    assert await _names(repo, FacetKind.STUDIO) == {"S1 NO.1 STYLE": 3}


@pytest.mark.parametrize(
    ("with_manual", "expected"),
    [
        # (fork) 同键的手动别名按比对键套用 (db/repos/manual_rules.py), 在按键找自动规则之前
        (True, "T1"),
        # 按键找自动规则只认目标唯一的行: 两条自动规则目标不同 (T2 / T3), 不用
        (False, "エス-ワン"),
    ],
)
async def test_same_key_lookup_ignores_ambiguous_targets(repo: Repository, with_manual: bool, expected: str) -> None:
    """按键找规则只认 origin=r18dev 且目标唯一的行; 手动别名另按比对键先套."""
    rows = [("エス・ワン", "T2", FacetRuleOrigin.R18DEV), ("エス ワン", "T3", FacetRuleOrigin.R18DEV)]
    if with_manual:
        rows.append(("エスワン", "T1", FacetRuleOrigin.MANUAL))
    async with repo._write_session() as session:
        for name, target, origin in rows:
            session.add(
                FacetRule(
                    kind=FacetKind.STUDIO,
                    source_name=name,
                    action=FacetRuleAction.ALIAS,
                    target_name=target,
                    origin=origin,
                    source_key=match_key(name) if origin is FacetRuleOrigin.R18DEV else None,
                )
            )
        await session.commit()
    created = await repo.upsert_metadata("X-1", studio="エス-ワン")
    assert created.studio == expected


async def test_rename_collision_with_a_concurrently_created_entity_becomes_a_merge(
    repo: Repository, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """M3: 备份期间刮削新建了显示名的实体: 按现在的实体表重算, 并入而不是改名失败后静默跳过."""
    await repo.upsert_metadata("MAX-1", studio="マックスエー")
    handler = _handler(repo, FakeR18(MAKERS, LABELS), tmp_path)
    real_backup = handler._backup

    async def backup_with_scrape() -> Path | bool | None:
        await repo.upsert_metadata("MAX-9", studio="Max A")  # 刮出来的片
        return await real_backup()

    monkeypatch.setattr(handler, "_backup", backup_with_scrape)
    result = await _run(handler)
    assert await _names(repo, FacetKind.STUDIO) == {"Max A": 2}
    assert result.studio.entities_merged == 1 and result.studio.entities_renamed == 0
    assert result.studio.rejected == 0 and result.studio.still_multiple == []


async def test_rename_collision_after_the_fresh_read_falls_back_to_merge(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M3: 重读实体之后、改名之前显示名又被占用 (改名抛 ValueError): 按显示名重新取实体并入."""
    await repo.upsert_metadata("MAX-1", studio="マックスエー")
    handler = _handler(repo, FakeR18(MAKERS, LABELS))
    real_rename = handler._rename
    injected: list[bool] = []

    async def rename_after_scrape(kind: FacetKind, entity_id: int, target: str) -> None:
        if not injected:
            injected.append(True)
            await repo.upsert_metadata("MAX-9", studio="Max A")
        await real_rename(kind, entity_id, target)

    monkeypatch.setattr(handler, "_rename", rename_after_scrape)
    result = await _run(handler)
    assert await _names(repo, FacetKind.STUDIO) == {"Max A": 2}
    assert [(c.old, c.action) for c in result.studio.changes] == [("マックスエー", "merge")]


async def test_rejected_change_fails_the_task_and_is_listed(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    """M3: 被拒绝的改名 / 并入要计数, 任务标为失败; 自检列出同一显示名在库里仍有多个名字的牌子."""
    await repo.upsert_metadata("MAX-1", studio="マックスエー")
    await repo.upsert_metadata("MAX-2", studio="Max A")
    handler = _handler(repo, FakeR18(MAKERS, LABELS))

    async def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise ValueError("来源实体已不存在")

    monkeypatch.setattr(handler, "_merge", refuse)
    outcome = await handler.handle(FacetNamesSyncPayload())
    assert not outcome.success and "没能改名或并入" in (outcome.error or "")
    assert outcome.result is not None
    studio = outcome.result.studio
    assert studio.rejected == 1 and studio.rejected_items[0].old == "マックスエー"
    assert [(m.display, m.names) for m in studio.still_multiple] == [("Max A", ["Max A", "マックスエー"])]
    assert await _names(repo, FacetKind.STUDIO) == {"マックスエー": 1, "Max A": 1}


async def test_each_change_has_its_own_lineage_scope(
    repo: Repository, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """S4: 后面的并入失败时, 前面已提交的改名仍有第二层记录."""
    lineage = LineageStore(tmp_path / "lineage.db")
    lineage_runtime.set_store(lineage)
    try:
        await _seed_unaligned(repo, monkeypatch, ("S1-1", "エスワン"), ("S1-2", "エスワン"), ("S1-3", "エス・ワン"))
        handler = _handler(repo, FakeR18(MAKERS, LABELS))

        async def refuse(*_args: Any, **_kwargs: Any) -> None:
            raise ValueError("来源实体已不存在")

        monkeypatch.setattr(handler, "_merge", refuse)
        outcome = await handler.handle(FacetNamesSyncPayload())
        assert not outcome.success
        rows = await lineage.rows("field_values", {"number": "S1-1", "field": "studio"})
        assert [(r["origin"], r["value"], r["before_value"]) for r in rows] == [
            ("facet_names", '"S1 NO.1 STYLE"', '"エスワン"')
        ]
    finally:
        lineage_runtime.set_store(None)
        await lineage.close()


async def test_lineage_records_before_and_after_for_renamed_films(repo: Repository, tmp_path: Path) -> None:
    lineage = LineageStore(tmp_path / "lineage.db")
    lineage_runtime.set_store(lineage)
    try:
        await repo.upsert_metadata("MAX-1", studio="マックスエー")
        await repo.upsert_metadata("MAX-2", studio="Max A")
        await _run(_handler(repo, FakeR18(MAKERS, LABELS)))
        [row] = await lineage.rows("field_values", {"number": "MAX-1", "field": "studio"})
        assert (row["origin"], row["decided_by"], row["value"], row["before_value"]) == (
            "facet_names",
            "system",
            '"Max A"',
            '"マックスエー"',
        )
    finally:
        lineage_runtime.set_store(None)
        await lineage.close()


async def _add_manual_alias(repo: Repository, kind: FacetKind, source: str, target: str) -> None:
    async with repo._write_session() as session:
        session.add(FacetRule(kind=kind, source_name=source, action=FacetRuleAction.ALIAS, target_name=target))
        await session.commit()


async def test_manual_display_owned_by_another_brand_is_not_merged(repo: Repository) -> None:
    """M4: 旧的错并规则「Max A → S1 NO.1 STYLE」(手动) 不能让マックスエー被并过去; 已有的自动规则行原样保留, 列为 manual_conflict."""
    await _add_manual_alias(repo, FacetKind.STUDIO, "Max A", "S1 NO.1 STYLE")
    await repo.replace_auto_rules(
        FacetKind.STUDIO, {"マックスエー": ("Old Target", {"table": "derived_maker", "ids": [40046]})}
    )
    await repo.upsert_metadata("MAX-1", studio="Max A")  # 手动规则把它放到 S1 NO.1 STYLE
    await repo.upsert_metadata("MAX-2", studio="マックスエー")  # 已有的自动规则把它放到 Old Target
    await repo.upsert_metadata("S1-1", studio="S1 NO.1 STYLE")
    result = await _run(_handler(repo, FakeR18(MAKERS, LABELS)))
    rules = await _rules(repo, FacetKind.STUDIO)
    assert rules["マックスエー"] == ("Old Target", "r18dev")  # 原样保留, 不新写 S1 NO.1 STYLE, 也没有被并过去
    assert await _names(repo, FacetKind.STUDIO) == {"Old Target": 1, "S1 NO.1 STYLE": 2}
    assert result.studio.entities_merged == 0
    assert [(m.display, m.conflict) for m in result.studio.manual_display] == [("S1 NO.1 STYLE", True)]
    listed = await unmapped_names(repo, cast("R18Database", FakeR18(MAKERS, LABELS)), FacetKind.STUDIO, STUDIO_ORDER)
    assert listed == [("Old Target", 1, UnmappedReason.NOT_IN_R18)]  # 清单按库里在用的名字列; 旧规则的假目标自然认不得


async def test_manual_conflict_is_listed_and_nothing_is_written_for_the_brand(repo: Repository) -> None:
    """M4: 没有已有规则时也一样: 不写规则、不并入, 原名列进未映射 (原因 manual_conflict)."""
    await _add_manual_alias(repo, FacetKind.STUDIO, "Max A", "S1 NO.1 STYLE")
    await repo.upsert_metadata("MAX-2", studio="マックスエー")
    await repo.upsert_metadata("S1-1", studio="S1 NO.1 STYLE")
    result = await _run(_handler(repo, FakeR18(MAKERS, LABELS)))
    assert "マックスエー" not in await _rules(repo, FacetKind.STUDIO)
    assert await _names(repo, FacetKind.STUDIO) == {"マックスエー": 1, "S1 NO.1 STYLE": 1}
    assert result.studio.unmapped_manual_conflict == 1
    listed = await unmapped_names(repo, cast("R18Database", FakeR18(MAKERS, LABELS)), FacetKind.STUDIO, STUDIO_ORDER)
    assert listed == [("マックスエー", 1, UnmappedReason.MANUAL_CONFLICT)]


async def test_dry_run_lists_brands_whose_display_name_is_manual(repo: Repository) -> None:
    """S8: 预演里列出显示名来自手动规则的牌子, 真跑前给用户看."""
    await repo.upsert_metadata("MAX-1", studio="Max A")
    item = (await repo.list_facets(FacetKind.STUDIO, search="Max A"))[0][0]
    await repo.rename_facet(FacetKind.STUDIO, item.id, "麦克斯A")
    result = await _run(_handler(repo, FakeR18(MAKERS, LABELS)), dry_run=True)
    assert [(m.names, m.display, m.conflict) for m in result.studio.manual_display] == [
        (["マックスエー", "Max A"], "麦克斯A", False)
    ]
    assert result.studio.manual_display_total == 1


async def test_manual_display_names_are_not_listed_as_unmapped(repo: Repository) -> None:
    """S2: 手动加的显示名 (中文) 不会被列成「r18dev 里没有」."""
    await repo.upsert_metadata("MAX-1", studio="Max A")
    item = (await repo.list_facets(FacetKind.STUDIO, search="Max A"))[0][0]
    await repo.rename_facet(FacetKind.STUDIO, item.id, "麦克斯A")
    await _run(_handler(repo, FakeR18(MAKERS, LABELS)))
    assert await _names(repo, FacetKind.STUDIO) == {"麦克斯A": 1}
    listed = await unmapped_names(repo, cast("R18Database", FakeR18(MAKERS, LABELS)), FacetKind.STUDIO, STUDIO_ORDER)
    assert listed == []


async def test_empty_r18_table_refuses_to_delete_rules(repo: Repository) -> None:
    """S1: r18dev 读到 0 行时拒绝删除自动规则: 真跑任务失败、规则表不变; 预演同样显示原因."""
    await repo.upsert_metadata("MAX-1", studio="マックスエー")
    r18 = FakeR18(MAKERS, LABELS)
    handler = _handler(repo, r18)
    await _run(handler)
    before = await _rules(repo, FacetKind.STUDIO)
    assert before["マックスエー"] == ("Max A", "r18dev")

    r18.tables["derived_maker"] = []
    preview = await _run(handler, dry_run=True)
    assert preview.dry_run and len(preview.refused) == 1 and "0 行" in preview.refused[0]
    outcome = await handler.handle(FacetNamesSyncPayload())
    assert not outcome.success and "0 行" in (outcome.error or "")
    assert await _rules(repo, FacetKind.STUDIO) == before
    created = await repo.upsert_metadata("MAX-2", studio="マックスエー")
    assert created.studio == "Max A"  # 规则还在, 不会回到日文名


async def test_large_rule_removal_is_refused(repo: Repository) -> None:
    """S1: 要删的自动规则超过 20% 且超过 50 条时拒绝; 删得少就照常删."""
    makers = [(1000 + i, f"メーカー{i}", f"Maker {i}") for i in range(120)]
    r18 = FakeR18(makers, [])
    handler = _handler(repo, r18)
    first = await _run(handler)
    assert first.studio.rules_added == 120
    r18.tables["derived_maker"] = makers[:50]  # 删 70 条 (58%)
    outcome = await handler.handle(FacetNamesSyncPayload())
    assert not outcome.success and outcome.result is not None and outcome.result.refused
    # r2 小问题 2: 拒绝时没写任何规则, 结果里的增改删数不能显示计划数.
    assert outcome.result.studio.rules_removed == 0 and outcome.result.studio.rules_added == 0
    assert len(await repo.list_auto_rules(FacetKind.STUDIO)) == 120
    r18.tables["derived_maker"] = makers[:115]  # 删 5 条: 不够 50 条, 照常
    ok = await _run(handler)
    assert ok.studio.rules_removed == 5 and ok.refused == []


async def test_removed_rules_whose_target_entity_still_exists_are_listed(repo: Repository) -> None:
    """S1: 被删规则的目标在库里仍有实体 (删规则不会把名字改回去): 列在结果里."""
    await repo.upsert_metadata("MAX-1", studio="マックスエー")
    await repo.upsert_metadata("MAX-2", studio="マックスエー")
    r18 = FakeR18(MAKERS, LABELS)
    handler = _handler(repo, r18)
    await _run(handler)
    r18.tables["derived_maker"] = [row for row in MAKERS if row[0] != 40046]
    result = await _run(handler)
    assert [(r.source, r.target, r.films) for r in result.studio.removed_targets_in_use] == [
        ("マックスエー", "Max A", 2)
    ]
    assert await _names(repo, FacetKind.STUDIO) == {"Max A": 2}


async def test_exclude_setting_keeps_names_and_drops_the_existing_auto_rule(repo: Repository) -> None:
    """S3: 排除名单里的原文不写自动规则、不改名不并入; 已有的自动规则被删, 库里已改的名字不改回."""
    await repo.upsert_metadata("MAX-1", studio="マックスエー")
    await repo.upsert_metadata("KI-1", publisher="Everyone's Porn Star")
    await _run(_handler(repo, FakeR18(MAKERS, LABELS)))
    assert (await _rules(repo, FacetKind.STUDIO))["マックスエー"] == ("Max A", "r18dev")
    assert (await _rules(repo, FacetKind.PUBLISHER))["Everyone's Porn Star"][1] == "r18dev"

    hot = HotSettings.model_validate(
        {"facet_names": {"exclude": {"studio": ["マックスエー"], "publisher": ["Everyone's Porn Star"]}}}
    )
    handler = _handler(repo, FakeR18(MAKERS, LABELS), hot=hot)
    await _run(handler)
    assert "マックスエー" not in await _rules(repo, FacetKind.STUDIO)
    assert "Everyone's Porn Star" not in await _rules(repo, FacetKind.PUBLISHER)
    assert await _names(repo, FacetKind.STUDIO) == {"Max A": 1}  # 不改回

    await repo.upsert_metadata("MAX-2", studio="マックスエー")  # 排除后新刮的片保持原名
    await repo.upsert_metadata("KI-2", publisher="Everyone's Porn Star")
    result = await _run(handler)
    assert await _names(repo, FacetKind.STUDIO) == {"Max A": 1, "マックスエー": 1}
    assert await _names(repo, FacetKind.PUBLISHER) == {"みんなのキカタン": 1, "Everyone's Porn Star": 1}
    assert result.studio.entities_merged == 0 and result.publisher.entities_merged == 0


# --- 审核修补 (r2) ---


async def test_manual_display_with_its_own_manual_rule_keeps_the_existing_auto_row(repo: Repository) -> None:
    """B1 (探针 P1): studio_order 去掉 manual, 人在界面上把显示名改名后再同步, 压缩过的自动行要保留, 新刮的旧名落到人定的名字."""
    hot = HotSettings.model_validate({"facet_names": {"studio_order": ["en", "ja"]}})
    handler = _handler(repo, FakeR18(MAKERS, LABELS), hot=hot)
    await repo.upsert_metadata("MAX-1", studio="マックスエー")
    await _run(handler)
    assert (await _rules(repo, FacetKind.STUDIO))["マックスエー"] == ("Max A", "r18dev")
    item = (await repo.list_facets(FacetKind.STUDIO, search="Max A"))[0][0]
    await repo.rename_facet(FacetKind.STUDIO, item.id, "麦克斯A")
    assert (await _rules(repo, FacetKind.STUDIO))["マックスエー"] == ("麦克斯A", "r18dev")  # 入边压缩

    await _run(handler)
    assert (await _rules(repo, FacetKind.STUDIO))["マックスエー"] == ("麦克斯A", "r18dev")  # 没被删
    created = await repo.upsert_metadata("MAX-2", studio="マックスエー")
    assert created.studio == "麦克斯A"
    assert await _names(repo, FacetKind.STUDIO) == {"麦克斯A": 2}


async def test_orphan_same_key_entity_joins_the_display_name(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    """B2 (探针 P2): 没有影片的同键写法实体 (孤儿) 也并入显示名, 之后新刮的这个写法落到显示名上."""
    await repo.upsert_metadata("S1-1", studio="エスワン")
    async with repo._write_session() as session:
        session.add(Studio(name="エス・ワン"))
        await session.commit()
    assert "エス・ワン" not in await _names(repo, FacetKind.STUDIO)  # 没有影片用它
    handler = _handler(repo, FakeR18(MAKERS, LABELS))
    result = await _run(handler)
    assert "エス・ワン" not in await repo.scalar_entity_counts(FacetKind.STUDIO)
    assert result.studio.still_multiple == []
    created = await repo.upsert_metadata("S1-2", studio="エス・ワン")
    assert created.studio == "S1 NO.1 STYLE"
    assert await _names(repo, FacetKind.STUDIO) == {"S1 NO.1 STYLE": 2}


async def test_exclude_applies_to_names_with_the_same_key(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    """B3 (探针 P5): 排除「マックスエー」后, 同键写法「マックス・エー」的规则也删掉, 两个写法新刮的片都保持原样."""
    await _seed_unaligned(repo, monkeypatch, ("MAX-1", "マックスエー"), ("MAX-2", "マックス・エー"))
    await _run(_handler(repo, FakeR18(MAKERS, LABELS)))
    rules = await _rules(repo, FacetKind.STUDIO)
    assert rules["マックスエー"][0] == rules["マックス・エー"][0] == "Max A"

    hot = HotSettings.model_validate({"facet_names": {"exclude": {"studio": ["マックスエー"]}}})
    result = await _run(_handler(repo, FakeR18(MAKERS, LABELS), hot=hot))
    assert not {"マックスエー", "マックス・エー"} & set(await _rules(repo, FacetKind.STUDIO))
    assert result.studio.rules_removed == 2
    assert (await repo.upsert_metadata("MAX-3", studio="マックスエー")).studio == "マックスエー"
    # 同键实体已存在时归到它 (既有行为), 总之不会被改成显示名
    assert (await repo.upsert_metadata("MAX-4", studio="マックス・エー")).studio == "マックスエー"
    assert "Max A" in await _names(repo, FacetKind.STUDIO) and len(await _names(repo, FacetKind.STUDIO)) == 2


async def test_excluding_a_variant_keeps_the_main_name_as_is_too(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B3 (探针 P3): 只排除同键写法「エス・ワン」时, 主名「エスワン」也不写规则, 新刮的「エス・ワン」不会被改成显示名."""
    await repo.upsert_metadata("S1-1", studio="エスワン")
    hot = HotSettings.model_validate({"facet_names": {"exclude": {"studio": ["エス・ワン"]}}})
    await _run(_handler(repo, FakeR18(MAKERS, LABELS), hot=hot))
    rules = await _rules(repo, FacetKind.STUDIO)
    assert "エスワン" not in rules and "エス・ワン" not in rules
    assert await _names(repo, FacetKind.STUDIO) == {"エスワン": 1}
    assert (await repo.upsert_metadata("S1-2", studio="エス・ワン")).studio == "エスワン"  # 同键实体还在, 归到它


async def test_dry_run_logs_each_planned_change(repo: Repository) -> None:
    """r2 小问题 3: 预演也逐条记 info, 「全量见任务日志」才成立."""
    from structlog.testing import capture_logs

    await repo.upsert_metadata("MAX-1", studio="マックスエー")
    with capture_logs() as logs:
        await _run(_handler(repo, FakeR18(MAKERS, LABELS)), dry_run=True)
    planned = [e for e in logs if "planned change" in e["event"]]
    assert [(e["old"], e["new"], e["action"]) for e in planned] == [("マックスエー", "Max A", "rename")]
    assert await _names(repo, FacetKind.STUDIO) == {"マックスエー": 1}


async def test_unchanged_auto_rule_rows_get_their_source_key_refreshed(repo: Repository) -> None:
    """r2 小问题 5: 没变的自动规则行也补齐 / 刷新比对键 (比对键算法改过之后旧行不会被刮削侧的按键回退找到)."""
    desired = {"エスワン": ("S1 NO.1 STYLE", {"table": "derived_maker", "ids": [300]})}
    await repo.replace_auto_rules(FacetKind.STUDIO, desired)
    async with repo._write_session() as session:
        row = (await session.exec(select(FacetRule).where(col(FacetRule.source_name) == "エスワン"))).one()
        row.source_key = "stale"
        session.add(row)
        await session.commit()
    diff = await repo.replace_auto_rules(FacetKind.STUDIO, desired)
    assert diff.total == 0
    async with repo._session() as session:
        row = (await session.exec(select(FacetRule).where(col(FacetRule.source_name) == "エスワン"))).one()
    assert row.source_key == match_key("エスワン")


async def test_scrape_probes_the_entity_table_once_when_the_name_exists(repo: Repository) -> None:
    """r2 小问题 6: 同名实体已存在 (常见情况) 时, 刮削侧只探一次实体表, 不再为按键回退重复查同名."""
    from sqlalchemy import event

    await repo.upsert_metadata("S1-1", studio="エスワン")
    statements: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        statements.append(statement)

    sync_engine = repo._engine.sync_engine
    event.listen(sync_engine, "before_cursor_execute", record)
    try:
        await repo.upsert_metadata("S1-2", studio="エスワン")
    finally:
        event.remove(sync_engine, "before_cursor_execute", record)
    probes = [s for s in statements if "FROM studios" in s and "studios.name = " in s and "LIMIT" in s]
    assert len(probes) == 1, probes
