"""第 7 轮 (第 3 轮审核后的修补): 守卫挡下的名字不写指向别家的名字级规则 (R1)、``raw_kept`` 只在原始快照是唯一拦截原因时记 (R2)、
手动写入删逐片结论记第二层 (S1)、别家牌子没有显示名的片改回原写法 (S2)、防翻转第 2 种情形 (S3);
第 4 轮审核后: r18dev 里没有的名字, 已有按片规则不被别家的片改指 (R3). r18dev 一律假数据."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from sqlmodel import col, select

from amane.db import raw_archive
from amane.db.models import FacetFilmRule, FacetKind, FacetRuleChange, Metadata, Task, TaskStatus, TaskType
from amane.db.repo_types import WriteMode
from tests.handlers.test_facet_names_by_film import MAKERS as BF_MAKERS
from tests.handlers.test_facet_names_by_film import video
from tests.handlers.test_facet_names_q167 import LABELS, _dmm_film  # 20 縛激/SHIGEKI, 21 職業女子
from tests.handlers.test_facet_names_r6 import _film_rule_ids, _setup_film_rules
from tests.handlers.test_facet_names_revert import _setup, _task, lineage  # noqa: F401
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


@pytest.mark.parametrize("why", ["shared", "unusable"])
async def test_r2_by_film_rule_blocked_for_another_reason_is_removed_even_with_a_foreign_witness(
    repo: Repository, tmp_path: Path, why: str
) -> None:
    """别的拦截原因 (来源名在新数据包里成了两家共用 / 规则的牌子没有可用的显示名), 库里又有别家的片作证: 规则照样删掉, 不经 raw_kept 留下."""
    for n in ("WANZ-001", "WANZ-002", "WANZ-003"):
        await repo.upsert_metadata(n, studio="WANZ", release="2020-06-01")
    r18 = FakeR18(BF_MAKERS, [], [video(f"WANZ-00{i}", maker=1) for i in range(1, 4)])
    handler = _handler(repo, r18, tmp_path)
    await _run(handler)
    assert (await _rules(repo, FacetKind.STUDIO))["WANZ"][0] == "WANZ FACTORY"
    if why == "shared":  # WANZ 的比对键属于 9 与 10 两个牌子
        r18.tables["derived_maker"] = [*BF_MAKERS, (9, "ワンズ", "WANZ"), (10, "WANZ", "Wanz Two")]
        foreign = 9
    else:  # 11 号与 1 号的日文名、英文名交叉争用, 11 号又有片在库里: 1 号没有可用的显示名
        r18.tables["derived_maker"] = [*BF_MAKERS, (11, "WANZ FACTORY", "ワンズファクトリー")]
        foreign = 11
    await repo.upsert_metadata(
        "WZX-001",
        studio="WANZ",
        raw={"javlibrary": {"studio": "WANZ"}},
        field_sources={"studio": "javlibrary"},
        release="2020-06-01",
    )
    r18.videos.append(video("WZX-001", maker=foreign))

    result = await _run(handler)

    rules = await _rules(repo, FacetKind.STUDIO)
    assert "WANZ" not in rules
    assert any(c.name == "WANZ" and c.rule_removed for c in result.studio.by_film_conflicts)
    assert not [s for s, (t, _e) in rules.items() if t in rules and t != s]  # 没有两跳
    again = await _run(handler)
    assert again.studio.rules_added == again.studio.rules_removed == again.studio.rules_changed == 0
    assert again.studio.film_changes == 0


# --- R3: r18dev 里没有的名字, 已有按片规则的牌子就是拥有者 ---

UNKNOWN = "シゲキ旧"  # r18dev 里没有这个名字 (拥有者为空): 按片规则的主要对象
UNKNOWN_FOREIGN_RAW: dict[str, dict[str, object]] = {
    "javlibrary": {"publisher": UNKNOWN},
    "r18dev:jp": {"publisher": "職業女子", "label_id": 21},
}


def _own_raw(*, with_id: bool) -> dict[str, dict[str, object]]:
    raw: dict[str, dict[str, object]] = {"javlibrary": {"publisher": UNKNOWN}}
    if with_id:
        raw["r18dev:jp"] = {"publisher": "縛激", "label_id": 20}
    return raw


@pytest.mark.parametrize("own_snapshot", [True, False])
async def test_r3_by_film_rule_of_a_name_unknown_to_r18dev_is_not_retargeted_by_the_other_brands_films(
    repo: Repository, tmp_path: Path, own_snapshot: bool
) -> None:
    """已有按片规則 シゲキ旧→縛激 (自家的片已整体改名, 库里这个名字下不剩自家的片); 别家 (職業女子) 刮进 2 部写着 シゲキ旧 的片 (快照带编号,
    刮削核对保留原名): 规则仍指向縛激, 别家的片逐片改; 自家新片刮进来落在縛激. 自家的片有没有快照都一样."""
    for i in range(1, 4):
        if own_snapshot:
            await _pub(repo, f"SGKI-00{i}", UNKNOWN, _own_raw(with_id=False), "javlibrary")
        else:
            await repo.upsert_metadata(f"SGKI-00{i}", publisher=UNKNOWN, release="2020-06-01")
    videos = [video(f"SGKI-00{i}", label=20) for i in range(1, 9)] + [
        video(f"PRED-00{i}", label=21) for i in range(1, 5)
    ]
    handler = _handler(repo, FakeR18([], LABELS, videos), tmp_path)
    await _run(handler)
    assert (await _rules(repo, FacetKind.PUBLISHER))[UNKNOWN][0] == "縛激"

    assert await _pub(repo, "PRED-001", UNKNOWN, UNKNOWN_FOREIGN_RAW, "javlibrary") == UNKNOWN  # 刮削核对保留原名
    assert await _pub(repo, "PRED-002", UNKNOWN, UNKNOWN_FOREIGN_RAW, "javlibrary") == UNKNOWN
    second = await _run(handler)
    assert (await _rules(repo, FacetKind.PUBLISHER))[UNKNOWN][0] == "縛激"  # 不改指别家
    assert second.publisher.rules_changed == 0
    assert await _names(repo, FacetKind.PUBLISHER) == {"縛激": 3, "職業女子": 2}

    created = await _pub(repo, "SGKI-007", UNKNOWN, _own_raw(with_id=False), "javlibrary")
    assert created == "縛激"  # 自家新片落在縛激
    for _ in range(2):
        again = await _run(handler)
        assert (await _rules(repo, FacetKind.PUBLISHER))[UNKNOWN][0] == "縛激"
        assert again.publisher.rules_changed == 0 and again.publisher.film_changes == 0
    assert await _names(repo, FacetKind.PUBLISHER) == {"縛激": 4, "職業女子": 2}


async def test_r3_rule_does_not_flip_when_batches_of_both_brands_arrive_with_brand_ids_in_their_snapshots(
    repo: Repository, tmp_path: Path
) -> None:
    """快照都带 r18dev 编号 (重刮以后的常态), 两家轮流各刮进 2 部写着 シゲキ旧 的片, 每批之后同步一次: 规则一直是 シゲキ旧→縛激, 不随批次来回翻;
    自家的片刮进来就落在縛激, 别家的片逐片改成職業女子."""
    for i in range(1, 4):
        await _pub(repo, f"SGKI-00{i}", UNKNOWN, _own_raw(with_id=True), "javlibrary")
    videos = [video(f"SGKI-00{i}", label=20) for i in range(1, 9)] + [
        video(f"PRED-00{i}", label=21) for i in range(1, 9)
    ]
    handler = _handler(repo, FakeR18([], LABELS, videos), tmp_path)
    await _run(handler)
    assert (await _rules(repo, FacetKind.PUBLISHER))[UNKNOWN][0] == "縛激"

    for prefix, start in (("PRED", 1), ("SGKI", 4), ("PRED", 3), ("SGKI", 6)):
        own = prefix == "SGKI"
        raw = _own_raw(with_id=True) if own else UNKNOWN_FOREIGN_RAW
        landed = [await _pub(repo, f"{prefix}-00{i}", UNKNOWN, raw, "javlibrary") for i in (start, start + 1)]
        assert landed == (["縛激", "縛激"] if own else [UNKNOWN, UNKNOWN])
        result = await _run(handler)
        assert (await _rules(repo, FacetKind.PUBLISHER))[UNKNOWN][0] == "縛激", f"{prefix}-{start}"
        assert result.publisher.rules_changed == 0
    assert await _names(repo, FacetKind.PUBLISHER) == {"縛激": 7, "職業女子": 4}


# --- S2 ---


async def test_s2_other_brands_film_without_a_display_name_goes_back_to_the_original_spelling(
    repo: Repository, tmp_path: Path
) -> None:
    """别家的牌子没有显示名 (被跳过), 刮削时快照又没有编号: 片被套成了规则目标. 同步把它改回取值站快照里的原写法, 冲突清单照列; 规则保留, 再跑稳定."""
    for n in ("WANZ-001", "WANZ-002", "WANZ-003"):
        await repo.upsert_metadata(n, studio="WANZ", release="2020-06-01")
    videos = [video(f"WANZ-00{i}", maker=1) for i in range(1, 4)]
    handler = _handler(repo, FakeR18(BF_MAKERS, [], videos), tmp_path)
    await _run(handler)
    assert (await _rules(repo, FacetKind.STUDIO))["WANZ"][0] == "WANZ FACTORY"
    stuck = await repo.upsert_metadata(  # 牌子 7 (Dup Brand) 被跳过; 快照没有牌子编号, 规则照套
        "DUP-001",
        studio="WANZ",
        raw={"javlibrary": {"studio": "WANZ"}},
        field_sources={"studio": "javlibrary"},
        release="2020-06-01",
    )
    assert stuck.studio == "WANZ FACTORY"
    # 牌子 7 与 8 互相争用显示名, 库里又有片指向 8: 7 没有显示名.
    await repo.upsert_metadata("DUP-002", studio="Dup Brand", release="2020-06-01")
    videos += [video("DUP-001", maker=7), video("DUP-002", maker=8)]
    handler = _handler(repo, FakeR18(BF_MAKERS, [], videos), tmp_path)

    first = await _run(handler)

    assert await _names(repo, FacetKind.STUDIO) == {"WANZ FACTORY": 3, "WANZ": 1, "Dup Brand": 1}
    assert (await _rules(repo, FacetKind.STUDIO))["WANZ"][0] == "WANZ FACTORY"
    [conflict] = [c for c in first.studio.by_film_conflicts if "DUP-001" in c.samples]
    assert conflict.name == "WANZ" and conflict.others == ["Dup X"] and conflict.moved == 1
    second = await _run(handler)
    assert await _names(repo, FacetKind.STUDIO) == {"WANZ FACTORY": 3, "WANZ": 1, "Dup Brand": 1}
    assert second.studio.film_changes == 0


# --- S1 ---


async def test_s1_manual_write_records_each_removed_film_rule_in_the_second_layer(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """手动写入删掉逐片结论时每删一条写一条记录: 番号、字段、来源名、旧目标, 原因 manual."""
    archive = tmp_path / "archive"
    monkeypatch.setattr(raw_archive, "_archive_dir", archive)
    _, pred_id = await _setup_film_rules(repo, tmp_path)
    async with repo._session() as session:
        rules = [(r.source_name, r.target_name) for r in (await session.exec(select(FacetFilmRule))).all()]
    assert rules and pred_id in await _film_rule_ids(repo)

    await repo.update_metadata(pred_id, mode=WriteMode.MANUAL, publisher="縛激")

    assert pred_id not in await _film_rule_ids(repo)
    rows = [
        json.loads(line)
        for path in sorted(archive.glob("field-changes-*.jsonl"))
        for line in path.read_text(encoding="utf-8").splitlines()
    ]
    removed = [r for r in rows if r["kind"] == "facet_film_rule"]
    assert sorted((r["before"]["source"], r["before"]["target"]) for r in removed) == sorted(rules)
    for row in removed:
        assert row["subject"] == "PRED-008" and row["field"] == "publisher"
        assert row["source"] == "manual" and row["after"] is None


# --- S3 ---


async def _set_dmm(repo: Repository, number: str, spelling: str | None) -> None:
    """直接改这部片 DMM 快照里的厂牌写法 (None: 快照没了), 不动库里的值."""
    async with repo._write_session() as session:
        meta = (await session.exec(select(Metadata).where(col(Metadata.number) == number))).one()
        meta.raw = {} if spelling is None else {"dmm": {"publisher": spelling}}
        session.add(meta)
        await session.commit()


async def test_s3_last_spelling_with_no_votes_holds_against_a_single_vote_and_changes_at_three(
    repo: Repository, tmp_path: Path
) -> None:
    """M3 第 2 种情形: 上次的写法 (SODSTAR) 现在 0 票, 另一种写法 (SOD STAR) 只有 1 票 -> 保持, 不换; 涨到 3 票才换."""
    for i in range(1, 4):
        await _dmm_film(repo, f"FLIP-00{i}", "SODSTAR")
    handler = _handler(repo, FakeR18([], LABELS, [video(f"FLIP-00{i}", label=11) for i in range(1, 4)]), tmp_path)
    await _run(handler)
    assert (await _rules(repo, FacetKind.PUBLISHER))["SOD star"][0] == "SODSTAR"

    await _set_dmm(repo, "FLIP-001", "SOD STAR")  # 另一种写法 1 票
    await _set_dmm(repo, "FLIP-002", None)  # SODSTAR 没票了
    await _set_dmm(repo, "FLIP-003", None)
    held = await _run(handler)
    assert (await _rules(repo, FacetKind.PUBLISHER))["SOD star"][0] == "SODSTAR"
    assert held.publisher.rules_changed == 0 and held.publisher.entities_renamed == 0
    assert await _names(repo, FacetKind.PUBLISHER) == {"SODSTAR": 3}

    for i in range(1, 4):  # 3 票
        await _set_dmm(repo, f"FLIP-00{i}", "SOD STAR")
    changed = await _run(handler)
    assert (await _rules(repo, FacetKind.PUBLISHER))["SOD star"][0] == "SOD STAR"
    assert [(c.old, c.new, c.held) for c in changed.publisher.display_changes] == [("SODSTAR", "SOD STAR", False)]


# --- 小问题: 撤回提示不把「拒绝执行」的失败任务算进去 ---


async def test_revert_note_ignores_failed_syncs_that_were_refused(repo: Repository, tmp_path: Path) -> None:
    handler, _ = await _setup(repo, tmp_path)
    sync_id, _r, ok, _e = await _task(repo, handler)
    assert ok

    async def failed(result: dict[str, object]) -> int:
        async with repo._write_session() as session:
            row = Task(
                type=TaskType.FACET_NAMES_SYNC,
                status=TaskStatus.FAILED,
                payload={"dry_run": False},
                result=result,
            )
            session.add(row)
            await session.commit()
            await session.refresh(row)
        assert row.id is not None
        return row.id

    refused_id = await failed({"refused": ["要删太多规则, 拒绝执行"]})
    changed_id = await failed({"refused": []})  # 有改名被拒绝的失败同步: 改过库 (写规则时留过 run 记号)
    async with repo._write_session() as session:
        session.add(FacetRuleChange(task_id=changed_id, kind=FacetKind.STUDIO, source_name="", change="run"))
        await session.commit()

    _id, done, ok, error = await _task(repo, handler, revert_task_id=sync_id, dry_run=True)

    assert ok, error
    assert done.revert is not None
    note = " ".join(done.revert.notes)
    assert str(changed_id) in note and str(refused_id) not in note
