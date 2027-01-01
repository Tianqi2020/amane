"""/identity-reviews: 列表与确认."""

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from amane import failures
from amane.api.routes import identity_reviews
from amane.db.models import IdentityResolution, IdentityReviewStatus, IdentityVerdict, TaskType
from amane.handlers.identity import record_identity
from amane.handlers.legacy_nfo import IdentityFinding

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

NUMBER = "AIAV-001"
_SCRIPT = {"X-Amane-Operator": "script", "X-Amane-Approval": "yes go ahead"}


async def _seed(repo: Repository, *, auto_organize: bool) -> tuple[int, int]:
    meta = await repo.upsert_metadata(NUMBER, title="标题")
    library = await repo.create_library(name="lib", path="/lib", auto_organize=auto_organize)
    assert meta.id is not None and library.id is not None
    media = await repo.create_media_file(library.id, path=f"/lib/{NUMBER}.mp4", metadata_id=meta.id, number=NUMBER)
    assert media.id is not None
    review = await repo.hold_identity(
        media.id,
        meta.id,
        verdict=IdentityVerdict.NO,
        confidence=0.8,
        reason="演员不同",
        file_duration=6000,
        difference_reasons=["actors_disjoint"],
        differences=[{"field": "actors", "nfo": ["甲"], "online": ["乙"]}],
    )
    assert review.id is not None
    return review.id, media.id


@pytest.mark.asyncio(loop_scope="function")
async def test_list(client: AsyncClient, repo: Repository) -> None:
    await _seed(repo, auto_organize=False)
    body = (await client.get("identity-reviews", params={"status": "pending"})).json()
    assert body["total"] == 1
    item = body["items"][0]
    assert (item["number"], item["verdict"], item["confidence"], item["reason"]) == (NUMBER, "no", 0.8, "演员不同")
    assert item["path"].endswith(f"{NUMBER}.mp4") and item["file_duration"] == 6000
    assert item["differences"] == [{"field": "actors", "nfo": ["甲"], "online": ["乙"], "site": None}]
    assert (await client.get("identity-reviews", params={"status": "resolved"})).json()["total"] == 0
    assert (await client.get("identity-reviews", params={"status": "bogus"})).status_code == 422


@pytest.mark.asyncio(loop_scope="function")
async def test_list_recheck_passed_has_no_stale_verdict(client: AsyncClient, repo: Repository) -> None:
    """Q183: 重新核对通过的项, 接口不再带着上一次的 verdict / reason / 差别."""
    _, media_id = await _seed(repo, auto_organize=False)
    assert await repo.clear_pending_identity(media_id, IdentityResolution.RECHECKED) is True
    item = (await client.get("identity-reviews", params={"status": "resolved"})).json()["items"][0]
    assert item["resolution"] == "recheck_passed"
    assert item["verdict"] is None and item["reason"] == "" and item["confidence"] is None
    assert item["differences"] == [] and item["difference_reasons"] == []


@pytest.mark.asyncio(loop_scope="function")
async def test_same_queues_organize_when_library_auto_organizes(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    review_id, media_id = await _seed(repo, auto_organize=True)
    resp = await client.post(f"identity-reviews/{review_id}/resolve", json={"action": "same"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["review"]["status"], body["review"]["resolution"]) == ("resolved", "confirmed")
    [task_id] = body["organize_task_ids"]
    task = await repo.get_task(task_id)
    assert task is not None and task.type is TaskType.ORGANIZE
    assert task.payload["media_file_ids"] == [media_id]
    review = await repo.get_identity_review(review_id)
    assert review is not None
    assert (review.status, review.resolution) == (IdentityReviewStatus.RESOLVED, IdentityResolution.CONFIRMED)


@pytest.mark.asyncio(loop_scope="function")
async def test_same_without_auto_organize_queues_nothing(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    review_id, _ = await _seed(repo, auto_organize=False)
    resp = await client.post(f"identity-reviews/{review_id}/resolve", json={"action": "same"})
    assert resp.status_code == 200
    assert resp.json()["organize_task_ids"] == []


@pytest.mark.asyncio(loop_scope="function")
async def test_resolve_errors(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    assert (await client.post("identity-reviews/999/resolve", json={"action": "same"})).status_code == 404
    review_id, _ = await _seed(repo, auto_organize=False)
    assert (await client.post(f"identity-reviews/{review_id}/resolve", json={"action": "nope"})).status_code == 422
    assert (await client.post(f"identity-reviews/{review_id}/resolve", json={"action": "same"})).status_code == 200
    assert (await client.post(f"identity-reviews/{review_id}/resolve", json={"action": "same"})).status_code == 409


@pytest.mark.asyncio(loop_scope="function")
async def test_same_reuses_queued_organize(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    from amane.handlers import OrganizePayload

    review_id, media_id = await _seed(repo, auto_organize=True)
    media = await repo.get_media_file(media_id)
    assert media is not None
    queued = await repo.create_task(
        TaskType.ORGANIZE, OrganizePayload(library_id=media.library_id, media_file_ids=[media_id])
    )
    resp = await client.post(f"identity-reviews/{review_id}/resolve", json={"action": "same"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["organize_task_ids"] == [queued.id]
    assert len(await repo.list_tasks(task_types=[TaskType.ORGANIZE])) == 1


async def _witness_conflict(repo: Repository, *, auto_organize: bool = False):
    """条目里 dmm 被扣着 (held)、javbus 被排除 (excluded); 一条 witness_conflict 待审. 返回 (metadata, review)."""
    snap = {"number": NUMBER, "title": "网上", "runtime": 100}
    meta = await repo.upsert_metadata(
        NUMBER,
        title="标题",
        raw={
            "dmm": {**snap, "_identity": {"state": "held", "at": "t"}},
            "javbus": {**snap, "_identity": {"state": "excluded", "at": "t"}},
            "local_nfo": {"title": "旧"},
        },
    )
    library = await repo.create_library(name="lib", path="/lib", auto_organize=auto_organize)
    assert meta.id is not None and library.id is not None
    media = await repo.create_media_file(library.id, path=f"/lib/{NUMBER}.mp4", metadata_id=meta.id, number=NUMBER)
    assert media.id is not None
    review = await repo.hold_identity(
        media.id,
        meta.id,
        verdict=IdentityVerdict.NO,
        confidence=None,
        reason="用户文件与一部分网上来源不是同一部",
        file_duration=None,
        difference_reasons=["witness_conflict"],
        differences=[],
    )
    assert review.id is not None
    return meta, review


def _states(raw: dict) -> dict[str, str | None]:
    return {k: (v.get("_identity") or {}).get("state") for k, v in raw.items()}


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("action", "resolution", "states"),
    [
        ("same", IdentityResolution.CONFIRMED, {"dmm": "held", "javbus": "excluded"}),  # 只放行整理, 站点快照不动
        ("nfo", IdentityResolution.NFO, {"dmm": "held", "javbus": "excluded"}),  # 用户强度靠待审记录, 不动快照
        ("online", IdentityResolution.ONLINE, {"dmm": "released", "javbus": "released"}),  # 扣着的与被排除的都放行
    ],
)
async def test_three_actions_each_do_one_thing(
    client: AsyncClient,
    repo: Repository,
    stop_worker: None,
    action: str,
    resolution: IdentityResolution,
    states: dict[str, str],
) -> None:
    _meta, review = await _witness_conflict(repo)

    resp = await client.post(f"identity-reviews/{review.id}/resolve", json={"action": action})

    assert resp.status_code == 200, resp.text
    assert resp.json()["review"]["resolution"] == resolution.value
    after = await repo.get_metadata_by_number(NUMBER)
    assert after is not None
    assert {k: v for k, v in _states(after.raw).items() if k != "local_nfo"} == states
    if action == "online":
        assert after.raw["dmm"]["_identity"]["dims"]  # 放行记录带内容指纹


@pytest.mark.asyncio(loop_scope="function")
async def test_online_release_can_be_undone(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    _meta, review = await _witness_conflict(repo)
    assert (await client.post(f"identity-reviews/{review.id}/resolve", json={"action": "online"})).status_code == 200

    resp = await client.post(f"identity-reviews/{review.id}/resolve", json={"action": "undo"})

    assert resp.status_code == 200, resp.text
    assert resp.json()["review"]["status"] == IdentityReviewStatus.PENDING.value
    after = await repo.get_metadata_by_number(NUMBER)
    assert after is not None
    assert _states(after.raw)["dmm"] is None and _states(after.raw)["javbus"] is None  # 记录去掉, 数据留着
    assert after.raw["dmm"]["title"] == "网上"
    # 没选过「是网上那部」的项没有可撤销的.
    assert (await client.post(f"identity-reviews/{review.id}/resolve", json={"action": "undo"})).status_code == 409


@pytest.mark.asyncio(loop_scope="function")
async def test_nfo_choice_can_be_undone_and_touches_no_snapshot(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    _meta, review = await _witness_conflict(repo)
    assert (await client.post(f"identity-reviews/{review.id}/resolve", json={"action": "nfo"})).status_code == 200

    resp = await client.post(f"identity-reviews/{review.id}/resolve", json={"action": "undo"})

    assert resp.status_code == 200, resp.text
    assert resp.json()["review"]["status"] == IdentityReviewStatus.PENDING.value
    after = await repo.get_metadata_by_number(NUMBER)
    assert after is not None
    assert (_states(after.raw)["dmm"], _states(after.raw)["javbus"]) == ("held", "excluded")


@pytest.mark.asyncio(loop_scope="function")
async def test_undo_only_removes_what_this_click_released(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    """别的原因留下的 released 不被撤销: 这次点击只放行了 held / excluded 的站, 撤销只去掉这几个."""
    meta, review = await _witness_conflict(repo)
    raw = dict(meta.raw)
    raw["r18dev"] = {"title": "x", "_identity": {"state": "released", "at": "old", "dims": {}}}
    await repo.upsert_metadata(NUMBER, raw=raw)
    assert (await client.post(f"identity-reviews/{review.id}/resolve", json={"action": "online"})).status_code == 200

    assert (await client.post(f"identity-reviews/{review.id}/resolve", json={"action": "undo"})).status_code == 200

    after = await repo.get_metadata_by_number(NUMBER)
    assert after is not None
    assert _states(after.raw)["r18dev"] == "released"
    assert _states(after.raw)["dmm"] is None


@pytest.mark.asyncio(loop_scope="function")
async def test_second_click_on_a_resolved_review_conflicts(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    """乐观并发: 已被处理的项再点 (另一个人先点了) 返回 409, 不覆盖先到的选择; 后到的 online 放行的站也撤回."""
    _meta, review = await _witness_conflict(repo)
    assert (await client.post(f"identity-reviews/{review.id}/resolve", json={"action": "nfo"})).status_code == 200

    resp = await client.post(f"identity-reviews/{review.id}/resolve", json={"action": "online"})

    assert resp.status_code == 409
    after = await repo.get_metadata_by_number(NUMBER)
    assert after is not None and _states(after.raw)["dmm"] == "held"
    fresh = await repo.get_identity_review(review.id or 0)
    assert fresh is not None and fresh.resolution is IdentityResolution.NFO


@pytest.mark.asyncio(loop_scope="function")
async def test_duration_reviews_only_accept_same(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    meta, review = await _witness_conflict(repo)
    from amane.db.models import IdentityReview, IdentityReviewKind

    assert meta.id is not None
    async with repo._write_session() as session:
        row = IdentityReview(
            media_file_id=review.media_file_id,
            kind=IdentityReviewKind.DURATION,
            metadata_id=meta.id,
            verdict=IdentityVerdict.DURATION,
            status=IdentityReviewStatus.PENDING,
        )
        session.add(row)
        await session.commit()
        await session.refresh(row)

    resp = await client.post(f"identity-reviews/{row.id}/resolve", json={"action": "online"})

    assert resp.status_code == 422


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(("action", "queued"), [("same", 0), ("nfo", 1), ("online", 1)])
async def test_choice_queues_one_cache_rescrape_that_does_not_organize(
    client: AsyncClient, repo: Repository, stop_worker: None, action: str, queued: int
) -> None:
    """选了「是网上那部」「是旧 NFO 那部」之后自动排一次缓存重刮 (只刮削, 不落盘); 只放行整理不重刮."""
    _meta, review = await _witness_conflict(repo)

    assert (await client.post(f"identity-reviews/{review.id}/resolve", json={"action": action})).status_code == 200

    tasks = await repo.list_tasks(task_types=[TaskType.SCRAPE])
    assert len(tasks) == queued
    assert not await repo.list_tasks(task_types=[TaskType.ORGANIZE])
    for task in tasks:
        assert not task.payload.get("legacy_nfo") and set(task.payload["use_cache"]) >= {"metadata"}


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("sent", "headers", "recorded"),
    [
        (None, _SCRIPT, "api:script"),
        ("ui", _SCRIPT, "api:script"),  # 自报界面不算数
        ("api", {}, "ui"),
        ("thread:修复刮削", _SCRIPT, "api:script"),
    ],
)
async def test_choice_is_recorded_in_lineage_with_who_clicked(
    client: AsyncClient,
    repo: Repository,
    app,
    stop_worker: None,
    sent: str | None,
    headers: dict[str, str],
    recorded: str,
) -> None:
    from amane.lineage.store import JUDGMENTS

    meta, review = await _witness_conflict(repo)
    store = app.state.runtime.lineage_store
    await store.record_user_decision(meta.number, "", metadata_id=meta.id, decision="seed")  # 当前判定的起点

    body = {"action": "online"} | ({"decided_by": sent} if sent is not None else {})
    assert (await client.post(f"identity-reviews/{review.id}/resolve", json=body, headers=headers)).status_code == 200

    current = await store.rows(JUDGMENTS, {"number": meta.number})
    assert len(current) == 1
    assert (current[0]["decided_by"], current[0]["witness_decision"], current[0]["review_id"]) == (
        recorded,
        "user_online",
        review.id,
    )
    history = await store.rows(JUDGMENTS, {"number": meta.number}, current=False)
    assert len(history) == 2 and history[0]["superseded_by"] == current[0]["id"]


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(("action", "ready"), [("nfo", True), ("online", True), ("same", False)])
async def test_which_film_answers_never_queue_organize_even_with_auto_organize(
    client: AsyncClient, repo: Repository, stop_worker: None, action: str, ready: bool
) -> None:
    """「是网上那部」「是旧 NFO 那部」只回答是哪部片: 库开了自动整理也不排整理 (整理只由用户本人发起, 且可能先于重刮写出旧值), 只提示可以去整理;
    「只放行整理」是用户明确点的整理, 照旧排."""
    _meta, review = await _witness_conflict(repo, auto_organize=True)

    resp = await client.post(f"identity-reviews/{review.id}/resolve", json={"action": action})

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["organize_ready"] is ready
    organize = await repo.list_tasks(task_types=[TaskType.ORGANIZE])
    assert (len(organize) == 1) is (action == "same") and (body["organize_task_ids"] == []) is (action != "same")


@pytest.mark.asyncio(loop_scope="function")
async def test_duration_review_list_exposes_gap_note_but_hides_context_entry(
    client: AsyncClient, repo: Repository
) -> None:
    """片长不符待审的细分说明经 ``duration_gap`` 给出, 上下文项不混进差异列表; 没有说明时为空."""
    from amane.db.models import IdentityReview, IdentityReviewKind

    review_ids = []
    for number, extra in (
        ("GAP-900", [{"context": "duration_gap", "kind": "likely_trimmed", "minutes": 12}]),
        ("GAP-901", []),
    ):
        meta = await repo.upsert_metadata(number, runtime=120)
        library = (
            (await repo.list_libraries())[0]
            if await repo.list_libraries()
            else await repo.create_library(name="l", path="/l")
        )
        assert meta.id is not None and library.id is not None
        media = await repo.create_media_file(library.id, path=f"/l/{number}.mp4", metadata_id=meta.id, number=number)
        assert media.id is not None
        async with repo._write_session() as session:
            row = IdentityReview(
                media_file_id=media.id,
                kind=IdentityReviewKind.DURATION,
                metadata_id=meta.id,
                verdict=IdentityVerdict.DURATION,
                status=IdentityReviewStatus.PENDING,
                differences=[{"field": "runtime", "nfo": 120, "online": 108}, *extra],
            )
            session.add(row)
            await session.commit()
            review_ids.append(row.id)
    items = {i["number"]: i for i in (await client.get("identity-reviews")).json()["items"]}
    assert items["GAP-900"]["duration_gap"] == {"kind": "likely_trimmed", "minutes": 12}
    assert items["GAP-900"]["differences"] == [{"field": "runtime", "nfo": 120, "online": 108, "site": None}]
    assert items["GAP-901"]["duration_gap"] is None


@pytest.mark.asyncio(loop_scope="function")
async def test_bad_duration_gap_detail_does_not_break_the_list(client: AsyncClient, repo: Repository) -> None:
    from amane.db.models import IdentityReview, IdentityReviewKind

    meta = await repo.upsert_metadata("GAP-910", runtime=120)
    library = await repo.create_library(name="bad", path="/bad")
    assert meta.id is not None and library.id is not None
    media = await repo.create_media_file(library.id, path="/bad/GAP-910.mp4", metadata_id=meta.id, number="GAP-910")
    assert media.id is not None
    async with repo._write_session() as session:
        session.add(
            IdentityReview(
                media_file_id=media.id,
                kind=IdentityReviewKind.DURATION,
                metadata_id=meta.id,
                verdict=IdentityVerdict.DURATION,
                status=IdentityReviewStatus.PENDING,
                differences=[
                    {"field": "runtime", "nfo": 120, "online": 108},
                    {"context": "duration_gap", "kind": "bogus", "minutes": "x"},
                ],
            )
        )
        await session.commit()
    resp = await client.get("identity-reviews")
    assert resp.status_code == 200
    assert resp.json()["items"][0]["duration_gap"] is None


async def _confirmed_review(repo: Repository, resolution: IdentityResolution = IdentityResolution.CONFIRMED):
    """一条已处理的旧 NFO 待审 (差别: actors). 返回 (metadata_id, media_file_id, review_id)."""
    review_id, media_id = await _seed(repo, auto_organize=False)
    assert await repo.resolve_identity(review_id, resolution) is not None
    review = await repo.get_identity_review(review_id)
    assert review is not None
    return review.metadata_id, media_id, review_id


@pytest.mark.asyncio(loop_scope="function")
async def test_rejudge_reopens_confirmed_review_and_records_it(
    client: AsyncClient, repo: Repository, app, stop_worker: None
) -> None:
    from amane.lineage.store import JUDGMENTS

    meta_id, media_id, review_id = await _confirmed_review(repo)
    store = app.state.runtime.lineage_store
    await store.record_user_decision(NUMBER, "", metadata_id=meta_id, decision="seed")

    resp = await client.post(
        f"identity-reviews/{review_id}/resolve",
        json={"action": "rejudge", "note": "按现规则重判", "decided_by": "thread:修复刮削"},
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["review"]["status"], body["review"]["resolution"]) == ("pending", None)
    assert body["organize_task_ids"] == []
    assert not await repo.list_tasks(task_types=[TaskType.ORGANIZE])
    # 排一次缓存重刮 (只刮削, 读旧 NFO, 不整理), 否则普通重刮会把待审里旧 NFO 那部分原样留下
    [task_id] = body["rescrape_task_ids"]
    task = await repo.get_task(task_id)
    assert task is not None and task.type is TaskType.SCRAPE
    assert not task.payload.get("legacy_nfo") and task.payload["no_organize"] is True
    assert task.payload["media_file_id"] == media_id
    current = await store.rows(JUDGMENTS, {"number": NUMBER})
    assert (current[0]["decided_by"], current[0]["witness_decision"], current[0]["review_id"]) == (
        "ui",  # 自报的 thread:<名字> 不采用
        "user_rejudge",
        review_id,
    )
    assert current[0]["note"] == "按现规则重判"


@pytest.mark.asyncio(loop_scope="function")
async def test_rejudge_then_rescrape_without_finding_is_rechecked(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    meta_id, media_id, review_id = await _confirmed_review(repo)
    assert (await client.post(f"identity-reviews/{review_id}/resolve", json={"action": "rejudge"})).status_code == 200

    await record_identity(repo, media_id, meta_id, None)

    review = await repo.get_identity_review(review_id)
    assert review is not None
    assert (review.status, review.resolution) == (IdentityReviewStatus.RESOLVED, IdentityResolution.RECHECKED)


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("verdict", [IdentityVerdict.NO, IdentityVerdict.UNDECIDED])
async def test_rejudge_then_rescrape_with_finding_stays_pending_and_refreshes(
    client: AsyncClient, repo: Repository, stop_worker: None, verdict: IdentityVerdict
) -> None:
    """没重判时 UNDECIDED 且差别在快照内会被已确认盖住; 重判之后不论判成什么都按本次内容留在待确认."""
    meta_id, media_id, review_id = await _confirmed_review(repo)
    assert (await client.post(f"identity-reviews/{review_id}/resolve", json={"action": "rejudge"})).status_code == 200
    finding = IdentityFinding(
        verdict=verdict,
        confidence=0.4,
        reason="现规则的理由",
        file_duration=6000,
        difference_reasons=["actors_disjoint"],
        differences=[{"field": "actors", "nfo": ["甲"], "online": ["乙"]}],
    )

    await record_identity(repo, media_id, meta_id, finding)

    review = await repo.get_identity_review(review_id)
    assert review is not None
    assert (review.status, review.resolution, review.verdict, review.reason) == (
        IdentityReviewStatus.PENDING,
        None,
        verdict,
        "现规则的理由",
    )


@pytest.mark.asyncio(loop_scope="function")
async def test_without_rejudge_confirmed_review_hides_undecided_finding(repo: Repository) -> None:
    """对照: 不重判时, 同样的 UNDECIDED 结论被人工确认盖住 (这就是要加重判的原因)."""
    meta_id, media_id, review_id = await _confirmed_review(repo)
    finding = IdentityFinding(
        verdict=IdentityVerdict.UNDECIDED,
        confidence=None,
        reason="x",
        file_duration=None,
        difference_reasons=[],
        differences=[{"field": "actors", "nfo": ["甲"], "online": ["乙"]}],
    )
    await record_identity(repo, media_id, meta_id, finding)
    review = await repo.get_identity_review(review_id)
    assert review is not None and review.resolution is IdentityResolution.CONFIRMED


@pytest.mark.asyncio(loop_scope="function")
async def test_rejudge_conflicts_when_not_a_confirmed_nfo_review(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    pending_id, _ = await _seed(repo, auto_organize=False)
    _m, _f, rechecked_id = await _confirmed_review_on_other_number(repo, IdentityResolution.RECHECKED)
    _m, _f, nfo_id = await _confirmed_review_on_other_number(repo, IdentityResolution.NFO, number="BBBB-002")
    _m, _f, online_id = await _confirmed_review_on_other_number(repo, IdentityResolution.ONLINE, number="CCCC-003")
    for review_id in (pending_id, rechecked_id, nfo_id, online_id):
        resp = await client.post(f"identity-reviews/{review_id}/resolve", json={"action": "rejudge"})
        assert resp.status_code == 409, resp.text
    assert (await client.post("identity-reviews/9999/resolve", json={"action": "rejudge"})).status_code == 404
    # 状态没被动过
    review = await repo.get_identity_review(rechecked_id)
    assert review is not None and review.resolution is IdentityResolution.RECHECKED


@pytest.mark.asyncio(loop_scope="function")
async def test_rejudge_conflicts_for_duration_review(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    from amane.db.models import IdentityReview, IdentityReviewKind

    meta_id, media_id, _ = await _confirmed_review(repo)
    async with repo._write_session() as session:
        row = IdentityReview(
            media_file_id=media_id,
            kind=IdentityReviewKind.DURATION,
            metadata_id=meta_id,
            verdict=IdentityVerdict.DURATION,
            status=IdentityReviewStatus.RESOLVED,
            resolution=IdentityResolution.CONFIRMED,
        )
        session.add(row)
        await session.commit()
        await session.refresh(row)

    assert (await client.post(f"identity-reviews/{row.id}/resolve", json={"action": "rejudge"})).status_code == 409


async def _confirmed_review_on_other_number(
    repo: Repository, resolution: IdentityResolution, *, number: str = "AAAA-001"
):
    meta = await repo.upsert_metadata(number, title="标题")
    library = await repo.create_library(name=f"lib-{number}", path=f"/lib-{number}")
    assert meta.id is not None and library.id is not None
    media = await repo.create_media_file(
        library.id, path=f"/lib-{number}/{number}.mp4", metadata_id=meta.id, number=number
    )
    assert media.id is not None
    review = await repo.hold_identity(
        media.id,
        meta.id,
        verdict=IdentityVerdict.UNDECIDED,
        confidence=None,
        reason="r",
        file_duration=None,
        difference_reasons=[],
        differences=[],
    )
    assert review.id is not None
    assert await repo.resolve_identity(review.id, resolution) is not None
    return meta.id, media.id, review.id


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("bad", ["user", "thread:", "", "UI"])
async def test_decided_by_only_accepts_known_forms(client: AsyncClient, repo: Repository, bad: str) -> None:
    review_id, _ = await _seed(repo, auto_organize=False)
    resp = await client.post(f"identity-reviews/{review_id}/resolve", json={"action": "same", "decided_by": bad})
    assert resp.status_code == 422


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(("action", "queued"), [("same", 0), ("nfo", 1), ("online", 1), ("undo", 1)])
async def test_response_lists_the_rescrape_tasks_it_queued(
    client: AsyncClient, repo: Repository, stop_worker: None, action: str, queued: int
) -> None:
    _meta, review = await _witness_conflict(repo)
    if action == "undo":
        assert (await client.post(f"identity-reviews/{review.id}/resolve", json={"action": "nfo"})).status_code == 200
    before = {t.id for t in await repo.list_tasks(task_types=[TaskType.SCRAPE])}

    resp = await client.post(f"identity-reviews/{review.id}/resolve", json={"action": action})

    assert resp.status_code == 200, resp.text
    ids = resp.json()["rescrape_task_ids"]
    assert len(ids) == queued
    after = {t.id for t in await repo.list_tasks(task_types=[TaskType.SCRAPE])}
    assert set(ids) == after - before


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("action", ["same", "nfo", "undo"])
async def test_every_action_records_who_clicked(
    client: AsyncClient, repo: Repository, app, stop_worker: None, action: str
) -> None:
    from amane.lineage.store import JUDGMENTS

    meta, review = await _witness_conflict(repo)
    store = app.state.runtime.lineage_store
    if action == "undo":
        assert (await client.post(f"identity-reviews/{review.id}/resolve", json={"action": "nfo"})).status_code == 200

    resp = await client.post(
        f"identity-reviews/{review.id}/resolve", json={"action": action, "decided_by": "thread:修复刮削"}
    )

    assert resp.status_code == 200, resp.text
    [current] = await store.rows(JUDGMENTS, {"number": meta.number})
    assert (current["decided_by"], current["witness_decision"]) == ("ui", f"user_{action}")  # 自报的不采用


@pytest.mark.asyncio
async def test_unrecorded_decision_alerts_on_first_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """(fork) 没有自动重试: 第一次记不进第二层就进告警栏, 不说「会自动再试」."""
    shown: list[str] = []
    monkeypatch.setattr(failures, "_show", lambda key, severity, title, reason, hint, **_: shown.append(hint))
    monkeypatch.setattr(failures, "_counts", {})
    store = MagicMock()
    store.record_user_decision = AsyncMock(side_effect=RuntimeError("disk"))
    monkeypatch.setattr(identity_reviews.lineage_runtime, "get_store", lambda: store)
    await identity_reviews._record_decision(
        MagicMock(), MagicMock(variant=""), "same", released=[], note="", decided_by="ui"
    )
    assert len(shown) == 1 and failures.AUTO_RETRY not in shown[0]


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("field", ["rescue_unverified", "fallback_route"])
async def test_site_note_rows_list_and_resolve(
    client: AsyncClient, repo: Repository, stop_worker: None, field: str
) -> None:
    """Q581: 差异项不是元数据字段时整页照常列出、能裁决; 认不出的一行只跳过这一行."""
    review_id, media_id = await _seed(repo, auto_organize=False)
    review = await repo.get_identity_review(review_id)
    assert review is not None
    await repo.hold_identity(
        media_id,
        review.metadata_id,
        verdict=IdentityVerdict.NO,
        confidence=None,
        reason="兜底来源给出了结果",
        file_duration=None,
        difference_reasons=[],
        differences=[
            {"site": "javlibrary", "field": field, "nfo": None, "online": NUMBER},
            {"field": "no_such_field", "nfo": None, "online": None},
        ],
    )
    resp = await client.get("identity-reviews")
    assert resp.status_code == 200, resp.text
    [item] = resp.json()["items"]
    assert item["differences"] == [{"field": field, "nfo": None, "online": NUMBER, "site": "javlibrary"}]
    resp = await client.post(f"identity-reviews/{review_id}/resolve", json={"action": "same"})
    assert resp.status_code == 200, resp.text
