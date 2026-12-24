"""系列清单作品的番号改名: 旧写法改成修正后的写法、按 cid / 同键认出同一部、写法对齐片库."""

from typing import TYPE_CHECKING

import pytest
from sqlmodel import col, select, update

from amane.crawlers.models import SeriesWork
from amane.crawlers.series_facets import WorkSource
from amane.db.models import SeriesCatalogWork, SeriesWorkStatus
from amane.db.repos.series_work_numbers import rename_work

if TYPE_CHECKING:
    from amane.db.repository import Repository


async def _catalog(repo: Repository) -> int:
    seed = await repo.upsert_metadata("SEED-001", series="系列甲")
    [ref] = await repo.list_series_without_catalog()
    catalog = await repo.link_series_catalog(ref.id, "100", "系列甲")
    assert catalog.id is not None and seed.id is not None
    await repo.delete_metadata(seed.id)  # 留着会作为「一览没列出的影片」出现在清单里
    return catalog.id


async def _store_as(repo: Repository, catalog_id: int, renames: dict[str, str]) -> None:
    """把已入库作品的番号改回旧写法 (模拟旧代码留下的行)."""
    async with repo._write_session() as session:
        for new, old in renames.items():
            await session.exec(
                update(SeriesCatalogWork)
                .where(col(SeriesCatalogWork.catalog_id) == catalog_id, col(SeriesCatalogWork.number) == new)
                .values(number=old)
            )
        await session.commit()


async def _numbers(repo: Repository, catalog_id: int) -> dict[str, SeriesCatalogWork]:
    return {w.number: w for w in await repo.list_series_catalog_works(catalog_id)}


@pytest.mark.asyncio(loop_scope="function")
async def test_stale_numbers_are_renamed_by_cid_and_by_repair(repo: Repository) -> None:
    """旧代码留下的写法: 按 cid 认出的改成这次一览的写法; 一览不再给出的单条按修正规则改名; 合不上的照旧新建."""
    catalog_id = await _catalog(repo)
    await repo.apply_series_works(
        catalog_id,
        [
            SeriesWork(number="T38-009", content_id="55t3800009", title="甲"),
            SeriesWork(number="MUGE-003", content_id="muge000003", title="乙"),
        ],
    )
    await repo.apply_series_works(catalog_id, [SeriesWork(number="SDMM-192", title="丙")], site=WorkSource.MGSTAGE)
    await _store_as(repo, catalog_id, {"T38-009": "55T38-9", "MUGE-003": "MUGE0-3", "SDMM-192": "107SDMM-192Z"})
    first = await _numbers(repo, catalog_id)
    assert set(first) == {"55T38-9", "MUGE0-3", "107SDMM-192Z"}

    added = await repo.apply_series_works(
        catalog_id,
        [
            SeriesWork(number="T38-9", content_id="55t3800009", title="甲"),  # 一览给的写法也可以不规范
            SeriesWork(number="MUGE0-3", content_id="muge000003", title="乙"),  # 补零过多的 cid 按 cid 取番号
        ],
    )

    rows = await _numbers(repo, catalog_id)
    assert added == 0
    assert set(rows) == {"T38-009", "MUGE-003", "SDMM-192"}
    assert rows["T38-009"].id == first["55T38-9"].id and rows["SDMM-192"].id == first["107SDMM-192Z"].id
    assert rows["SDMM-192"].listed_on == {"mgstage": True}  # DMM 刷新不动 MGStage 的标记


@pytest.mark.asyncio(loop_scope="function")
async def test_old_row_of_a_work_merged_from_two_cids_does_not_linger(repo: Repository) -> None:
    """旧写法 ``MUGE0-3`` (补零过多的 cid) 与 ``MUGE-003`` (另一个 cid) 各一条; 这次一览把两个 cid 并成 ``MUGE-003``, cid 写进了
    同号那条: 旧写法那条不该留成「来源已无」的第二张卡, 并进同一条, 首见时间取早的."""
    catalog_id = await _catalog(repo)
    await repo.apply_series_works(catalog_id, [SeriesWork(number="MUGE-003", content_id="muge000003", title="乙")])
    await repo.apply_series_works(catalog_id, [SeriesWork(number="MUGE-004", content_id="muge0004", title="丁")])
    await _store_as(repo, catalog_id, {"MUGE-003": "MUGE0-3", "MUGE-004": "MUGE-003"})
    async with repo._write_session() as session:
        row = (
            await session.exec(
                select(SeriesCatalogWork).where(
                    col(SeriesCatalogWork.catalog_id) == catalog_id, col(SeriesCatalogWork.number) == "MUGE-003"
                )
            )
        ).one()
        row.content_id = "muge0003"
        session.add(row)
        await session.commit()
    old = await _numbers(repo, catalog_id)

    await repo.apply_series_works(
        catalog_id,
        [
            SeriesWork(number="MUGE0-3", content_id="muge000003", title="乙"),
            SeriesWork(number="MUGE-003", content_id="muge0003", title="乙"),
        ],
    )

    rows = await _numbers(repo, catalog_id)
    assert list(rows) == ["MUGE-003"]
    assert rows["MUGE-003"].in_source and rows["MUGE-003"].listed_on == {"dmm": True}
    assert rows["MUGE-003"].first_seen_at == min(old["MUGE0-3"].first_seen_at, old["MUGE-003"].first_seen_at)


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("stored", "listed", "expected"),
    [
        pytest.param("日文标题", "English title", "日文标题", id="english-fallback-keeps-japanese"),
        pytest.param("日文标题", "新しい日文标题", "新しい日文标题", id="japanese-updates"),
        pytest.param("Old English", "New English", "New English", id="english-updates-english"),
        pytest.param("Old English", None, "Old English", id="empty-keeps"),
    ],
)
async def test_refresh_does_not_replace_japanese_title_with_english(
    repo: Repository, stored: str, listed: str | None, expected: str
) -> None:
    catalog_id = await _catalog(repo)
    await repo.apply_series_works(catalog_id, [SeriesWork(number="ABC-001", content_id="abc00001", title=stored)])
    await repo.apply_series_works(catalog_id, [SeriesWork(number="ABC-001", content_id="abc00001", title=listed)])
    assert (await _numbers(repo, catalog_id))["ABC-001"].title == expected


@pytest.mark.asyncio(loop_scope="function")
async def test_mgstage_store_and_tail_letters_fold_into_the_work(repo: Repository) -> None:
    """MGStage 的 ``107SDJS-344V`` (门店码 + 特典版尾巴) 并进同号作品, 不另出一张卡; 旧行一并并掉, 字段以 DMM 的为准."""
    catalog_id = await _catalog(repo)
    await repo.apply_series_works(
        catalog_id, [SeriesWork(number="SDJS-344", content_id="1sdjs00344", title="DMM の題名")]
    )
    await repo.apply_series_works(
        catalog_id, [SeriesWork(number="SDJS-344", title="MGS の題名")], site=WorkSource.MGSTAGE
    )
    await _store_as(repo, catalog_id, {"SDJS-344": "107SDJS-344V"})  # 先改 DMM 那条, 再补回 DMM 行
    await repo.apply_series_works(
        catalog_id, [SeriesWork(number="SDJS-344", content_id="1sdjs00344", title="DMM の題名")]
    )

    await repo.apply_series_works(
        catalog_id, [SeriesWork(number="107SDJS-344V", title="【特典版】MGS の題名")], site=WorkSource.MGSTAGE
    )

    rows = await _numbers(repo, catalog_id)
    assert list(rows) == ["SDJS-344"]
    assert (rows["SDJS-344"].title, rows["SDJS-344"].listed_on) == ("DMM の題名", {"dmm": True, "mgstage": True})


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("library", "listed", "expected"),
    [
        pytest.param(["AV-66"], "AV-066", "AV-66", id="zero-padding"),
        pytest.param(["24ID-017"], "ID-017", "24ID-017", id="digit-label-prefix"),
        pytest.param(["T38-009"], "T38-009", "T38-009", id="already-same"),
        # 片库里同键的写法不止一种: 认不准是哪一部, 不改.
        pytest.param(["24ID-017", "25ID-017"], "ID-017", "ID-017", id="ambiguous-library"),
        # 带尾巴的写法没有键, 不拿去对齐 (版本不当成正片).
        pytest.param(["GAS-519"], "GAS-519SP", "GAS-519SP", id="variant-not-aligned"),
        pytest.param([], "AV-066", "AV-066", id="not-in-library"),
    ],
)
async def test_numbers_align_with_library_spelling(
    repo: Repository, library: list[str], listed: str, expected: str
) -> None:
    catalog_id = await _catalog(repo)
    for number in library:
        await repo.upsert_metadata(number, title=number)

    await repo.apply_series_works(catalog_id, [SeriesWork(number=listed, content_id="x00001", title="t")])

    assert list(await _numbers(repo, catalog_id)) == [expected]


@pytest.mark.asyncio(loop_scope="function")
async def test_aligned_spelling_is_stable_across_refreshes(repo: Repository) -> None:
    """对齐过的写法下次刷新不被改回 (按 cid 与同键认出同一部), MGStage 也不因写法不同另建一条、不算新片."""
    catalog_id = await _catalog(repo)
    await repo.upsert_metadata("AV-66", title="t")
    await repo.upsert_metadata("259LUXU-1234", title="t")
    await repo.apply_series_works(catalog_id, [SeriesWork(number="AV-066", content_id="h_186av00066", title="t")])
    await repo.apply_series_works(catalog_id, [SeriesWork(number="LUXU-1234", title="t")], site=WorkSource.MGSTAGE)
    first = await _numbers(repo, catalog_id)
    assert set(first) == {"AV-66", "259LUXU-1234"}

    for _ in range(2):
        assert await repo.apply_series_works(catalog_id, [SeriesWork(number="AV-066", content_id="h_186av00066")]) == 0
        new = await repo.apply_series_works(catalog_id, [SeriesWork(number="259LUXU-1234")], site=WorkSource.MGSTAGE)
        assert new == 0

    rows = await _numbers(repo, catalog_id)
    assert {n: r.id for n, r in rows.items()} == {n: r.id for n, r in first.items()}
    detail = await repo.get_series_catalog_detail(catalog_id)
    assert detail is not None
    assert {row.work.number: row.status for row in detail.works} == {
        "AV-66": SeriesWorkStatus.METADATA_ONLY,
        "259LUXU-1234": SeriesWorkStatus.METADATA_ONLY,
    }


@pytest.mark.asyncio(loop_scope="function")
async def test_rename_work_refuses_a_taken_number(repo: Repository) -> None:
    """目标番号已被清单里另一条占用时不改, 映射不动; 改名后映射跟着换, 种类与首次发现时间不丢."""
    catalog_id = await _catalog(repo)
    await repo.apply_series_works(catalog_id, [SeriesWork(number="AB-001"), SeriesWork(number="AB-002")])
    async with repo._write_session() as session:
        rows = list(
            (await session.exec(select(SeriesCatalogWork).where(col(SeriesCatalogWork.catalog_id) == catalog_id))).all()
        )
        taken = {row.number: row for row in rows}
        first, second = taken["AB-001"], taken["AB-002"]
        seen_at = first.first_seen_at

        assert await rename_work(session, first, "AB-002", taken) is False
        assert await rename_work(session, first, "AB-001", taken) is False  # 同名不算改
        assert taken == {"AB-001": first, "AB-002": second}
        assert await rename_work(session, first, "AB-003", taken) is True
        assert taken == {"AB-003": first, "AB-002": second}
        await session.commit()

    rows_after = await _numbers(repo, catalog_id)
    assert set(rows_after) == {"AB-002", "AB-003"} and rows_after["AB-003"].first_seen_at == seen_at
