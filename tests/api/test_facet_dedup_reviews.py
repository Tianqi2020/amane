"""/facet-dedup-reviews: 列表、合并、不是同一个、撤销; 分类页改名与合并提交 NFO 同步."""

from typing import TYPE_CHECKING, Any

import pytest
from sqlmodel import select

from amane.db.models import (
    Actor,
    ActorIdentityRecord,
    FacetDedupSource,
    FacetDedupStatus,
    FacetKind,
    FacetRule,
    FacetRuleAction,
    Metadata,
    MetadataActor,
    MetadataTag,
    Studio,
    Tag,
    TaskType,
)
from amane.db.repo_types import FacetGroupDraft
from amane.handlers.models import NfoFieldSyncPayload

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


_PAIR = {"names": ["Foo Bar", "FooBar"]}


async def _pending(repo: Repository, names: dict[str, int], kind: FacetKind = FacetKind.STUDIO) -> int:
    async with repo._write_session() as session:
        serial = 0
        for name, films in names.items():
            session.add(Studio(name=name))
            for _ in range(films):
                serial += 1
                session.add(Metadata(number=f"T-{serial}", studio=name))
        await session.commit()
    draft = FacetGroupDraft(
        kind=kind,
        names=list(names),
        suggested_canonical=next(iter(names)),
        confidence=0.6,
        reason="像",
        source=FacetDedupSource.LLM,
    )
    [row] = await repo.replace_pending_facet_dedup(kind, [(draft, dict(names))])
    assert row.id is not None
    return row.id


async def _sync_tasks(repo: Repository) -> list[NfoFieldSyncPayload]:
    tasks = await repo.list_tasks(task_types=[TaskType.NFO_FIELD_SYNC])
    return [NfoFieldSyncPayload.model_validate(t.payload) for t in tasks]


async def test_list_filters_and_pages(client: AsyncClient, repo: Repository) -> None:
    await _pending(repo, {"Foo Bar": 2, "FooBar": 1})

    body = (await client.get("facet-dedup-reviews", params={"status": "pending", "kind": "studio"})).json()

    assert body["total"] == 1
    item = body["items"][0]
    assert (item["kind"], item["names"], item["counts"], item["status"]) == (
        "studio",
        ["Foo Bar", "FooBar"],
        {"Foo Bar": 2, "FooBar": 1},
        "pending",
    )
    assert (item["source"], item["confidence"], item["merged_names"]) == ("llm", 0.6, [])
    assert (await client.get("facet-dedup-reviews", params={"status": ["merged", "auto_merged"]})).json()["total"] == 0
    assert (await client.get("facet-dedup-reviews", params={"kind": "series"})).json()["total"] == 0
    assert (await client.get("facet-dedup-reviews", params={"status": "bogus"})).status_code == 422
    assert (await client.get("facet-dedup-reviews", params={"limit": 0})).status_code == 422


async def test_merge_submits_nfo_sync_and_undo_reverses_it(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    review_id = await _pending(repo, {"Foo Bar": 2, "FooBar": 1})

    merged = await client.post(
        f"facet-dedup-reviews/{review_id}/merge", json={"canonical": "Foo Bar", "reorganize": True}
    )

    assert merged.status_code == 200, merged.text
    body = merged.json()
    assert (body["review"]["status"], body["review"]["decided_canonical"], body["review"]["merged_names"]) == (
        "merged",
        "Foo Bar",
        ["FooBar"],
    )
    [sync] = await _sync_tasks(repo)
    assert [(r.kind, r.old, r.new) for r in sync.renames] == [(FacetKind.STUDIO, "FooBar", "Foo Bar")]
    assert sync.reorganize is True and len(sync.metadata_ids) == 1
    assert (
        body["sync_task_ids"]
        and (await client.post(f"facet-dedup-reviews/{review_id}/merge", json={"canonical": "Foo Bar"})).status_code
        == 409
    )

    undone = await client.post(f"facet-dedup-reviews/{review_id}/undo")

    assert undone.status_code == 200, undone.text
    assert (undone.json()["review"]["status"], undone.json()["skipped"]) == ("undone", 0)
    [reverse] = [t for t in await _sync_tasks(repo) if t.renames[0].old == "Foo Bar"]
    assert [(r.old, r.new) for r in reverse.renames] == [("Foo Bar", "FooBar")] and reverse.reorganize is False
    assert (await client.post(f"facet-dedup-reviews/{review_id}/undo")).status_code == 409


async def test_undo_without_nfo_sync_only_changes_db(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    review_id = await _pending(repo, {"Foo Bar": 2, "FooBar": 1})
    merged = await client.post(f"facet-dedup-reviews/{review_id}/merge", json={"canonical": "Foo Bar"})
    assert merged.status_code == 200, merged.text
    before = len(await _sync_tasks(repo))

    undone = await client.post(f"facet-dedup-reviews/{review_id}/undo", params={"sync_nfo": "false"})

    assert undone.status_code == 200, undone.text
    body = undone.json()
    assert (body["review"]["status"], body["sync_task_ids"], body["restored"]) == ("undone", [], 1)
    assert len(await _sync_tasks(repo)) == before


async def test_merge_into_a_new_name(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    review_id = await _pending(repo, {"Foo Bar": 1, "FooBar": 2})

    resp = await client.post(f"facet-dedup-reviews/{review_id}/merge", json={"canonical": "  Foo-Bar  "})

    assert resp.status_code == 200, resp.text
    assert resp.json()["review"]["decided_canonical"] == "Foo-Bar"
    assert {e.name for e in await repo.list_facet_dedup_entities(FacetKind.STUDIO)} == {"Foo-Bar"}
    [sync] = await _sync_tasks(repo)
    assert {(r.old, r.new) for r in sync.renames} == {("FooBar", "Foo-Bar"), ("Foo Bar", "Foo-Bar")}


async def test_merge_rejects_bad_requests(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    review_id = await _pending(repo, {"Foo Bar": 2, "FooBar": 1})
    bad: list[dict[str, object]] = [
        {"canonical": ""},
        {"canonical": "  "},
        {"canonical": "A", "names": ["Foo Bar"]},
        {"canonical": "A", "names": ["Foo Bar", "别的"]},
        {},
    ]

    for body in bad:
        assert (await client.post(f"facet-dedup-reviews/{review_id}/merge", json=body)).status_code == 422, body
    review = await repo.get_facet_dedup_review(review_id)
    assert review is not None and review.status is FacetDedupStatus.PENDING
    assert await _sync_tasks(repo) == []


async def test_missing_and_stale(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    for action in ("merge", "reject", "undo"):
        resp = await client.post(
            f"facet-dedup-reviews/999/{action}",
            json={"merge": {"canonical": "A"}, "reject": {"names": ["A"]}}.get(action),
        )
        assert resp.status_code == 404, action
    review_id = await _pending(repo, {"Foo Bar": 2, "FooBar": 1})
    merged_elsewhere = await client.post("facets/studio/merge", json=await _merge_body(repo))
    assert merged_elsewhere.status_code == 200
    # 组里的实体已被分类页合并掉, 不够合并.
    assert (
        await client.post(f"facet-dedup-reviews/{review_id}/merge", json={"canonical": "Foo Bar"})
    ).status_code == 409
    assert (await client.post(f"facet-dedup-reviews/{review_id}/undo")).status_code == 409


async def _merge_body(repo: Repository) -> dict[str, object]:
    entities = {e.name: e.id for e in await repo.list_facet_dedup_entities(FacetKind.STUDIO)}
    return {"target_id": entities["Foo Bar"], "source_ids": [entities["FooBar"]]}


async def test_reject_is_remembered(client: AsyncClient, repo: Repository) -> None:
    review_id = await _pending(repo, {"Foo Bar": 2, "FooBar": 1})

    resp = await client.post(f"facet-dedup-reviews/{review_id}/reject", json=_PAIR)

    assert (
        resp.status_code == 200 and resp.json()["review"]["status"] == "rejected" and resp.json()["sync_task_ids"] == []
    )
    assert await repo.list_facet_dedup_declined(FacetKind.STUDIO) == [frozenset({"Foo Bar", "FooBar"})]
    assert (await client.post(f"facet-dedup-reviews/{review_id}/reject", json=_PAIR)).status_code == 409
    assert (
        await client.post(f"facet-dedup-reviews/{review_id}/merge", json={"canonical": "Foo Bar"})
    ).status_code == 409


async def test_sync_switch_off_submits_nothing(
    client: AsyncClient, repo: Repository, app: FastAPI, stop_worker: None
) -> None:
    app.state.runtime.config.hot.facet_dedup.sync_nfo = False
    review_id = await _pending(repo, {"Foo Bar": 2, "FooBar": 1})

    resp = await client.post(f"facet-dedup-reviews/{review_id}/merge", json={"canonical": "Foo Bar"})

    assert resp.status_code == 200 and resp.json()["sync_task_ids"] == []
    assert await _sync_tasks(repo) == []


async def test_facet_page_rename_and_merge_submit_sync(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    cases = [(FacetKind.STUDIO, True), (FacetKind.SERIES, True), (FacetKind.ACTOR, True), (FacetKind.TAG, True)]
    for kind, queued in cases:
        await _film(repo, f"{kind.value}-1", kind, "旧名甲")
        await _film(repo, f"{kind.value}-2", kind, "旧名乙")
        entities = {e.name: e.id for e in (await repo.list_facets(kind, search=None, offset=0, limit=50))[0]}

        renamed = await client.patch(
            f"facets/{kind.value}/{entities['旧名甲']}", json={"name": "新名", "reorganize": True}
        )
        assert renamed.status_code == 200, renamed.text
        merged = await client.post(
            f"facets/{kind.value}/merge", json={"target_id": entities["旧名甲"], "source_ids": [entities["旧名乙"]]}
        )
        assert merged.status_code == 200, merged.text

        tasks = await _sync_tasks(repo)
        mine = [t for t in tasks if t.renames[0].kind is kind]
        assert len(mine) == (2 if queued else 0), kind
        assert sorted((t.renames[0].old, t.renames[0].new, t.reorganize) for t in mine) == (
            [("旧名乙", "新名", False), ("旧名甲", "新名", kind is not FacetKind.TAG)] if queued else []
        ), kind


async def _film(repo: Repository, number: str, kind: FacetKind, value: str) -> Metadata:
    match kind:
        case FacetKind.STUDIO:
            return await repo.upsert_metadata(number, studio=value)
        case FacetKind.PUBLISHER:
            return await repo.upsert_metadata(number, publisher=value)
        case FacetKind.SERIES:
            return await repo.upsert_metadata(number, series=value)
        case FacetKind.ACTOR:
            return await repo.upsert_metadata(number, actors=[value])
        case FacetKind.TAG:
            return await repo.upsert_metadata(number, tags=[value])
        case _:
            raise AssertionError(kind)


async def test_undo_conflict_returns_409_with_reason(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    from sqlmodel import col, select

    from amane.db.models import FacetRule

    review_id = await _pending(repo, {"Foo Bar": 2, "FooBar": 1})
    assert (
        await client.post(f"facet-dedup-reviews/{review_id}/merge", json={"canonical": "Foo Bar"})
    ).status_code == 200
    async with repo._write_session() as session:
        rule = (await session.exec(select(FacetRule).where(col(FacetRule.source_name) == "FooBar"))).one()
        rule.target_name = "Elsewhere"
        session.add(rule)
        await session.commit()

    undone = await client.post(f"facet-dedup-reviews/{review_id}/undo")

    assert undone.status_code == 409 and "无法自动撤销" in undone.json()["detail"]
    row = await repo.get_facet_dedup_review(review_id)
    assert row is not None and row.status is FacetDedupStatus.MERGED


async def test_tag_group_with_vr_spelling_must_use_it_as_canonical(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    from amane.db.models import MetadataTag, Tag

    async with repo._write_session() as session:
        for index, (name, films) in enumerate({"高清VR": 3, "VR": 1}.items()):
            tag = Tag(name=name)
            session.add(tag)
            await session.flush()
            assert tag.id is not None
            for film in range(films):
                meta = Metadata(number=f"V-{index}-{film}", tags=[name])
                session.add(meta)
                await session.flush()
                assert meta.id is not None
                session.add(MetadataTag(metadata_id=meta.id, tag_id=tag.id, position=0))
        await session.commit()
    draft = FacetGroupDraft(
        kind=FacetKind.TAG,
        names=["高清VR", "VR"],
        suggested_canonical="高清VR",
        reason="像",
        source=FacetDedupSource.LLM,
    )
    [row] = await repo.replace_pending_facet_dedup(FacetKind.TAG, [(draft, {"高清VR": 3, "VR": 1})])

    refused = await client.post(f"facet-dedup-reviews/{row.id}/merge", json={"canonical": "高清VR"})
    custom = await client.post(f"facet-dedup-reviews/{row.id}/merge", json={"canonical": "超高清"})
    accepted = await client.post(f"facet-dedup-reviews/{row.id}/merge", json={"canonical": "VR"})

    assert refused.status_code == 422 and "VR" in refused.json()["detail"]
    assert custom.status_code == 422
    assert accepted.status_code == 200, accepted.text
    assert [(t.renames[0].kind, t.renames[0].old, t.renames[0].new) for t in await _sync_tasks(repo)] == [
        (FacetKind.TAG, "高清VR", "VR")
    ]


async def test_tag_merge_converts_canonical_to_target_glyph_and_translation_follows(
    app: FastAPI, client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    """标签翻译开着且目标是中文: 选了日文字形的标准名会转成中文字形, 译名表跟着改; 关着时按所选名合并."""
    from amane.db.models import MetadataTag, Tag
    from amane.enums import Language, MetadataField

    async with repo._write_session() as session:
        for index, (name, films) in enumerate([("不倫", 3), ("不伦", 1)]):
            tag = Tag(name=name)
            session.add(tag)
            await session.flush()
            assert tag.id is not None
            for serial in range(films):
                meta = Metadata(number=f"G-{index}-{serial}", tags=[name])
                session.add(meta)
                await session.flush()
                assert meta.id is not None
                session.add(MetadataTag(metadata_id=meta.id, tag_id=tag.id, position=0))
        await session.commit()
    await repo.add_tag_translation("浮気", "不倫", Language.ZH_CN)
    draft = FacetGroupDraft(
        kind=FacetKind.TAG,
        names=["不倫", "不伦"],
        suggested_canonical="不伦",
        confidence=0.6,
        reason="像",
        source=FacetDedupSource.LLM,
    )
    [row] = await repo.replace_pending_facet_dedup(FacetKind.TAG, [(draft, {"不倫": 3, "不伦": 1})])
    hot = app.state.runtime.config.hot
    hot.llm.enabled, hot.llm.api_key, hot.llm.translate_fields = True, "k", [MetadataField.TAGS]
    hot.scraping.field_language = {MetadataField.TAGS: Language.ZH_CN}

    merged = await client.post(f"facet-dedup-reviews/{row.id}/merge", json={"canonical": "不倫"})

    assert merged.status_code == 200, merged.text
    assert merged.json()["review"]["decided_canonical"] == "不伦"
    rules = await repo.list_facet_rules(FacetKind.TAG)
    assert [(r.source_name, r.target_name) for r in rules] == [("不倫", "不伦")]
    rows, _ = await repo.list_tag_translations(search=None, offset=0, limit=10)
    assert [(r.source, r.translated) for r in rows] == [("浮気", "不伦")]


async def test_tag_merge_rejects_kana_canonical_when_group_has_kana_free_member(
    app: FastAPI, client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    from amane.db.models import Tag
    from amane.enums import Language, MetadataField

    async with repo._write_session() as session:
        session.add_all([Tag(name="中出し"), Tag(name="内射")])
        await session.commit()
    draft = FacetGroupDraft(
        kind=FacetKind.TAG,
        names=["中出し", "内射"],
        suggested_canonical="内射",
        confidence=0.6,
        reason="像",
        source=FacetDedupSource.LLM,
    )
    [row] = await repo.replace_pending_facet_dedup(FacetKind.TAG, [(draft, {"中出し": 1, "内射": 1})])
    hot = app.state.runtime.config.hot
    hot.llm.enabled, hot.llm.api_key, hot.llm.translate_fields = True, "k", [MetadataField.TAGS]
    hot.scraping.field_language = {MetadataField.TAGS: Language.ZH_CN}

    rejected = await client.post(f"facet-dedup-reviews/{row.id}/merge", json={"canonical": "中出し"})

    assert rejected.status_code == 400, rejected.text
    assert (await client.post(f"facet-dedup-reviews/{row.id}/merge", json={"canonical": "内射"})).status_code == 200


async def test_director_merge_rewrites_films_syncs_nfo_and_undo_restores(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    await repo.upsert_metadata("D-1", directors=["宝瀬博教"])
    await repo.upsert_metadata("D-2", directors=["宮瀬博教"])
    draft = FacetGroupDraft(
        kind=FacetKind.DIRECTOR,
        names=["宝瀬博教", "宮瀬博教"],
        suggested_canonical="宝瀬博教",
        confidence=0.6,
        reason="像",
        source=FacetDedupSource.LLM,
    )
    [row] = await repo.replace_pending_facet_dedup(FacetKind.DIRECTOR, [(draft, {"宝瀬博教": 1, "宮瀬博教": 1})])

    merged = await client.post(f"facet-dedup-reviews/{row.id}/merge", json={"canonical": "宝瀬博教"})

    assert merged.status_code == 200, merged.text
    assert merged.json()["review"]["kind"] == "director" and len(merged.json()["sync_task_ids"]) == 1
    film = await repo.get_metadata_by_number("D-2")
    assert film is not None and film.directors == ["宝瀬博教"]
    assert len(await _sync_tasks(repo)) == 1  # (fork) 导演写进 NFO, 改了名要同步

    undone = await client.post(f"facet-dedup-reviews/{row.id}/undo")

    assert undone.status_code == 200, undone.text
    film = await repo.get_metadata_by_number("D-2")
    assert film is not None and film.directors == ["宮瀬博教"]


async def test_director_dedup_task_can_be_submitted(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    resp = await client.post("tasks", json={"type": "facet_dedup", "kind": "director"})

    assert resp.status_code in (200, 201, 202), resp.text


async def test_sources_per_name_from_raw_snapshots(client: AsyncClient, repo: Repository) -> None:
    """写法来自不同站点、旧 NFO、同片多站: 按各站原始快照逐字比对."""
    async with repo._write_session() as session:
        session.add(Studio(name="Foo Bar"))
        session.add(Studio(name="FooBar"))
        session.add(
            Metadata(
                number="A-1",
                studio="Foo Bar",
                field_sources={"studio": "dmm"},
                raw={
                    "dmm": {"studio": "Foo Bar"},
                    "r18dev:zh_cn": {"studio": "Foo Bar"},
                    "r18dev:jp": {"studio": "Foo Bar"},
                },
            )
        )
        session.add(
            Metadata(
                number="A-2",
                studio="FooBar",
                field_sources={"studio": "local_nfo"},
                raw={"local_nfo": {"studio": "FooBar"}, "javdb": {"studio": "Foo Bar"}},
            )
        )
        session.add(
            Metadata(
                number="A-3",
                studio="FooBar",
                field_sources={"studio": "javbus"},
                raw={"javbus": {"studio": "Other"}},  # 写法被规则改写过: 快照里没有
            )
        )
        await session.commit()
    draft = FacetGroupDraft(
        kind=FacetKind.STUDIO,
        names=["Foo Bar", "FooBar"],
        suggested_canonical=None,
        confidence=None,
        reason="",
        source=FacetDedupSource.KEY,
    )
    [row] = await repo.replace_pending_facet_dedup(FacetKind.STUDIO, [(draft, {"Foo Bar": 1, "FooBar": 2})])

    body = (await client.get(f"facet-dedup-reviews/{row.id}/sources")).json()["names"]

    assert body["Foo Bar"]["total"] == 1
    assert body["Foo Bar"]["sources"] == {"dmm": 1, "r18dev": 1}
    assert body["Foo Bar"]["films"] == [
        {"id": body["Foo Bar"]["films"][0]["id"], "number": "A-1", "sources": ["dmm", "r18dev"], "exact": True}
    ]
    assert body["FooBar"]["total"] == 2
    assert body["FooBar"]["sources"] == {"local_nfo": 1}
    assert body["FooBar"]["inferred_sources"] == {"javbus": 1}
    assert [(f["number"], f["sources"], f["exact"]) for f in body["FooBar"]["films"]] == [
        ("A-2", ["local_nfo"], True),
        ("A-3", ["javbus"], False),
    ]


async def test_sources_for_actor_snapshots_and_limit(client: AsyncClient, repo: Repository) -> None:
    async with repo._write_session() as session:
        a = Actor(name="北條麻妃")
        b = Actor(name="北条麻妃")
        session.add(a)
        session.add(b)
        await session.flush()
        assert a.id is not None and b.id is not None
        for i in range(25):
            m = Metadata(
                number=f"JUR-{i:03d}",
                actors=["北條麻妃"],
                field_sources={"actors": "dmm"},
                raw={"dmm": {"actors": [{"name": "北條麻妃"}]}, "javdb": {"actors": [{"name": "北條麻妃"}]}},
            )
            session.add(m)
            await session.flush()
            assert m.id is not None
            session.add(MetadataActor(metadata_id=m.id, actor_id=a.id))
        m2 = Metadata(
            number="JUQ-1",
            actors=["北条麻妃"],
            field_sources={"actors": "dmm"},
            raw={"dmm": {"actors": [{"name": "北条麻妃"}]}, "local_nfo": {"actors": [{"name": "北條麻妃"}]}},
        )
        session.add(m2)
        await session.flush()
        assert m2.id is not None
        session.add(MetadataActor(metadata_id=m2.id, actor_id=b.id))
        await session.commit()
    draft = FacetGroupDraft(
        kind=FacetKind.ACTOR,
        names=["北條麻妃", "北条麻妃"],
        suggested_canonical=None,
        confidence=None,
        reason="",
        source=FacetDedupSource.KEY,
    )
    [row] = await repo.replace_pending_facet_dedup(FacetKind.ACTOR, [(draft, {"北條麻妃": 25, "北条麻妃": 1})])

    body = (await client.get(f"facet-dedup-reviews/{row.id}/sources")).json()["names"]

    assert body["北條麻妃"]["total"] == 25
    assert len(body["北條麻妃"]["films"]) == 20
    assert body["北條麻妃"]["sources"] == {"dmm": 25, "javdb": 25}
    assert body["北条麻妃"]["sources"] == {"dmm": 1}


async def test_sources_missing_review_is_404(client: AsyncClient) -> None:
    assert (await client.get("facet-dedup-reviews/9999/sources")).status_code == 404


async def test_sources_follow_alias_rules_and_list_fields(client: AsyncClient, repo: Repository) -> None:
    """别名规则的原文也在快照里反查 (算精确); 标签是字符串列表."""
    async with repo._write_session() as session:
        session.add(Tag(name="Big Tits"))
        session.add(Tag(name="BigTits"))
        session.add(
            FacetRule(kind=FacetKind.TAG, source_name="巨乳", action=FacetRuleAction.ALIAS, target_name="Big Tits")
        )
        m1 = Metadata(
            number="T-1",
            tags=["Big Tits"],
            field_sources={"tags": "dmm"},
            raw={"dmm": {"tags": ["巨乳", "x"]}, "javbus": {"tags": ["Big Tits"]}, "javdb": {"tags": ["其它"]}},
        )
        m2 = Metadata(number="T-2", tags=["BigTits"], field_sources={"tags": "dmm"}, raw={"dmm": {"tags": ["BigTits"]}})
        session.add(m1)
        session.add(m2)
        await session.flush()
        assert m1.id is not None and m2.id is not None
        tag_ids = {t.name: t.id for t in (await session.exec(select(Tag))).all()}
        assert all(tag_id is not None for tag_id in tag_ids.values())
        session.add(MetadataTag(metadata_id=m1.id, tag_id=tag_ids["Big Tits"] or 0))
        session.add(MetadataTag(metadata_id=m2.id, tag_id=tag_ids["BigTits"] or 0))
        await session.commit()
    draft = FacetGroupDraft(
        kind=FacetKind.TAG,
        names=["Big Tits", "BigTits"],
        suggested_canonical=None,
        confidence=None,
        reason="",
        source=FacetDedupSource.KEY,
    )
    [row] = await repo.replace_pending_facet_dedup(FacetKind.TAG, [(draft, {"Big Tits": 1, "BigTits": 1})])

    body = (await client.get(f"facet-dedup-reviews/{row.id}/sources")).json()["names"]

    assert body["Big Tits"]["sources"] == {"dmm": 1, "javbus": 1}
    assert body["Big Tits"]["inferred_sources"] == {}
    assert body["BigTits"]["sources"] == {"dmm": 1}


async def test_sources_of_handled_review_is_409(client: AsyncClient, repo: Repository) -> None:
    review_id = await _pending(repo, {"Foo Bar": 1, "FooBar": 1})
    await repo.reject_facet_dedup(review_id)
    assert (await client.get(f"facet-dedup-reviews/{review_id}/sources")).status_code == 409


async def test_list_with_sources_gives_per_name_counts_and_script(client: AsyncClient, repo: Repository) -> None:
    """列表带 with_sources 时一个请求给出整页每个写法的站点计数和文字判断; 默认不带来源计数."""
    async with repo._write_session() as session:
        session.add(Studio(name="沢北"))
        session.add(Studio(name="Sawakita"))
        session.add(
            Metadata(
                number="B-1",
                studio="沢北",
                field_sources={"studio": "dmm"},
                raw={"dmm": {"studio": "沢北"}, "javbus": {"studio": "Sawakita"}},
            )
        )
        session.add(Metadata(number="B-2", studio="Sawakita", field_sources={"studio": "javdb"}, raw={}))
        await session.commit()
    draft = FacetGroupDraft(
        kind=FacetKind.STUDIO,
        names=["沢北", "Sawakita"],
        suggested_canonical=None,
        confidence=None,
        reason="",
        source=FacetDedupSource.RULE,
    )
    await repo.replace_pending_facet_dedup(FacetKind.STUDIO, [(draft, {"沢北": 1, "Sawakita": 1})])

    bare = (await client.get("facet-dedup-reviews", params={"status": "pending"})).json()["items"][0]
    assert bare["name_info"]["沢北"]["sources"] == {}
    assert bare["name_info"]["沢北"]["total"] == 1  # 取自审核行当时的计数

    [item] = (await client.get("facet-dedup-reviews", params={"status": "pending", "with_sources": True})).json()[
        "items"
    ]
    info = item["name_info"]
    assert info["沢北"]["script"] == "ja"
    assert "沢" in info["沢北"]["script_basis"]
    assert info["沢北"]["sources"] == {"dmm": 1}
    assert info["Sawakita"]["script"] == "en"
    assert info["Sawakita"]["sources"] == {}
    assert info["Sawakita"]["inferred_sources"] == {"javdb": 1}
    assert info["Sawakita"]["total"] == 1
    assert item["unverified_site"] is None
    # 每个写法直接给出前几部影片 (番号 + id), 界面链到详情
    assert [f["number"] for f in info["沢北"]["films"]] == ["B-1"]
    assert info["沢北"]["films"][0]["id"] > 0
    assert [f["number"] for f in info["Sawakita"]["films"]] == ["B-2"]


async def test_list_with_sources_limits_queries_to_pending_rows(client: AsyncClient, repo: Repository) -> None:
    """已处理的项不带 name_info."""
    review_id = await _pending(repo, {"Foo Bar": 1, "FooBar": 1})
    await repo.reject_facet_dedup(review_id)
    items = (await client.get("facet-dedup-reviews", params={"status": "rejected", "with_sources": True})).json()[
        "items"
    ]
    assert items[0]["name_info"] == {}


async def test_sougouwiki_pending_is_flagged_unverified(client: AsyncClient, repo: Repository) -> None:
    """只靠 sougouwiki 别名 / 另一艺名得出的待审建议标「未核实」; 别的来源和已处理的不标."""
    async with repo._write_session() as session:
        session.add_all([Actor(name="つぼみ"), Actor(name="石原希望")])
        await session.commit()
    draft = FacetGroupDraft(
        kind=FacetKind.ACTOR,
        names=["つぼみ", "石原希望"],
        suggested_canonical="つぼみ",
        confidence=None,
        reason="sougouwiki 标题里的另一个艺名, 但独立作品不足以确认是同一人, 需要人工确认",
        source=FacetDedupSource.SOUGOUWIKI,
    )
    added = await repo.add_pending_facet_dedup(draft)
    assert added is not None

    [item] = (await client.get("facet-dedup-reviews", params={"status": "pending"})).json()["items"]
    assert item["unverified_site"] == "sougouwiki"
    assert item["name_info"]["つぼみ"]["script"] == "ja"
    assert item["name_info"]["石原希望"]["script"] == "han"

    assert added.id is not None
    await repo.reject_facet_dedup(added.id)
    [done] = (await client.get("facet-dedup-reviews", params={"status": "rejected"})).json()["items"]
    assert done["unverified_site"] is None


async def test_unverified_merge_needs_confirm_unverified(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    """sougouwiki 别名类建议合并必须带 confirm_unverified, 否则 409 且什么都不改; 带上才合并."""
    async with repo._write_session() as session:
        session.add_all([Actor(name="つぼみ"), Actor(name="石原希望")])
        await session.commit()
    draft = FacetGroupDraft(
        kind=FacetKind.ACTOR,
        names=["つぼみ", "石原希望"],
        suggested_canonical="つぼみ",
        confidence=None,
        reason="sougouwiki 标题里的另一个艺名",
        source=FacetDedupSource.SOUGOUWIKI,
    )
    added = await repo.add_pending_facet_dedup(draft)
    assert added is not None
    url = f"facet-dedup-reviews/{added.id}/merge"

    refused = await client.post(url, json={"canonical": "つぼみ"})
    assert refused.status_code == 409
    assert "sougouwiki" in refused.json()["detail"]
    assert (await client.post(url, json={"canonical": "つぼみ", "confirm_unverified": False})).status_code == 409
    assert (await repo.get_facet_dedup_review(added.id)).status is FacetDedupStatus.PENDING  # type: ignore[union-attr]

    done = await client.post(url, json={"canonical": "つぼみ", "confirm_unverified": True})
    assert done.status_code == 200, done.text


async def test_weak_actor_merge_confirmed_on_the_review_page_is_archived_and_undoes_fully(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    """审核页确认弱证据的演员待审组: 合并一律存档, 撤销后双方整行还原 (生产连接外键打开, 被并方的关联行随级联删除)."""
    async with repo._write_session() as session:
        session.add_all(
            [Actor(name="つぼみ", bust=80), Actor(name="石原希望", height=160, field_sources={"height": "x"})]
        )
        await session.commit()
    draft = FacetGroupDraft(
        kind=FacetKind.ACTOR,
        names=["つぼみ", "石原希望"],
        suggested_canonical="つぼみ",
        confidence=None,
        reason="sougouwiki 标题里的另一个艺名",
        source=FacetDedupSource.SOUGOUWIKI,
    )
    added = await repo.add_pending_facet_dedup(draft)
    assert added is not None and added.id is not None
    [gone] = await repo.get_actors_by_names(["石原希望"])
    async with repo._write_session() as session:
        session.add(ActorIdentityRecord(actor_id=gone.id or 0, site="minnano", evidence="none", status="accepted"))
        await session.commit()

    url = f"facet-dedup-reviews/{added.id}"
    done = await client.post(f"{url}/merge", json={"canonical": "つぼみ", "confirm_unverified": True})
    assert done.status_code == 200, done.text
    review = await repo.get_facet_dedup_review(added.id)
    assert review is not None and review.affected["actor_archive"]["sources"][0]["row"]["name"] == "石原希望"
    assert await repo.get_actors_by_names(["石原希望"]) == []
    [main] = await repo.get_actors_by_names(["つぼみ"])
    assert main.height == 160

    undone = await client.post(f"{url}/undo")
    assert undone.status_code == 200, undone.text
    body = undone.json()
    assert body["skipped_fields"] == [] and body["skipped_groups"] == [] and body["name_conflicts"] == []
    [back] = await repo.get_actors_by_names(["石原希望"])
    assert back.id == gone.id and back.height == 160 and back.field_sources == {"height": "x"}
    [main] = await repo.get_actors_by_names(["つぼみ"])
    assert main.height is None and main.bust == 80 and "height" not in main.field_sources
    async with repo._session() as session:
        rows = (await session.exec(select(ActorIdentityRecord).where(ActorIdentityRecord.actor_id == gone.id))).all()
        assert [r.site for r in rows] == ["minnano"]


async def test_list_with_sources_limit_is_capped(client: AsyncClient) -> None:
    ok = await client.get("facet-dedup-reviews", params={"with_sources": True, "limit": 50})
    assert ok.status_code == 200
    too_many = await client.get("facet-dedup-reviews", params={"with_sources": True, "limit": 51})
    assert too_many.status_code == 422
    assert (await client.get("facet-dedup-reviews", params={"limit": 200})).status_code == 200


async def test_name_language_uses_snapshot_lang_suffix_and_kind(client: AsyncClient, repo: Repository) -> None:
    """纯汉字写法的语言: 快照键的 :lang 后缀优先; javbus 的演员名不算中文来源, 标签才算."""
    async with repo._write_session() as session:
        actor, tag = Actor(name="石原希望"), Tag(name="中出")
        film = Metadata(number="C-1", actors=["石原希望"], tags=["中出"], raw={})
        session.add_all([actor, tag, film])
        await session.flush()
        assert actor.id is not None
        assert tag.id is not None
        assert film.id is not None
        session.add(MetadataActor(metadata_id=film.id, actor_id=actor.id))
        session.add(MetadataTag(metadata_id=film.id, tag_id=tag.id))
        film.raw = {"javbus": {"actors": [{"name": "石原希望"}], "tags": ["中出"]}}
        await session.commit()
    assert await repo.facet_name_sites(FacetKind.ACTOR, "石原希望") == ["javbus"]
    assert await repo.facet_name_sites(FacetKind.TAG, "中出") == ["javbus"]
    assert await repo.facet_name_sites(FacetKind.TAG, "不存在") == []
    async with repo._write_session() as session:
        film = (await session.exec(select(Metadata).where(Metadata.number == "C-1"))).one()
        film.raw = {"r18dev:jp": {"actors": [{"name": "石原希望"}]}, "javbus": {"tags": ["中出"]}}
        session.add(film)
        await session.commit()
    assert await repo.facet_name_sites(FacetKind.ACTOR, "石原希望") == ["r18dev:jp"]


async def test_list_with_sources_caches_name_counts(
    client: AsyncClient, repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同一页第二次打开不再扫快照: 计数按 (分类, 写法, 审核行记的影片数) 缓存."""
    await _pending(repo, {"Foo Bar": 1, "FooBar": 1})
    calls = 0
    original = repo.facet_name_sources

    async def counting(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        return await original(*args, **kwargs)

    monkeypatch.setattr(repo, "facet_name_sources", counting)
    for _ in range(3):
        items = (await client.get("facet-dedup-reviews", params={"status": "pending", "with_sources": True})).json()[
            "items"
        ]
        assert items[0]["name_info"]["Foo Bar"]["total"] == 1
    assert calls == 2  # 两个写法各算一次


async def test_merge_reject_undo_drop_the_name_brief_cache(client: AsyncClient, repo: Repository) -> None:
    """合并 / 驳回之后概要缓存清掉, 下次列表重新计数."""
    from amane.api.routes.facet_dedup_reviews import _BRIEF_CACHES

    review_id = await _pending(repo, {"Foo Bar": 1, "FooBar": 1})
    await client.get("facet-dedup-reviews", params={"status": "pending", "with_sources": True})
    assert _BRIEF_CACHES.get(repo)
    assert (await client.post(f"facet-dedup-reviews/{review_id}/reject", json=_PAIR)).status_code == 200
    assert not _BRIEF_CACHES.get(repo)


@pytest.mark.asyncio
async def test_sources_per_name_skip_identity_marked_snapshots(client: AsyncClient, repo: Repository) -> None:
    """被站级身份核对排除 / 身份未定的站 (``_identity``) 可能是另一部片, 不当这个写法的来源证据."""
    async with repo._write_session() as session:
        session.add(Studio(name="Foo Bar"))
        session.add(Studio(name="FooBar"))
        session.add(
            Metadata(
                number="I-1",
                studio="Foo Bar",
                field_sources={"studio": "dmm"},
                raw={
                    "dmm": {"studio": "Foo Bar"},
                    "javbus": {
                        "studio": "Foo Bar",
                        "_identity": {"state": "excluded", "at": "2026-12-11T00:00:00+00:00"},
                    },
                },
            )
        )
        await session.commit()
    draft = FacetGroupDraft(
        kind=FacetKind.STUDIO,
        names=["Foo Bar", "FooBar"],
        suggested_canonical=None,
        confidence=None,
        reason="",
        source=FacetDedupSource.KEY,
    )
    [row] = await repo.replace_pending_facet_dedup(FacetKind.STUDIO, [(draft, {"Foo Bar": 1, "FooBar": 0})])

    body = (await client.get(f"facet-dedup-reviews/{row.id}/sources")).json()["names"]

    assert body["Foo Bar"]["sources"] == {"dmm": 1}
    assert await repo.facet_name_sites(FacetKind.STUDIO, "Foo Bar") == ["dmm"]


async def test_brief_films_are_capped_and_sources_limit_is_adjustable(client: AsyncClient, repo: Repository) -> None:
    """列表每个写法只直接列前 5 部; 来源明细默认 20 部, 带 limit 可要全部 (上限 500)."""
    async with repo._write_session() as session:
        session.add(Studio(name="大手"))
        session.add(Studio(name="Ote"))
        for i in range(30):
            session.add(Metadata(number=f"OTE-{i:03d}", studio="大手", raw={"dmm": {"studio": "大手"}}))
        session.add(Metadata(number="OTE-900", studio="Ote", raw={}))
        await session.commit()
    draft = FacetGroupDraft(
        kind=FacetKind.STUDIO, names=["大手", "Ote"], suggested_canonical=None, confidence=None, reason="",
        source=FacetDedupSource.RULE,
    )  # fmt: skip
    await repo.replace_pending_facet_dedup(FacetKind.STUDIO, [(draft, {"大手": 30, "Ote": 1})])
    [item] = (await client.get("facet-dedup-reviews", params={"status": "pending", "with_sources": True})).json()[
        "items"
    ]
    brief = item["name_info"]["大手"]
    assert brief["total"] == 30 and len(brief["films"]) == 5
    review_id = item["id"]
    assert len((await client.get(f"facet-dedup-reviews/{review_id}/sources")).json()["names"]["大手"]["films"]) == 20
    full = (await client.get(f"facet-dedup-reviews/{review_id}/sources", params={"limit": 500})).json()
    assert len(full["names"]["大手"]["films"]) == 30
    assert (await client.get(f"facet-dedup-reviews/{review_id}/sources", params={"limit": 501})).status_code == 422


async def test_batch_suggestions_list_only_high_confidence_llm_groups_and_confirm_merges_them(
    client: AsyncClient, repo: Repository
) -> None:
    """建议批量确认: 大模型给过建议名、把握度达到门槛 (默认 0.8, 取 min(batch_confirm_threshold, min_confidence)) 的组单独列出, 一键按建议名合并; 低把握和规则给的不在其中."""
    async with repo._write_session() as session:
        for name in ("甲社", "甲社 ", "乙社", "乙 社", "丙社", "丙 社"):
            session.add(Studio(name=name))
        session.add(Metadata(number="C-1", studio="甲社"))
        session.add(Metadata(number="C-2", studio="甲社 "))
        await session.commit()

    def draft(names: list[str], source: FacetDedupSource, confidence: float | None) -> FacetGroupDraft:
        return FacetGroupDraft(
            kind=FacetKind.STUDIO,
            names=names,
            suggested_canonical=names[0],
            confidence=confidence,
            reason="r",
            source=source,
        )

    await repo.replace_pending_facet_dedup(
        FacetKind.STUDIO,
        [
            (draft(["甲社", "甲社 "], FacetDedupSource.LLM, 0.95), {"甲社": 1, "甲社 ": 1}),
            (draft(["乙社", "乙 社"], FacetDedupSource.LLM, 0.6), {"乙社": 0, "乙 社": 0}),
            (draft(["丙社", "丙 社"], FacetDedupSource.RULE, None), {"丙社": 0, "丙 社": 0}),
        ],
    )
    listed = (await client.get("facet-dedup-reviews/batch-suggestions")).json()
    assert listed["threshold"] == 0.8 and listed["total"] == 1
    assert listed["items"][0]["names"] == ["甲社", "甲社 "]

    body = {"items": _picks(listed["items"])}
    done = (await client.post("facet-dedup-reviews/batch-confirm", json=body)).json()
    assert len(done["merged"]) == 1 and done["failed"] == {} and done["skipped"] == []
    pending = (await client.get("facet-dedup-reviews", params={"status": "pending"})).json()["items"]
    assert sorted(i["names"][0] for i in pending) == ["丙社", "乙社"]  # 低把握与规则给的仍待逐条看
    assert (await client.get("facet-dedup-reviews/batch-suggestions")).json()["total"] == 0
    # 每组仍可单独撤销
    assert (
        await client.post(f"facet-dedup-reviews/{done['merged'][0]}/undo", params={"sync_nfo": False})
    ).status_code == 200


async def test_batch_hold_keeps_guarded_groups_out_of_batch_suggestions(client: AsyncClient, repo: Repository) -> None:
    """入待审时记了护栏标记的大模型组: 不进「建议批量确认」, 列表里带原因 (逐条看); 没标记的照常进."""
    async with repo._write_session() as session:
        for name in ("甲社", "甲社 ", "乙社", "乙 社"):
            session.add(Studio(name=name))
        await session.commit()

    def draft(names: list[str], hold: str) -> FacetGroupDraft:
        return FacetGroupDraft(
            kind=FacetKind.STUDIO,
            names=names,
            suggested_canonical=names[0],
            confidence=0.95,
            reason="r",
            source=FacetDedupSource.LLM,
            batch_hold=hold,
        )

    await repo.replace_pending_facet_dedup(
        FacetKind.STUDIO,
        [
            (draft(["甲社", "甲社 "], ""), {"甲社": 0, "甲社 ": 0}),
            (draft(["乙社", "乙 社"], "variant"), {"乙社": 0, "乙 社": 0}),
        ],
    )
    listed = (await client.get("facet-dedup-reviews/batch-suggestions")).json()
    assert listed["total"] == 1 and listed["items"][0]["names"] == ["甲社", "甲社 "]
    assert listed["items"][0]["batch_hold"] is None
    pending = {
        i["names"][0]: i["batch_hold"]
        for i in (await client.get("facet-dedup-reviews", params={"status": "pending"})).json()["items"]
    }
    assert pending == {"甲社": None, "乙社": "variant"}
    every = _picks((await client.get("facet-dedup-reviews", params={"status": "pending"})).json()["items"])
    done = (await client.post("facet-dedup-reviews/batch-confirm", json={"items": every})).json()
    assert len(done["merged"]) == 1 and len(done["skipped"]) == 1  # 带护栏标记的不会被一键确认带走


def _picks(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """(fork) 清单项 -> 批量确认带的内容."""
    return [{k: i[k] for k in ("id", "names", "suggested_canonical")} for i in items]


async def _llm_groups(repo: Repository, *bases: str) -> None:
    """每个 ``base`` 一组高把握的大模型待审组 (两个写法)."""
    async with repo._write_session() as session:
        for base in bases:
            session.add(Studio(name=base))
            session.add(Studio(name=f"{base} "))
        await session.commit()
    await repo.replace_pending_facet_dedup(
        FacetKind.STUDIO,
        [
            (
                FacetGroupDraft(
                    kind=FacetKind.STUDIO,
                    names=[base, f"{base} "],
                    suggested_canonical=base,
                    confidence=0.95,
                    reason="r",
                    source=FacetDedupSource.LLM,
                ),
                {base: 0, f"{base} ": 0},
            )
            for base in bases
        ],
    )


async def test_batch_confirm_only_merges_the_groups_named_in_the_request(client: AsyncClient, repo: Repository) -> None:
    """(fork, Q403) 用户没看到的组不合并; 已处理过的记进 ``skipped``; 不带 ids 回 422, 不当「全部」."""
    await _llm_groups(repo, "甲社", "乙社", "丙社")
    listed = (await client.get("facet-dedup-reviews/batch-suggestions")).json()["items"]
    by_name = {i["names"][0]: i["id"] for i in listed}
    for body in ({}, {"items": []}, {"items": None}, {"ids": [by_name["甲社"]]}):
        assert (await client.post("facet-dedup-reviews/batch-confirm", json=body)).status_code == 422
    assert (
        await client.post(f"facet-dedup-reviews/{by_name['乙社']}/reject", json={"names": ["乙社", "乙社 "]})
    ).status_code == 200

    body = {"items": _picks([i for i in listed if i["names"][0] in ("甲社", "乙社")])}
    done = (await client.post("facet-dedup-reviews/batch-confirm", json=body)).json()
    assert done["merged"] == [by_name["甲社"]] and done["skipped"] == [by_name["乙社"]] and done["failed"] == {}
    left = (await client.get("facet-dedup-reviews/batch-suggestions")).json()["items"]
    assert [i["id"] for i in left] == [by_name["丙社"]]


async def test_batch_confirm_reports_what_was_merged_when_a_later_group_raises(
    client: AsyncClient, repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _llm_groups(repo, "甲社", "乙社")
    picks = _picks((await client.get("facet-dedup-reviews/batch-suggestions")).json()["items"])
    real = repo.merge_facet_group
    calls: list[int] = []

    async def flaky(*args: Any, **kwargs: Any) -> Any:
        calls.append(kwargs["review"])
        if len(calls) > 1:
            raise RuntimeError("database is locked")
        return await real(*args, **kwargs)

    monkeypatch.setattr(repo, "merge_facet_group", flaky)
    response = await client.post("facet-dedup-reviews/batch-confirm", json={"items": picks})
    assert response.status_code == 200
    done = response.json()
    assert done["merged"] == calls[:1] and list(done["failed"]) == [str(calls[1])]


@pytest.mark.parametrize(
    ("payload", "status"),
    [
        pytest.param(
            {"names": ["みゆき", "加藤みゆ紀"], "canonical": "加藤みゆ紀", "reason": "javbus 署全名"},
            200,
            id="合并并留记录",
        ),
        pytest.param({"names": ["みゆき", "不存在"], "canonical": "みゆき", "reason": "r"}, 409, id="现存不足两个"),
        pytest.param({"names": ["みゆき", "加藤みゆ紀"], "canonical": "加藤みゆ紀", "reason": ""}, 422, id="没写依据"),
        pytest.param({"names": ["みゆき"], "canonical": "みゆき", "reason": "r"}, 422, id="只有一个写法"),
        pytest.param({"names": [" みゆき ", "みゆき"], "canonical": "みゆき", "reason": "r"}, 422, id="去重后只剩一个"),
    ],
)
async def test_manual_merge_records_a_review(
    client: AsyncClient, repo: Repository, stop_worker: None, payload: dict[str, Any], status: int
) -> None:
    """(fork) 没有待审项时人工确认的合并: 走同一条合并路径, 留 source=manual / merged 的记录 (依据在 reason), 可撤销; 重刮仍挂合并成的演员."""
    await repo.upsert_metadata("SGA-083", actors=["みゆき"])
    async with repo._write_session() as session:
        session.add(Actor(name="加藤みゆ紀"))
        await session.commit()

    resp = await client.post("facet-dedup-reviews/manual-merge", json={"kind": "actor", **payload})

    assert resp.status_code == status, resp.text
    if status != 200:
        return
    review = resp.json()["review"]
    assert (review["source"], review["status"], review["decided_canonical"]) == ("manual", "merged", "加藤みゆ紀")
    assert review["reason"] == "javbus 署全名"
    await repo.upsert_metadata("SGA-083", actors=["みゆき"])  # 重刮: 片商仍只写名
    async with repo._session() as session:
        meta = (await session.exec(select(Metadata).where(Metadata.number == "SGA-083"))).one()
    assert meta.actors == ["加藤みゆ紀"]
    undone = await client.post(f"facet-dedup-reviews/{review['id']}/undo", params={"sync_nfo": "false"})
    assert undone.status_code == 200, undone.text


async def test_recycled_review_id_is_not_merged_or_rejected(client: AsyncClient, repo: Repository) -> None:
    """(fork) 清单打开后重新查重, 旧 id 落到别的组: 批量确认跳过, 驳回回 409."""
    await _llm_groups(repo, "甲社")
    listed = (await client.get("facet-dedup-reviews/batch-suggestions")).json()["items"]
    await _llm_groups(repo, "丙社")
    [now] = (await client.get("facet-dedup-reviews/batch-suggestions")).json()["items"]
    assert now["id"] == listed[0]["id"] and now["names"][0] == "丙社"

    done = (await client.post("facet-dedup-reviews/batch-confirm", json={"items": _picks(listed)})).json()
    assert done["merged"] == [] and done["skipped"] == [now["id"]]
    url = f"facet-dedup-reviews/{now['id']}/reject"
    assert (await client.post(url, json={"names": listed[0]["names"]})).status_code == 409
    assert (await client.get("facet-dedup-reviews/batch-suggestions")).json()["total"] == 1
