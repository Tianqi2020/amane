"""(fork) 审核列表的服务端排序: 默认顺序不变, 各字段升降序, 空值最后, 非法值 422, 翻页接得上."""

from typing import TYPE_CHECKING, Any

import pytest

from amane.db.models import (
    FacetKind,
    IdentityVerdict,
    NfoFieldReview,
    NfoReviewStatus,
)
from amane.enums import MetadataField

from .test_facet_dedup_reviews import _pending
from .test_unmask_records import _tags, _title

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _ids(client: AsyncClient, url: str, **params: Any) -> list[int]:
    resp = await client.get(url, params=params)
    assert resp.status_code == 200, resp.text
    return [i["id"] for i in resp.json()["items"]]


async def _expect(client: AsyncClient, url: str, sort: str, asc: list[int], desc: list[int], **base: Any) -> None:
    """逐字段验升序、降序, 并验翻页 (第 1 条 + 其余 == 整页)."""
    assert await _ids(client, url, sort=sort, order="asc", **base) == asc, (sort, "asc")
    assert await _ids(client, url, sort=sort, order="desc", **base) == desc, (sort, "desc")
    first = await _ids(client, url, sort=sort, order="asc", limit=1, **base)
    rest = await _ids(client, url, sort=sort, order="asc", offset=1, **base)
    assert first + rest == asc, (sort, "page")
    # 只给 sort 不给 order: 默认升序
    assert await _ids(client, url, sort=sort, **base) == asc, (sort, "default order")


async def _invalid(client: AsyncClient, url: str) -> None:
    assert (await client.get(url, params={"sort": "bogus"})).status_code == 422
    assert (await client.get(url, params={"sort": "number", "order": "up"})).status_code == 422


async def test_nfo_reviews_sort(client: AsyncClient, repo: Repository) -> None:
    b = await repo.upsert_metadata("BBB-001", title="b")
    a = await repo.upsert_metadata("AAA-001", title="a")
    assert a.id is not None and b.id is not None

    def review(field: MetadataField, status: NfoReviewStatus, confidence: float | None = None) -> NfoFieldReview:
        return NfoFieldReview(
            metadata_id=0, field=field, status=status, nfo_value="x", online_value="y", confidence=confidence
        )

    await repo.replace_nfo_reviews(b.id, [review(MetadataField.TITLE, NfoReviewStatus.PENDING)])
    await repo.replace_nfo_reviews(
        a.id,
        [review(MetadataField.TAGS, NfoReviewStatus.LLM, 0.9), review(MetadataField.TITLE, NfoReviewStatus.PENDING)],
    )
    rows, _ = await repo.list_nfo_reviews(limit=10)
    by = {(r.number, r.review.field): r.review.id for r in rows}
    bt, at, atl = (
        by[("BBB-001", MetadataField.TITLE)],
        by[("AAA-001", MetadataField.TAGS)],
        by[("AAA-001", MetadataField.TITLE)],
    )
    assert bt is not None and at is not None and atl is not None
    assert await _ids(client, "nfo-reviews") == [bt, at, atl]  # 默认: 条目 id、记录 id
    await _expect(client, "nfo-reviews", "number", [at, atl, bt], [bt, at, atl])
    await _expect(client, "nfo-reviews", "field", [at, bt, atl], [bt, atl, at])
    await _expect(client, "nfo-reviews", "confidence", [at, bt, atl], [at, bt, atl])  # 空值恒在最后
    await _expect(client, "nfo-reviews", "verdict", [at, bt, atl], [bt, atl, at])  # llm < pending
    await _invalid(client, "nfo-reviews")


async def _two_files(repo: Repository) -> tuple[tuple[int, int], tuple[int, int]]:
    library = await repo.create_library(name="lib", path="/lib")
    assert library.id is not None
    out: list[tuple[int, int]] = []
    for number, folder in (("ZZZ-001", "a"), ("AAA-001", "z")):
        meta = await repo.upsert_metadata(number, title=number)
        assert meta.id is not None
        media = await repo.create_media_file(
            library.id, path=f"/lib/{folder}/{number}.mp4", metadata_id=meta.id, number=number
        )
        assert media.id is not None
        out.append((meta.id, media.id))
    return out[0], out[1]


async def test_identity_reviews_sort(client: AsyncClient, repo: Repository) -> None:
    (m1, f1), (m2, f2) = await _two_files(repo)
    two = [{"field": "actors", "nfo": ["甲"], "online": ["乙"]}, {"field": "title", "nfo": "a", "online": "b"}]
    r1 = await repo.hold_identity(
        f1, m1, verdict=IdentityVerdict.NO, confidence=0.8, reason="x", file_duration=1,
        difference_reasons=[], differences=two,
    )  # fmt: skip
    r2 = await repo.hold_identity(
        f2, m2, verdict=IdentityVerdict.UNDECIDED, confidence=None, reason="x", file_duration=1,
        difference_reasons=[], differences=two[:1],
    )  # fmt: skip
    assert r1.id is not None and r2.id is not None
    i1, i2 = r1.id, r2.id
    assert await _ids(client, "identity-reviews") == [i2, i1]  # 默认: 更新时间倒序
    await _expect(client, "identity-reviews", "number", [i2, i1], [i1, i2])
    await _expect(client, "identity-reviews", "path", [i1, i2], [i2, i1])
    await _expect(client, "identity-reviews", "differences", [i2, i1], [i1, i2])
    await _expect(client, "identity-reviews", "confidence", [i1, i2], [i1, i2])  # 空值最后
    await _expect(client, "identity-reviews", "verdict", [i1, i2], [i2, i1])  # no < undecided
    await _expect(client, "identity-reviews", "updated_at", [i1, i2], [i2, i1])
    assert await _ids(client, "identity-reviews", status="resolved", sort="number") == []
    await _invalid(client, "identity-reviews")


async def test_series_folder_reviews_sort(client: AsyncClient, repo: Repository) -> None:
    (m1, f1), (m2, f2) = await _two_files(repo)
    r1 = await repo.hold_series_folder(f1, m1, "文件夹乙", "系列", None, None)
    r2 = await repo.hold_series_folder(f2, m2, "文件夹甲", None, None, None)
    assert r1.id is not None and r2.id is not None
    s1, s2 = r1.id, r2.id
    assert await _ids(client, "series-folder-reviews") == [s2, s1]  # 默认: 更新时间倒序
    await _expect(client, "series-folder-reviews", "number", [s2, s1], [s1, s2])
    await _expect(client, "series-folder-reviews", "folder", [s1, s2], [s2, s1])
    await _expect(client, "series-folder-reviews", "series", [s1, s2], [s1, s2])  # 空值最后
    await _expect(client, "series-folder-reviews", "updated_at", [s1, s2], [s2, s1])
    await _expect(client, "series-folder-reviews", "status", [s2, s1], [s2, s1])  # 同状态按默认顺序
    await _invalid(client, "series-folder-reviews")


def _costar(name: str, sources: list[str], reason: str | None) -> dict:
    return {
        "name": name,
        "status": "pending",
        "reason": reason,
        "sources": sources,
        "groups": sources,
        "written": dict.fromkeys(sources, name),
    }


async def test_costars_sort(client: AsyncClient, repo: Repository) -> None:
    a = await repo.upsert_metadata("ABC-123", title="甲片")
    b = await repo.upsert_metadata("ABC-124", title="乙片")
    assert a.id is not None and b.id is not None
    await repo.replace_costar_records(
        a.id, [_costar("丙", ["javdb"], "single_source"), _costar("甲", ["javdb", "avbase"], None)]
    )
    await repo.replace_costar_records(b.id, [_costar("乙", ["javdb", "avbase", "dmm"], "identity_ambiguous")])
    rows, _ = await repo.list_costar_rows(status=None, offset=0, limit=10)
    ids = {r.record.name: r.record.id for r in rows}
    bing, jia, yi = ids["丙"], ids["甲"], ids["乙"]
    assert bing is not None and jia is not None and yi is not None
    default = await _ids(client, "costars")
    assert default == [bing, jia, yi]  # 番号、记录 id
    await _expect(client, "costars", "number", [bing, jia, yi], [yi, bing, jia])
    await _expect(client, "costars", "sources", [bing, jia, yi], [yi, jia, bing])
    await _expect(client, "costars", "reason", [yi, bing, jia], [bing, yi, jia])  # 空值最后
    names = [i["name"] for i in (await client.get("costars", params={"sort": "name"})).json()["items"]]
    assert names == sorted(names)
    await _invalid(client, "costars")


async def test_facet_dedup_sort(client: AsyncClient, repo: Repository) -> None:
    z = await _pending(repo, {"Zed A": 0, "Zed B": 0}, FacetKind.STUDIO)
    a = await _pending(repo, {"Alpha A": 0, "Alpha B": 0}, FacetKind.SERIES)
    default = await _ids(client, "facet-dedup-reviews")
    assert default == [a, z]  # 创建时间倒序
    assert await _ids(client, "facet-dedup-reviews", sort="names", order="asc") == [a, z]
    assert await _ids(client, "facet-dedup-reviews", sort="names", order="desc") == [z, a]
    assert await _ids(client, "facet-dedup-reviews", sort="created_at", order="asc") == [z, a]
    kinds = [i["kind"] for i in (await client.get("facet-dedup-reviews", params={"sort": "kind"})).json()["items"]]
    assert kinds == sorted(kinds)
    first = await _ids(client, "facet-dedup-reviews", sort="names", limit=1)
    rest = await _ids(client, "facet-dedup-reviews", sort="names", offset=1)
    assert first + rest == [a, z]
    assert (await client.get("facet-dedup-reviews", params={"sort": "bogus"})).status_code == 422


async def test_unmask_sort(client: AsyncClient, repo: Repository) -> None:
    m1 = await repo.upsert_metadata("ZZZ-001", title="t", tags=["巨乳", "レイプ"])
    m2 = await repo.upsert_metadata("AAA-001", title="t", tags=["巨乳", "レイプ"])
    assert m1.id is not None and m2.id is not None
    await repo.record_unmask(m1.id, [_title()], tags=_tags())
    await repo.record_unmask(m2.id, [_title()])
    items = (await client.get("unmask-records", params={"sort": "number", "order": "asc"})).json()["items"]
    assert [i["number"] for i in items] == sorted(i["number"] for i in items) and items[0]["number"] == "AAA-001"
    items = (await client.get("unmask-records", params={"sort": "number", "order": "desc"})).json()["items"]
    assert items[0]["number"] == "ZZZ-001"
    fields = [i["field"] for i in (await client.get("unmask-records", params={"sort": "field"})).json()["items"]]
    assert fields == sorted(fields)
    default = [i["id"] for i in (await client.get("unmask-records")).json()["items"]]
    assert default == [i["id"] for i in (await client.get("unmask-records", params={"order": "desc"})).json()["items"]]
    assert (await client.get("unmask-records", params={"sort": "bogus"})).status_code == 422
