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
    """只取有效快照 (不过期、身份放行、``_identity`` 不是对象的也不要); 取值站是 dmm 的不进来, 取值站是 r18dev 的带 ``r18_sourced``; 带上快照记的行 (external_id)."""
    stale: dict[str, dict[str, object]] = {"r18dev": {"label_id": 20, "_stale": "2020-01-01"}}
    held: dict[str, dict[str, object]] = {"r18dev": {"label_id": 21, "_identity": {"state": "held"}}}
    odd: dict[str, dict[str, object]] = {"r18dev": {"label_id": 23, "_identity": "x"}}
    snap: dict[str, dict[str, object]] = {"javlibrary": {"publisher": "x"}}
    await _pub(repo, "AAA-001", "x", {**snap, "r18dev:jp": {"label_id": 20, "external_id": "aaa00001"}}, "javlibrary")
    await _pub(repo, "AAA-002", "x", {**snap, **stale}, "javlibrary")
    await _pub(repo, "AAA-003", "x", {**snap, **held}, "javlibrary")
    await _pub(repo, "AAA-004", "x", {**snap, "r18dev": {"label_id": 22}}, "r18dev")
    await _pub(repo, "AAA-005", "x", {**snap, **odd}, "javlibrary")
    await _pub(repo, "AAA-006", "x", {"dmm": {"publisher": "x"}, "r18dev": {"label_id": 24}}, "dmm")
    got = [
        (s.ref.number, s.brand_id, s.content_id, s.r18_sourced)
        for s in await repo.r18_snapshot_brand_ids(FacetKind.PUBLISHER)
    ]
    assert got == [("AAA-001", 20, "aaa00001", False), ("AAA-004", 22, None, True)]


def test_r18_ids_from_snapshots_ignores_a_non_object_identity() -> None:
    """``_identity`` 不是对象的快照和 ``SNAPSHOT_LIVE_SQL`` 一样不要 (之前放过去了)."""
    from amane.db.facet_rules import r18_ids_from_snapshots

    assert r18_ids_from_snapshots({"r18dev": {"label_id": 5, "_identity": "x"}})[FacetKind.PUBLISHER] is None
    assert (
        r18_ids_from_snapshots({"r18dev": {"label_id": 5, "_identity": {"state": "released"}}})[FacetKind.PUBLISHER]
        == 5
    )
    assert r18_ids_from_snapshots({"r18dev": {"label_id": 5}})[FacetKind.PUBLISHER] == 5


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


# --- 6. 第 1 轮审核 (Opus, 12-13) ---


def _snap(label: int, *, content_id: str | None = None, publisher: str = "SHIGEKI") -> dict[str, dict[str, object]]:
    r18: dict[str, object] = {"publisher": "縛激", "label_id": label}
    if content_id is not None:
        r18["external_id"] = content_id
    return {"javlibrary": {"publisher": publisher}, "r18dev:jp": r18}


async def _put(
    repo: Repository,
    number: str,
    raw: dict[str, dict[str, object]],
    *,
    value: str = "SHIGEKI",
    variant: str = "",
    taken: str = "javlibrary",
) -> int:
    meta = await repo.upsert_metadata(
        number, variant=variant, publisher=value, raw=raw, field_sources={"publisher": taken}, release="2020-06-01"
    )
    assert meta.id is not None
    return meta.id


async def _all_film_rules(repo: Repository) -> list[tuple[int, str, str]]:
    async with repo._session() as session:
        rows = (await session.exec(select(FacetFilmRule))).all()
    return sorted((r.metadata_id, r.source_name, r.target_name) for r in rows)


async def test_film_rules_counts_the_rows_written_not_the_films(repo: Repository, tmp_path: Path) -> None:
    """M1: PRED-008 带两个写法 (SHIGEKI / 縛激) 只改了一部片, 却写两条逐片结论: ``film_rules`` 是 2 (真跑是 upsert 的返回值, 预演按同一集合预算),
    ``film_changes`` 仍是 1; 再跑一轮 (结论都已在) 真跑写 0 条. 撤掉修复 (``film_rules=len(film_changes)``) 这里得到 1."""
    for i in range(1, 4):
        await _pub(repo, f"SGKI-00{i}", "SHIGEKI", {"javlibrary": {"publisher": "SHIGEKI"}}, "javlibrary")
    r18 = FakeR18([], LABELS, [video(f"SGKI-00{i}", label=20) for i in range(1, 4)] + [video("PRED-008", label=21)])
    handler = _handler(repo, r18, tmp_path)
    await _run(handler)
    raw: dict[str, dict[str, object]] = {"local_nfo": {"publisher": "SHIGEKI"}, "javlibrary": {"publisher": "縛激"}}
    pred = await repo.upsert_metadata(
        "PRED-008", publisher="SHIGEKI", raw=raw, field_sources={"publisher": "local_nfo"}, release="2020-06-01"
    )
    assert pred.id is not None

    preview = await _run(handler, dry_run=True)
    assert (preview.publisher.film_changes, preview.publisher.film_rules) == (1, 2)
    assert await _all_film_rules(repo) == []  # 预演不写

    result = await _run(handler)
    assert (result.publisher.film_changes, result.publisher.film_rules) == (1, 2)
    assert len(await _all_film_rules(repo)) == 2 == len(await _film_rule_map(repo, pred.id))

    again = await _run(handler)
    assert (again.publisher.film_changes, again.publisher.film_rules) == (0, 0)


async def test_sibling_entries_of_one_number_are_pinned_independently(repo: Repository, tmp_path: Path) -> None:
    """M2: 同号兄弟条目 (variant 不同、同年) 的快照编号不同: 主条目快照 20 现查 20, 兄弟快照 21 现查 20. pin 按 (类别, 影片 id), 兄弟的 pin 不影响主条目:
    主条目照常改成縛激, 兄弟 (要重刮) 只列出来. 撤掉修复 (按番号 + 年份记) 时兄弟的 21 盖掉主条目的, 主条目被改成職業女子."""
    ids = [await _put(repo, f"SGKI-00{i}", _snap(20)) for i in range(1, 4)]
    sibling = await _put(repo, "SGKI-001", _snap(21), variant="x")
    r18 = FakeR18([], LABELS, [video(f"SGKI-00{i}", label=20) for i in range(1, 4)])
    handler = _handler(repo, r18, tmp_path)

    for _round in range(2):
        result = await _run(handler)
        assert [m.metadata_id for m in result.publisher.snapshot_mismatches] == [sibling]
        assert await _names(repo, FacetKind.PUBLISHER) == {"縛激": 3, "SHIGEKI": 1}
    assert await _film_rule_map(repo, sibling) == {}  # 兄弟 (要重刮) 不记结论
    main = await repo.get_metadata(ids[0])
    assert main is not None and main.publisher == "縛激"


async def test_films_listed_for_rescrape_get_no_film_level_change_in_either_direction(
    repo: Repository, tmp_path: Path
) -> None:
    """M3 (快照别家、现查本家, P4/P5): SGKI-004 快照记的是別家 21, 现查是本家 20. 它被列进「要重刮」, 同时不写片级改动、不记逐片结论 (连续两轮都是 0),
    值保持原样; 重刮 (快照改成 20) 之后不再列、也不留结论, 跟着本家的规则走. 撤掉修复时它被改成職業女子并留下 SHIGEKI→職業女子 的结论, 重刮后仍被套回去."""
    for i in range(1, 4):
        await _put(repo, f"SGKI-00{i}", _snap(20))
    held = await _put(repo, "SGKI-004", _snap(21, content_id="sgki00004"))
    r18 = FakeR18([], LABELS, [video(f"SGKI-00{i}", label=20) for i in range(1, 5)])
    handler = _handler(repo, r18, tmp_path)

    preview = await _run(handler, dry_run=True)
    assert [m.number for m in preview.publisher.snapshot_mismatches] == ["SGKI-004"]
    assert "SGKI-004" not in [f.number for f in preview.publisher.film_change_items]

    for _round in range(2):
        result = await _run(handler)
        assert [m.number for m in result.publisher.snapshot_mismatches] == ["SGKI-004"]
        assert "SGKI-004" not in [f.number for f in result.publisher.film_change_items]
        assert await _film_rule_map(repo, held) == {}
        meta = await repo.get_metadata(held)
        assert meta is not None and meta.publisher == "SHIGEKI"
    assert (await _run(handler)).publisher.film_changes == 0

    # 重刮: 快照带上现在的编号 20; 不再列, 片按本家处理, 没有旧结论把它拉走.
    await _put(repo, "SGKI-004", _snap(20, content_id="sgki00004"))
    after = await _run(handler)
    assert after.publisher.snapshot_mismatches == []
    assert await _film_rule_map(repo, held) == {}
    assert await _names(repo, FacetKind.PUBLISHER) == {"縛激": 4}


async def test_films_listed_for_rescrape_keep_existing_conclusions_untouched(repo: Repository, tmp_path: Path) -> None:
    """N1 (复核循环): 已有逐片结论的片被列为要重刮时复核不碰它. 构造要让快照指向的牌子 ≠ 结论目标 (否则撤掉 held 判断也过):
    结论指向 職業女子(21); 按 10 重刮后快照变成 10, 值被结论留在 職業女子; 数据包再改成 20, 还没重刮 (快照 10, 现查 20).
    有 held: 0 改动, 片保持 職業女子, 列进要重刮; 撤掉: 复核按快照编号 10 把片改成 ももいろ家族."""
    for i in range(1, 4):
        await _put(repo, f"SGKI-00{i}", _snap(20))
    r18 = FakeR18([], LABELS, [video(f"SGKI-00{i}", label=20) for i in range(1, 4)] + [video("PRED-008", label=21)])
    handler = _handler(repo, r18, tmp_path)
    await _run(handler)
    pred = await _put(repo, "PRED-008", _snap(21, publisher="SHIGEKI"))
    await _run(handler)
    assert set((await _film_rule_map(repo, pred)).values()) == {"職業女子"}

    # 按 10 重刮: 快照变成 10, 值被已有结论留在 職業女子
    await _put(repo, "PRED-008", _snap(10, publisher="SHIGEKI"), value="職業女子")
    for row in r18.videos:  # 数据包再更正成本家 20, 还没重刮: 快照 10, 现查 20
        if row["dvd_id"] == "PRED-008":
            row["label_id"] = 20
    result = await _run(handler)
    assert [m.number for m in result.publisher.snapshot_mismatches] == ["PRED-008"]
    assert result.publisher.film_changes == 0
    meta = await repo.get_metadata(pred)
    assert meta is not None and meta.publisher == "職業女子"


async def test_two_ids_of_one_brand_are_not_listed_for_rescrape(repo: Repository, tmp_path: Path) -> None:
    """M4(a): r18dev 把同一个牌子写成两行 (12 monroe / 13 MONROE, 并成一个牌子): 快照 12、现查 13 不算要重刮 (重刮之后名字与规则一样).
    撤掉修复 (只比原始编号) 时它被列出来."""
    for i in range(1, 4):
        await _put(
            repo,
            f"MON-00{i}",
            {"javlibrary": {"publisher": "モンロー"}, "r18dev:jp": {"label_id": 12}},
            value="モンロー",
        )
    r18 = FakeR18([], LABELS, [video(f"MON-00{i}", label=13) for i in range(1, 4)])
    result = await _run(_handler(repo, r18, tmp_path), dry_run=True)
    assert result.publisher.snapshot_mismatches == [] and result.publisher.snapshot_mismatches_total == 0


async def test_a_different_row_picked_by_the_sync_is_pinned_but_not_listed(repo: Repository, tmp_path: Path) -> None:
    """M4(b): 快照记的行 (external_id) 和同步选中的主行 (content_id) 不是同一行 (刮削按片长重选到了特典版行): 与换号无关, 重刮也不会变, 不列;
    但仍按快照里的编号判断 (pin), 和刮削核对一致: 三部片按快照都是縛激 → 整体改名, 不因同步选了别的行而拆成两个牌子.
    撤掉「比行」时它被列出来; 撤掉 pin 时 SGKI-001 被现查的 21 拆走."""
    await _put(repo, "SGKI-001", _snap(20, content_id="sgki00001tk"))
    for i in (2, 3):
        await _put(repo, f"SGKI-00{i}", _snap(20))
    videos = [video("SGKI-001", label=21)] + [video(f"SGKI-00{i}", label=20) for i in (2, 3)]
    handler = _handler(repo, FakeR18([], LABELS, videos), tmp_path)
    for _round in range(2):
        result = await _run(handler)
        assert result.publisher.snapshot_mismatches == []
        assert result.publisher.film_changes == 0
        assert await _names(repo, FacetKind.PUBLISHER) == {"縛激": 3}


async def test_snapshot_pin_covers_films_the_live_lookup_cannot_place(repo: Repository) -> None:
    """建议 4: 现查认不到 (r18dev 没有这部片) 或分不清哪一行 (年份对不上、候选行属于不止一个牌子) 但快照有编号: 照快照编号判断 (pin), 不提示重刮."""
    from amane.crawlers.r18dev.names import FilmBrandLookup
    from amane.db.facet_names import FilmRef, SnapshotBrandId
    from amane.handlers.facet_names_sync import needs_rescrape

    old = video("OLD-001", label=21, year=2015)
    other = video("OLD-001", label=22, year=2018)
    other["content_id"] = "old00001b"
    lookup = FilmBrandLookup(FakeR18([], LABELS, [old, other]))  # type: ignore[arg-type]
    ghost, ambiguous = FilmRef(1, "GHOST-001", 2020), FilmRef(2, "OLD-001", 2020)
    lookup.set_snapshots(
        FacetKind.PUBLISHER, [SnapshotBrandId(ghost, 20, None, False), SnapshotBrandId(ambiguous, 20, None, False)]
    )
    for film in (ghost, ambiguous):
        found = await lookup.brand_id(FacetKind.PUBLISHER, film)
        assert (found.in_r18, found.brand_id) == (True, 20)
    compares = lookup.compares(FacetKind.PUBLISHER)
    assert [c.live_id for c in compares] == [None, None]
    plan = None  # 现查没有编号, 不需要牌子表就不提示
    assert not any(needs_rescrape(plan, c) for c in compares)  # type: ignore[arg-type]


async def test_snapshot_ids_are_compared_on_demand_only(repo: Repository, tmp_path: Path) -> None:
    """建议 3: 快照编号一次读出、只对同步真正查到的片比较: 名字本来就对得上牌子的片 (「縛激」就是 r18dev 的名字) 不用逐片反查, 也就不为快照编号去查 r18dev
    (之前每次对每一部带快照编号的片都查一遍 PG, 打开未映射页就全库查)."""
    for i in range(1, 4):
        await _put(repo, f"SGKI-00{i}", _snap(20, publisher="縛激"), value="縛激")
    r18 = FakeR18([], LABELS, [video(f"SGKI-00{i}", label=21) for i in range(1, 4)])
    result = await _run(_handler(repo, r18, tmp_path), dry_run=True)
    assert r18.video_queries == []
    assert result.publisher.snapshot_mismatches == []


async def test_films_taken_from_r18dev_are_listed_apart_and_not_pinned(repo: Repository, tmp_path: Path) -> None:
    """建议 2: 这个字段取自 r18dev 的片, 快照过期时值本身就旧, 最需要重刮: 列出来并标 ``r18_sourced``, 不 pin (同步照现查的牌子判断). dmm 取值的不查."""
    for i in range(1, 4):
        await _put(repo, f"SGKI-00{i}", _snap(20))
    await _put(repo, "SGKI-004", _snap(20), taken="r18dev")
    r18 = FakeR18([], LABELS, [video(f"SGKI-00{i}", label=20) for i in range(1, 4)] + [video("SGKI-004", label=21)])
    result = await _run(_handler(repo, r18, tmp_path), dry_run=True)
    [item] = result.publisher.snapshot_mismatches
    assert (item.number, item.r18_sourced, item.snapshot_id, item.live_id) == ("SGKI-004", True, 20, 21)


async def test_mismatch_brand_falls_back_to_the_brand_name_without_a_display_name(
    repo: Repository, tmp_path: Path
) -> None:
    """建议 7: 没显示名的牌子 (被跳过) 不留空, 用它的第一个名字."""
    for i in range(1, 4):
        await _put(repo, f"SGKI-00{i}", _snap(20))
    # 牌子 40 / 41 的日文英文名互相交叉争用: 两个都没有显示名
    labels = [*LABELS, (40, "Dup A", "Dup B"), (41, "Dup B", "Dup A")]
    r18 = FakeR18([], labels, [video(f"SGKI-00{i}", label=20) for i in range(1, 3)] + [video("SGKI-003", label=40)])
    result = await _run(_handler(repo, r18, tmp_path), dry_run=True)
    [item] = result.publisher.snapshot_mismatches
    assert item.live_id == 40 and item.live_brand == "Dup A"


async def test_rule_brand_is_not_suspect_when_own_films_grew_after_the_rule_was_written(
    repo: Repository, tmp_path: Path
) -> None:
    """M5 (P6): WANZ 规则写下时 2 部本家; 之后 20 部本家片进来被规则直接改成 WANZ FACTORY (既不在 WANZ 名字下、规则里记的也只有 2), 再有 3 部别家片落在 WANZ 下:
    本家数再加上原始快照证据的下限 (20), 别家 3 < 本家 20, 不标「规则牌子可能有误」. 撤掉修复时标出「别家 3 / 本家 2」."""
    for i in range(1, 3):
        await _film(repo, f"WANZ-00{i}", "WANZ")
    videos = [video(f"WANZ-00{i}", maker=1) for i in range(1, 3)]
    videos += [video(f"NANPA-00{i}", maker=2) for i in range(1, 4)]
    videos += [video(f"WANZ-1{i:02d}", maker=1) for i in range(20)]
    handler = _handler(repo, FakeR18(BF_MAKERS, [], videos), tmp_path)
    await _run(handler)
    assert (await _rules(repo, FacetKind.STUDIO))["WANZ"][0] == "WANZ FACTORY"

    for i in range(20):  # 规则写下之后新来的本家片: 被规则直接改成显示名, 取值站的快照里留着来源名
        await repo.upsert_metadata(
            f"WANZ-1{i:02d}",
            studio="WANZ FACTORY",
            raw={"javlibrary": {"studio": "WANZ"}},
            field_sources={"studio": "javlibrary"},
            release="2020-06-01",
        )
    for i in range(1, 4):
        await _film(repo, f"NANPA-00{i}", "x")
        await _set_raw(repo, f"NANPA-00{i}", "studio", "WANZ")

    result = await _run(handler)
    [wanz] = [c for c in result.studio.by_film_conflicts if c.name == "WANZ"]
    assert (wanz.films, wanz.own_films, wanz.suspect) == (3, 20, False)


async def test_revert_does_not_count_a_later_sync_that_changed_nothing(repo: Repository, tmp_path: Path) -> None:
    """建议 1: 「之后还有真跑过的同步」只算写过规则 (留过 run 记号) 的任务; 之后崩溃、没写任何东西就失败的同步 (结果为空) 不算. 撤掉修复时它也被列进提示."""
    from datetime import UTC, datetime

    from amane.db.models import Task, TaskStatus, TaskType

    for i in range(1, 4):
        await _put(repo, f"SGKI-00{i}", _snap(20))
    handler = _handler(repo, FakeR18([], LABELS, [video(f"SGKI-00{i}", label=20) for i in range(1, 4)]), tmp_path)
    sync_id, _r, ok, _e = await _task(repo, handler)
    assert ok
    async with repo._write_session() as session:
        crashed = Task(
            type=TaskType.FACET_NAMES_SYNC,
            status=TaskStatus.FAILED,
            payload={"dry_run": False},
            started_at=datetime.now(UTC),
            finished_at=datetime.now(UTC),
        )
        session.add(crashed)
        await session.commit()
        await session.refresh(crashed)
    assert crashed.id is not None and crashed.id > sync_id

    _id, preview, ok, error = await _task(repo, handler, revert_task_id=sync_id, dry_run=True)
    assert ok, error
    assert preview.revert is not None
    assert not any("之后还有" in n for n in preview.revert.notes)
