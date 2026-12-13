"""身份核对「演员不交集」与字段级比对记录都按演员库别名认人 (台账 Q172: FSDSS-721 蜜美杏 = 藤井蘭々)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.aggregate.actor_merge import ActorEntity
from amane.aggregate.disagreement import find_field_disagreements
from amane.aggregate.models import AggregatedMetadata
from amane.aggregate.reconcile import FieldComparison, Verdict, assess_difference, name_lists_share_person
from amane.config import HotSettings, NfoImportConfig
from amane.crawlers.models import FilmActor, MediaMetadata
from amane.enums import MetadataField
from amane.handlers import ScrapeHandler
from amane.llm.adjudicator import Adjudication, IdentityQuestion, IdentityRuling, Ruling, SameFilm

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore

DISJOINT = "actors_disjoint"


def _cmp(nfo: list[str], online: list[str]) -> FieldComparison:
    return FieldComparison(field=MetadataField.ACTORS, verdict=Verdict.CONFLICT, nfo=nfo, online=online)


def _reasons(cmp: FieldComparison, identity: dict[str, ActorEntity] | None = None) -> list[str]:
    return [r.value for r in assess_difference([cmp], actor_identity=identity).reasons]


def test_alias_of_the_same_entity_is_not_disjoint() -> None:
    """旧 NFO 写旧艺名 (实体别名), 网上写正名: 同一个实体, 不报演员无交集."""
    cmp = _cmp(["蜜美杏"], ["藤井蘭々"])
    assert _reasons(cmp) == [DISJOINT]  # 不查演员库时只看名字写法
    identity = {"蜜美杏": ActorEntity(ids=frozenset({7})), "藤井蘭々": ActorEntity(ids=frozenset({7}))}
    assert _reasons(cmp, identity) == []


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
    assert _reasons(cmp, identity) == []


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


async def _judge(repo: Repository, resource_store: ResourceStore, nfo_actor: str) -> tuple[_IdentityFake, object]:
    adjudicator = _IdentityFake()
    handler = ScrapeHandler(
        repo=repo,
        factory=None,  # type: ignore[arg-type]
        resource_store=resource_store,
        pipeline_config=HotSettings(nfo_import=NfoImportConfig(order_fields=[])),
        adjudicator=adjudicator,  # type: ignore[arg-type]
    )
    nfo = MediaMetadata.model_validate(
        {"number": "FSDSS-721", "title": "同一标题", "actors": [nfo_actor], "runtime": 120, "studio": "片商"}
    )
    online = MediaMetadata.model_validate(
        {"number": "FSDSS-721", "title": "同一标题", "actors": ["藤井蘭々"], "runtime": 120, "studio": "片商"}
    )
    metadata = AggregatedMetadata(
        number="FSDSS-721", title="同一标題", actors=[FilmActor(name="藤井蘭々")], runtime=120, studio="片商"
    )
    _, _, outcome = await handler._judge_against_nfo(
        "FSDSS-721", nfo, metadata, {"dmm": online.model_dump()}, None, 0.8, primary_actors=["藤井蘭々"]
    )
    return adjudicator, outcome


@pytest.mark.asyncio
async def test_handler_passes_actor_library_aliases_into_identity_check(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """FSDSS-721: 库里 藤井蘭々 有别名 蜜美杏, 旧 NFO 写 蜜美杏 -> 不进身份待审 (不向模型问身份)."""
    await repo.upsert_metadata("FSDSS-001", actors=["藤井蘭々"])
    ids = await repo.actor_ids_by_name(["藤井蘭々"])
    await repo.add_actor_alias(ids["藤井蘭々"], "蜜美杏")

    adjudicator, outcome = await _judge(repo, resource_store, "蜜美杏")

    assert adjudicator.questions == []
    assert getattr(outcome, "identity", None) is None


@pytest.mark.asyncio
async def test_handler_still_reports_disjoint_for_unrelated_actor(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """库里 蜜美杏 是另一个演员 (不是 藤井蘭々 的别名): 仍然演员无交集."""
    await repo.upsert_metadata("FSDSS-001", actors=["藤井蘭々", "蜜美杏"])

    adjudicator, outcome = await _judge(repo, resource_store, "蜜美杏")

    assert len(adjudicator.questions) == 1
    assert getattr(outcome, "identity", None) is not None
