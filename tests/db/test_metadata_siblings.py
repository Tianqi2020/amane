"""同号两部片: 仓库按 (number, variant) 取与写, 兄弟条目列表, 区分值的挑选规则."""

import pytest

from amane.db.models import Metadata
from amane.db.repository import Repository
from amane.db.siblings import folder_label, match_sibling, new_variant_label, year_of, years_of


@pytest.mark.asyncio(loop_scope="function")
async def test_get_and_upsert_by_variant(repo: Repository) -> None:
    main = await repo.upsert_metadata("ABC-123", title="main")
    other = await repo.upsert_metadata("abc-123", variant="2009", title="other")
    assert main.id != other.id
    assert (main.variant, other.variant) == ("", "2009")

    assert (await repo.get_metadata_by_number("ABC-123")).id == main.id  # type: ignore[union-attr]
    assert (await repo.get_metadata_by_number("ABC-123", "2009")).id == other.id  # type: ignore[union-attr]
    assert await repo.get_metadata_by_number("ABC-123", "2010") is None

    # 同 (number, variant) 再写是更新, 不新建; 另一条不受影响.
    again = await repo.upsert_metadata("ABC-123", variant="2009", title="other 2")
    assert again.id == other.id and again.title == "other 2"
    assert (await repo.get_metadata_by_number("ABC-123")).title == "main"  # type: ignore[union-attr]


@pytest.mark.asyncio(loop_scope="function")
async def test_list_by_number_main_first(repo: Repository) -> None:
    second = await repo.upsert_metadata("ABC-123", variant="2009")
    main = await repo.upsert_metadata("ABC-123")
    third = await repo.upsert_metadata("ABC-123", variant="2")
    await repo.upsert_metadata("ABC-124")
    rows = await repo.list_metadata_by_number("abc-123")
    assert [m.id for m in rows] == [main.id, second.id, third.id]
    assert await repo.list_metadata_by_number("NONE-001") == []


def _meta(id_: int, variant: str = "", release: str | None = None) -> Metadata:
    return Metadata(id=id_, number="ABC-123", variant=variant, release=release)


def test_year_helpers() -> None:
    assert year_of("2009-12-28") == 2009
    assert year_of("n/a") is None and year_of(None) is None
    meta = Metadata(number="X-1", release="2010-01-01", release_digital="2009-12-20")
    assert years_of(meta) == {2009, 2010}


def test_match_sibling_prefers_variant_then_release_year() -> None:
    main = _meta(1, release="2015-05-05")
    by_variant = _meta(2, "2009")
    by_release = _meta(3, "2", release="2009-03-03")
    siblings = [main, by_release, by_variant]
    assert match_sibling(siblings, 2009) is by_variant
    assert match_sibling(siblings, 2015) is main
    assert match_sibling(siblings, 2015, exclude_id=1) is None
    assert match_sibling([main, by_release], 2009) is by_release
    assert match_sibling(siblings, None) is None
    assert match_sibling(siblings, 1999) is None
    # 跨年发售差一年: 只在用户已确认是另一部片时 (near) 放宽; 只有一个候选时取它, 两个都差一年就不猜.
    assert match_sibling(siblings, 2016) is None
    assert match_sibling(siblings, 2016, near=True) is main
    assert match_sibling([main, by_release], 2010, near=True) is by_release
    assert match_sibling([_meta(4, "2009"), _meta(5, "2011")], 2010, near=True) is None


def test_new_variant_label() -> None:
    assert new_variant_label([""], 2009) == "2009"
    assert new_variant_label(["", "2009"], 2009) == "2"
    assert new_variant_label(["", "2009", "2"], None) == "3"
    assert new_variant_label([""], None) == "2"


def test_folder_label_prefers_variant_year_then_release_year_then_serial() -> None:
    main = Metadata(id=1, number="ABC-123", release="2015-01-01")
    by_year = Metadata(id=2, number="ABC-123", variant="2009", release="2011-03-03")
    serial = Metadata(id=3, number="ABC-123", variant="2", release="2012-04-04")
    no_year = Metadata(id=4, number="ABC-123", variant="3")
    everyone = [main, by_year, serial, no_year]
    assert folder_label(by_year, everyone) == "2009"  # variant 是年份: 用它, 不用发行年份
    assert folder_label(serial, everyone) == "2012"  # variant 是序号: 用发行年份
    assert folder_label(main, everyone) == "2015"
    assert folder_label(no_year, everyone) == "3"  # 没有年份: 用 variant 序号
    assert folder_label(Metadata(id=5, number="ABC-123"), everyone) is None  # 主条目没年份也没 variant: 无从区分


def test_folder_label_falls_back_to_serial_when_year_taken() -> None:
    main = Metadata(id=1, number="ABC-123", release="2015-01-01")
    twin = Metadata(id=2, number="ABC-123", variant="2", release="2015-06-06")
    assert folder_label(twin, [main, twin]) == "2"
    assert folder_label(main, [main, twin]) is None
