"""Q177 (PR 180 之后的改进): 快照编号和现查编号不一致提示重刮 (S6)、撤回补回被删的兄弟结论 (S7)、规则牌子可能有误 (suspect)、
逐片结论只读列表接口、逐片结论复核认排除名单、``film_raw_spellings`` 只取有效快照. r18dev 一律假数据."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from sqlmodel import col, select

from amane.config import HotSettings
from amane.db.models import FacetFilmRule, FacetFilmRuleRemoval, FacetKind
from amane.db.repo_types import WriteMode
from tests.handlers.test_facet_names_by_film import MAKERS as BF_MAKERS
from tests.handlers.test_facet_names_by_film import _film, _set_raw, video
from tests.handlers.test_facet_names_q167 import LABELS  # 20 縛激/SHIGEKI, 21 職業女子
from tests.handlers.test_facet_names_revert import _task, lineage  # noqa: F401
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


async def _film_rule_map(repo: Repository, metadata_id: int) -> dict[str, str]:
    async with repo._session() as session:
        rows = (await session.exec(select(FacetFilmRule).where(col(FacetFilmRule.metadata_id) == metadata_id))).all()
    return {r.source_name: r.target_name for r in rows}


async def _removals(repo: Repository) -> list[FacetFilmRuleRemoval]:
    async with repo._session() as session:
        return list((await session.exec(select(FacetFilmRuleRemoval))).all())


# --- 1. 快照编号和现查编号不一致 (r3 S6) ---

OWN_RAW: dict[str, dict[str, object]] = {
    "javlibrary": {"publisher": "SHIGEKI"},
    "r18dev:jp": {"publisher": "縛激", "label_id": 20},
}


async def test_snapshot_brand_id_differing_from_the_live_one_is_listed_and_nothing_flips(
    repo: Repository, tmp_path: Path
) -> None:
    """r18dev 数据包更新后 SGKI-001 的牌子由 20 换成 21, 片还没重刮 (快照里还是 20): 同步 (预演与真跑) 都列出这部片提示重刮;
    名字与规则按快照里的编号 (与刮削核对一致) 不跟着现查的变; 连续两轮, 第二轮 0 变化, 两轮都列出; 重刮之后不再列、片按新编号改."""
    for i in range(1, 4):
        assert await _pub(repo, f"SGKI-00{i}", "SHIGEKI", OWN_RAW, "javlibrary") == "SHIGEKI"
    r18 = FakeR18([], LABELS, [video(f"SGKI-00{i}", label=20) for i in range(1, 4)])
    handler = _handler(repo, r18, tmp_path)
    first = await _run(handler)
    assert await _names(repo, FacetKind.PUBLISHER) == {"縛激": 3}
    assert first.publisher.snapshot_mismatches == []

    for row in r18.videos:  # 数据包换了号
        if row["dvd_id"] == "SGKI-001":
            row["label_id"] = 21

    preview = await _run(handler, dry_run=True)
    assert preview.publisher.film_changes == 0 and preview.publisher.films_changed == 0
    [item] = preview.publisher.snapshot_mismatches
    assert (item.number, item.snapshot_id, item.snapshot_brand, item.live_id, item.live_brand) == (
        "SGKI-001",
        20,
        "縛激",
        21,
        "職業女子",
    )
    assert preview.publisher.snapshot_mismatches_total == 1 and preview.studio.snapshot_mismatches == []

    rules_before = await _rules(repo, FacetKind.PUBLISHER)
    for _round in range(2):
        result = await _run(handler)
        part = result.publisher
        assert [m.number for m in part.snapshot_mismatches] == ["SGKI-001"]  # 两轮都列出
        assert part.rules_added == part.rules_changed == part.rules_removed == 0
        assert part.film_changes == 0 and part.films_changed == 0 and part.entities_renamed + part.entities_merged == 0
        assert await _names(repo, FacetKind.PUBLISHER) == {"縛激": 3}
        assert await _rules(repo, FacetKind.PUBLISHER) == rules_before

    # 重刮: 快照带上新编号, 不再提示, 同步按新编号处理.
    new_raw: dict[str, dict[str, object]] = {
        "javlibrary": {"publisher": "SHIGEKI"},
        "r18dev:jp": {"publisher": "職業女子", "label_id": 21},
    }
    assert await _pub(repo, "SGKI-001", "SHIGEKI", new_raw, "javlibrary") == "SHIGEKI"  # 刮削核对: 别家的片不套规则
    after = await _run(handler)
    assert after.publisher.snapshot_mismatches == [] and after.publisher.snapshot_mismatches_total == 0
    assert await _names(repo, FacetKind.PUBLISHER) == {"縛激": 2, "職業女子": 1}


async def test_snapshot_ids_of_films_taken_from_dmm_or_r18dev_are_not_checked(repo: Repository, tmp_path: Path) -> None:
    """取值站是 dmm / r18dev 的片, 刮削照常套规则、不按编号核对, 同步也不列 (和刮削同一口径)."""
    raw: dict[str, dict[str, object]] = {
        "dmm": {"publisher": "縛激"},
        "r18dev:jp": {"publisher": "縛激", "label_id": 20},
    }
    for i in range(1, 4):
        await _pub(repo, f"SGKI-00{i}", "縛激", raw, "dmm")
    r18 = FakeR18([], LABELS, [video(f"SGKI-00{i}", label=21) for i in range(1, 4)])
    result = await _run(_handler(repo, r18, tmp_path), dry_run=True)
    assert result.publisher.snapshot_mismatches == []


async def test_repo_snapshot_brand_ids_only_reads_live_r18dev_snapshots(repo: Repository) -> None:
    stale: dict[str, dict[str, object]] = {"r18dev": {"label_id": 20, "_stale": "2020-01-01"}}
    held: dict[str, dict[str, object]] = {"r18dev": {"label_id": 21, "_identity": {"state": "held"}}}
    await _pub(repo, "AAA-001", "x", {"javlibrary": {"publisher": "x"}, "r18dev:jp": {"label_id": 20}}, "javlibrary")
    await _pub(repo, "AAA-002", "x", {"javlibrary": {"publisher": "x"}, **stale}, "javlibrary")
    await _pub(repo, "AAA-003", "x", {"javlibrary": {"publisher": "x"}, **held}, "javlibrary")
    await _pub(repo, "AAA-004", "x", {"javlibrary": {"publisher": "x"}, "r18dev": {"label_id": 22}}, "r18dev")
    assert [(ref.number, brand) for ref, brand in await repo.r18_snapshot_brand_ids(FacetKind.PUBLISHER)] == [
        ("AAA-001", 20)
    ]


# --- 2. 撤回补回被删的兄弟结论 (r3 S7) ---


async def _setup_siblings(repo: Repository, tmp_path: Path) -> tuple[Any, FakeR18, int]:
    """PRED-008 (r18dev 说属于職業女子 21) 带两个写法 SHIGEKI / 縛激, 同步 1 写下两条逐片结论 (都改成職業女子). 返回 (handler, r18, PRED-008 的 id)."""
    for i in range(1, 4):
        await _pub(repo, f"SGKI-00{i}", "SHIGEKI", {"javlibrary": {"publisher": "SHIGEKI"}}, "javlibrary")
    r18 = FakeR18([], LABELS, [video(f"SGKI-00{i}", label=20) for i in range(1, 4)] + [video("PRED-008", label=21)])
    handler = _handler(repo, r18, tmp_path)
    await _task(repo, handler)
    raw: dict[str, dict[str, object]] = {"local_nfo": {"publisher": "SHIGEKI"}, "javlibrary": {"publisher": "縛激"}}
    pred = await repo.upsert_metadata(
        "PRED-008", publisher="SHIGEKI", raw=raw, field_sources={"publisher": "local_nfo"}, release="2020-06-01"
    )
    assert pred.id is not None
    await _task(repo, handler)
    assert await _film_rule_map(repo, pred.id) == {"SHIGEKI": "職業女子", "縛激": "職業女子"}
    return handler, r18, pred.id


async def test_revert_brings_back_the_sibling_film_rule_the_sync_deleted(repo: Repository, tmp_path: Path) -> None:
    """r18dev 更正牌子 (PRED-008 改回縛激), 同步删掉了 縛激→職業女子 (会把新值改回去); 撤回这次同步, 它回来 (预演只算不写)."""
    handler, r18, pred_id = await _setup_siblings(repo, tmp_path)
    for row in r18.videos:
        if row["dvd_id"] == "PRED-008":
            row["label_id"] = 20
    sync_id, result, ok, _err = await _task(repo, handler)
    assert ok and result.publisher.film_changes == 1
    assert await _film_rule_map(repo, pred_id) == {"SHIGEKI": "縛激", "職業女子": "縛激"}
    [removal] = await _removals(repo)
    assert (removal.source_name, removal.target_name, removal.removed_by_task_id) == ("縛激", "職業女子", sync_id)

    _id, preview, ok, _err = await _task(repo, handler, revert_task_id=sync_id, dry_run=True)
    assert ok and preview.revert is not None and preview.revert.publisher.film_rules_recovered == 1
    assert (
        await _film_rule_map(repo, pred_id) == {"SHIGEKI": "縛激", "職業女子": "縛激"}
        and len(await _removals(repo)) == 1
    )  # 预演不写

    _id, done, ok, error = await _task(repo, handler, revert_task_id=sync_id)
    assert ok, error
    assert done.revert is not None and done.revert.publisher.film_rules_recovered == 1
    assert await _film_rule_map(repo, pred_id) == {"SHIGEKI": "職業女子", "縛激": "職業女子"}
    assert await _removals(repo) == []
    assert await _names(repo, FacetKind.PUBLISHER) == {"縛激": 3, "職業女子": 1}


async def test_revert_does_not_recreate_a_removed_film_rule_that_exists_again(repo: Repository) -> None:
    """补回只在这部片这个来源名现在没有结论时做 (之后又有新结论的不覆盖); 记录照样清掉."""
    kind = FacetKind.PUBLISHER
    await repo.upsert_film_rules(kind, [(7, "SHIGEKI", "職業女子"), (7, "縛激", "職業女子")], task_id=1)
    await repo.upsert_film_rules(kind, [(7, "SHIGEKI", "縛激")], task_id=2)
    assert await _film_rule_map(repo, 7) == {"SHIGEKI": "縛激"}
    async with repo._write_session() as session:  # 之后又有了 縛激 的结论 (别的任务写的)
        session.add(FacetFilmRule(kind=kind, metadata_id=7, source_name="縛激", target_name="別名", task_id=3))
        await session.commit()
    assert await repo.revert_film_rules(kind, 2) == (0, 1, 0)
    assert await _film_rule_map(repo, 7) == {"SHIGEKI": "職業女子", "縛激": "別名"}
    assert await _removals(repo) == []

    # 对照: 没有后来的结论时补回.
    await repo.upsert_film_rules(kind, [(8, "SHIGEKI", "職業女子"), (8, "縛激", "職業女子")], task_id=4)
    await repo.upsert_film_rules(kind, [(8, "SHIGEKI", "縛激")], task_id=5)
    assert await repo.revert_film_rules(kind, 5, apply=False) == (0, 1, 1)
    assert await repo.revert_film_rules(kind, 5) == (0, 1, 1)
    assert await _film_rule_map(repo, 8) == {"SHIGEKI": "職業女子", "縛激": "職業女子"}


async def test_removal_records_go_when_the_film_is_deleted_or_written_manually(repo: Repository) -> None:
    kind = FacetKind.PUBLISHER
    deleted = await repo.upsert_metadata("DEL-001", publisher="x", release="2020-06-01")
    manual = await repo.upsert_metadata("MAN-001", publisher="x", release="2020-06-01")
    assert deleted.id is not None and manual.id is not None
    for meta_id in (deleted.id, manual.id):
        await repo.upsert_film_rules(kind, [(meta_id, "SHIGEKI", "職業女子"), (meta_id, "縛激", "職業女子")], task_id=1)
        await repo.upsert_film_rules(kind, [(meta_id, "SHIGEKI", "縛激")], task_id=2)
    assert {r.metadata_id for r in await _removals(repo)} == {deleted.id, manual.id}

    assert await repo.update_metadata(manual.id, mode=WriteMode.MANUAL, publisher="縛激") is not None
    assert {r.metadata_id for r in await _removals(repo)} == {deleted.id}
    assert await repo.delete_metadata(deleted.id)
    assert await _removals(repo) == []


# --- 3. 规则牌子可能有误 ---


async def test_rule_brand_possibly_wrong_is_flagged_and_listed_first(repo: Repository, tmp_path: Path) -> None:
    """名字 WANZ 已有按片规则 (2 部本家), 之后有 3 部指向别家的片落在 WANZ 下: 别家 3 > 本家 2, 标出「规则牌子可能有误」, 排在冲突清单最前面;
    只有 1 部别家片的 REAL 规则不标. 只提示, 规则一条不改."""
    for i in range(1, 3):
        await _film(repo, f"WANZ-00{i}", "WANZ")
    for i in range(1, 4):
        await _film(repo, f"REAL-00{i}", "Real")
    videos = [video(f"WANZ-00{i}", maker=1) for i in range(1, 3)] + [video(f"REAL-00{i}", maker=4) for i in range(1, 4)]
    videos += [video(f"NANPA-00{i}", maker=2) for i in range(1, 4)] + [video("NANPA-100", maker=2)]
    r18 = FakeR18(BF_MAKERS, [], videos)
    handler = _handler(repo, r18, tmp_path)
    await _run(handler)
    rules = await _rules(repo, FacetKind.STUDIO)
    assert rules["WANZ"][0] == "WANZ FACTORY" and rules["Real"][0] == "Real Works"

    for i in range(1, 4):
        await _film(repo, f"NANPA-00{i}", "x")
        await _set_raw(repo, f"NANPA-00{i}", "studio", "WANZ")  # 别家的片带着来源名 WANZ 出现在库里
    await _film(repo, "NANPA-100", "x")
    await _set_raw(repo, "NANPA-100", "studio", "Real")

    result = await _run(handler)

    assert await _rules(repo, FacetKind.STUDIO) == rules  # 只提示, 不改规则
    conflicts = result.studio.by_film_conflicts
    assert [c.name for c in conflicts] == ["WANZ", "Real"]  # 可能有误的排最前面 (字典序上 Real 在前)
    wanz, real = conflicts
    assert wanz.suspect and (wanz.films, wanz.own_films) == (3, 2)
    assert not real.suspect and real.films == 1


# --- 5. 小问题 ---


async def test_film_rule_review_respects_the_exclude_list(repo: Repository, tmp_path: Path) -> None:
    """逐片结论复核认 facet_names.exclude: r18dev 更正了 PRED-008 的牌子, 但片现在的值 (職業女子) 在排除名单里, 就不改它."""
    for i in range(1, 4):
        await _pub(repo, f"SGKI-00{i}", "SHIGEKI", {"javlibrary": {"publisher": "SHIGEKI"}}, "javlibrary")
    r18 = FakeR18([], LABELS, [video(f"SGKI-00{i}", label=20) for i in range(1, 4)] + [video("PRED-008", label=21)])
    hot = HotSettings.model_validate({"facet_names": {"exclude": {"publisher": ["職業女子"]}}})
    handler = _handler(repo, r18, tmp_path, hot=hot)
    await _run(handler)
    pred = await repo.upsert_metadata(
        "PRED-008",
        publisher="SHIGEKI",
        raw={"local_nfo": {"publisher": "SHIGEKI"}},
        field_sources={"publisher": "local_nfo"},
        release="2020-06-01",
    )
    await _run(handler)
    assert pred.id is not None and set((await _film_rule_map(repo, pred.id)).values()) == {"職業女子"}

    for row in r18.videos:
        if row["dvd_id"] == "PRED-008":
            row["label_id"] = 20
    result = await _run(handler)

    assert result.publisher.film_changes == 0
    assert (await _names(repo, FacetKind.PUBLISHER)).get("職業女子") == 1


async def test_film_raw_spellings_only_reads_live_snapshots(repo: Repository) -> None:
    """只取有效快照 (不过期、身份放行), 与 films_with_sited_raw_names 同一口径."""
    raw: dict[str, dict[str, Any]] = {
        "dmm": {"publisher": "有效"},
        "old": {"publisher": "过期", "_stale": "2020-01-01"},
        "held": {"publisher": "身份没放行", "_identity": {"state": "held"}},
        "odd": {"publisher": "身份不是对象", "_identity": "x"},
        "released": {"publisher": "放行", "_identity": {"state": "released"}},
    }
    meta = await repo.upsert_metadata("SPL-001", publisher="有效", raw=raw, release="2020-06-01")
    assert meta.id is not None
    spellings = await repo.film_raw_spellings(FacetKind.PUBLISHER, [meta.id])
    assert spellings[meta.id] == {"有效", "放行"}
    sited = await repo.films_with_sited_raw_names(
        FacetKind.PUBLISHER, ["有效", "过期", "身份没放行", "身份不是对象", "放行"]
    )
    assert set(sited) == {"有效", "放行"}
