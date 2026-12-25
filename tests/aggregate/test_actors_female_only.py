"""片库名单不留男演员 (用户 2026-12-16 定): 合并之前逐来源去掉男演员, 再比较、挑名单; 只剩男演员 = 空名单 (女演员不详);
伪娘 / 变性演员 (受保护、变性题材片) 不当男优去掉."""

from collections import defaultdict

import pytest

from amane.aggregate import aggregate
from amane.aggregate.actor_merge import (
    ActorEntity,
    is_trans_film,
    merge_actor_lists,
    protected_names_from_marks,
    screen_male_actors,
)
from amane.crawlers.models import FilmActor, MediaMetadata, SearchQuery
from amane.enums import ActorGender, MetadataField

M, F, U = ActorGender.MALE, ActorGender.FEMALE, ActorGender.UNKNOWN


def _src(**sources: list[tuple[str, ActorGender]]) -> list[tuple[str, list[FilmActor]]]:
    return [(key, [FilmActor(name=n, gender=g) for n, g in items]) for key, items in sources.items()]


def _names(screen) -> dict[str, list[str]]:
    return {key: [a.name for a in actors] for key, actors in screen.sources}


def test_source_marked_male_is_removed_from_that_source_only() -> None:
    screen = screen_male_actors(_src(javdb=[("甲", F), ("男一", M), ("丙", U)]))
    assert _names(screen) == {"javdb": ["甲", "丙"]} and screen.removed == ["男一"]


def test_one_source_male_other_unmarked_keeps_the_unmarked_writing() -> None:
    screen = screen_male_actors(_src(dmm=[("甲", F), ("乙", U)], javdb=[("甲", F), ("乙", M)]))
    assert _names(screen) == {"dmm": ["甲", "乙"], "javdb": ["甲"]}
    assert screen.removed == ["乙"] and screen.unconfirmed == ["乙"]  # 从标男的 javdb 去掉; dmm 的未标写法保留并留痕


def test_two_independent_groups_marking_male_remove_everywhere() -> None:
    screen = screen_male_actors(_src(dmm=[("甲", F), ("乙", U)], javdb=[("乙", M)], javbus=[("乙", M)]))
    assert _names(screen) == {"dmm": ["甲"]} and screen.removed == ["乙"]


def test_library_male_entity_needs_profile_site_confirmation() -> None:
    sources = _src(dmm=[("甲", F), ("丙", U)])
    weak = {"丙": ActorEntity(gender=M)}  # 性别只来自出演名单: 不够
    assert screen_male_actors(sources, weak).removed == []
    strong = {"丙": ActorEntity(gender=M, gender_confirmed=True)}
    assert screen_male_actors(sources, strong).removed == ["丙"]
    ambiguous = {"丙": ActorEntity(gender=M, gender_confirmed=True, ambiguous=True)}
    assert screen_male_actors(sources, ambiguous).removed == []


def test_male_in_one_source_and_female_in_another_is_disputed_not_removed() -> None:
    screen = screen_male_actors(_src(javdb=[("乙", M)], dmm=[("乙", F)]))
    assert _names(screen) == {"javdb": ["乙"], "dmm": ["乙"]} and screen.removed == []
    assert [(d.name, d.male_in, d.female_in) for d in screen.disputed] == [("乙", ("javdb",), ("dmm",))]


def test_male_only_source_counts_as_no_actors_and_all_male_gives_empty() -> None:
    screen = screen_male_actors(_src(javdb=[("男一", M), ("男二", M)]))
    assert screen.sources == [] and screen.removed == ["男一", "男二"]


def test_jan024_javdb_lists_only_a_male_and_sougouwiki_the_actress() -> None:
    """javdb 只列男优、别的来源列了女优: 先各自去男演员再挑名单, 选中的是有女优的那份."""
    screen = screen_male_actors(_src(javdb=[("杉山", M)], sougouwiki=[("和葉のぞみ", F)]))
    merged = merge_actor_lists(screen.sources)
    assert [a.name for a in merged.actors] == ["和葉のぞみ"] and merged.source == "sougouwiki"


def test_protected_actor_marked_male_is_kept() -> None:
    sources = _src(javdb=[("伪娘A", M), ("男一", M)], dmm=[("甲", F)])
    by_entity = screen_male_actors(sources, {"伪娘A": ActorEntity(protected=True)})
    assert by_entity.removed == ["男一"] and "伪娘A" in _names(by_entity)["javdb"]
    by_mark = screen_male_actors(sources, marked=protected_names_from_marks(["伪娘A:TS"]))
    assert by_mark.removed == ["男一"] and "伪娘A" in _names(by_mark)["javdb"]


@pytest.mark.parametrize(
    ("written", "identity", "marks"),
    [
        ("伪娘A（旧名B）", {"伪娘A": ActorEntity(protected=True)}, ()),
        ("旧名B（伪娘A）", {"伪娘A": ActorEntity(protected=True)}, ()),
        ("伪娘A（旧名B）", {}, ("伪娘A:TS",)),
        ("伪娘A（ニューハーフ）", {}, ()),
    ],
)
def test_protected_person_written_with_brackets_is_kept(written: str, identity: dict, marks: tuple) -> None:
    sources = _src(javdb=[(written, M), ("甲", F)])
    screen = screen_male_actors(sources, identity, marked=protected_names_from_marks(marks))
    assert screen.removed == []


def test_trans_film_unknown_male_is_kept_and_reviewed() -> None:
    sources = _src(javdb=[("伪娘B", M)], dmm=[("甲", F)])
    screen = screen_male_actors(sources, trans_film=True)
    assert screen.removed == [] and screen.trans_review == ["伪娘B"] and "伪娘B" in _names(screen)["javdb"]


def test_trans_film_confirmed_male_with_a_protected_or_female_cast_is_removed() -> None:
    entity = {"男一": ActorEntity(gender=M, gender_confirmed=True)}
    sources = _src(javdb=[("男一", M)], dmm=[("甲", F)])
    assert screen_male_actors(sources, entity, trans_film=True).removed == ["男一"]
    alone = _src(javdb=[("男一", M)])  # 名单里没有别的受保护演员或女演员: 不够依据
    screen = screen_male_actors(alone, entity, trans_film=True)
    assert screen.removed == [] and screen.trans_review == ["男一"]


def test_ordinary_film_removes_as_usual() -> None:
    sources = _src(javdb=[("伪娘B", M)], dmm=[("甲", F)])
    assert screen_male_actors(sources, trans_film=False).removed == ["伪娘B"]


def test_trans_film_words() -> None:
    assert is_trans_film(["ニューハーフ"]) and is_trans_film(["タイトル 男の娘 xx"]) and is_trans_film(["Hot TS girl"])
    assert not is_trans_film(["普通のタイトル", "ITS"])
    assert is_trans_film(["トランスジェンダー"]) and is_trans_film(["トランス女性 出演"])
    assert not is_trans_film(["トランス状態で"]) and not is_trans_film(["男の子と遊ぶ"])


class _Crawler:
    def __init__(self, meta: MediaMetadata) -> None:
        self.meta = meta

    async def fetch(self, query, options=None) -> MediaMetadata | None:
        return self.meta


@pytest.mark.asyncio
async def test_engine_male_only_film_gets_empty_list_and_female_unknown_note() -> None:
    priority = defaultdict(lambda: ["javdb", "dmm"])
    crawlers = {
        "javdb": _Crawler(MediaMetadata(number="X-1", title="t", actors=[FilmActor(name="男一", gender=M)])),
        "dmm": _Crawler(MediaMetadata(number="X-1", title="t")),
    }
    result = await aggregate(SearchQuery("X-1"), crawlers, priority)
    assert result.metadata.actors == []
    notes = result.field_notes[str(MetadataField.ACTORS)]
    assert "female_unknown" in notes and "male_removed:男一" in notes


@pytest.mark.asyncio
async def test_engine_disputed_male_becomes_a_pending_actor_review() -> None:
    priority = defaultdict(lambda: ["javdb", "dmm"])
    crawlers = {
        "javdb": _Crawler(MediaMetadata(number="X-1", title="t", actors=[FilmActor(name="乙", gender=M)])),
        "dmm": _Crawler(MediaMetadata(number="X-1", title="t", actors=[FilmActor(name="乙", gender=F)])),
    }
    result = await aggregate(SearchQuery("X-1"), crawlers, priority)
    assert [a.name for a in result.metadata.actors] == ["乙"]
    assert [r["field"] for r in result.rule_reviews] == ["actors"]
    assert "male_disputed:乙" in result.field_notes["actors"]


@pytest.mark.asyncio
async def test_engine_disputed_review_alternative_is_the_list_without_the_disputed() -> None:
    """选「NFO」= 去掉争议者: 候选值是去掉争议者后的名单, 不是争议者本身 (否则选 NFO 会把整份名单换掉)."""
    priority = defaultdict(lambda: ["javdb", "dmm"])
    crawlers = {
        "javdb": _Crawler(
            MediaMetadata(
                number="X-1", title="t", actors=[FilmActor(name="乙", gender=M), FilmActor(name="甲", gender=F)]
            )
        ),
        "dmm": _Crawler(MediaMetadata(number="X-1", title="t", actors=[FilmActor(name="乙", gender=F)])),
    }
    result = await aggregate(SearchQuery("X-1"), crawlers, priority)
    [review] = result.rule_reviews
    assert "乙" in review["value"] and review["alternative"] == [n for n in review["value"] if n != "乙"]
    assert "去掉 乙" in review["reason"]


@pytest.mark.asyncio
async def test_sync_rule_review_merges_into_existing_actor_row_unless_manual(repo) -> None:  # type: ignore[no-untyped-def]
    from sqlmodel import col, select

    from amane.db.models import NfoFieldReview, NfoReviewChoice, NfoReviewStatus

    meta = await repo.upsert_metadata("ABC-123", title="t")
    assert meta.id is not None

    async def put(status: NfoReviewStatus, choice: NfoReviewChoice | None, reason: str) -> None:
        async with repo._write_session() as session:
            for old in (await session.exec(select(NfoFieldReview))).all():
                await session.delete(old)
            await session.flush()
            session.add(
                NfoFieldReview(
                    metadata_id=meta.id,
                    field=MetadataField.ACTORS,
                    status=status,
                    choice=choice,
                    nfo_value=["甲"],
                    online_value=["甲", "乙"],
                    reason=reason,
                )
            )
            await session.commit()

    async def rows() -> list[NfoFieldReview]:
        async with repo._session() as session:
            return list(
                (await session.exec(select(NfoFieldReview).where(col(NfoFieldReview.metadata_id) == meta.id))).all()
            )

    new = NfoFieldReview(
        metadata_id=0,
        field=MetadataField.ACTORS,
        status=NfoReviewStatus.PENDING,
        choice=None,
        nfo_value=["甲"],
        online_value=["甲", "乙"],
        evidence={"乙": "男: javdb; 女: dmm"},
        reason="规则: 男演员待审: 乙 在一个来源标男",
    )
    await put(NfoReviewStatus.LLM, NfoReviewChoice.ONLINE, "规则: 别的")
    await repo.sync_rule_reviews(meta.id, [new], managed=(MetadataField.ACTORS,))
    [row] = await rows()
    assert row.status is NfoReviewStatus.PENDING and row.choice is None
    assert "男演员待审" in row.reason and "规则: 别的" in row.reason and "_male: 乙" in row.evidence

    await put(NfoReviewStatus.MANUAL, NfoReviewChoice.NFO, "人工")
    await repo.sync_rule_reviews(meta.id, [new], managed=(MetadataField.ACTORS,))
    [row] = await rows()
    assert row.status is NfoReviewStatus.MANUAL and row.reason == "人工"


def test_rescue_actors_screen_confirmed_male_and_clear_female_unknown() -> None:
    from types import SimpleNamespace

    from amane.aggregate.engine import FEMALE_UNKNOWN_NOTE, _apply_rescue_actors
    from amane.aggregate.models import AggregatedMetadata

    state = SimpleNamespace(
        usable={},
        actor_identity={"男一": ActorEntity(gender=M, gender_confirmed=True)},
        field_notes={"actors": [FEMALE_UNKNOWN_NOTE]},
        result=AggregatedMetadata(number="X-1"),
        actor_sources={},
    )
    adopted = [(FilmActor(name="男一"), ("mgs:ja",)), (FilmActor(name="甲", gender=F), ("mgs:ja",))]
    keys = _apply_rescue_actors(state, adopted)  # type: ignore[arg-type]
    assert [a.name for a in state.result.actors] == ["甲"] and keys == ["mgs:ja"]
    assert "actors" not in state.field_notes


@pytest.mark.asyncio
async def test_only_confirmed_performer_flags_protect() -> None:
    """变性者标记只认 CONFIRMED 级; NAME_ONLY 不算受保护."""
    from types import SimpleNamespace

    from amane.handlers.scrape import ScrapeHandler

    class Repo:
        async def actor_entities_with_ambiguity(self, names):  # type: ignore[no-untyped-def]
            return {"甲": ({1}, F, False), "乙": ({2}, F, False)}

        async def actor_gender_confirmed_names(self, names):  # type: ignore[no-untyped-def]
            return set()

        async def established_actor_ids(self, ids, exclude_metadata_id=None):  # type: ignore[no-untyped-def]
            return frozenset()

        async def placeholder_actor_ids(self, ids, exclude_metadata_id=None):  # type: ignore[no-untyped-def]
            return frozenset()

        async def lone_actor_ids(self, ids, exclude_metadata_id=None):  # type: ignore[no-untyped-def]
            return frozenset()

        async def actor_performer_flags(self, ids):  # type: ignore[no-untyped-def]
            return {1: SimpleNamespace(level="confirmed"), 2: SimpleNamespace(level="name_only")}

    handler = SimpleNamespace(_repo=Repo())
    found = await ScrapeHandler._load_actor_identity(handler, ["甲", "乙"])  # type: ignore[arg-type]
    assert found["甲"].protected and not found["乙"].protected
