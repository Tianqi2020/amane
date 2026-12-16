"""身份核对「演员不交集」与字段级比对记录都按演员库别名认人 (台账 Q172: FSDSS-721 蜜美杏 = 藤井蘭々)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.aggregate.actor_merge import ActorEntity
from amane.aggregate.disagreement import find_field_disagreements
from amane.aggregate.models import AggregatedMetadata
from amane.aggregate.reconcile import (
    RULE_RELEASE_ONLINE,
    FieldComparison,
    Verdict,
    assess_difference,
    name_lists_share_person,
)
from amane.config import HotSettings, NfoImportConfig
from amane.crawlers.models import FilmActor, MediaMetadata
from amane.db.models import IdentityResolution, IdentityReviewStatus, IdentityVerdict
from amane.enums import MetadataField
from amane.handlers import ScrapeHandler
from amane.handlers.identity import update_identity
from amane.llm.adjudicator import Adjudication, IdentityQuestion, IdentityRuling, Ruling, SameFilm

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.handlers.legacy_nfo import ImportOutcome
    from amane.media import ResourceStore

DISJOINT = "actors_disjoint"


def _cmp(nfo: list[str], online: list[str]) -> FieldComparison:
    return FieldComparison(field=MetadataField.ACTORS, verdict=Verdict.CONFLICT, nfo=nfo, online=online)


def _c(field: MetadataField, verdict: Verdict, nfo: object, online: object) -> FieldComparison:
    return FieldComparison(field=field, verdict=verdict, nfo=nfo, online=online)  # type: ignore[arg-type]


AGREE_DATE = _c(MetadataField.RELEASE, Verdict.AGREE, "2024-01-01", "2024-01-01")
AGREE_RUNTIME = _c(MetadataField.RUNTIME, Verdict.AGREE, 120, 121)
AGREE_STUDIO = _c(MetadataField.STUDIO, Verdict.AGREE, "片商", "片商")
CONFLICT_DATE = _c(MetadataField.RELEASE, Verdict.CONFLICT, "2024-01-01", "2020-05-05")
CORROBORATION = [AGREE_DATE, AGREE_RUNTIME]


def _assess(
    cmp: FieldComparison, identity: dict[str, ActorEntity] | None = None, extra: list[FieldComparison] | None = None
):
    return assess_difference([cmp, *(extra or [])], actor_identity=identity)


def _reasons(
    cmp: FieldComparison, identity: dict[str, ActorEntity] | None = None, extra: list[FieldComparison] | None = None
) -> list[str]:
    return [r.value for r in _assess(cmp, identity, extra).reasons]


def test_alias_of_the_same_entity_is_not_disjoint() -> None:
    """旧 NFO 写旧艺名 (实体别名), 网上写正名: 同一个实体, 不报演员无交集."""
    cmp = _cmp(["蜜美杏"], ["藤井蘭々"])
    assert _reasons(cmp) == [DISJOINT]  # 不查演员库时只看名字写法
    identity = {"蜜美杏": ActorEntity(ids=frozenset({7})), "藤井蘭々": ActorEntity(ids=frozenset({7}))}
    assert _reasons(cmp, identity) == [DISJOINT]  # 只靠别名、片子没有佐证: 不放行 (别名库可能被污染)
    assessment = _assess(cmp, identity, CORROBORATION)
    assert assessment.reasons == ()
    assert [(m.nfo_name, m.online_name, m.entity_id) for m in assessment.alias_matches] == [("蜜美杏", "藤井蘭々", 7)]
    assert assessment.alias_matches[0].note() == "actor_alias_match:蜜美杏|藤井蘭々|#7"


def test_alias_needs_two_agreeing_items_and_no_conflict() -> None:
    cmp = _cmp(["蜜美杏"], ["藤井蘭々"])
    identity = {"蜜美杏": ActorEntity(ids=frozenset({7})), "藤井蘭々": ActorEntity(ids=frozenset({7}))}
    # (a) 只有 1 项一致
    assert _reasons(cmp, identity, [AGREE_DATE]) == [DISJOINT]
    assert _reasons(cmp, identity, [AGREE_DATE, _c(MetadataField.STUDIO, Verdict.CONFLICT, "甲", "乙")]) == [DISJOINT]
    # 2 项一致但有 1 项冲突 (日期一致、时长一致、片商冲突)
    clash = _c(MetadataField.STUDIO, Verdict.CONFLICT, "甲", "乙")
    assert _reasons(cmp, identity, [AGREE_DATE, AGREE_RUNTIME, clash]) == [DISJOINT]
    assert _reasons(cmp, identity, [CONFLICT_DATE, AGREE_RUNTIME, AGREE_STUDIO]) == [DISJOINT]
    # 旧 NFO 缺字段不算一致
    assert _reasons(
        cmp, identity, [_c(MetadataField.RELEASE, Verdict.ONLINE_ONLY, None, "2024-01-01"), AGREE_RUNTIME]
    ) == [DISJOINT]
    # 日期 / 时长 / 片商任两项一致都行
    assert _reasons(cmp, identity, [AGREE_DATE, AGREE_STUDIO]) == []
    assert _reasons(cmp, identity, [AGREE_RUNTIME, AGREE_STUDIO]) == []


def test_publisher_union_counts_as_studio_agreement() -> None:
    cmp = _cmp(["蜜美杏"], ["藤井蘭々"])
    identity = {"蜜美杏": ActorEntity(ids=frozenset({7})), "藤井蘭々": ActorEntity(ids=frozenset({7}))}
    studio = _c(MetadataField.STUDIO, Verdict.CONFLICT, "甲", "乙")
    publisher = _c(MetadataField.PUBLISHER, Verdict.AGREE, "乙", "丙")
    assert _reasons(cmp, identity, [AGREE_DATE, studio, publisher]) == []


def test_hub_entity_with_two_different_people_needs_corroboration() -> None:
    """(b) 枢纽实体: アンナ 的别名里挂着 杏奈 与 桃谷りり 两个不同的人, 都命中 133."""
    cmp = _cmp(["杏奈"], ["桃谷りり"])
    hub = {"杏奈": ActorEntity(ids=frozenset({133})), "桃谷りり": ActorEntity(ids=frozenset({133}))}
    assert _reasons(cmp, hub) == [DISJOINT]
    assert _reasons(cmp, hub, [AGREE_DATE, _c(MetadataField.RUNTIME, Verdict.CONFLICT, 120, 90)]) == [DISJOINT]
    assert _reasons(cmp, hub, [AGREE_DATE]) == [DISJOINT]
    assert _reasons(cmp, hub, CORROBORATION) == []  # 有佐证时放行并留痕, 清掉别名污染后可据此查出
    assert [m.entity_id for m in _assess(cmp, hub, CORROBORATION).alias_matches] == [133]


def test_same_name_two_entities_does_not_intersect() -> None:
    """同名异人 (ambiguous) 单凭名字不算交集; 各自命中不同实体也不算."""
    cmp = _cmp(["蜜美杏"], ["藤井蘭々"])
    ambiguous = {"蜜美杏": ActorEntity(ambiguous=True), "藤井蘭々": ActorEntity(ids=frozenset({7}))}
    assert _reasons(cmp, ambiguous) == [DISJOINT]
    apart = {"蜜美杏": ActorEntity(ids=frozenset({3})), "藤井蘭々": ActorEntity(ids=frozenset({7}))}
    assert _reasons(cmp, apart) == [DISJOINT]


def test_none_and_empty_identity_keep_name_only_behaviour() -> None:
    cmp = _cmp(["甲"], ["乙"])
    assert _reasons(cmp, None) == _reasons(cmp, {}) == [DISJOINT]
    assert _reasons(_cmp(["木下ひまり"], ["木下ひまり（花沢ひまり）"])) == []


def test_bracket_alias_piece_is_looked_up() -> None:
    """网上写 ``新名（旧名）``: 括号里的旧名也按演员库查."""
    cmp = _cmp(["蜜美杏"], ["藤井蘭々（別名）"])
    identity = {"蜜美杏": ActorEntity(ids=frozenset({7})), "別名": ActorEntity(ids=frozenset({7}))}
    assert _reasons(cmp, identity, CORROBORATION) == []


def test_shared_helper_used_by_name_lists() -> None:
    identity = {"a": ActorEntity(ids=frozenset({1})), "b": ActorEntity(ids=frozenset({1}))}
    assert name_lists_share_person(["a"], ["b"], identity)
    assert not name_lists_share_person(["a"], ["b"])
    assert not name_lists_share_person([], ["b"], identity)


def test_field_disagreement_uses_the_same_identity() -> None:
    """Q30: 取值站与另两站写的是同一个演员实体的不同名字, 不记「多数站不一致」."""
    result = AggregatedMetadata(number="X-1", field_sources={MetadataField.ACTORS: "dmm"})
    nodes = [("dmm", "dmm"), ("javbus", "javbus"), ("javdb", "javdb")]
    usable = {
        "dmm": MediaMetadata(number="X-1", actors=[FilmActor(name="藤井蘭々")]),
        "javbus": MediaMetadata(number="X-1", actors=[FilmActor(name="蜜美杏")]),
        "javdb": MediaMetadata(number="X-1", actors=[FilmActor(name="蜜美杏")]),
    }
    assert [d["field"] for d in find_field_disagreements(result, nodes, usable)] == ["actors"]
    identity = {"蜜美杏": ActorEntity(ids=frozenset({7})), "藤井蘭々": ActorEntity(ids=frozenset({7}))}
    assert find_field_disagreements(result, nodes, usable, identity) == []


# --- 集成: ScrapeHandler 把演员库查询传给身份核对 ---


class _IdentityFake:
    def __init__(self) -> None:
        self.questions: list[IdentityQuestion] = []

    async def adjudicate(self, number, conflicts) -> dict[MetadataField, Ruling]:
        return {}

    async def adjudicate_identity(self, number, conflicts, question) -> Adjudication:
        self.questions.append(question)
        return Adjudication(
            rulings={}, identity=IdentityRuling(same_film=SameFilm.NO, confidence=0.95, reason="不是同一部")
        )


async def _judge(
    repo: Repository,
    resource_store: ResourceStore,
    nfo_actor: str,
    *,
    nfo_extra: dict[str, object] | None = None,
    online_actor: str = "藤井蘭々",
) -> tuple[_IdentityFake, ImportOutcome]:
    adjudicator = _IdentityFake()
    handler = ScrapeHandler(
        repo=repo,
        factory=None,  # type: ignore[arg-type]
        resource_store=resource_store,
        pipeline_config=HotSettings(nfo_import=NfoImportConfig(order_fields=[])),
        adjudicator=adjudicator,  # type: ignore[arg-type]
    )
    base: dict[str, object] = {"number": "FSDSS-721", "title": "同一标题", "runtime": 120, "studio": "片商"}
    nfo = MediaMetadata.model_validate({**base, "release": "2024-01-01", "actors": [nfo_actor], **(nfo_extra or {})})
    online = MediaMetadata.model_validate({**base, "release": "2024-01-01", "actors": [online_actor]})
    metadata = AggregatedMetadata(
        number="FSDSS-721",
        title="同一標題",
        actors=[FilmActor(name=online_actor)],
        runtime=120,
        studio="片商",
        release="2024-01-01",
    )
    _, _, outcome = await handler._judge_against_nfo(
        "FSDSS-721", nfo, metadata, {"dmm": online.model_dump()}, None, 0.8, primary_actors=[online_actor]
    )
    return adjudicator, outcome


async def _alias(repo: Repository, owner: str, *aliases: str) -> int:
    await repo.upsert_metadata(f"SEED-{owner}", actors=[owner])
    actor_id = (await repo.actor_ids_by_name([owner]))[owner]
    for alias in aliases:
        await repo.add_actor_alias(actor_id, alias)
    return actor_id


@pytest.mark.asyncio
async def test_handler_passes_actor_library_aliases_into_identity_check(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """FSDSS-721: 库里 藤井蘭々 有别名 蜜美杏, 旧 NFO 写 蜜美杏, 日期 / 时长 / 片商一致 -> 不进身份待审, 并留 actor_alias_match."""
    actor_id = await _alias(repo, "藤井蘭々", "蜜美杏")

    adjudicator, outcome = await _judge(repo, resource_store, "蜜美杏")

    assert adjudicator.questions == []
    assert outcome.identity is None
    assert outcome.field_notes["actors"] == [f"actor_alias_match:蜜美杏|藤井蘭々|#{actor_id}"]


@pytest.mark.asyncio
async def test_handler_alias_without_corroboration_still_disjoint(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """别名交上, 但旧 NFO 缺日期与片商、只剩时长一项一致: 不放行 (别名库可能被污染)."""
    await _alias(repo, "藤井蘭々", "蜜美杏")

    adjudicator, outcome = await _judge(repo, resource_store, "蜜美杏", nfo_extra={"release": None, "studio": None})

    assert len(adjudicator.questions) == 1
    assert outcome.identity is not None
    assert "actors" not in outcome.field_notes or not any(
        n.startswith("actor_alias_match") for n in outcome.field_notes["actors"]
    )


@pytest.mark.asyncio
async def test_handler_hub_entity_not_released_without_corroboration(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """(b) アンナ 的别名里挂着 杏奈 与 桃谷りり 两个人: 旧 NFO 杏奈、网上 桃谷りり, 日期冲突 -> 仍报演员无交集."""
    await _alias(repo, "アンナ", "杏奈", "桃谷りり")

    adjudicator, outcome = await _judge(
        repo, resource_store, "杏奈", online_actor="桃谷りり", nfo_extra={"release": "2019-03-03"}
    )

    assert len(adjudicator.questions) == 1
    assert outcome.identity is not None


@pytest.mark.asyncio
async def test_handler_lookup_failure_falls_back_to_name_only(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(c) 查演员库抛异常: 退回只按名字比, 仍报演员无交集."""
    await _alias(repo, "藤井蘭々", "蜜美杏")

    # 只让身份核对那一次查询失败 (旧 NFO 演员筛选走同一个查询函数, 它们照常).
    original = ScrapeHandler._actor_identity_for_difference

    async def failing(self: ScrapeHandler, comparisons: object, primary: object) -> object:
        async def boom(names: object) -> object:
            raise RuntimeError("db down")

        self._load_actor_identity = boom  # type: ignore[method-assign]
        return await original(self, comparisons, primary)  # type: ignore[arg-type]

    monkeypatch.setattr(ScrapeHandler, "_actor_identity_for_difference", failing)
    adjudicator, outcome = await _judge(repo, resource_store, "蜜美杏")

    assert len(adjudicator.questions) == 1
    assert outcome.identity is not None


@pytest.mark.asyncio
async def test_handler_still_reports_disjoint_for_unrelated_actor(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """库里 蜜美杏 是另一个演员 (不是 藤井蘭々 的别名): 仍然演员无交集."""
    await repo.upsert_metadata("FSDSS-001", actors=["藤井蘭々", "蜜美杏"])

    adjudicator, outcome = await _judge(repo, resource_store, "蜜美杏")

    assert len(adjudicator.questions) == 1
    assert outcome.identity is not None


@pytest.mark.asyncio
async def test_real_repo_ambiguous_alias_is_not_an_intersection(repo: Repository) -> None:
    """(d) 同一个别名挂在两个不相干的实体上 (同名异人): 查库结果标 ambiguous, 不算交集."""
    first = await _alias(repo, "甲演员", "共用名")
    second = await _alias(repo, "乙演员", "共用名")
    assert first != second
    found = await repo.actor_entities_with_ambiguity(["共用名", "甲演员"])
    identity = {name: ActorEntity(ids=ids, ambiguous=amb) for name, (ids, _g, amb) in found.items()}
    assert identity["共用名"].ambiguous
    cmp = _cmp(["共用名"], ["甲演员"])
    assert _reasons(cmp, identity, CORROBORATION) == [DISJOINT]


@pytest.mark.asyncio
async def test_update_identity_closes_pending_as_rechecked_with_prior_finding(repo: Repository) -> None:
    """(e) 旧 NFO 重判得到「没有结论」(例如靠别名佐证放行): 待审结案为 RECHECKED, 旧结论进 prior_findings."""
    meta = await repo.upsert_metadata("FSDSS-721", title="标题")
    library = await repo.create_library(name="lib", path="/lib")
    assert library.id is not None and meta.id is not None
    media = await repo.create_media_file(library_id=library.id, path="/lib/FSDSS-721.mp4")
    assert media.id is not None
    await repo.hold_identity(
        media.id,
        meta.id,
        verdict=IdentityVerdict.NO,
        confidence=0.9,
        reason="理由",
        file_duration=6000,
        difference_reasons=["actors_disjoint"],
        differences=[{"field": "actors", "nfo": ["蜜美杏"], "online": ["藤井蘭々"]}],
    )

    await update_identity(
        repo, media.id, meta.id, has_legacy=True, nfo_finding=None, site_finding=None, unverified_sites=[]
    )

    review = await repo.get_identity_review_by_media(media.id)
    assert review is not None
    assert (review.status, review.resolution) == (IdentityReviewStatus.RESOLVED, IdentityResolution.RECHECKED)
    assert review.prior_findings is not None and len(review.prior_findings) == 1


def test_alias_explainable_release_gap_is_not_corroboration() -> None:
    """日期 RULED 但差距可解释 (网上只有配信日、相差 180 天内) 只是不算冲突, 不算正面一致:
    别名交上 + 片商一致 + 时长缺失 时佐证只有 1 项, 仍报演员无交集 (监视线程复核 PR 199)."""
    explainable = FieldComparison(
        field=MetadataField.RELEASE,
        verdict=Verdict.RULED,
        nfo="2024-01-01",
        online="2024-03-01",
        decided="2024-03-01",
        rule=RULE_RELEASE_ONLINE,
    )
    identity = {"蜜美杏": ActorEntity(ids=frozenset({7})), "藤井蘭々": ActorEntity(ids=frozenset({7}))}
    cmp = _cmp(["蜜美杏"], ["藤井蘭々"])
    result = _assess(cmp, identity, [explainable, AGREE_STUDIO])
    assert [r.value for r in result.reasons] == [DISJOINT]
    assert result.alias_matches == ()
    # 同样的日期差换成正面一致的时长补足两项, 才放行
    assert _reasons(cmp, identity, [explainable, AGREE_STUDIO, AGREE_RUNTIME]) == []
