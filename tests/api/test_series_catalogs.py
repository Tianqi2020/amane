"""/series-catalogs: 清单总览、按系列取清单 (含按番号现算的状态)、标为已看; 刷新经 /tasks 提交."""

import io
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from PIL import Image

from amane.crawlers.models import SeriesWork
from amane.db.models import SeriesKindSource, SeriesWorkKind, TaskType
from amane.db.repos import WorkKindUpdate
from amane.media.series_catalog_cache import SERIES_CATALOG_DIRNAME, SeriesCatalogImageCache

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository


async def _seed(repo: Repository) -> tuple[int, int]:
    """系列「甲」有影片并关联了清单 (4 部: 有视频 / 只有资料 / 没有 / 来源已无), 系列「乙」解析失败. 返回 (甲, 乙) 的实体 id."""
    owned = await repo.upsert_metadata("A-1", series="甲", thumb_urls=["/api/resources/a1-thumb.jpg"])
    await repo.upsert_metadata("A-2")
    await repo.upsert_metadata("B-1", series="乙")
    refs = {ref.name: ref.id for ref in await repo.list_series_without_catalog()}
    catalog = await repo.link_series_catalog(refs["甲"], "100", "甲 (日文)")
    assert catalog.id is not None and owned.id is not None
    await repo.apply_series_works(
        catalog.id, [SeriesWork(number=n, title=f"T-{n}") for n in ("A-1", "A-2", "A-3", "A-4")]
    )
    await repo.apply_series_works(
        catalog.id, [SeriesWork(number=n, title=f"T-{n}") for n in ("A-1", "A-2", "A-3", "A-5")]
    )
    library = await repo.create_library(name="lib", path="/lib")
    assert library.id is not None
    await repo.create_media_file(library.id, path="/lib/A-1.mp4", metadata_id=owned.id)
    await repo.mark_series_unresolved(refs["乙"], "没有线索")
    return refs["甲"], refs["乙"]


@pytest.mark.asyncio(loop_scope="function")
async def test_overview_and_by_series(client: AsyncClient, repo: Repository) -> None:
    empty = (await client.get("series-catalogs")).json()
    assert empty == {"items": [], "unresolved": []}

    series_id, unresolved_id = await _seed(repo)

    overview = (await client.get("series-catalogs")).json()
    assert len(overview["items"]) == 1
    item = overview["items"][0]
    assert (item["dmm_series_id"], item["name"]) == ("100", "甲 (日文)")
    assert item["series"] == [{"id": series_id, "name": "甲"}]
    # A-1 有视频, A-2 只有资料, A-3 / A-5 没有 (A-5 是第二次刷新新出现的), A-4 来源已无不算缺口.
    assert item["counts"] == {
        "owned": 1,
        "metadata_only": 1,
        "missing": 2,
        "new": 1,
        "total": 5,
        "limited": 0,
        "limited_kinds": {},
    }
    assert item["error"] is None and item["refreshed_at"] is not None
    assert [(u["series"]["name"], u["error"]) for u in overview["unresolved"]] == [("乙", "没有线索")]
    assert overview["unresolved"][0]["series"]["id"] == unresolved_id

    body = (await client.get(f"series-catalogs/by-series/{series_id}")).json()
    assert body["unresolved_reason"] is None
    works = {w["number"]: w for w in body["catalog"]["works"]}
    assert {n: (w["status"], w["is_new"], w["in_source"]) for n, w in works.items()} == {
        "A-1": ("owned", False, True),
        "A-2": ("metadata_only", False, True),
        "A-3": ("missing", False, True),
        "A-4": ("missing", False, False),
        "A-5": ("missing", True, True),
    }
    assert works["A-3"]["title"] == "T-A-3"
    assert body["catalog"]["counts"] == item["counts"]


@pytest.mark.asyncio(loop_scope="function")
async def test_by_series_without_catalog(client: AsyncClient, repo: Repository) -> None:
    _, unresolved_id = await _seed(repo)
    await repo.upsert_metadata("C-1", series="丙")
    untried = next(ref.id for ref in await repo.list_series_without_catalog() if ref.name == "丙")

    failed = (await client.get(f"series-catalogs/by-series/{unresolved_id}")).json()
    assert failed == {"catalog": None, "unresolved_reason": "没有线索"}
    never = (await client.get(f"series-catalogs/by-series/{untried}")).json()
    assert never == {"catalog": None, "unresolved_reason": None}
    assert (await client.get("series-catalogs/by-series/99999")).status_code == 404
    assert (await client.get("series-catalogs/by-series/abc")).status_code == 422


@pytest.mark.asyncio(loop_scope="function")
async def test_mark_seen(client: AsyncClient, repo: Repository) -> None:
    series_id, _ = await _seed(repo)
    catalog_id = (await repo.list_series_catalog_ids())[0]

    assert (await client.post("series-catalogs/seen", json={"catalog_ids": [catalog_id + 100]})).json() == {
        "cleared": 0
    }
    assert (await client.post("series-catalogs/seen", json={"catalog_ids": [catalog_id]})).json() == {"cleared": 1}
    assert (await client.post("series-catalogs/seen", json={})).json() == {"cleared": 0}
    assert (await client.post("series-catalogs/seen", json={"catalog_ids": []})).status_code == 422

    works = (await client.get(f"series-catalogs/by-series/{series_id}")).json()["catalog"]["works"]
    assert not any(w["is_new"] for w in works)


@pytest.mark.asyncio(loop_scope="function")
async def test_refresh_is_submitted_through_tasks(client: AsyncClient, repo: Repository) -> None:
    for body, payload in [
        ({"type": "series_refresh"}, {"series_id": None, "catalog_id": None}),
        ({"type": "series_refresh", "series_id": 7}, {"series_id": 7, "catalog_id": None}),
        ({"type": "series_refresh", "catalog_id": 3}, {"series_id": None, "catalog_id": 3}),
        ({"type": "series_refresh", "subscribed_only": True}, {"subscribed_only": True}),
        ({"type": "series_refresh", "series_id": 7, "subscribe": True}, {"series_id": 7, "subscribe": True}),
        ({"type": "series_refresh", "reclassify": True}, {"reclassify": True, "dry_run": False}),
        (
            {"type": "series_refresh", "reclassify": True, "dry_run": True, "catalog_id": 3},
            {"reclassify": True, "dry_run": True, "catalog_id": 3},
        ),
    ]:
        response = await client.post("tasks", json=body)
        assert response.status_code == 202
        task = await repo.get_task(response.json()["id"])
        assert task is not None and task.type is TaskType.SERIES_REFRESH
        assert payload.items() <= task.payload.items()

    both = await client.post("tasks", json={"type": "series_refresh", "series_id": 1, "catalog_id": 1})
    assert both.status_code == 422
    for bad in (
        {"type": "series_refresh", "subscribed_only": True, "series_id": 1},
        {"type": "series_refresh", "subscribed_only": True, "catalog_id": 1},
        {"type": "series_refresh", "subscribe": True},
        {"type": "series_refresh", "dry_run": True},
        {"type": "series_refresh", "reclassify": True, "series_id": 1},
    ):
        assert (await client.post("tasks", json=bad)).status_code == 422


@pytest.mark.asyncio(loop_scope="function")
async def test_limited_editions_are_flagged_and_not_counted(client: AsyncClient, repo: Repository) -> None:
    await repo.upsert_metadata("XVSR-886", series="甲")
    refs = {ref.name: ref.id for ref in await repo.list_series_without_catalog()}
    catalog = await repo.link_series_catalog(refs["甲"], "100", "甲")
    assert catalog.id is not None
    # DKXVSR-886 / TKXVSR-886 的主作品在清单里 → 限定版; DKABC-1 的主作品不在 → 独立作品.
    numbers = ["XVSR-886", "DKXVSR-886", "TKXVSR-886", "DKABC-001", "XVSR-887"]
    await repo.apply_series_works(catalog.id, [SeriesWork(number=n) for n in numbers])
    await repo.apply_series_works(catalog.id, [SeriesWork(number=n) for n in [*numbers, "XVSR-888"]])

    body = (await client.get(f"series-catalogs/by-series/{refs['甲']}")).json()["catalog"]
    flags = {w["number"]: w["limited"] for w in body["works"]}
    assert flags == {
        "XVSR-886": False,
        "DKXVSR-886": True,
        "TKXVSR-886": True,
        "DKABC-001": False,
        "XVSR-887": False,
        "XVSR-888": False,
    }
    # 限定版不进有视频 / 只有资料 / 没有 / 新 / 总数.
    assert body["counts"] == {
        "owned": 0,
        "metadata_only": 1,
        "missing": 3,
        "new": 1,
        "total": 4,
        "limited": 2,
        "limited_kinds": {"edition": 2},
    }
    item = (await client.get("series-catalogs")).json()["items"][0]
    assert item["counts"] == body["counts"]


async def _subscribed_alert_setup(repo: Repository) -> tuple[int, int]:
    """甲已订阅: 新出现 A-5 (没有)、A-6 (只有资料); 乙未订阅, 新出现 B-2. 返回 (甲清单, 乙清单)."""
    await repo.upsert_metadata("A-1", series="甲")
    await repo.upsert_metadata("A-6")
    await repo.upsert_metadata("B-1", series="乙")
    refs = {ref.name: ref.id for ref in await repo.list_series_without_catalog()}
    a = await repo.link_series_catalog(refs["甲"], "100", "甲")
    b = await repo.link_series_catalog(refs["乙"], "200", "乙")
    assert a.id is not None and b.id is not None
    await repo.apply_series_works(a.id, [SeriesWork(number="A-1")])
    await repo.apply_series_works(b.id, [SeriesWork(number="B-1")])
    await repo.apply_series_works(
        a.id, [SeriesWork(number=n, title=f"T-{n}", cover_url="http://x/c.jpg") for n in ("A-1", "A-5", "A-6")]
    )
    await repo.apply_series_works(b.id, [SeriesWork(number="B-1"), SeriesWork(number="B-2")])
    return a.id, b.id


@pytest.mark.asyncio(loop_scope="function")
async def test_subscription_endpoints(client: AsyncClient, repo: Repository) -> None:
    a, b = await _subscribed_alert_setup(repo)
    items = {i["id"]: i for i in (await client.get("series-catalogs")).json()["items"]}
    assert items[a]["subscribed"] is False and items[a]["subscribed_at"] is None

    assert (
        await client.post("series-catalogs/subscription", json={"catalog_ids": [a, 9999], "subscribed": True})
    ).json() == {
        "changed": 1,
        "task_id": None,
    }
    items = {i["id"]: i for i in (await client.get("series-catalogs")).json()["items"]}
    assert items[a]["subscribed"] is True and items[a]["subscribed_at"] is not None
    assert items[b]["subscribed"] is False
    assert (await client.post("series-catalogs/subscription", json={"catalog_ids": [a], "subscribed": False})).json()[
        "changed"
    ] == 1
    assert (
        await client.post("series-catalogs/subscription", json={"catalog_ids": [], "subscribed": True})
    ).status_code == 422


@pytest.mark.asyncio(loop_scope="function")
async def test_series_subscription(client: AsyncClient, repo: Repository) -> None:
    a, _ = await _subscribed_alert_setup(repo)
    series_id = (await repo.get_series_catalog_detail(a)).series[0].id  # type: ignore[union-attr]
    resp = await client.post(f"series-catalogs/by-series/{series_id}/subscription", json={"subscribed": True})
    assert resp.json()["changed"] == 1
    detail = (await client.get(f"series-catalogs/by-series/{series_id}")).json()["catalog"]
    assert detail["subscribed"] is True

    # 没有清单: 订阅提交一个任务 (重复点击不再建), 取消订阅什么也不做.
    await repo.upsert_metadata("C-1", series="丙")
    lone = next(ref.id for ref in await repo.list_series_without_catalog() if ref.name == "丙")
    first = (await client.post(f"series-catalogs/by-series/{lone}/subscription", json={"subscribed": True})).json()
    assert first["changed"] == 0 and first["task_id"] is not None
    task = await repo.get_task(first["task_id"])
    assert task is not None and task.type is TaskType.SERIES_REFRESH
    assert task.payload["series_id"] == lone and task.payload["subscribe"] is True
    again = (await client.post(f"series-catalogs/by-series/{lone}/subscription", json={"subscribed": True})).json()
    assert again["task_id"] == first["task_id"]
    off = (await client.post(f"series-catalogs/by-series/{lone}/subscription", json={"subscribed": False})).json()
    assert off == {"changed": 0, "task_id": None}

    assert (
        await client.post("series-catalogs/by-series/99999/subscription", json={"subscribed": True})
    ).status_code == 404
    assert (await client.post(f"series-catalogs/by-series/{lone}/subscription", json={})).status_code == 422


@pytest.mark.asyncio(loop_scope="function")
async def test_alerts_and_seen_by_work(client: AsyncClient, repo: Repository) -> None:
    a, _ = await _subscribed_alert_setup(repo)
    assert (await client.get("series-catalogs/alerts")).json() == {"items": [], "total": 0}
    assert (await client.get("series-catalogs/alerts/count")).json() == {"unread": 0}

    await repo.set_series_catalogs_subscribed([a], True)
    body = (await client.get("series-catalogs/alerts")).json()
    assert body["total"] == 1  # A-6 只有资料不算; B-2 未订阅不算
    [item] = body["items"]
    assert (item["number"], item["catalog_id"], item["catalog_name"], item["title"]) == ("A-5", a, "甲", "T-A-5")
    assert item["cover_url"] == "http://x/c.jpg" and item["series"][0]["name"] == "甲"
    assert (await client.get("series-catalogs/alerts/count")).json() == {"unread": 1}
    assert (await client.get("series-catalogs/alerts?limit=0")).status_code == 422

    both = await client.post("series-catalogs/seen", json={"catalog_ids": [a], "work_ids": [item["id"]]})
    assert both.status_code == 422
    assert (await client.post("series-catalogs/seen", json={"work_ids": [item["id"]]})).json() == {"cleared": 1}
    assert (await client.get("series-catalogs/alerts/count")).json() == {"unread": 0}
    assert (await client.post("series-catalogs/seen", json={"work_ids": []})).status_code == 422


class _BytesClient:
    def __init__(self, payloads: dict[str, bytes]) -> None:
        self.payloads = payloads

    async def download(self, url: str, dest: Path, **kwargs: object) -> bool:
        if url not in self.payloads:
            statuses = kwargs.get("status_out")
            if isinstance(statuses, list) and "timeout" not in url:
                statuses.append(404)  # 没有状态码的失败 (url 含 timeout) 当作连接超时
            return False
        dest.write_bytes(self.payloads[url])
        return True


def _jpeg() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (60, 40), "blue").save(buf, format="JPEG")
    return buf.getvalue()


@pytest.mark.asyncio(loop_scope="function")
async def test_works_carry_local_images_and_image_endpoint(
    client: AsyncClient, repo: Repository, tmp_path: Path
) -> None:
    """刷新时缓存到本地的封面 / 剧照由接口给出本地地址并直出; 全是占位图的标 not_found; 没缓存的是 pending."""
    series_id, _ = await _seed(repo)
    cover, still = "https://img.example.com/a3.jpg", "https://img.example.com/a3-1.jpg"
    images = SeriesCatalogImageCache(
        tmp_path / "data" / SERIES_CATALOG_DIRNAME,
        _BytesClient({cover: _jpeg(), still: _jpeg()}),  # type: ignore[arg-type]
    )
    await images.fill(SeriesWork(number="A-3", cover_url=cover, still_sets=[[still]]))
    await images.fill(SeriesWork(number="A-5", cover_url="https://img.example.com/gone.jpg"))
    await images.fill(SeriesWork(number="A-4", cover_url="https://img.example.com/timeout.jpg"))
    await images.fill(SeriesWork(number="A-2", cover_url=cover))
    await images.fill(SeriesWork(number="A-1", cover_url=cover))

    body = (await client.get(f"series-catalogs/by-series/{series_id}")).json()
    works = {w["number"]: w for w in body["catalog"]["works"]}
    assert (works["A-3"]["image_status"], works["A-3"]["cover_local"], works["A-3"]["still_urls"]) == (
        "cached",
        "/api/series-catalogs/images/A-3/cover.jpg",
        ["/api/series-catalogs/images/A-3/still-01.jpg"],
    )
    assert (works["A-5"]["image_status"], works["A-5"]["cover_local"]) == ("not_found", None)
    assert (works["A-4"]["image_status"], works["A-4"]["cover_local"]) == ("failed", None)
    assert works["A-2"]["still_urls"] == []

    # 片库里已有的作品 (A-1 / A-2) 给影片 id 与封面, 不读缓存; 没有的作品这两项为空.
    assert works["A-3"]["metadata_id"] is None and works["A-3"]["library_cover_url"] is None
    assert (
        works["A-1"]["metadata_id"] is not None and works["A-1"]["library_cover_url"] == "/api/resources/a1-thumb.jpg"
    )
    assert works["A-2"]["metadata_id"] is not None and works["A-2"]["library_cover_url"] is None
    # 片库里有影片但没封面的作品 (A-2) 照缓存流程走: 缓存里有图就用缓存图.
    assert (works["A-2"]["image_status"], works["A-2"]["cover_local"]) == (
        "cached",
        "/api/series-catalogs/images/A-2/cover.jpg",
    )
    # 有片库封面的作品 (A-1) 即便缓存里有图也不读缓存.
    assert (works["A-1"]["image_status"], works["A-1"]["cover_local"]) == ("pending", None)

    got = await client.get("series-catalogs/images/A-3/cover.jpg")
    assert got.status_code == 200 and got.content == _jpeg()
    for path in ("A-3/info.json", "A-3/still-02.jpg", "A-5/cover.jpg", "..%2Fseries-catalog/cover.jpg"):
        assert (await client.get(f"series-catalogs/images/{path}")).status_code == 404


@pytest.mark.asyncio(loop_scope="function")
async def test_kinds_hide_works_and_include_hidden_switch(client: AsyncClient, repo: Repository) -> None:
    """非正片带种类字段、标 limited、不计数; include_hidden=false 时 works 里只有正片, 计数不变."""
    await repo.upsert_metadata("A-1", series="甲")
    refs = {ref.name: ref.id for ref in await repo.list_series_without_catalog()}
    catalog = await repo.link_series_catalog(refs["甲"], "100", "甲")
    assert catalog.id is not None
    await repo.apply_series_works(catalog.id, [SeriesWork(number=n, title=f"T-{n}") for n in ("A-1", "A-2", "A-3")])
    ids = {w.number: w.id for w in await repo.list_series_catalog_works(catalog.id)}

    assert (
        await client.put(f"series-catalogs/works/{ids['A-2']}/kind", json={"kind": "split", "original": "A-1"})
    ).json() == {
        "id": ids["A-2"],
        "kind": "split",
        "kind_source": "manual",
        "kind_of": "A-1",
        "kind_reason": "人工指定",
    }
    await client.put(f"series-catalogs/works/{ids['A-3']}/kind", json={"kind": "compilation", "original": "A-1"})

    url = f"series-catalogs/by-series/{refs['甲']}"
    everything = (await client.get(url)).json()["catalog"]
    assert {w["number"]: (w["kind"], w["limited"], w["kind_of"]) for w in everything["works"]} == {
        "A-1": ("original", False, None),
        "A-2": ("split", True, "A-1"),
        "A-3": ("compilation", True, None),  # 合集没有原片, 传了也不记
    }
    assert everything["counts"]["total"] == 1 and everything["counts"]["limited"] == 2

    only_originals = (await client.get(url, params={"include_hidden": "false"})).json()["catalog"]
    assert [w["number"] for w in only_originals["works"]] == ["A-1"]
    assert only_originals["counts"] == everything["counts"]
    assert (await client.get("series-catalogs")).json()["items"][0]["counts"] == everything["counts"]


@pytest.mark.asyncio(loop_scope="function")
async def test_manual_kind_endpoint_validation_and_reset(client: AsyncClient, repo: Repository) -> None:
    await repo.upsert_metadata("A-1", series="甲")
    ref = (await repo.list_series_without_catalog())[0]
    catalog = await repo.link_series_catalog(ref.id, "100", "甲")
    assert catalog.id is not None
    await repo.apply_series_works(catalog.id, [SeriesWork(number="A-1")])
    work_id = (await repo.list_series_catalog_works(catalog.id))[0].id

    assert (await client.put("series-catalogs/works/99999/kind", json={"kind": "split"})).status_code == 404
    assert (await client.put(f"series-catalogs/works/{work_id}/kind", json={"kind": "movie"})).status_code == 422
    assert (
        await client.put(f"series-catalogs/works/{work_id}/kind", json={})
    ).status_code == 422  # kind 必须给 (空值表示撤销)
    await client.put(f"series-catalogs/works/{work_id}/kind", json={"kind": "edition"})
    reset = await client.put(f"series-catalogs/works/{work_id}/kind", json={"kind": None})
    assert reset.json() == {
        "id": work_id,
        "kind": "original",
        "kind_source": None,
        "kind_of": None,
        "kind_reason": None,
    }


@pytest.mark.asyncio(loop_scope="function")
async def test_by_catalog_works_without_any_local_series(client: AsyncClient, repo: Repository) -> None:
    """没有本地系列关联的清单 (孤儿清单) 也能按清单 id 取详情; 不存在的清单 404."""
    await repo.upsert_metadata("SEED-001", series="种子")
    seed = next(r for r in await repo.list_series_without_catalog() if r.name == "种子")
    catalog = await repo.link_series_catalog(seed.id, "149", "孤儿清单")
    assert catalog.id is not None
    await repo.apply_series_works(catalog.id, [SeriesWork(number=n, title=f"T-{n}") for n in ("X-1", "X-2")])
    await repo.mark_series_unresolved(seed.id, "测试: 关联被清掉")  # 清单不再有任何本地系列

    body = (await client.get(f"series-catalogs/by-catalog/{catalog.id}")).json()
    assert body["catalog"]["id"] == catalog.id and body["catalog"]["series"] == []
    assert [w["number"] for w in body["catalog"]["works"]] == ["X-1", "X-2"]
    assert (await client.get("series-catalogs/by-catalog/99999")).status_code == 404


@pytest.mark.asyncio(loop_scope="function")
async def test_overview_counts_limited_by_kind(client: AsyncClient, repo: Repository) -> None:
    """总览的 limited 按种类分开: 全是 AI 重制的清单 total 为 0, limited_kinds 里是 reissue."""
    await repo.upsert_metadata("SEED-001", series="种子")
    seed = next(r for r in await repo.list_series_without_catalog() if r.name == "种子")
    catalog = await repo.link_series_catalog(seed.id, "149", "全是重制的清单")
    assert catalog.id is not None
    await repo.apply_series_works(
        catalog.id,
        [
            SeriesWork(number=n, content_id=f"{n.lower().replace('-', '')}ai", title="【AIリマスター】作品")
            for n in ("X-001", "X-002")
        ],
    )
    works = await repo.list_series_catalog_works(catalog.id)
    await repo.apply_series_work_kinds(
        [
            WorkKindUpdate(w.id or 0, SeriesWorkKind.REISSUE, SeriesKindSource.RULE, "AI リマスター", None, 1)
            for w in works
        ]
    )

    counts = (await client.get("series-catalogs")).json()["items"][0]["counts"]
    assert (counts["total"], counts["limited"], counts["limited_kinds"]) == (0, 2, {"reissue": 2})
