"""第 6 轮: 守卫只认实际取值站、旁证清单、撤销标记范围、防翻转补洞、DMM 写法争用、逐片结论、刮削核对牌子. r18dev 一律假数据."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from sqlmodel import col, select

from amane.db.models import FacetFilmRule, FacetKind
from amane.utils.name_key import match_key
from tests.handlers.test_facet_names_by_film import video
from tests.handlers.test_facet_names_q167 import LABELS, _dmm_film
from tests.handlers.test_facet_names_revert import _task, lineage  # noqa: F401
from tests.handlers.test_facet_names_sync import FakeR18, _handler, _names, _rules, _run

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("lineage")]


async def _film(repo: Repository, number: str, publisher: str, sources: dict[str, Any], taken: str) -> None:
    """publisher 取自 ``taken`` 这个站 (field_sources), raw 里各站的写法是 ``sources``."""
    await repo.upsert_metadata(
        number,
        publisher=publisher,
        raw={site: {"publisher": value} for site, value in sources.items()},
        field_sources={"publisher": taken},
        release="2020-06-01",
    )


# --- 第 1 点: 守卫只认实际取值站 ---


@pytest.mark.parametrize("side_site", ["local_nfo", "javlibrary", "mgstage", "official"])
async def test_a_site_that_is_not_the_value_source_never_blocks_the_rule_but_is_listed_as_side_evidence(
    repo: Repository, tmp_path: Path, side_site: str
) -> None:
    """S級素人 / ケイ・エム・プロデュース 的情形: 别牌子的片 (值取自 javlibrary) 的旧 NFO / 母公司名 / 发行方写着这个来源名, 但它不是取值站 -> 规则照写、不进守卫, 旁证清单里能看到."""
    for i in range(1, 4):
        await _film(repo, f"SGKI-00{i}", "SHIGEKI", {"javlibrary": "SHIGEKI"}, "javlibrary")
    other = (
        {"javlibrary": "職業女子", side_site: "SHIGEKI"} if side_site != "javlibrary" else {"javlibrary": "職業女子"}
    )
    await _film(repo, "SGKI-010", "職業女子", other, "javlibrary")
    if side_site == "javlibrary":  # 母公司名写在另一个站的快照里
        await _film(repo, "SGKI-010", "職業女子", {"javlibrary": "職業女子", "local_nfo": "SHIGEKI"}, "javlibrary")
    videos = [video(f"SGKI-00{i}", label=20) for i in range(1, 4)] + [video("SGKI-010", label=21)]

    result = await _run(_handler(repo, FakeR18([], LABELS, videos), tmp_path))

    assert (await _rules(repo, FacetKind.PUBLISHER))["SHIGEKI"][0] == "縛激"
    assert result.publisher.raw_guarded_total == 0
    [side] = [s for s in result.publisher.side_evidence if s.name == "SHIGEKI"]
    assert side.films == 1 and side.samples == ["SGKI-010"] and side.site in {"local_nfo", side_site}
    assert await _names(repo, FacetKind.PUBLISHER) == {"縛激": 3, "職業女子": 1}


# --- 第 3 点: 防翻转补洞 ---


async def test_display_name_stays_when_the_dmm_votes_are_gone(repo: Repository, tmp_path: Path) -> None:
    """DMM 快照过期 (没票) 时保持上次显示名, 不翻回日文."""
    for i in range(1, 4):
        await _dmm_film(repo, f"FLIP-00{i}", "SODSTAR")
    videos = [video(f"FLIP-00{i}", label=11) for i in range(1, 4)]
    handler = _handler(repo, FakeR18([], LABELS, videos), tmp_path)
    await _run(handler)
    assert (await _rules(repo, FacetKind.PUBLISHER))["SOD star"][0] == "SODSTAR"
    for i in range(1, 4):  # 快照没了
        async with repo._write_session() as session:
            from amane.db.models import Metadata

            meta = (await session.exec(select(Metadata).where(col(Metadata.number) == f"FLIP-00{i}"))).one()
            meta.raw = {}
            session.add(meta)
            await session.commit()
    second = await _run(handler)
    assert (await _rules(repo, FacetKind.PUBLISHER))["SOD star"][0] == "SODSTAR"
    assert second.publisher.rules_changed == 0


async def test_brand_without_rule_still_remembers_a_display_name_that_is_in_use_and_is_a_dmm_spelling(
    repo: Repository, tmp_path: Path
) -> None:
    """不需要规则的牌子 (库里在用的名字就是显示名, r18dev 只有一个名字): DMM 另一种写法 (6 票比 5 票, 不到 2/3) 不会让显示名翻转."""
    labels = [*LABELS, (50, "Madonna", None)]
    for i in range(1, 6):
        await _dmm_film(repo, f"MAD-00{i}", "Madonna")
    for i in range(6, 12):
        await _dmm_film(repo, f"MAD-{i:03d}", "Madonna", dmm="MADONNA")
    videos = [video(f"MAD-{i:03d}", label=50) for i in range(1, 12)]

    result = await _run(_handler(repo, FakeR18([], labels, videos), tmp_path))

    assert await _names(repo, FacetKind.PUBLISHER) == {"Madonna": 11}
    assert [(c.old, c.new, c.held) for c in result.publisher.display_changes] == [("Madonna", "Madonna", True)]
    assert result.publisher.entities_renamed == 0 and result.publisher.rules_changed == 0


# --- 第 4 点: DMM 写法争用 ---


async def test_two_brands_picking_the_same_dmm_spelling_back_off(repo: Repository, tmp_path: Path) -> None:
    """两个牌子都挑中同一个 DMM 写法 -> 按争用退位, 各用自己的名字, 不会两个牌子写成同一个显示名."""
    for i in range(1, 4):
        await _dmm_film(repo, f"CON-00{i}", "Same Name")
        await _dmm_film(repo, f"CON-01{i}", "Same Name")
    videos = [video(f"CON-00{i}", label=10) for i in range(1, 4)] + [video(f"CON-01{i}", label=11) for i in range(1, 4)]
    await _run(_handler(repo, FakeR18([], LABELS, videos), tmp_path))
    assert await _names(repo, FacetKind.PUBLISHER) == {"SOD star": 3, "ももいろ家族": 3}


# --- 第 2/5 点: 撤销标记范围 ---


async def test_revert_marks_only_brands_that_really_changed(repo: Repository, tmp_path: Path) -> None:
    from tests.handlers.test_facet_names_revert import _setup

    handler, _ = await _setup(repo, tmp_path)
    sync_id, _r, ok, _e = await _task(repo, handler)
    assert ok
    _id, done, ok, _e = await _task(repo, handler, revert_task_id=sync_id)
    assert ok and done.revert is not None
    [marker] = await repo.list_reverts(FacetKind.STUDIO)
    assert {match_key("マックスエー"), match_key("エスワン")} <= set(marker.name_keys)  # 真改回了的牌子
    assert await repo.list_reverts(FacetKind.PUBLISHER) == []  # 没动过的类别不标
    # 再撤回同一个任务被拒绝, 不再多写标记.
    before = len(await repo.list_reverts())
    _id, _r, ok, error = await _task(repo, handler, revert_task_id=sync_id)
    assert not ok and error is not None
    assert len(await repo.list_reverts()) == before


# --- 第 7 点: 逐片结论 ---


async def test_film_level_rule_keeps_the_changed_name_after_rescraping_and_leaves_same_name_films_alone(
    repo: Repository, tmp_path: Path
) -> None:
    """逐片改过的片, 重刮后仍是改后的显示名; 同名的别的片 (没有逐片结论) 不被带走 (PRED-008 型); 撤回时逐片结论恢复."""
    for i in range(1, 4):
        await _film(repo, f"SGKI-00{i}", "SHIGEKI", {"javlibrary": "SHIGEKI"}, "javlibrary")
    videos = [video(f"SGKI-00{i}", label=20) for i in range(1, 4)] + [video("PRED-008", label=21)]
    handler = _handler(repo, FakeR18([], LABELS, videos), tmp_path)
    await _run(handler)
    assert (await _rules(repo, FacetKind.PUBLISHER))["SHIGEKI"][0] == "縛激"
    # PRED-008: 值取自旧 NFO, 写着 SHIGEKI (规则把它改成了縛激), 而 r18dev 说它属于職業女子.
    await repo.upsert_metadata(
        "PRED-008",
        publisher="SHIGEKI",
        raw={"local_nfo": {"publisher": "SHIGEKI"}},
        field_sources={"publisher": "local_nfo"},
        release="2020-06-01",
    )
    assert await _names(repo, FacetKind.PUBLISHER) == {"縛激": 4}

    result = await _run(handler)

    assert await _names(repo, FacetKind.PUBLISHER) == {"縛激": 3, "職業女子": 1}
    assert result.publisher.film_rules == 2  # 一部片两条结论 (改前的名字 + 站点原写法), 按条计
    async with repo._session() as session:
        rows = (await session.exec(select(FacetFilmRule))).all()
    assert {(r.source_name, r.target_name) for r in rows} == {
        ("縛激", "職業女子"),
        ("SHIGEKI", "職業女子"),
    }  # 键是 影片 + 字段 + 来源名

    pred = await repo.upsert_metadata(
        "PRED-008",
        publisher="SHIGEKI",
        raw={"local_nfo": {"publisher": "SHIGEKI"}},
        field_sources={"publisher": "local_nfo"},
        release="2020-06-01",
    )
    stranger = await repo.upsert_metadata("PRED-099", publisher="SHIGEKI", release="2020-06-01")
    assert pred.publisher == "職業女子"  # 重刮仍是改后的显示名
    assert stranger.publisher != "職業女子"  # 同名的另一部没有结论的片不被带走


# --- 第 8 点: 刮削时核对牌子 ---


async def test_scraping_a_same_name_film_of_another_brand_is_not_written_as_the_rule_target(
    repo: Repository, tmp_path: Path
) -> None:
    """SHIGEKI→縛激 规则存在, 刮进一部 r18dev 说属于職業女子 (label 21) 的片 (值取自 javlibrary): 保留原名; 编号一致的照常套用."""
    await _film(repo, "SGKI-001", "SHIGEKI", {"javlibrary": "SHIGEKI"}, "javlibrary")
    await _film(repo, "SGKI-002", "SHIGEKI", {"javlibrary": "SHIGEKI"}, "javlibrary")
    handler = _handler(repo, FakeR18([], LABELS, [video("SGKI-001", label=20), video("SGKI-002", label=20)]), tmp_path)
    await _run(handler)
    assert (await _rules(repo, FacetKind.PUBLISHER))["SHIGEKI"][0] == "縛激"

    meta = await repo.upsert_metadata(
        "SGKI-099",
        publisher="SHIGEKI",
        raw={"javlibrary": {"publisher": "SHIGEKI"}, "r18dev:jp": {"publisher": "職業女子", "label_id": 21}},
        field_sources={"publisher": "javlibrary"},
        release="2020-06-01",
    )
    assert meta.publisher == "SHIGEKI"  # 牌子编号不一致: 不套规则
    same = await repo.upsert_metadata(
        "SGKI-098",
        publisher="SHIGEKI",
        raw={"javlibrary": {"publisher": "SHIGEKI"}, "r18dev:jp": {"publisher": "縛激", "label_id": 20}},
        field_sources={"publisher": "javlibrary"},
        release="2020-06-01",
    )
    assert same.publisher == "縛激"  # 编号一致: 照常套用
    # 取值站是 dmm / r18dev 的数据冲突 (AEG-003 型) 照常套规则, 与同步列清单交人看的口径一致.
    dmm = await repo.upsert_metadata(
        "AEG-003",
        publisher="SHIGEKI",
        raw={"dmm": {"publisher": "SHIGEKI"}, "r18dev:jp": {"publisher": "職業女子", "label_id": 21}},
        field_sources={"publisher": "dmm"},
        release="2020-06-01",
    )
    assert dmm.publisher == "縛激"


async def test_other_brands_film_keeps_the_name_level_rule_and_is_moved_to_its_own_display_name(
    repo: Repository, tmp_path: Path
) -> None:
    """N1(a): 规则存在后刮进一部别家的片 (值取自 javlibrary, 写 SHIGEKI, r18dev 说属于職業女子). 同步后规则还在, 这部片改成自己牌子的显示名并记逐片结论;
    之后刮进的自家片落在縛激, 别家的片重刮仍是職業女子, 再同步零变化."""
    for i in range(1, 4):
        await _film(repo, f"SGKI-00{i}", "SHIGEKI", {"javlibrary": "SHIGEKI"}, "javlibrary")
    videos = [video(f"SGKI-00{i}", label=20) for i in range(1, 6)] + [video("SGKI-099", label=21)]
    handler = _handler(repo, FakeR18([], LABELS, videos), tmp_path)
    await _run(handler)
    r18dev_other = {"javlibrary": {"publisher": "SHIGEKI"}, "r18dev:jp": {"publisher": "職業女子", "label_id": 21}}
    other = await repo.upsert_metadata(
        "SGKI-099",
        publisher="SHIGEKI",
        raw=r18dev_other,
        field_sources={"publisher": "javlibrary"},
        release="2020-06-01",
    )
    assert other.publisher == "SHIGEKI"

    second = await _run(handler)

    assert (await _rules(repo, FacetKind.PUBLISHER))["SHIGEKI"][0] == "縛激"  # 规则还在
    assert await _names(repo, FacetKind.PUBLISHER) == {"縛激": 3, "職業女子": 1}
    assert second.publisher.film_rules >= 1
    for _round in range(2):  # 重刮 + 同步连做两轮, 名字稳定
        mine = await _film(repo, "SGKI-005", "SHIGEKI", {"javlibrary": "SHIGEKI"}, "javlibrary")
        del mine
        again = await repo.upsert_metadata(
            "SGKI-099",
            publisher="SHIGEKI",
            raw=r18dev_other,
            field_sources={"publisher": "javlibrary"},
            release="2020-06-01",
        )
        assert again.publisher == "職業女子"
        result = await _run(handler)
        assert await _names(repo, FacetKind.PUBLISHER) == {"縛激": 4, "職業女子": 1}
        assert (await _rules(repo, FacetKind.PUBLISHER))["SHIGEKI"][0] == "縛激"
        assert result.publisher.rules_removed == 0 and result.publisher.film_changes == 0


async def test_data_conflict_film_with_dmm_as_value_source_never_flips_between_rescrape_and_sync(
    repo: Repository, tmp_path: Path
) -> None:
    """N1(b) AEG-003 型: 值取自 DMM、r18dev 说属于別家. 规则照套, 同步每次都把它列进冲突清单 (番号、来源名、r18dev 的牌子), 连做两轮重刮 + 同步值不来回翻."""
    from tests.handlers.test_facet_names_by_film import MAKERS

    for i in range(1, 4):
        await repo.upsert_metadata(
            f"WZ-00{i}",
            studio="ワンズファクトリー",
            raw={"javlibrary": {"studio": "ワンズファクトリー"}},
            field_sources={"studio": "javlibrary"},
            release="2020-06-01",
        )
    dmm_raw = {"dmm": {"studio": "ワンズファクトリー"}, "r18dev:jp": {"studio": "ナンパJAPAN", "maker_id": 2}}

    async def scrape() -> str | None:
        meta = await repo.upsert_metadata(
            "AEG-003", studio="ワンズファクトリー", raw=dmm_raw, field_sources={"studio": "dmm"}, release="2020-06-01"
        )
        return meta.studio

    await scrape()
    videos = [video(f"WZ-00{i}", maker=1) for i in range(1, 4)] + [video("AEG-003", maker=2)]
    handler = _handler(repo, FakeR18(MAKERS, [], videos), tmp_path)
    for _round in range(3):
        result = await _run(handler)
        conflicts = [c for c in result.studio.by_film_conflicts if "AEG-003" in c.samples]
        assert conflicts and conflicts[0].others == ["NANPA JAPAN"]  # 每次同步都列: 番号、来源名、r18dev 的牌子
        assert await _names(repo, FacetKind.STUDIO) == {"WANZ FACTORY": 4}
        assert await scrape() == "WANZ FACTORY"  # 重刮: dmm 取值站照常套规则
        assert await _names(repo, FacetKind.STUDIO) == {"WANZ FACTORY": 4}


async def test_revert_removes_the_film_level_rules_the_sync_created(repo: Repository, tmp_path: Path) -> None:
    for i in range(1, 4):
        await _film(repo, f"SGKI-00{i}", "SHIGEKI", {"javlibrary": "SHIGEKI"}, "javlibrary")
    videos = [video(f"SGKI-00{i}", label=20) for i in range(1, 4)] + [video("PRED-008", label=21)]
    handler = _handler(repo, FakeR18([], LABELS, videos), tmp_path)
    await _task(repo, handler)
    await repo.upsert_metadata(
        "PRED-008",
        publisher="SHIGEKI",
        raw={"local_nfo": {"publisher": "SHIGEKI"}},
        field_sources={"publisher": "local_nfo"},
        release="2020-06-01",
    )
    sync_id, _r, ok, _e = await _task(repo, handler)
    assert ok
    async with repo._session() as session:
        assert (await session.exec(select(FacetFilmRule))).all()

    _id, done, ok, error = await _task(repo, handler, revert_task_id=sync_id)

    assert ok, error
    assert done.revert is not None and done.revert.publisher.film_rules_removed >= 1
    async with repo._session() as session:
        assert (await session.exec(select(FacetFilmRule))).all() == []
    assert "職業女子" not in await _names(repo, FacetKind.PUBLISHER)


# --- N2 / N3: 手动写入与删片 ---


async def _setup_film_rules(repo: Repository, tmp_path: Path) -> tuple[Any, int]:
    """同步后 PRED-008 (別家的片) 有逐片结论; 返回 (handler, PRED-008 的 id)."""
    for i in range(1, 4):
        await _film(repo, f"SGKI-00{i}", "SHIGEKI", {"javlibrary": "SHIGEKI"}, "javlibrary")
    videos = [video(f"SGKI-00{i}", label=20) for i in range(1, 4)] + [video("PRED-008", label=21)]
    handler = _handler(repo, FakeR18([], LABELS, videos), tmp_path)
    await _run(handler)
    pred = await repo.upsert_metadata(
        "PRED-008",
        publisher="SHIGEKI",
        raw={"local_nfo": {"publisher": "SHIGEKI"}},
        field_sources={"publisher": "local_nfo"},
        release="2020-06-01",
    )
    await _run(handler)
    assert pred.id is not None
    return handler, pred.id


async def _film_rule_ids(repo: Repository) -> set[int]:
    async with repo._session() as session:
        return {r.metadata_id for r in (await session.exec(select(FacetFilmRule))).all()}


async def test_manual_write_is_not_overridden_by_the_film_level_rule_and_removes_it(
    repo: Repository, tmp_path: Path
) -> None:
    """N2: 用户手动把厂牌改成縛激, 逐片结论不再把它改回職業女子; 这部片这个字段的逐片结论被删掉, 之后别的写入也不改回."""
    from amane.db.repo_types import WriteMode

    _, pred_id = await _setup_film_rules(repo, tmp_path)
    assert pred_id in await _film_rule_ids(repo)

    manual = await repo.update_metadata(pred_id, mode=WriteMode.MANUAL, publisher="縛激")
    assert manual is not None and manual.publisher == "縛激"
    assert pred_id not in await _film_rule_ids(repo)
    later = await repo.update_metadata(pred_id, mode=WriteMode.MANUAL, title="别的字段")
    assert later is not None and later.publisher == "縛激"


async def test_deleting_a_film_removes_its_film_level_rules_for_all_three_entry_points(
    repo: Repository, tmp_path: Path
) -> None:
    """N3: 单个删除 / 批量删除 / 合并条目删掉来源条目, 逐片结论都不残留; 编号复用时新片不受影响."""
    _, pred_id = await _setup_film_rules(repo, tmp_path)
    assert pred_id in await _film_rule_ids(repo)
    assert await repo.delete_metadata(pred_id)
    assert pred_id not in await _film_rule_ids(repo)
    fresh = await repo.upsert_metadata("ABC-123", publisher="SHIGEKI", release="2021-01-01")
    assert fresh.id == pred_id  # SQLite 复用了最大的编号
    assert fresh.publisher != "職業女子"

    # 批量删除.
    sgki = await repo.upsert_metadata("SGKI-001", publisher="SHIGEKI", release="2020-06-01")
    assert sgki.id is not None
    await _add_film_rule(repo, sgki.id)
    assert sgki.id in await _film_rule_ids(repo)
    assert await repo.batch_delete_metadata([sgki.id]) == (1, 0)
    assert sgki.id not in await _film_rule_ids(repo)

    # 合并条目: 来源条目被删.
    target = await repo.upsert_metadata("SGKI-002", publisher="縛激", release="2020-06-01")
    source = await repo.upsert_metadata("SGKI-002", variant="x", publisher="縛激", release="2020-06-01")
    assert target.id is not None and source.id is not None
    await _add_film_rule(repo, source.id)
    await repo.merge_metadata_entries(target.id, [source.id])
    assert source.id not in await _film_rule_ids(repo)


async def _add_film_rule(repo: Repository, metadata_id: int) -> None:
    await repo.upsert_film_rules(FacetKind.PUBLISHER, [(metadata_id, "SHIGEKI", "職業女子")], task_id=None)


async def test_film_rules_revert_in_newest_first_order_leaves_nothing_behind(repo: Repository) -> None:
    """P8: 任务 101 写下 X→A, 任务 102 改成 X→B; 先撤 102 再撤 101, 结论表里什么都不剩 (改回旧值时任务号也恢复)."""
    await repo.upsert_film_rules(FacetKind.PUBLISHER, [(7, "X", "A")], task_id=101)
    await repo.upsert_film_rules(FacetKind.PUBLISHER, [(7, "X", "B")], task_id=102)

    assert await repo.revert_film_rules(FacetKind.PUBLISHER, 102) == (0, 1, 0)
    async with repo._session() as session:
        [row] = (await session.exec(select(FacetFilmRule))).all()
    assert (row.target_name, row.task_id) == ("A", 101)
    assert await repo.revert_film_rules(FacetKind.PUBLISHER, 101) == (1, 0, 0)
    assert await _film_rule_ids(repo) == set()


async def test_new_film_rule_retargets_the_films_other_conclusions_and_drops_the_one_that_would_flip_back(
    repo: Repository,
) -> None:
    """P10 的 (縛激→職業女子) 一行: 这部片有了新结论后, 别的来源名的旧结论跟着改成新目标, 来源名等于新目标的删掉."""
    await repo.upsert_film_rules(FacetKind.PUBLISHER, [(7, "SHIGEKI", "職業女子"), (7, "縛激", "職業女子")], task_id=1)
    await repo.upsert_film_rules(FacetKind.PUBLISHER, [(7, "SHIGEKI", "縛激")], task_id=2)
    async with repo._session() as session:
        rows = {r.source_name: r.target_name for r in (await session.exec(select(FacetFilmRule))).all()}
    assert rows == {"SHIGEKI": "縛激"}


async def test_film_rules_are_rechecked_when_r18dev_corrects_the_films_brand(repo: Repository, tmp_path: Path) -> None:
    """P10: r18dev 把 PRED-008 改回属于縛激 (label 20) 之后再同步: 片改成縛激, 逐片结论跟着改, 之后重刮仍是縛激."""
    for i in range(1, 4):
        await _film(repo, f"SGKI-00{i}", "SHIGEKI", {"javlibrary": "SHIGEKI"}, "javlibrary")
    r18 = FakeR18([], LABELS, [*(video(f"SGKI-00{i}", label=20) for i in range(1, 4)), video("PRED-008", label=21)])
    handler = _handler(repo, r18, tmp_path)
    await _run(handler)
    raw: dict[str, dict[str, object]] = {"local_nfo": {"publisher": "SHIGEKI"}}
    pred = await repo.upsert_metadata(
        "PRED-008", publisher="SHIGEKI", raw=raw, field_sources={"publisher": "local_nfo"}, release="2020-06-01"
    )
    await _run(handler)
    assert (await _names(repo, FacetKind.PUBLISHER)) == {"縛激": 3, "職業女子": 1}

    for row in r18.videos:
        if row["dvd_id"] == "PRED-008":
            row["label_id"] = 20
    await _run(handler)

    assert await _names(repo, FacetKind.PUBLISHER) == {"縛激": 4}
    again = await repo.upsert_metadata(
        "PRED-008", publisher="SHIGEKI", raw=raw, field_sources={"publisher": "local_nfo"}, release="2020-06-01"
    )
    assert pred.id == again.id and again.publisher == "縛激"
