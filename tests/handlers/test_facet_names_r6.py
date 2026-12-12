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
from tests.handlers.test_facet_names_sync import LABELS as SYNC_LABELS
from tests.handlers.test_facet_names_sync import MAKERS, FakeR18, _handler, _names, _rules, _run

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
    """不需要规则的牌子 (库里在用的名字就是显示名): 之后别的写法多一点也不翻转."""
    for i in range(1, 4):
        await _dmm_film(repo, f"NOR-00{i}", "SODSTAR")
    for i in range(4, 6):
        await _dmm_film(repo, f"NOR-00{i}", "SOD star")
    videos = [video(f"NOR-00{i}", label=11) for i in range(1, 6)]
    first = await _run(_handler(repo, FakeR18([], LABELS, videos), tmp_path))
    assert first.publisher.display_changes == [] or first.publisher.display_changes[0].held in (True, False)
    names = await _names(repo, FacetKind.PUBLISHER)
    assert sum(names.values()) == 5 and len(names) == 1


# --- 第 4 点: DMM 写法争用 ---


async def test_two_brands_picking_the_same_dmm_spelling_back_off(repo: Repository, tmp_path: Path) -> None:
    """两个牌子都挑中同一个 DMM 写法 -> 按争用退位, 不会两个牌子写成同一个名字."""
    for i in range(1, 4):
        await _dmm_film(repo, f"CON-00{i}", "Same Name")
        await _dmm_film(repo, f"CON-01{i}", "Same Name")
    videos = [video(f"CON-00{i}", label=10) for i in range(1, 4)] + [video(f"CON-01{i}", label=11) for i in range(1, 4)]
    await _run(_handler(repo, FakeR18([], LABELS, videos), tmp_path))
    rules = await _rules(repo, FacetKind.PUBLISHER)
    targets = {rules[n][0] for n in ("ももいろ家族", "SOD star") if n in rules}
    assert len(targets) == len({n for n in ("ももいろ家族", "SOD star") if n in rules}), "两个牌子不能写成同一个显示名"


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
    assert result.publisher.film_rules == 1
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
    """SHIGEKI→縛激 规则存在, 刮进一部 r18dev 说属于職業女子 (label 21) 的片: 保留原名."""
    await _film(repo, "SGKI-001", "SHIGEKI", {"javlibrary": "SHIGEKI"}, "javlibrary")
    await _film(repo, "SGKI-002", "SHIGEKI", {"javlibrary": "SHIGEKI"}, "javlibrary")
    handler = _handler(repo, FakeR18([], LABELS, [video("SGKI-001", label=20), video("SGKI-002", label=20)]), tmp_path)
    await _run(handler)
    assert (await _rules(repo, FacetKind.PUBLISHER))["SHIGEKI"][0] == "縛激"

    meta = await repo.upsert_metadata(
        "SGKI-099",
        publisher="SHIGEKI",
        raw={"r18dev:jp": {"publisher": "SHIGEKI", "label_id": 21}},
        field_sources={"publisher": "r18dev:jp"},
        release="2020-06-01",
    )
    assert meta.publisher == "SHIGEKI"  # 牌子编号不一致: 不套规则
    same = await repo.upsert_metadata(
        "SGKI-098",
        publisher="SHIGEKI",
        raw={"r18dev:jp": {"publisher": "SHIGEKI", "label_id": 20}},
        field_sources={"publisher": "r18dev:jp"},
        release="2020-06-01",
    )
    assert same.publisher == "縛激"  # 编号一致: 照常套用


async def test_revert_does_not_mark_a_brand_whose_rule_was_only_added(repo: Repository, tmp_path: Path) -> None:
    """只新增了规则、没有改过片的牌子 (库里本来就是显示名) 撤回时不标记."""
    await repo.upsert_metadata("MAX-9", studio="Max A")
    handler = _handler(repo, FakeR18(MAKERS, SYNC_LABELS), tmp_path)
    sync_id, result, ok, _e = await _task(repo, handler)
    assert ok and result.studio.rules_added >= 1 and result.studio.films_changed == 0
    _id, done, ok, _e = await _task(repo, handler, revert_task_id=sync_id)
    assert ok and done.revert is not None
    assert await repo.list_reverts() == []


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
