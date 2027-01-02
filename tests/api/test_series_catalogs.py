"""/series-catalogs: 清单总览、按系列取清单 (含按番号现算的状态)、标为已看; 刷新经 /tasks 提交."""

import asyncio
import io
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from PIL import Image

from amane.crawlers.models import SeriesWork
from amane.db.discard import DiscardRecord
from amane.db.models import Actor, SeriesKindSource, SeriesWorkKind, TaskType
from amane.db.repos import WorkKindUpdate
from amane.media.series_catalog_cache import SERIES_CATALOG_DIRNAME, SeriesCatalogImageCache

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository


async def _drop_film(repo: Repository, number: str) -> None:
    """删掉只为建系列用的影片: 留着会作为「一览没列出的影片」出现在清单里."""
    film = await repo.get_metadata_by_number(number)
    assert film is not None and film.id is not None
    await repo.delete_metadata(film.id)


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
    assert empty["items"] == [] and empty["unresolved"] == []
    assert (empty["total"], empty["all_total"], empty["filtered_ids"]) == (0, 0, [])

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
        "unsure": 0,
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
    assert (await client.post("series-catalogs/seen", json={})).status_code == 422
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
        "unsure": 0,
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
async def test_actor_hints_endpoint(client: AsyncClient, repo: Repository) -> None:
    """接口只给有推测的作品, 清单详情里的演员仍为空 (推测不写进清单); 不存在的清单 404."""
    await repo.upsert_metadata("SEED-001", series="种子")
    [seed] = await repo.list_series_without_catalog()
    catalog = await repo.link_series_catalog(seed.id, "149", "清单")
    assert catalog.id is not None
    await _drop_film(repo, "SEED-001")
    await repo.apply_series_works(catalog.id, [SeriesWork(number=n) for n in ("ABC-001", "ABC-002")])
    url = f"series-catalogs/by-catalog/{catalog.id}"
    assert (await client.get(f"{url}/actor-hints")).json() == {"items": []}

    async with repo._write_session() as session:
        session.add(Actor(name="甲", raw={"sougouwiki": {"film_numbers": ["abc001"]}}))
        await session.commit()
    assert (await client.get(f"{url}/actor-hints")).json() == {
        "items": [{"number": "ABC-001", "actors": [{"name": "甲", "sites": ["sougouwiki"]}], "agreed": False}]
    }
    assert [w["actors"] for w in (await client.get(url)).json()["catalog"]["works"]] == [[], []]
    assert (await client.get("series-catalogs/by-catalog/99999/actor-hints")).status_code == 404


@pytest.mark.asyncio(loop_scope="function")
async def test_overview_counts_limited_by_kind(client: AsyncClient, repo: Repository) -> None:
    """总览的 limited 按种类分开: 全是 AI 重制的清单 total 为 0, limited_kinds 里是 reissue."""
    await repo.upsert_metadata("SEED-001", series="种子")
    seed = next(r for r in await repo.list_series_without_catalog() if r.name == "种子")
    catalog = await repo.link_series_catalog(seed.id, "149", "全是重制的清单")
    assert catalog.id is not None
    await _drop_film(repo, "SEED-001")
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


@pytest.mark.asyncio(loop_scope="function")
async def test_library_films_missing_from_the_list_are_shown(client: AsyncClient, repo: Repository) -> None:
    """一览没列出、片库里归在这个系列的影片: 标 ``unlisted``, 没有作品 id 与来源网站, 封面取片库的; 总览与详情计数一致."""
    series_id, _ = await _seed(repo)
    film = await repo.upsert_metadata("A-9", series="甲", thumb_urls=["/api/resources/a9-thumb.jpg"])

    catalog = (await client.get(f"series-catalogs/by-series/{series_id}")).json()["catalog"]
    [added] = [w for w in catalog["works"] if w["unlisted"]]
    assert {k: added[k] for k in ("id", "number", "status", "in_source", "sources", "metadata_id")} == {
        "id": 0,
        "number": "A-9",
        "status": "metadata_only",
        "in_source": False,
        "sources": [],
        "metadata_id": film.id,
    }
    assert added["library_cover_url"] == "/api/resources/a9-thumb.jpg"
    [item] = (await client.get("series-catalogs")).json()["items"]
    assert item["counts"] == catalog["counts"]
    assert (item["counts"]["metadata_only"], item["counts"]["total"]) == (2, 6)


async def _catalog_with_kinds(
    repo: Repository, local_name: str, dmm_id: str, dmm_name: str, kinds: dict[str, tuple[SeriesWorkKind, int]]
) -> int:
    """建一个清单, 作品按 ``{番号: (种类, 规则版本)}`` 分类; 版本 0 的正片 = 拿不准. 返回清单 id."""
    await repo.upsert_metadata(f"S-{dmm_id}", series=local_name)
    ref = next(r for r in await repo.list_series_without_catalog() if r.name == local_name)
    catalog = await repo.link_series_catalog(ref.id, dmm_id, dmm_name)
    assert catalog.id is not None
    await _drop_film(repo, f"S-{dmm_id}")
    await repo.apply_series_works(catalog.id, [SeriesWork(number=n, title=f"T-{n}") for n in kinds])
    by_number = {w.number: w.id or 0 for w in await repo.list_series_catalog_works(catalog.id)}
    await repo.apply_series_work_kinds(
        [
            WorkKindUpdate(by_number[n], kind, SeriesKindSource.RULE, "测试", None, version)
            for n, (kind, version) in kinds.items()
        ]
    )
    return catalog.id


async def _filter_seed(repo: Repository) -> dict[str, int]:
    """五个清单: 正片 / 只有重发 / 只有合集 + 分割版 / 拿不准 + 版本 / 全齐 (有视频)."""
    ids = {
        "orig": await _catalog_with_kinds(
            repo,
            "正片系列",
            "201",
            "ノーマル",
            {"N-1": (SeriesWorkKind.ORIGINAL, 3), "N-2": (SeriesWorkKind.ORIGINAL, 3)},
        ),
        "reissue": await _catalog_with_kinds(
            repo,
            "重发系列",
            "202",
            "リイシュー",
            {"R-1": (SeriesWorkKind.REISSUE, 3), "R-2": (SeriesWorkKind.REISSUE, 3)},
        ),
        "comp": await _catalog_with_kinds(
            repo,
            "合集系列",
            "203",
            "コンピ",
            {"C-1": (SeriesWorkKind.COMPILATION, 3), "C-2": (SeriesWorkKind.SPLIT, 3)},
        ),
        "unsure": await _catalog_with_kinds(
            repo,
            "拿不准系列",
            "204",
            "アンシュア",
            {"U-1": (SeriesWorkKind.ORIGINAL, 0), "U-2": (SeriesWorkKind.EDITION, 3)},
        ),
        "full": await _catalog_with_kinds(
            repo, "全齐系列", "205", "コンプリート", {"F-1": (SeriesWorkKind.ORIGINAL, 3)}
        ),
    }
    film = await repo.upsert_metadata("F-1", series="全齐系列")
    library = await repo.create_library(name="lib", path="/lib")
    assert library.id is not None and film.id is not None
    await repo.create_media_file(library.id, path="/lib/F-1.mp4", metadata_id=film.id)
    return ids


async def _list(client: AsyncClient, params: dict[str, Any] | None = None) -> dict[str, Any]:
    resp = await client.get("series-catalogs", params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _names(body: dict[str, Any]) -> list[str]:
    return sorted(item["name"] for item in body["items"])


@pytest.mark.asyncio(loop_scope="function")
async def test_kind_filter_multi_select_and_counts(client: AsyncClient, repo: Repository) -> None:
    """种类多选: 清单里有所选种类的作品就出现; 每个选项带数; 拿不准是正片的子集, 单独成项."""
    await _filter_seed(repo)
    everything = await _list(client)
    assert everything["total"] == everything["all_total"] == 5
    assert everything["kind_counts"] == {
        "original": 2,  # 正片 + 全齐 (拿不准的 U-1 不算正片)
        "edition": 1,
        "compilation": 1,
        "reissue": 1,
        "split": 1,
        "unsure": 1,
    }
    # 默认勾选 (正片 + 版本 + 拿不准): 只有重发的清单、只有合集 / 分割版的清单被藏.
    default = await _list(client, {"kinds": ["original", "edition", "unsure"]})
    assert _names(default) == ["アンシュア", "コンプリート", "ノーマル"]
    assert default["total"] == 3 and default["all_total"] == 5
    only_reissue = await _list(client, {"kinds": ["reissue"]})
    assert _names(only_reissue) == ["リイシュー"]
    union = await _list(client, {"kinds": ["split", "reissue"]})
    assert _names(union) == ["コンピ", "リイシュー"]
    only_unsure = await _list(client, {"kinds": "unsure"})
    assert _names(only_unsure) == ["アンシュア"]
    # 计数不受 kinds 影响.
    assert default["kind_counts"] == everything["kind_counts"]
    assert (await client.get("series-catalogs", params={"kinds": "nope"})).status_code == 422


@pytest.mark.asyncio(loop_scope="function")
async def test_search_japanese_local_name_and_dmm_id(client: AsyncClient, repo: Repository) -> None:
    await _filter_seed(repo)
    assert _names(await _list(client, {"q": "リイシュー"})) == ["リイシュー"]  # 日文名
    assert _names(await _list(client, {"q": "合集"})) == ["コンピ"]  # 本地 (中文) 系列名
    assert _names(await _list(client, {"q": "204"})) == ["アンシュア"]  # DMM 系列 ID
    # 每个词都要命中同一个清单 (名字可以分属日文名与本地名)
    assert _names(await _list(client, {"q": "正片 リイシュー"})) == []
    assert _names(await _list(client, {"q": "正片 ノーマル"})) == ["ノーマル"]
    assert (await _list(client, {"q": "不存在"}))["total"] == 0
    # 搜索也改变各种类的计数.
    searched = await _list(client, {"q": "205"})
    assert searched["kind_counts"]["original"] == 1 and searched["kind_counts"]["reissue"] == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_gap_subscribed_new_error_filters(client: AsyncClient, repo: Repository) -> None:
    seed = await _filter_seed(repo)
    # F-1 有视频: 全齐; 其余清单都有「没有」的作品 (非正片不算缺口, 所以只有 正片 / 拿不准 清单有缺口).
    assert _names(await _list(client, {"gap": "complete"})) == ["コンプリート"]
    assert _names(await _list(client, {"gap": "has_gap"})) == ["アンシュア", "ノーマル"]
    await client.post("series-catalogs/subscription", json={"catalog_ids": [seed["orig"]], "subscribed": True})
    assert _names(await _list(client, {"subscribed": True})) == ["ノーマル"]
    assert len((await _list(client, {"subscribed": False}))["items"]) == 4
    await repo.record_series_refresh_error(seed["reissue"], "boom")
    assert _names(await _list(client, {"has_error": True})) == ["リイシュー"]
    assert (await _list(client, {"has_new": True}))["total"] == 0
    both = await _list(client, {"subscribed": False, "gap": "has_gap"})
    assert _names(both) == ["アンシュア"]


@pytest.mark.asyncio(loop_scope="function")
async def test_pagination_and_sorting(client: AsyncClient, repo: Repository) -> None:
    await _filter_seed(repo)
    page1 = await _list(client, {"limit": 2, "offset": 0})
    page2 = await _list(client, {"limit": 2, "offset": 2})
    page3 = await _list(client, {"limit": 2, "offset": 4})
    assert [len(p["items"]) for p in (page1, page2, page3)] == [2, 2, 1]
    assert page1["total"] == page2["total"] == 5
    ids = [i["id"] for p in (page1, page2, page3) for i in p["items"]]
    assert ids == page1["filtered_ids"]
    assert len(set(ids)) == 5
    asc = await _list(client, {"sort": "series", "order": "asc"})
    desc = await _list(client, {"sort": "series", "order": "desc"})
    assert [i["id"] for i in desc["items"]] == [i["id"] for i in reversed(asc["items"])]
    assert (await client.get("series-catalogs", params={"limit": 0})).status_code == 422


@pytest.mark.asyncio(loop_scope="function")
async def test_unsure_counts_only_pending_rule_results(client: AsyncClient, repo: Repository) -> None:
    """人工分类与带当前规则版本的结果都不算拿不准; 版本 0 的规则结果才算."""
    catalog_id = await _catalog_with_kinds(
        repo, "混合", "300", "ミックス", {"M-1": (SeriesWorkKind.ORIGINAL, 0), "M-2": (SeriesWorkKind.ORIGINAL, 3)}
    )
    works = {w.number: w.id or 0 for w in await repo.list_series_catalog_works(catalog_id)}
    await repo.apply_series_work_kinds(
        [WorkKindUpdate(works["M-2"], SeriesWorkKind.ORIGINAL, SeriesKindSource.MANUAL, None, None, 0)]
    )
    counts = (await _list(client))["items"][0]["counts"]
    assert (counts["total"], counts["unsure"]) == (2, 1)


@pytest.mark.asyncio(loop_scope="function")
async def test_overview_cover_candidates_prefer_the_newest_works_in_the_library(
    client: AsyncClient, repo: Repository, tmp_path: Path
) -> None:
    """(fork) 总览海报的代表作候选: 正片里片库有的在前、同组新的在前, 至多 3 部; 片库有的带它的剧照, 没有的带缓存图;
    非正片不当候选, 只有非正片的清单为空."""
    owned = await repo.upsert_metadata(
        "C-1",
        series="丙",
        thumb_urls=["/api/resources/c1-thumb.jpg"],
        extrafanart_urls={"dmm": ["/api/resources/c1-1.jpg", "/api/resources/c1-2.jpg"]},
    )
    await repo.upsert_metadata("D-0", series="丁")
    refs = {ref.name: ref.id for ref in await repo.list_series_without_catalog()}
    with_library = await repo.link_series_catalog(refs["丙"], "301", "丙")
    without_library = await repo.link_series_catalog(refs["丁"], "302", "丁")
    assert with_library.id is not None and without_library.id is not None and owned.id is not None
    await _drop_film(repo, "D-0")
    await repo.apply_series_works(
        with_library.id,
        [
            SeriesWork(number="C-1", release="2020-01-01", cover_url="https://img.example.com/c1.jpg"),
            SeriesWork(number="C-2", release="2026-01-01", cover_url="https://img.example.com/c2.jpg"),
        ],
    )
    await repo.apply_series_works(
        without_library.id,
        [
            SeriesWork(number=f"D-{i}", release=f"20{18 + i}-01-01", cover_url=f"https://img.example.com/d{i}.jpg")
            for i in range(1, 6)
        ],
    )
    works = {w.number: w.id or 0 for w in await repo.list_series_catalog_works(without_library.id)}
    only_limited = await _catalog_with_kinds(repo, "戊", "303", "戊", {"E-1": (SeriesWorkKind.REISSUE, 3)})
    assert only_limited
    await repo.apply_series_work_kinds(
        [WorkKindUpdate(works["D-5"], SeriesWorkKind.REISSUE, SeriesKindSource.RULE, "重发", "D-1", 3)]
    )
    images = SeriesCatalogImageCache(
        tmp_path / "data" / SERIES_CATALOG_DIRNAME,
        _BytesClient({"https://img.example.com/d4.jpg": _jpeg(), "https://img.example.com/d4-1.jpg": _jpeg()}),  # type: ignore[arg-type]
    )
    await images.fill(
        SeriesWork(
            number="D-4", cover_url="https://img.example.com/d4.jpg", still_sets=[["https://img.example.com/d4-1.jpg"]]
        )
    )

    items = {i["name"]: i["covers"] for i in (await client.get("series-catalogs")).json()["items"]}

    assert [c["number"] for c in items["丙"]] == ["C-1", "C-2"]
    assert items["丙"][0] == {
        "number": "C-1",
        "cover_url": "https://img.example.com/c1.jpg",
        "library_cover_url": "/api/resources/c1-thumb.jpg",
        "library_still_urls": ["/api/resources/c1-1.jpg", "/api/resources/c1-2.jpg"],
        "image_status": "pending",
        "cover_local": None,
        "still_urls": [],
    }
    # D-5 是重发、D-1 最旧: 候选是剩下的 3 部正片, 新的在前.
    assert [c["number"] for c in items["丁"]] == ["D-4", "D-3", "D-2"]
    assert items["丁"][0] == {
        "number": "D-4",
        "cover_url": "https://img.example.com/d4.jpg",
        "library_cover_url": None,
        "library_still_urls": [],
        "image_status": "cached",
        "cover_local": "/api/series-catalogs/images/D-4/cover.jpg",
        "still_urls": ["/api/series-catalogs/images/D-4/still-01.jpg"],
    }
    assert items["戊"] == []


@pytest.mark.asyncio(loop_scope="function")
async def test_owned_work_carries_library_stills(client: AsyncClient, repo: Repository) -> None:
    """(fork) 片库已有的作品带那部影片的剧照 (第一个来源的), 不带缓存图; 没有剧照时为空."""
    await repo.upsert_metadata(
        "G-1", series="己", extrafanart_urls={"dmm": ["/api/resources/g1-1.jpg"], "x": ["/x.jpg"]}
    )
    await repo.upsert_metadata("G-2", series="己")
    ref = next(r.id for r in await repo.list_series_without_catalog() if r.name == "己")
    catalog = await repo.link_series_catalog(ref, "304", "己")
    assert catalog.id is not None
    await repo.apply_series_works(
        catalog.id, [SeriesWork(number="G-1"), SeriesWork(number="G-2"), SeriesWork(number="G-3")]
    )

    works = {
        w["number"]: w
        for w in (await client.get(f"series-catalogs/by-catalog/{catalog.id}")).json()["catalog"]["works"]
    }

    assert {n: w["library_still_urls"] for n, w in works.items()} == {
        "G-1": ["/api/resources/g1-1.jpg"],
        "G-2": [],
        "G-3": [],
    }


async def _mixed_format_catalog(repo: Repository) -> int:
    """(fork) 清单混着 2D 正片 3 部 (片库有 F-001) 与 VR 正片 2 部 (V-002 是新片), 另有 2D 的蓝光版 1 部. 返回清单 id."""
    await repo.upsert_metadata("F-001", series="混")
    ref = next(r.id for r in await repo.list_series_without_catalog() if r.name == "混")
    catalog = await repo.link_series_catalog(ref, "300", "混")
    assert catalog.id is not None
    first = [
        SeriesWork(number="F-001", title="作品名サンプル F-001"),
        SeriesWork(number="F-002", title="作品名サンプル F-002"),
        SeriesWork(number="F-003", title="作品名サンプル F-003"),
        SeriesWork(number="BDF-003", content_id="bdf003", title="作品名サンプル F-003 （ブルーレイディスク）"),
        SeriesWork(number="V-001", title="【VR】作品名サンプル V-001"),
    ]
    await repo.apply_series_works(catalog.id, first)
    await repo.apply_series_works(
        catalog.id, [*first, SeriesWork(number="V-002", title="【ＶＲ】作品名サンプル V-002")]
    )
    return catalog.id


@pytest.mark.asyncio(loop_scope="function")
async def test_formats_default_choice_counts_and_alerts(client: AsyncClient, repo: Repository) -> None:
    """没选过显示部数多的 2D, 计数 / 新片提醒只算显示的形态; 选了 VR 记在清单上, 撤销后回到现算."""
    catalog_id = await _mixed_format_catalog(repo)
    await repo.set_series_catalogs_subscribed([catalog_id], True)

    async def state() -> tuple[dict[str, Any], dict[str, Any], int]:
        [item] = (await client.get("series-catalogs")).json()["items"]
        detail = (await client.get(f"series-catalogs/by-catalog/{catalog_id}")).json()["catalog"]
        unread = (await client.get("series-catalogs/alerts/count")).json()["unread"]
        assert detail["counts"] == item["counts"] and detail["formats"] == item["formats"]
        return item, detail, unread

    item, detail, unread = await state()
    assert item["formats"] == {"counts": {"2d": 3, "vr": 2}, "shown": ["2d"], "chosen": False}
    assert (item["counts"]["total"], item["counts"]["missing"], item["counts"]["new"]) == (3, 2, 0)
    assert item["counts"]["limited"] == 1 and unread == 0  # 新片 V-002 是 VR, 没显示不提醒
    assert {w["number"]: w["format"] for w in detail["works"]} == {
        "F-001": "2d",
        "F-002": "2d",
        "F-003": "2d",
        "BDF-003": "2d",
        "V-001": "vr",
        "V-002": "vr",
    }

    assert (await client.put(f"series-catalogs/{catalog_id}/formats", json={"formats": ["vr"]})).status_code == 200
    item, _, unread = await state()
    assert item["formats"]["shown"] == ["vr"] and item["formats"]["chosen"] is True
    assert (item["counts"]["total"], item["counts"]["missing"], item["counts"]["limited"], unread) == (2, 2, 0, 1)

    both = await client.put(f"series-catalogs/{catalog_id}/formats", json={"formats": ["vr", "2d", "vr"]})
    assert both.status_code == 200
    item, _, unread = await state()
    assert item["formats"]["shown"] == ["2d", "vr"] and (item["counts"]["total"], unread) == (5, 1)

    assert (await client.put(f"series-catalogs/{catalog_id}/formats", json={"formats": None})).status_code == 200
    item, _, _ = await state()
    assert item["formats"] == {"counts": {"2d": 3, "vr": 2}, "shown": ["2d"], "chosen": False}


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("catalog", "body", "status"),
    [
        ("missing", {"formats": ["vr"]}, 404),
        ("exists", {"formats": []}, 422),  # 至少显示一种
        ("exists", {"formats": ["3d"]}, 422),
        ("exists", {}, 422),
    ],
)
async def test_formats_endpoint_rejects_bad_requests(
    client: AsyncClient, repo: Repository, catalog: str, body: dict[str, Any], status: int
) -> None:
    catalog_id = await _mixed_format_catalog(repo) if catalog == "exists" else 999
    assert (await client.put(f"series-catalogs/{catalog_id}/formats", json=body)).status_code == status


@pytest.mark.asyncio(loop_scope="function")
async def test_discarded_works_are_flagged_and_filterable(client: AsyncClient, repo: Repository) -> None:
    series_id, _ = await _seed(repo)
    url = f"series-catalogs/by-series/{series_id}"
    before = (await client.get(url)).json()["catalog"]
    target = next(w for w in before["works"] if w["number"] == "A-2")
    await repo.apply_metadata_discard(target["metadata_id"], DiscardRecord(), [])

    only = (await client.get(url, params={"discarded": "true"})).json()["catalog"]
    rest = (await client.get(url, params={"discarded": "false"})).json()["catalog"]

    assert [(w["number"], w["discarded"]) for w in only["works"]] == [("A-2", True)]
    assert "A-2" not in {w["number"] for w in rest["works"]} and len(rest["works"]) == len(before["works"]) - 1
    assert only["counts"] == before["counts"]


@pytest.mark.asyncio(loop_scope="function")
async def test_series_totals_and_latest_covers(client: AsyncClient, repo: Repository) -> None:
    series_id, unresolved_id = await _seed(repo)

    [item] = (await client.get("series-catalogs")).json()["items"]
    assert [(c["number"], c["library_cover_url"]) for c in item["latest_covers"]] == [
        ("A-1", "/api/resources/a1-thumb.jpg")
    ]
    facets = {f["id"]: f["series_total"] for f in (await client.get("facets/series")).json()["items"]}
    assert facets == {series_id: item["counts"]["total"], unresolved_id: None}
    single = (await client.get(f"facets/series/{series_id}")).json()
    assert single["series_total"] == item["counts"]["total"]
    shelf = (await client.get("series-shelf")).json()["items"]
    assert {r["id"]: r["total_works"] for r in shelf} == facets
    owned = item["counts"]["owned"]
    assert single["series_owned"] == owned and single["series_owned"] <= single["series_total"]
    assert {r["id"]: r["owned_works"] for r in shelf} == {series_id: owned, unresolved_id: None}


@pytest.mark.asyncio(loop_scope="function")
async def test_concurrent_series_subscriptions_queue_one_task(
    client: AsyncClient, repo: Repository, stop_worker: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    await repo.upsert_metadata("C-1", series="丙")
    lone = next(ref.id for ref in await repo.list_series_without_catalog() if ref.name == "丙")
    find = repo.find_tasks

    async def slow_find(*args: Any, **kwargs: Any) -> Any:
        found = await find(*args, **kwargs)
        await asyncio.sleep(0.2)
        return found

    monkeypatch.setattr(repo, "find_tasks", slow_find)
    url = f"series-catalogs/by-series/{lone}/subscription"
    first, second = await asyncio.gather(
        client.post(url, json={"subscribed": True}), client.post(url, json={"subscribed": True})
    )

    assert first.json()["task_id"] == second.json()["task_id"]
    assert len(await repo.list_tasks(task_types=[TaskType.SERIES_REFRESH])) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_image_lookup_reads_the_cache_off_the_event_loop(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(fork, Q248) 直出缓存图要先读 ``info.json``; 一页很多张图, 不能在事件循环上读磁盘."""
    on_loop: list[bool] = []

    def looked(self: SeriesCatalogImageCache, number: str, name: str) -> Path | None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            on_loop.append(False)
        else:
            on_loop.append(True)
        return None

    monkeypatch.setattr(SeriesCatalogImageCache, "file", looked)
    got = await client.get("series-catalogs/images/A-3/cover.jpg")
    assert got.status_code == 404
    assert on_loop == [False]
