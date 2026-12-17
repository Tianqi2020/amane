"""演员冲突只看网上来源 (用户 2026-12-17): 网上有名单一律按网上定、旧 NFO 不作依据; 括号旧名记别名、写法取多数; 网上没有名单时留空并标「演员不详」."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import TYPE_CHECKING

import pytest

from amane.aggregate.actor_merge import ActorEntity
from amane.aggregate.engine import FEMALE_UNKNOWN_NOTE
from amane.aggregate.models import AggregatedMetadata
from amane.aggregate.reconcile import FieldComparison, Verdict
from amane.crawlers.models import FilmActor, MediaMetadata
from amane.db.completeness import ActorsUnknown, actors_unknown
from amane.db.models import NfoFieldReview, NfoReviewChoice, NfoReviewStatus
from amane.enums import MetadataField
from amane.handlers.actor_online import (
    NOTE_ALIAS_SPLIT,
    NOTE_WRITING,
    ONLINE_ONLY_KEY,
    online_only_decision,
    tidy_brackets,
)
from amane.handlers.conflict_rules import RuleContext
from amane.handlers.legacy_nfo import ACTORS_UNKNOWN_NOTE, ruling_from_review
from amane.llm.adjudicator import Choice
from tests.handlers.test_legacy_nfo_import import FakeAdjudicator, _handler
from tests.handlers.test_legacy_only_actors import ActorsCrawler, _actor_state, _media, _payload

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.media import ResourceStore

F = MetadataField


def _ctx(table: Mapping[str, int] | None = None, males: Collection[str] = ()) -> RuleContext:
    ids = dict(table or {})

    async def lookup(names: Collection[str]) -> Mapping[str, ActorEntity]:
        return {n: ActorEntity(ids=frozenset({ids[n]})) for n in names if n in ids}

    async def male(names):
        return [n for n in names if n in males]

    return RuleContext(actor_identity=lookup, actor_males=male)


def _cmp(nfo: list[str], online: list[str]) -> FieldComparison:
    return FieldComparison(field=F.ACTORS, verdict=Verdict.CONFLICT, nfo=nfo, online=online)


# --- 纯函数 ---


@pytest.mark.asyncio
async def test_alias_equal_lists_choose_online_by_rule() -> None:
    # 规则 1 以前「保留 NFO」: 现在别名相同也选网上, 状态是规则裁决.
    got = await online_only_decision(
        _cmp(["旧艺名"], ["新艺名"]), _ctx({"旧艺名": 1, "新艺名": 1}), {"dmm": ["新艺名"]}
    )
    assert got is not None and got.ruling.choice is Choice.ONLINE and got.ruling.rule
    assert "旧 NFO 不作依据" in got.ruling.reason and got.ruling.reason.startswith("兜底规则:")
    assert got.online == ["新艺名"]


@pytest.mark.asyncio
async def test_retry_and_scrape_share_the_identity_loader_for_protection_and_confirmed_male(repo: Repository) -> None:
    """走真实的加载函数 (刮削与重试 / 重审共用 ``load_actor_identity``): 演员库带 CONFIRMED 变性者标记的人, 一站标男也保留; 没标性别但资料站确认是男的人去掉;
    快照里写法不同于合并名单的名字也查得到身份."""
    from functools import partial

    from amane.enums import ActorGender
    from amane.handlers.conflict_rules import load_actor_identity
    from amane.performer_flag.judge import Flag
    from amane.performer_flag.kinds import FlagLevel, PerformerCategory

    await repo.upsert_metadata("ID-001", actors=["保护者", "确认男", "别写法实体"])
    ids: dict[str, int] = {}
    for name, gender, source in (
        ("保护者", ActorGender.MALE, "dmm"),
        ("确认男", ActorGender.MALE, "dmm"),
        ("别写法实体", ActorGender.MALE, "dmm"),
    ):
        actor = (await repo.lookup_actors_by_name(name))[0]
        actor.gender = gender
        actor.field_sources = {"gender": source}
        await repo.save_actor(actor, aliases=["别写法"] if name == "别写法实体" else [])
        assert actor.id is not None
        ids[name] = actor.id
    flag = Flag(FlagLevel.CONFIRMED, True, (PerformerCategory.NEWHALF,), False)
    await repo.replace_performer_flags(films={}, actors={ids["保护者"]: flag})
    ctx = RuleContext(actor_identity=partial(load_actor_identity, repo))
    snapshots = {
        "dmm": {"actors": [{"name": "乙"}, {"name": "保护者", "gender": "male"}, {"name": "确认男"}]},
        "javbus": {"actors": [{"name": "别写法", "gender": "male"}]},
    }
    got = await online_only_decision(
        _cmp(["甲"], ["乙", "保护者", "确认男", "别写法实体"]), ctx, {}, snapshots=snapshots
    )
    assert got is not None
    # 别写法实体: 快照里写成「别写法」(javbus 标男), 实体是资料站确认的男 -> 查到身份才去得掉
    assert got.online == ["乙", "保护者"] and got.removed == ["确认男", "别写法实体"]


@pytest.mark.asyncio
async def test_not_applicable_without_online_side_or_nfo() -> None:
    # 网上一侧什么都没有, 或旧 NFO 没有名单: 不适用.
    assert await online_only_decision(_cmp(["甲"], []), _ctx(), {}) is None
    assert await online_only_decision(_cmp([], ["乙"]), _ctx(), {"dmm": ["乙"]}) is None


@pytest.mark.asyncio
async def test_online_side_with_only_placeholders_or_only_males_leaves_the_list_empty() -> None:
    """网上一侧整理后为空 (只有占位名 / 只有男演员) 而旧 NFO 有名单: 规则裁决, 名单留空并标原因, 不退回旧流程."""
    got = await online_only_decision(_cmp(["甲"], ["-"]), _ctx(), {})
    assert got is not None and got.online == [] and got.unknown == ACTORS_UNKNOWN_NOTE
    assert got.ruling.choice is Choice.ONLINE and got.ruling.rule and "旧 NFO 不作依据" in got.ruling.reason
    assert ACTORS_UNKNOWN_NOTE in got.notes
    male_snapshot = {"dmm": {"actors": [{"name": "男优", "gender": "male"}]}}
    got = await online_only_decision(_cmp(["甲"], ["男优"]), _ctx(), {}, snapshots=male_snapshot)
    assert got is not None and got.online == [] and got.unknown == FEMALE_UNKNOWN_NOTE
    mixed = await online_only_decision(_cmp(["甲"], ["-", "男优"]), _ctx(), {}, snapshots=male_snapshot)
    assert mixed is not None and mixed.unknown == FEMALE_UNKNOWN_NOTE


@pytest.mark.asyncio
async def test_male_screen_on_the_online_side_keeps_protected_and_disputed_actors() -> None:
    """重试 / 重审重筛网上一侧的男演员时与刮削同一口径: ``[TS]`` 标记的、一站标男另一站标女的、受保护实体不去掉."""
    snapshots = {
        "dmm": {
            "actors": [{"name": "乙"}, {"name": "男优", "gender": "male"}, {"name": "变性者", "gender": "male"}],
            "placeholder_values": {"actor_marks": ["变性者:TS"]},
        },
        "javbus": {"actors": [{"name": "争议者", "gender": "female"}]},
        "r18dev": {"actors": [{"name": "争议者", "gender": "male"}]},
    }
    got = await online_only_decision(_cmp(["甲"], ["乙", "男优", "变性者", "争议者"]), _ctx(), {}, snapshots=snapshots)
    assert got is not None and got.online == ["乙", "变性者", "争议者"] and got.removed == ["男优"]
    protected = {"dmm": {"actors": [{"name": "乙"}, {"name": "实体者", "gender": "male"}]}}

    async def lookup(names: Collection[str]) -> Mapping[str, ActorEntity]:
        return {n: ActorEntity(ids=frozenset({9}), protected=True) for n in names if n == "实体者"}

    got = await online_only_decision(
        _cmp(["甲"], ["乙", "实体者"]), RuleContext(actor_identity=lookup), {}, snapshots=protected
    )
    assert got is not None and got.online == ["乙", "实体者"]


@pytest.mark.asyncio
async def test_placeholders_and_males_are_not_part_of_the_online_list() -> None:
    snapshots = {"dmm": {"actors": [{"name": "乙"}, {"name": "男优", "gender": "male"}]}}
    got = await online_only_decision(
        _cmp(["甲"], ["乙", "-", "男优"]), _ctx(), {"dmm": ["乙", "-", "男优"]}, snapshots=snapshots
    )
    assert got is not None and got.online == ["乙"] and got.removed == ["-", "男优"]


@pytest.mark.asyncio
async def test_bracket_old_name_goes_to_alias_and_non_names_are_not_split() -> None:
    got = await online_only_decision(
        _cmp(["旧名"], ["新名子（旧名子）", "山田花子（やまだはなこ）", "佐藤愛（仮名）"]),
        _ctx(),
        {"dmm": ["新名子（旧名子）"]},
    )
    assert got is not None
    assert got.aliases == {"新名子": ["旧名子"]}  # 括号里是人名: 保留 新名子（旧名子） 交写库层建别名
    assert got.online == ["新名子（旧名子）", "山田花子", "佐藤愛"]  # 读音、注记不拆, 括号去掉
    assert got.ignored == {"山田花子": ["やまだはなこ"], "佐藤愛": ["仮名"]}
    assert f"{NOTE_ALIAS_SPLIT}:新名子=旧名子" in got.notes
    # 库里认得的平假名艺名 (有实体) 不当读音.
    assert tidy_brackets("山田花子（はなこ）", {"はなこ": ActorEntity(ids=frozenset({3}))})[1] == ["はなこ"]


@pytest.mark.asyncio
async def test_writing_follows_site_group_majority_and_nfo_has_no_vote() -> None:
    ctx = _ctx({"A写法": 1, "B写法": 1})
    # dmm 与 r18dev 同组只算一票; javbus、javlibrary 两组写 B: B 两票胜 A 一票.
    lists = {"dmm": ["A写法"], "r18dev": ["A写法"], "javbus": ["B写法"], "javlibrary": ["B写法"]}
    got = await online_only_decision(_cmp(["A写法"], ["A写法"]), ctx, lists)
    assert got is not None and got.online == ["B写法"] and got.rewritten == {"A写法": "B写法"}
    assert f"{NOTE_WRITING}:A写法->B写法" in got.notes
    # 平票不动: 旧 NFO 的 B 不计票 (javbus 一票对 dmm 一票).
    tie = await online_only_decision(
        _cmp(["B写法"], ["A写法"]), ctx, {"dmm": ["A写法"], "javbus": ["B写法"], "local_nfo": ["B写法"]}
    )
    assert tie is not None and tie.online == ["A写法"] and not tie.rewritten
    # 身份没认定是同一人 (演员库里没有): 不统一写法.
    other = await online_only_decision(_cmp(["A写法"], ["A写法"]), _ctx(), lists)
    assert other is not None and other.online == ["A写法"]
    # 别处写在括号里的是旧名, 不参与竞选: 现艺名是括号外的那个.
    old = await online_only_decision(
        _cmp(["新"], ["RUU（十束るう）"]),
        _ctx({"RUU": 2, "十束るう": 2}),
        {"dmm": ["RUU（十束るう）"], "javbus": ["十束るう"]},
    )
    assert old is not None and old.online == ["RUU（十束るう）"]



@pytest.mark.asyncio
async def test_writing_majority_replaces_current_writing_that_is_an_old_name_elsewhere() -> None:
    """当前写法 (官方站的「ＭＥＷ」) 在别处写在括号里 = 旧名, 不在票里: 照样换成得票最多的现名写法 (ATAD-043 / SSPD-031)."""
    ctx = _ctx({"Maika": 1, "ＭＥＷ": 1, "MEW": 1})
    lists = {"dmm": ["Maika（MEW）"], "javbus": ["Maika（MEW）"], "r18dev": ["Maika（MEW）"], "official": ["ＭＥＷ"]}
    got = await online_only_decision(_cmp(["ＭＥＷ"], ["ＭＥＷ"]), ctx, lists)
    assert got is not None and got.online == ["Maika"] and got.rewritten == {"ＭＥＷ": "Maika"}


# --- ruling_from_review: 不沿用旧的 NFO / 并集 / 待审裁决 ---


def _row(status: NfoReviewStatus, choice: NfoReviewChoice | None, online: list[str], confidence: float | None = 0.9):
    return NfoFieldReview(
        metadata_id=1,
        field=F.ACTORS,
        status=status,
        choice=choice,
        nfo_value=["甲"],
        online_value=online,
        confidence=confidence,
        reason="理由",
    )


def test_ruling_from_review_drops_old_nfo_rulings_when_online_has_names() -> None:
    for choice in (NfoReviewChoice.NFO, NfoReviewChoice.UNION):
        assert ruling_from_review(_row(NfoReviewStatus.LLM, choice, ["乙"])) is None
        assert ruling_from_review(_row(NfoReviewStatus.LLM, choice, ["乙"], confidence=None)) is None  # 规则行
    assert ruling_from_review(_row(NfoReviewStatus.PENDING, None, ["乙"])) is None
    assert (
        ruling_from_review(_row(NfoReviewStatus.MANUAL, NfoReviewChoice.NFO, ["乙"])) is None
    )  # 人工行不沿用 (用户锁着不进比对)
    # 网上只有占位名的行也不沿用 (旧 NFO 不作依据, 名单留空).
    assert ruling_from_review(_row(NfoReviewStatus.LLM, NfoReviewChoice.NFO, ["-"])) is None
    # 其它字段不受影响.
    other = _row(NfoReviewStatus.LLM, NfoReviewChoice.NFO, ["x"])
    other.field = F.TITLE
    assert ruling_from_review(other) is not None


# --- 刮削: 经 ScrapeHandler ---


@pytest.mark.asyncio
async def test_legacy_only_actor_is_dropped_without_pending_and_model_not_asked(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    media_id = await _media(repo, tmp_path, ["演员甲", "那々未"])
    ask = FakeAdjudicator(Choice.NFO)  # 若被问到会选 NFO
    handler = _handler(repo, resource_store, ActorsCrawler(["演员甲", "演员乙"]), ask)

    await handler.handle(_payload(media_id))

    meta, row = await _actor_state(repo)
    assert meta.actors == ["演员甲", "演员乙"]
    assert row is not None and row.status is NfoReviewStatus.LLM and row.choice is NfoReviewChoice.ONLINE
    assert "旧 NFO 不作依据" in row.reason and row.confidence is None
    assert row.nfo_value == ["演员甲", "那々未"]  # 完整名单留着, 用户在审核页能选「保留 NFO」恢复
    assert F.ACTORS not in [f for call in ask.calls for f in call]


@pytest.mark.asyncio
async def test_judge_with_site_list_never_keeps_nfo(repo: Repository, resource_store: ResourceStore) -> None:
    handler = _handler(repo, resource_store, ActorsCrawler([]), None)
    nfo = MediaMetadata(number="ABC-123", actors=[FilmActor(name="旧艺名")])
    metadata = AggregatedMetadata(number="ABC-123", actors=[FilmActor(name="新名（旧艺名）")])
    site_raw = {"dmm": {"number": "ABC-123", "actors": [{"name": "新名（旧艺名）"}]}}
    _, _, outcome = await handler._judge_against_nfo("ABC-123", nfo, metadata, site_raw, None, 0.8)
    [review] = [r for r in outcome.reviews if r.field is F.ACTORS]
    assert review.choice is NfoReviewChoice.ONLINE and review.status is NfoReviewStatus.LLM
    assert metadata.actors[0].name == "新名（旧艺名）"  # 旧名随条目交写库层记为别名
    assert any(n.startswith(NOTE_ALIAS_SPLIT) for n in outcome.field_notes.get("actors", []))


# --- 网上没有名单: 留空、标记、没有待审行、筛得出来 ---


@pytest.mark.asyncio
async def test_no_site_list_leaves_actors_empty_marked_unknown_and_filterable(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    media_id = await _media(repo, tmp_path, ["演员甲"])
    await _handler(repo, resource_store, ActorsCrawler([]), None).handle(_payload(media_id))

    meta, row = await _actor_state(repo)
    assert meta.actors == [] and row is None  # 旧 NFO 的名单不显示、也不留待审行
    assert actors_unknown(meta) is ActorsUnknown.NO_SITE_LIST
    # 经「缺指定项: 演员」筛选列得出来.
    from amane.enums import CompletenessItem

    found, _ = await repo.list_metadata(missing_items=[CompletenessItem.ACTORS], limit=50)  # type: ignore[call-arg]
    assert [m.number for m in found] == ["ABC-123"]


@pytest.mark.asyncio
async def test_judge_with_only_placeholder_online_names_leaves_empty_and_marks_unknown(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """刮削路径: 网上一侧只有占位名 (「-」)、旧 NFO 有名单: 名单留空、标演员不详、规则裁决 (不问模型, 不沿用旧 NFO)."""
    handler = _handler(repo, resource_store, ActorsCrawler([]), None)
    nfo = MediaMetadata(number="ABC-123", actors=[FilmActor(name="演员甲")])
    metadata = AggregatedMetadata(number="ABC-123", actors=[FilmActor(name="-")])
    _, _, outcome = await handler._judge_against_nfo(
        "ABC-123", nfo, metadata, {"dmm": {"number": "ABC-123", "actors": [{"name": "-"}]}}, None, 0.8
    )
    [review] = [r for r in outcome.reviews if r.field is F.ACTORS]
    assert review.choice is NfoReviewChoice.ONLINE and review.status is NfoReviewStatus.LLM
    assert metadata.actors == []
    assert ACTORS_UNKNOWN_NOTE in outcome.field_notes["actors"]
    assert ACTORS_UNKNOWN_NOTE in str(review.evidence[ONLINE_ONLY_KEY])  # 第二层记录: 与 field_notes 同一份


@pytest.mark.asyncio
async def test_scrape_and_review_retry_leave_the_same_actor_list_and_second_layer_record(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """同一个输入 (网上名单带括号旧名) 走刮削、再把判定行放回待审走审核页重试: 名单、判定行状态、证据里的整理说明一致 (新规则路径, 没有被夹具绕开)."""
    from amane.handlers.review_retry import ReviewRetryService, _Sink

    media_id = await _media(repo, tmp_path, ["甲"])
    await _handler(repo, resource_store, ActorsCrawler(["新名子（旧名子）", "乙"]), None).handle(_payload(media_id))
    meta, row = await _actor_state(repo)
    assert row is not None and meta.id is not None
    scraped = (meta.actors, row.status, row.choice, row.evidence.get(ONLINE_ONLY_KEY))
    assert scraped[3] == [f"{NOTE_ALIAS_SPLIT}:新名子=旧名子"]

    pending = NfoFieldReview(
        metadata_id=0,
        field=F.ACTORS,
        status=NfoReviewStatus.PENDING,
        nfo_value=row.nfo_value,
        online_value=row.online_value,
        evidence={k: v for k, v in row.evidence.items() if k != ONLINE_ONLY_KEY},
        reason="",
    )
    await repo.replace_nfo_reviews(meta.id, [pending])
    meta, row = await _actor_state(repo)
    assert row is not None
    assert meta.id is not None
    ask = FakeAdjudicator(Choice.NFO)
    await ReviewRetryService(repo, lambda: ask, lambda: 0.5)._retry_fields(ask, meta.id, [row], _Sink(), [])
    meta, row = await _actor_state(repo)
    assert row is not None
    assert (meta.actors, row.status, row.choice, row.evidence.get(ONLINE_ONLY_KEY)) == scraped
    assert F.ACTORS not in [f for call in ask.calls for f in call]


@pytest.mark.asyncio
async def test_fill_from_snapshot_never_fills_actors_from_the_old_nfo(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """比对出错的退路 (``_fill_from_snapshot``): 旧 NFO 的演员不补, 标演员不详 (与 ``apply_import`` 一致)."""
    from amane.aggregate.models import AggregateResult

    handler = _handler(repo, resource_store, ActorsCrawler([]), None)
    nfo = MediaMetadata(number="ABC-123", title="标题", actors=[FilmActor(name="演员甲")])
    result = AggregateResult(AggregatedMetadata(number="ABC-123"), {}, [], [], {}, "")
    handler._fill_from_snapshot(result, nfo, set())
    assert result.metadata.title == "标题" and result.metadata.actors == []
    assert result.field_notes["actors"] == [ACTORS_UNKNOWN_NOTE]


@pytest.mark.asyncio
async def test_judge_marks_unknown_note_when_only_nfo_has_actors(
    repo: Repository, resource_store: ResourceStore
) -> None:
    handler = _handler(repo, resource_store, ActorsCrawler([]), None)
    nfo = MediaMetadata(number="ABC-123", actors=[FilmActor(name="演员甲")])
    metadata = AggregatedMetadata(number="ABC-123", actors=[])
    _, _, outcome = await handler._judge_against_nfo(
        "ABC-123", nfo, metadata, {"dmm": {"number": "ABC-123"}}, None, 0.8
    )
    assert outcome.reviews == [] and outcome.field_notes == {"actors": [ACTORS_UNKNOWN_NOTE]}
    assert metadata.actors == []


def test_actors_unknown_reason_tells_the_two_cases_apart() -> None:
    from amane.db.models import Metadata

    only_male = Metadata(number="X-1", actors=[], raw={"dmm": {"actors": [{"name": "男优", "gender": "male"}]}})
    assert actors_unknown(only_male) is ActorsUnknown.ONLY_MALE
    none = Metadata(number="X-2", actors=[], raw={"dmm": {"actors": []}, "local_nfo": {"actors": [{"name": "甲"}]}})
    assert actors_unknown(none) is ActorsUnknown.NO_SITE_LIST  # 旧 NFO 的快照不算来源
    assert actors_unknown(Metadata(number="X-3", actors=["甲"], raw={"dmm": {"actors": [{"name": "甲"}]}})) is None
    assert actors_unknown(Metadata(number="X-4", actors=[], raw={})) is None  # 手工条目无从判断


class MaleOnlyCrawler:
    async def fetch(self, query, options=None) -> MediaMetadata | None:
        return MediaMetadata.model_validate(
            {
                "number": "ABC-123",
                "title": "日本語タイトル",
                "studio": "片商",
                "actors": [{"name": "男優甲", "gender": "male"}],
                "runtime": 120,
            }
        )


@pytest.mark.asyncio
async def test_only_male_actors_leave_the_list_empty_marked_and_filterable_as_a_separate_reason(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """去掉男演员后名单为空 (female_unknown): 与「网上没有名单」同在「演员」检查项里筛得出来, 详情里用原因区分."""
    from amane.enums import CompletenessItem

    media_id = await _media(repo, tmp_path, ["演员甲"])
    await _handler(repo, resource_store, MaleOnlyCrawler(), None).handle(_payload(media_id))

    meta, row = await _actor_state(repo)
    assert meta.actors == [] and row is None
    assert actors_unknown(meta) is ActorsUnknown.ONLY_MALE
    found, _ = await repo.list_metadata(missing_items=[CompletenessItem.ACTORS], limit=50)
    assert [m.number for m in found] == ["ABC-123"]
