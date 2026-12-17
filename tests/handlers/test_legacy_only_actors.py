"""旧 NFO 独有的演员 (台账 Q178): 网上有名单却没有这个人 -> 去掉 (或转待审); 所有站都没名单 -> 保留并标低把握; 旧艺名按别名表认同一人."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import TYPE_CHECKING, cast

import pytest

from amane.aggregate.actor_merge import ActorEntity
from amane.aggregate.models import AggregatedMetadata
from amane.crawlers.models import FilmActor, MediaMetadata
from amane.db.models import RULE_REASON_PREFIX, NfoReviewChoice, NfoReviewStatus
from amane.enums import MetadataField
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.handlers.conflict_rules import (
    NOTE_DROPPED,
    NOTE_NO_SITE_LIST,
    NOTE_PENDING,
    LegacyActorPolicy,
    RuleContext,
    screen_legacy_actors,
)
from amane.handlers.legacy_nfo import DROPPED_ACTORS_KEY, effective_nfo_value
from amane.llm.adjudicator import Choice
from amane.parsing import ContentType
from tests.handlers.test_legacy_nfo_import import FakeAdjudicator, _handler
from tests.handlers.test_nfo_snapshot_scrape import _plain

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.media import ResourceStore

F = MetadataField


def _ctx(table: Mapping[str, int] | None = None) -> RuleContext:
    """名字 -> 演员库实体 id (展示名与别名命中的 id 合并, 同一个人的几个写法共用一个 id)."""
    ids = dict(table or {})

    async def lookup(names: Collection[str]) -> Mapping[str, ActorEntity]:
        return {n: ActorEntity(ids=frozenset({ids[n]})) for n in names if n in ids}

    return RuleContext(actor_identity=lookup)


# --- 纯函数: 三种情形 ---


@pytest.mark.asyncio
async def test_site_list_without_the_name_drops_it(monkeypatch: pytest.MonkeyPatch) -> None:
    # REAL-923: javbus 单站写了 那々未. 默认 (至少两个站点组写过才保护) 仍进筛选; 改成 1 则不筛.
    sites = {"dmm": ["木下ひまり（花沢ひまり）"], "javbus": ["那々未", "花沢ひまり"]}
    monkeypatch.setattr("amane.handlers.conflict_rules.WRITTEN_PROTECT_MIN_GROUPS", 1)
    protected = await screen_legacy_actors(
        ["那々未", "木下ひまり"], ["木下ひまり"], sites, _ctx(), policy=LegacyActorPolicy.DROP
    )
    assert not protected.unsupported and protected.kept == ["那々未", "木下ひまり"]
    monkeypatch.undo()
    screen = await screen_legacy_actors(
        ["那々未", "木下ひまり"],
        ["木下ひまり"],
        {"dmm": ["木下ひまり（花沢ひまり）"], "javbus": ["那々未", "花沢ひまり"]},
        _ctx(),
        policy=LegacyActorPolicy.DROP,
    )
    assert screen.kept == ["木下ひまり"] and screen.dropped and not screen.no_site_list
    assert screen.unsupported == {"那々未": ["javbus"]}  # 单站给过但合并没采用: 记谁给的
    assert screen.notes == [f"{NOTE_DROPPED}:那々未"]
    assert "那々未" in screen.reason and "javbus" in screen.reason


@pytest.mark.asyncio
async def test_pending_policy_keeps_the_list_and_marks_pending() -> None:
    screen = await screen_legacy_actors(
        ["那々未", "木下ひまり"], ["木下ひまり"], {"dmm": ["木下ひまり"]}, _ctx(), policy=LegacyActorPolicy.PENDING
    )
    assert screen.kept == ["那々未", "木下ひまり"] and screen.pending and not screen.dropped
    assert screen.notes == [f"{NOTE_PENDING}:那々未"]


@pytest.mark.asyncio
async def test_no_site_gives_actors_keeps_nfo_with_low_confidence_note() -> None:
    screen = await screen_legacy_actors(["富田優衣"], [], {"dmm": [], "javbus": []}, _ctx())
    assert screen.kept == ["富田優衣"] and screen.no_site_list and not screen.unsupported
    assert screen.notes == [NOTE_NO_SITE_LIST]
    # 没有任何站结果同样算没名单.
    assert (await screen_legacy_actors(["富田優衣"], [], {}, None)).no_site_list


@pytest.mark.asyncio
async def test_old_stage_name_of_a_site_actor_is_the_same_person() -> None:
    # 旧艺名按演员别名表是网上某位演员: 不算独有, 保留.
    screen = await screen_legacy_actors(
        ["旧艺名", "木下ひまり"], ["新艺名", "木下ひまり"], {"dmm": ["新艺名"]}, _ctx({"旧艺名": 7, "新艺名": 7})
    )
    assert screen.kept == ["旧艺名", "木下ひまり"] and not screen.unsupported
    # 括号里的旧名也算.
    screen = await screen_legacy_actors(["旧艺名"], ["新艺名（旧艺名）"], {"dmm": ["新艺名（旧艺名）"]}, _ctx())
    assert not screen.unsupported
    # 没有别名记录时同一个人写成别的名字就是独有.
    assert (
        await screen_legacy_actors(["旧艺名", "甲"], ["新艺名", "甲"], {"dmm": ["新艺名", "甲"]}, _ctx())
    ).unsupported


@pytest.mark.asyncio
async def test_disjoint_lists_are_left_to_the_identity_check() -> None:
    # 一个人都对不上: 多半不是同一部片, 不在这里改名单 (身份核对要看到这份差别).
    screen = await screen_legacy_actors(["雅さやか"], ["香椎りあ"], {"dmm": ["香椎りあ"]}, _ctx())
    assert screen.kept == ["雅さやか"] and not screen.unsupported and not screen.no_site_list


# --- 经 ScrapeHandler: 比对、留痕、重刮重算 ---

NFO_TEMPLATE = """<?xml version="1.0" encoding="UTF-8"?>
<movie><num>ABC-123</num><title>ABC-123 日本語タイトル</title><studio>片商</studio>{actors}</movie>
"""


class ActorsCrawler:
    def __init__(self, actors: list[str]) -> None:
        self._actors = actors

    async def fetch(self, query, options=None) -> MediaMetadata | None:
        return MediaMetadata.model_validate(
            {"number": "ABC-123", "title": "日本語タイトル", "studio": "片商", "actors": self._actors, "runtime": 120}
        )


async def _media(repo: Repository, tmp_path: Path, names: list[str]) -> int:
    video = tmp_path / "ABC-123" / "ABC-123.mp4"
    video.parent.mkdir()
    video.write_bytes(b"")
    actors = "".join(f"<actor><name>{n}</name></actor>" for n in names)
    (video.parent / "ABC-123.nfo").write_text(NFO_TEMPLATE.format(actors=actors), encoding="utf-8")
    media = await repo.create_media_file(library_id=1, path=str(video))
    assert media.id is not None
    return media.id


def _payload(media_id: int) -> ScrapePayload:
    return ScrapePayload(number="ABC-123", content_type=ContentType.CENSORED, media_file_id=media_id, legacy_nfo=True)


@pytest.mark.asyncio
async def test_import_drops_the_nfo_only_actor_and_records_why(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("amane.handlers.conflict_rules.LEGACY_ONLY_ACTOR_POLICY", LegacyActorPolicy.DROP)
    media_id = await _media(repo, tmp_path, ["演员甲", "那々未"])
    handler = _handler(repo, resource_store, ActorsCrawler(["演员甲"]), None)

    await handler.handle(_payload(media_id))

    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    assert meta.actors == ["演员甲"] and meta.field_sources["actors"] == "javdb"
    assert meta.raw["local_nfo"]["actors"][1]["name"] == "那々未"  # 第一层的旧 NFO 快照原样
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id)
    [row] = [r.review for r in rows if r.review.field is F.ACTORS]
    # 名单照旧去掉旧 NFO 独有的人, 同一行转人工待审 (理由列出名字), 用户能在界面上看到并逐个决定.
    assert row.status is NfoReviewStatus.PENDING and row.choice is None and row.confidence is None
    assert row.reason.startswith("旧 NFO 演员待审") and "那々未" in row.reason
    # 判定行存旧 NFO 的完整名单, 被去掉的人记在证据里 (审核页能看到, 选「保留 NFO」整份恢复).
    assert row.nfo_value == ["演员甲", "那々未"] and row.evidence[DROPPED_ACTORS_KEY] == ["那々未"]

    # 重刮 (带旧 NFO) 程序自己算出同一个结果: 名单不变, 待审行替换成同样的一行 (不沿用成「采用旧 NFO」).
    await handler.handle(_payload(media_id))
    again = await repo.get_metadata_by_number("ABC-123")
    assert again is not None and again.actors == ["演员甲"]
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id)
    [row2] = [r.review for r in rows if r.review.field is F.ACTORS]
    assert row2.status is NfoReviewStatus.PENDING and "那々未" in row2.reason


@pytest.mark.asyncio
async def test_judge_records_field_notes_for_each_case(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    handler = _handler(repo, resource_store, ActorsCrawler([]), None)

    async def judge(nfo_names: list[str], online: list[str], site_actors: dict[str, list[str]]):
        nfo = MediaMetadata(number="ABC-123", actors=[FilmActor(name=n) for n in nfo_names])
        metadata = AggregatedMetadata(number="ABC-123", actors=[FilmActor(name=n) for n in online])
        site_raw = {
            site: {"number": "ABC-123", "actors": [{"name": n} for n in names]} for site, names in site_actors.items()
        }
        return await handler._judge_against_nfo("ABC-123", nfo, metadata, site_raw, None, 0.8)

    monkeypatch.setattr("amane.handlers.conflict_rules.LEGACY_ONLY_ACTOR_POLICY", LegacyActorPolicy.DROP)
    _, _, dropped = await judge(["甲", "那々未"], ["甲"], {"javbus": ["甲"], "dmm": ["甲"]})
    assert dropped.field_notes == {"actors": [f"{NOTE_DROPPED}:那々未"]}

    _, _, empty = await judge(["富田優衣"], [], {"dmm": []})
    assert empty.field_notes == {"actors": [NOTE_NO_SITE_LIST]}

    _, _, same = await judge(["甲"], ["甲"], {"dmm": ["甲"]})
    assert same.field_notes == {}


@pytest.mark.asyncio
async def test_pending_policy_keeps_nfo_actors_and_waits_for_review(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("amane.handlers.conflict_rules.LEGACY_ONLY_ACTOR_POLICY", LegacyActorPolicy.PENDING)
    media_id = await _media(repo, tmp_path, ["演员甲", "那々未"])

    await _handler(repo, resource_store, ActorsCrawler(["演员甲"]), None).handle(_payload(media_id))

    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None and meta.actors == ["演员甲", "那々未"]
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id)
    [row] = [r.review for r in rows if r.review.field is F.ACTORS]
    assert row.status is NfoReviewStatus.PENDING and "那々未" in row.reason


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("nfo_name", "site_name"),
    [
        ("坂道みる", "miru"),
        ("橋本ありな", "新ありな"),
        ("浅田結梨", "深田結梨"),
        ("乙アリス", "水嶋アリス"),
        ("斎藤ミオリ", "皆瀬杏樹"),
        ("百田くるみ", "一ノ瀬もも"),
        ("森沢かな", "饭冈加奈子"),
        ("紺野ひかる", "绀野光"),
    ],
)
async def test_renamed_actors_known_to_the_actor_library_are_the_same_person(nfo_name: str, site_name: str) -> None:
    # 演员库里两个写法 (展示名 / 别名) 指向同一个实体: 与聚合同一口径, 不能当成两个人.
    screen = await screen_legacy_actors(
        ["共同演员", nfo_name],
        ["共同演员", site_name],
        {"dmm": ["共同演员", site_name]},
        _ctx({nfo_name: 1, site_name: 1}),
    )
    assert screen.kept == ["共同演员", nfo_name] and not screen.unsupported
    # 库里没有这条别名记录时就是独有的.
    assert (
        await screen_legacy_actors(["共同演员", nfo_name], ["共同演员", site_name], {"dmm": [site_name]}, _ctx())
    ).unsupported


@pytest.mark.asyncio
async def test_bracket_old_name_with_several_people() -> None:
    policy = LegacyActorPolicy.DROP
    # 多人名单里括号旧名认同一人 (只有一个人时会被「一个都对不上不筛」挡掉, 测不出来).
    screen = await screen_legacy_actors(
        ["共同演员", "旧艺名", "路人甲"],
        ["共同演员", "新艺名（旧艺名）"],
        {"dmm": ["共同演员", "新艺名（旧艺名）"]},
        _ctx(),
        policy=policy,
    )
    assert screen.unsupported == {"路人甲": []} and screen.kept == ["共同演员", "旧艺名"]


@pytest.mark.asyncio
async def test_no_online_names_and_no_site_lists_are_separate_no_list_branches() -> None:
    # 合并名单为空 (站点快照里却有名单, 如全是男优): 不筛.
    assert (await screen_legacy_actors(["甲"], [], {"dmm": ["男优"]}, _ctx())).no_site_list
    # 有合并名单, 但各站快照都没有名单 (名单来自别处): 同样不筛.
    assert (await screen_legacy_actors(["甲"], ["乙"], {"dmm": [], "javbus": []}, _ctx())).no_site_list


# --- 修补轮: P14 稳定性 / 完整名单 / 锁定 / 审核页重试 ---

ORIGINAL_NFO = NFO_TEMPLATE.format(actors="<actor><name>甲</name></actor><actor><name>乙</name></actor>")


class JiaBingCrawler:
    """网上名单 [甲, 丙]: 旧 NFO 的 乙 是独有的人, 与网上还有 丙 的差别."""

    async def fetch(self, query, options=None) -> MediaMetadata | None:
        return MediaMetadata.model_validate(
            {"number": "ABC-123", "title": "日本語タイトル", "studio": "片商", "actors": ["甲", "丙"], "runtime": 120}
        )


async def _actor_state(repo: Repository):
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id)
    row = next((r.review for r in rows if r.review.field is F.ACTORS), None)
    return meta, row


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", [LegacyActorPolicy.PENDING, LegacyActorPolicy.DROP])
async def test_no_llm_actor_row_is_stable_across_file_import_and_plain_scrape(
    repo: Repository,
    resource_store: ResourceStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    policy: LegacyActorPolicy,
) -> None:
    """P14: 没有大模型时, 带文件导入与普通刮削交替跑, 演员与判定行不来回变 (筛选说明不混进模型理由字段)."""
    monkeypatch.setattr("amane.handlers.conflict_rules.LEGACY_ONLY_ACTOR_POLICY", policy)
    video = tmp_path / "ABC-123" / "ABC-123.mp4"
    video.parent.mkdir()
    video.write_bytes(b"")
    (video.parent / "ABC-123.nfo").write_text(ORIGINAL_NFO, encoding="utf-8")
    media = await repo.create_media_file(library_id=1, path=str(video))
    assert media.id is not None
    handler = _handler(repo, resource_store, JiaBingCrawler(), None)
    seen = []
    for step in ("file", "plain", "file", "plain"):
        await handler.handle(_payload(media.id) if step == "file" else _plain())
        meta, row = await _actor_state(repo)
        assert row is not None
        seen.append((meta.actors, row.status, row.choice, row.reason, row.nfo_value, row.evidence))
    assert len(set(map(str, seen))) == 1
    if policy is LegacyActorPolicy.PENDING:
        assert seen[0][0] == ["甲", "乙"] and seen[0][1] is NfoReviewStatus.PENDING
    else:
        # 去掉乙之后旧 NFO 剩下的 [甲] 都在网上名单 [甲, 丙] 里: 名单取网上的, 不用大模型; 去掉的乙转人工待审 (名单不变).
        assert seen[0][0] == ["甲", "丙"] and seen[0][1] is NfoReviewStatus.PENDING and seen[0][2] is None
        assert "乙" in seen[0][3]
        assert seen[0][4] == ["甲", "乙"] and seen[0][5][DROPPED_ACTORS_KEY] == ["乙"]


@pytest.mark.asyncio
async def test_original_input_pending_policy_waits_for_review_without_model(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """原输入 (旧 NFO [甲, 乙] 对网上 [甲]): 待审策略 (默认已改成去掉) 下转待审, 即使大模型想选网上也不问、不套兜底规则."""
    monkeypatch.setattr("amane.handlers.conflict_rules.LEGACY_ONLY_ACTOR_POLICY", LegacyActorPolicy.PENDING)
    video = tmp_path / "ABC-123" / "ABC-123.mp4"
    video.parent.mkdir()
    video.write_bytes(b"")
    (video.parent / "ABC-123.nfo").write_text(ORIGINAL_NFO, encoding="utf-8")
    media = await repo.create_media_file(library_id=1, path=str(video))
    assert media.id is not None
    asked = FakeAdjudicator(Choice.ONLINE)

    await _handler(repo, resource_store, ActorsCrawler(["甲"]), asked).handle(_payload(media.id))

    meta, row = await _actor_state(repo)
    assert meta.actors == ["甲", "乙"] and row is not None and row.status is NfoReviewStatus.PENDING
    assert F.ACTORS not in [f for call in asked.calls for f in call]


def test_effective_nfo_value_skips_dropped_names() -> None:
    from amane.db.models import NfoFieldReview

    row = NfoFieldReview(
        metadata_id=1,
        field=F.ACTORS,
        status=NfoReviewStatus.LLM,
        nfo_value=["甲", "乙", "丙"],
        online_value=["甲"],
        evidence={DROPPED_ACTORS_KEY: ["乙"]},
    )
    assert effective_nfo_value(row) == ["甲", "丙"]
    row.evidence = {}
    assert effective_nfo_value(row) == ["甲", "乙", "丙"]


@pytest.mark.asyncio
async def test_locked_actors_are_not_screened_and_get_no_review_row(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("amane.handlers.conflict_rules.LEGACY_ONLY_ACTOR_POLICY", LegacyActorPolicy.DROP)
    handler = _handler(repo, resource_store, ActorsCrawler([]), None)
    nfo = MediaMetadata(number="ABC-123", actors=[FilmActor(name="甲"), FilmActor(name="那々未")])
    metadata = AggregatedMetadata(number="ABC-123", actors=[FilmActor(name="甲")])
    site_raw = {"dmm": {"number": "ABC-123", "actors": [{"name": "甲"}]}}

    _, _, locked = await handler._judge_against_nfo("ABC-123", nfo, metadata, site_raw, None, 0.8, skip={F.ACTORS})
    assert locked.reviews == [] and locked.field_notes == {}

    _, _, free = await handler._judge_against_nfo("ABC-123", nfo, metadata, site_raw, None, 0.8)
    assert [r.field for r in free.reviews] == [F.ACTORS] and free.field_notes == {"actors": [f"{NOTE_DROPPED}:那々未"]}


@pytest.mark.asyncio
async def test_screen_notes_of_a_locked_field_are_not_merged_into_lineage_steps(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("amane.handlers.conflict_rules.LEGACY_ONLY_ACTOR_POLICY", LegacyActorPolicy.DROP)
    media_id = await _media(repo, tmp_path, ["演员甲", "那々未"])
    handler = _handler(repo, resource_store, ActorsCrawler(["演员甲"]), None)
    captured: list[dict[str, list[str]]] = []
    real = ScrapeHandler._record_lineage

    async def spy(self, meta, result, bound, payload, *rest):
        captured.append({k: list(v) for k, v in result.field_notes.items()})
        return await real(self, meta, result, bound, payload, *rest)

    monkeypatch.setattr(ScrapeHandler, "_record_lineage", spy)

    await handler.handle(_payload(media_id))
    assert captured[-1] == {"actors": [f"{NOTE_DROPPED}:那々未"]}  # 没锁时说明并入

    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    await repo.set_metadata_locks(meta.id, {F.ACTORS})
    await handler.handle(_payload(media_id))
    assert "actors" not in captured[-1]  # 锁着的字段值不是这次取的, 说明不并入


@pytest.mark.asyncio
async def test_existing_review_gets_the_screen_reason_appended_only_when_it_has_one() -> None:
    from amane.aggregate.reconcile import compare_field
    from amane.db.models import NfoFieldReview
    from amane.handlers.conflict_rules import LegacyActorScreen
    from amane.handlers.legacy_nfo import ImportOutcome
    from amane.handlers.scrape import ScrapeHandler

    screen = LegacyActorScreen(
        kept=["甲"], original=["甲", "乙"], unsupported={"乙": []}, policy=LegacyActorPolicy.DROP
    )
    comparisons = [compare_field(F.ACTORS, ["甲"], ["甲", "丙"])]

    def outcome(reason: str) -> ImportOutcome:
        row = NfoFieldReview(
            metadata_id=0,
            field=F.ACTORS,
            status=NfoReviewStatus.PENDING,
            nfo_value=["甲"],
            online_value=["甲", "丙"],
            reason=reason,
        )
        return ImportOutcome(reviews=[row])

    with_reason, without = outcome("模型拿不准"), outcome("")
    ScrapeHandler._record_actor_screen(with_reason, comparisons, screen)
    ScrapeHandler._record_actor_screen(without, comparisons, screen)
    assert "乙" in with_reason.reviews[0].reason and with_reason.reviews[0].reason.startswith("模型拿不准")
    assert without.reviews[0].reason == ""  # 空理由不能变成「模型答过」
    for out in (with_reason, without):
        assert out.reviews[0].nfo_value == ["甲", "乙"] and out.reviews[0].evidence[DROPPED_ACTORS_KEY] == ["乙"]


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", [LegacyActorPolicy.PENDING, LegacyActorPolicy.DROP])
async def test_review_retry_applies_the_same_screen(
    repo: Repository,
    resource_store: ResourceStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    policy: LegacyActorPolicy,
) -> None:
    """M1: 审核页重试重建比对时也先筛旧 NFO 独有的演员: 待审策略下不问模型仍待审; 去掉策略下按筛过的名单裁决."""
    from amane.handlers.review_retry import ReviewRetryService, _Sink

    media_id = await _media(repo, tmp_path, ["演员甲", "那々未"])
    # 先按待审策略刮出一条待审行 (默认策略已改成去掉), 再换策略重试.
    monkeypatch.setattr("amane.handlers.conflict_rules.LEGACY_ONLY_ACTOR_POLICY", LegacyActorPolicy.PENDING)
    await _handler(repo, resource_store, ActorsCrawler(["演员甲"]), None).handle(_payload(media_id))
    meta, row = await _actor_state(repo)
    assert row is not None and row.id is not None and row.status is NfoReviewStatus.PENDING
    assert meta.id is not None
    monkeypatch.setattr("amane.handlers.conflict_rules.LEGACY_ONLY_ACTOR_POLICY", policy)
    asked = FakeAdjudicator(Choice.NFO)  # 若被问到会选 NFO (保留那々未)
    service = ReviewRetryService(repo, lambda: asked, lambda: 0.5)
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id)

    await service._retry_fields(asked, meta.id, [r.review for r in rows if r.review.field is F.ACTORS], _Sink(), [])

    after, after_row = await _actor_state(repo)
    assert after_row is not None and F.ACTORS not in [f for call in asked.calls for f in call]
    if policy is LegacyActorPolicy.PENDING:
        assert after_row.status is NfoReviewStatus.PENDING and after.actors == ["演员甲", "那々未"]
    else:
        assert after_row.status is NfoReviewStatus.LLM and after_row.choice is NfoReviewChoice.ONLINE
        assert after.actors == ["演员甲"]


def _key_ctx(by_key: Mapping[str, frozenset[int]]) -> RuleContext:
    async def lookup(keys: Collection[str]) -> Mapping[str, frozenset[int]]:
        return {k: by_key[k] for k in keys if k in by_key}

    return RuleContext(actor_identity=_ctx().actor_identity, actor_key_ids=lookup)


@pytest.mark.asyncio
async def test_two_spellings_with_the_same_alias_key_are_one_person() -> None:
    """旧 NFO 写 ``紺野ひかる``、网上写 ``绀野光``: 两个写法互不相同, 展示名精确查询也都查不到, 只有比对键各自命中同一演员 (别名 紺野光) 才认得出."""
    from amane.utils.name_key import match_key

    ctx = _key_ctx({match_key("紺野ひかる"): frozenset({424}), match_key("绀野光"): frozenset({424})})
    args = (["紺野ひかる", "咲坂花恋"], ["绀野光", "咲坂花恋"], {"javbus": ["绀野光", "咲坂花恋"]})

    screen = await screen_legacy_actors(*args, ctx, policy=LegacyActorPolicy.DROP)
    assert not screen.unsupported and screen.kept == ["紺野ひかる", "咲坂花恋"]
    # 没有比对键这一层, 同一份输入里 紺野ひかる 是独有
    bare = await screen_legacy_actors(*args, _ctx(), policy=LegacyActorPolicy.DROP)
    assert list(bare.unsupported) == ["紺野ひかる"]


@pytest.mark.asyncio
async def test_a_key_shared_by_several_actors_is_not_guessed() -> None:
    """比对键命中多个演员 (同名异人) 时不猜, 仍当独有."""
    from amane.utils.name_key import match_key

    ctx = _key_ctx({match_key("紺野ひかる"): frozenset({424, 425}), match_key("绀野光"): frozenset({424, 425})})
    screen = await screen_legacy_actors(
        ["紺野ひかる", "咲坂花恋"],
        ["绀野光", "咲坂花恋"],
        {"javbus": ["绀野光", "咲坂花恋"]},
        ctx,
        policy=LegacyActorPolicy.DROP,
    )
    assert list(screen.unsupported) == ["紺野ひかる"]


@pytest.mark.asyncio
async def test_actor_ids_by_match_key_reads_display_names_and_aliases(repo: Repository) -> None:
    from amane.utils.name_key import match_key

    await repo.upsert_metadata("ABC-123", actors=["紺野ひかる", "別人A", "別人B"])
    hikaru = (await repo.lookup_actors_by_name("紺野ひかる"))[0]
    await repo.save_actor(hikaru, aliases=["紺野光"])
    for name in ("別人A", "別人B"):
        await repo.save_actor((await repo.lookup_actors_by_name(name))[0], aliases=["共用"])

    found = await repo.actor_ids_by_match_key(
        [match_key("绀野光"), match_key("紺野ひかる"), match_key("共用"), "", "zzz"]
    )

    assert found[match_key("绀野光")] == found[match_key("紺野ひかる")] == frozenset({hikaru.id})
    assert len(found[match_key("共用")]) == 2 and "zzz" not in found and "" not in found


@pytest.mark.asyncio
async def test_a_name_written_by_a_site_is_never_nfo_only_even_when_the_merged_list_uses_the_canonical_name() -> None:
    """原始写法保护: 旧 NFO 把同一人写了两遍 (善場まみ / 茉城まみ, 演员库里互为别名), 合并名单只有规范名;
    站点原样写了 善場まみ 的, 就不算旧 NFO 独有, 与演员库认不认人无关 (同一份名单里的两个写法不互相认同)."""
    nfo = ["茉城まみ", "善場まみ"]
    merged = ["茉城まみ"]
    sites = {"javlibrary": ["善場まみ"], "dmm": ["善場まみ（茉城まみ）"], "faleno": ["茉城まみ"]}
    ctx = _ctx({"茉城まみ": 632, "善場まみ": 632})  # 同一个演员库实体
    screen = await screen_legacy_actors(nfo, merged, sites, ctx, policy=LegacyActorPolicy.DROP)
    assert not screen.unsupported and screen.kept == nfo
    # 站点只给过规范名时 (没有任何站写过这个旧名), 旧名仍是独有
    lonely = await screen_legacy_actors(nfo, merged, {"faleno": ["茉城まみ"]}, ctx, policy=LegacyActorPolicy.DROP)
    assert list(lonely.unsupported) == ["善場まみ"]
    # 只差繁简 / 全半角的写法也算站点写过
    other = await screen_legacy_actors(
        ["绀野光", "咲坂花恋", "路人"],
        ["咲坂花恋"],
        {"javbus": ["紺野光", "咲坂花恋"], "javdb": ["紺野光"]},
        _ctx(),
        policy=LegacyActorPolicy.DROP,
    )
    assert list(other.unsupported) == ["路人"]


@pytest.mark.asyncio
async def test_written_protection_needs_two_site_groups_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """默认至少两个站点组写过才保护 (dmm 与 r18dev 算一组); 常量改成 1 则任何一个站写过都不筛."""
    sites = {"javbus": ["甲", "那々未"], "dmm": ["甲"], "r18dev": ["甲"]}
    one = await screen_legacy_actors(["甲", "那々未"], ["甲"], sites, _ctx(), policy=LegacyActorPolicy.DROP)
    assert list(one.unsupported) == ["那々未"]
    same_group = await screen_legacy_actors(
        ["甲", "乙"], ["甲"], {"dmm": ["甲", "乙"], "r18dev": ["甲", "乙"]}, _ctx(), policy=LegacyActorPolicy.DROP
    )
    assert list(same_group.unsupported) == ["乙"]  # dmm 与 r18dev 是一个站点组
    two = await screen_legacy_actors(
        ["甲", "那々未"], ["甲"], {**sites, "avbase": ["那々未"]}, _ctx(), policy=LegacyActorPolicy.DROP
    )
    assert not two.unsupported
    monkeypatch.setattr("amane.handlers.conflict_rules.WRITTEN_PROTECT_MIN_GROUPS", 1)
    relaxed = await screen_legacy_actors(["甲", "那々未"], ["甲"], sites, _ctx(), policy=LegacyActorPolicy.DROP)
    assert not relaxed.unsupported


@pytest.mark.asyncio
async def test_screen_notes_tell_one_group_writers_from_names_nobody_wrote() -> None:
    screen = await screen_legacy_actors(
        ["甲", "乙", "丙"],
        ["甲"],
        {"dmm": ["甲"], "r18dev": ["甲"], "javbus": ["甲", "乙"]},
        _ctx(),
        policy=LegacyActorPolicy.PENDING,
    )
    assert screen.written_notes == {"乙": "只有一个站点组写过（javbus）", "丙": "没有任何站写过"}
    assert "乙 (只有一个站点组写过（javbus）)" in screen.reason and "丙 (没有任何站写过)" in screen.reason


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", [LegacyActorPolicy.PENDING, LegacyActorPolicy.DROP])
async def test_review_row_evidence_records_how_each_screened_name_was_written(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch, policy: LegacyActorPolicy
) -> None:
    from amane.handlers.legacy_nfo import WRITTEN_BY_KEY

    monkeypatch.setattr("amane.handlers.conflict_rules.LEGACY_ONLY_ACTOR_POLICY", policy)
    handler = _handler(repo, resource_store, ActorsCrawler([]), None)
    nfo = MediaMetadata(number="ABC-123", actors=[FilmActor(name=n) for n in ("甲", "乙", "丙")])
    metadata = AggregatedMetadata(number="ABC-123", actors=[FilmActor(name="甲")])
    site_raw = {
        "dmm": {"number": "ABC-123", "actors": [{"name": "甲"}]},
        "javbus": {"number": "ABC-123", "actors": [{"name": "甲"}, {"name": "乙"}]},
    }

    _, _, out = await handler._judge_against_nfo("ABC-123", nfo, metadata, site_raw, None, 0.8)

    row = next(r for r in out.reviews if r.field is F.ACTORS)
    assert row.evidence[WRITTEN_BY_KEY] == ["乙: 只有一个站点组写过（javbus）", "丙: 没有任何站写过"]


@pytest.mark.asyncio
async def test_screen_notes_count_site_groups_by_raw_writers_and_name_the_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """L: 站名按原始写法计数的站点组来列; 保护要求的组数大于 2 时文案不再写死「一个」."""
    monkeypatch.setattr("amane.handlers.conflict_rules.WRITTEN_PROTECT_MIN_GROUPS", 3)
    screen = await screen_legacy_actors(
        ["甲", "乙", "丙"],
        ["甲"],
        # 乙: dmm 与 r18dev 同组 + javbus = 两个站点组; 丙: 只有 javbus 写过 (avbase 写的是另一个名字, 靠演员库别名才同人, 不列)
        {"dmm": ["甲", "乙"], "r18dev": ["甲", "乙"], "javbus": ["甲", "乙", "丙"], "avbase": ["丙别名"]},
        _ctx({"丙": 9, "丙别名": 9}),
        policy=LegacyActorPolicy.PENDING,
    )
    assert screen.written_notes == {
        "乙": "只有两个站点组写过（dmm、javbus、r18dev）",
        "丙": "只有一个站点组写过（javbus）",
    }


async def _judge_with_local_nfo_snapshot(handler: ScrapeHandler):
    nfo = MediaMetadata(number="ABC-123", actors=[FilmActor(name=n) for n in ("甲", "乙")])
    metadata = AggregatedMetadata(number="ABC-123", actors=[FilmActor(name="甲")])
    site_raw = {
        "javbus": {"number": "ABC-123", "actors": [{"name": "甲"}, {"name": "乙"}]},
        # 快照导入时 site_raw 里带着旧 NFO 自己的快照: 它不是网上的站, 不能给自己的名字凑够站点组
        "local_nfo": {"number": "ABC-123", "actors": [{"name": "甲"}, {"name": "乙"}]},
    }
    return await handler._judge_against_nfo("ABC-123", nfo, metadata, site_raw, None, 0.8)


@pytest.mark.asyncio
async def test_scrape_path_does_not_count_the_legacy_nfo_snapshot_as_a_site_that_wrote_the_name(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M1 (刮削路径): 一个站写过 + site_raw 里的 local_nfo 快照不算两个站点组, 乙仍被筛 (转待审)."""
    monkeypatch.setattr("amane.handlers.conflict_rules.LEGACY_ONLY_ACTOR_POLICY", LegacyActorPolicy.PENDING)
    handler = _handler(repo, resource_store, ActorsCrawler([]), None)
    _, _, out = await _judge_with_local_nfo_snapshot(handler)
    assert out.field_notes == {"actors": [f"{NOTE_PENDING}:乙"]}


@pytest.mark.asyncio
async def test_review_retry_path_does_not_count_the_legacy_nfo_snapshot_as_a_site_that_wrote_the_name(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M1 (重试路径): meta.raw 里有一个站 (javdb) 写过 + local_nfo 快照, 重试重建时同样只算一个站点组, 仍转待审."""
    from amane.handlers.review_retry import ReviewRetryService, _Sink

    monkeypatch.setattr("amane.handlers.conflict_rules.LEGACY_ONLY_ACTOR_POLICY", LegacyActorPolicy.PENDING)
    media_id = await _media(repo, tmp_path, ["演员甲", "那々未"])
    await _handler(repo, resource_store, ActorsCrawler(["演员甲"]), None).handle(_payload(media_id))
    meta, row = await _actor_state(repo)
    assert row is not None and row.id is not None and meta.id is not None
    raw = dict(meta.raw)
    # 只有 javdb 一个站点组写过 那々未 (合并名单没有他); 旧 NFO 的快照 (local_nfo) 也写着他
    raw["javdb"] = {**raw["javdb"], "actors": [{"name": "演员甲"}, {"name": "那々未"}]}
    assert "那々未" in [a["name"] for a in raw["local_nfo"]["actors"]]
    await repo.update_metadata(meta.id, raw=raw)
    asked = FakeAdjudicator(Choice.NFO)
    service = ReviewRetryService(repo, lambda: asked, lambda: 0.5)
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id)

    await service._retry_fields(asked, meta.id, [r.review for r in rows if r.review.field is F.ACTORS], _Sink(), [])

    _, after_row = await _actor_state(repo)
    assert after_row is not None and after_row.status is NfoReviewStatus.PENDING and "那々未" in after_row.reason
    assert F.ACTORS not in [f for call in asked.calls for f in call]  # 筛选先于模型: 没被保护, 不问模型


# --- 用户 2026-12-15 定: 官方名单没有的人, 只有旧 NFO 与一个非官方站列着就去掉 (默认 DROP) ---

REAL_923_SITES = {
    "dmm": ["木下ひまり"],
    "r18dev": ["木下ひまり"],
    "avbase": ["木下ひまり"],
    "avwiki": ["木下ひまり"],
    "javlibrary": ["木下ひまり"],
    "javbus": ["那々未", "花沢ひまり"],
}


def test_policy_constants_follow_the_user_rule() -> None:
    from amane.handlers import conflict_rules

    assert conflict_rules.LEGACY_ONLY_ACTOR_POLICY_OFFICIAL is LegacyActorPolicy.DROP
    assert conflict_rules.LEGACY_ONLY_ACTOR_POLICY is LegacyActorPolicy.DROP  # 用户 12-16 (第六批) 由待审改成去掉


@pytest.mark.asyncio
async def test_real_923_with_an_official_list_drops_the_name_only_javbus_and_the_legacy_nfo_list() -> None:
    screen = await screen_legacy_actors(["那々未", "木下ひまり"], ["木下ひまり"], REAL_923_SITES, _ctx())
    assert screen.dropped and screen.kept == ["木下ひまり"] and list(screen.unsupported) == ["那々未"]
    assert screen.unsupported["那々未"] == ["javbus"] and screen.notes == [f"{NOTE_DROPPED}:那々未"]
    assert "已去掉" in screen.reason and "那々未" in screen.reason


@pytest.mark.asyncio
async def test_two_independent_unofficial_groups_keep_the_name() -> None:
    sites = {**REAL_923_SITES, "javdb": ["那々未"]}
    screen = await screen_legacy_actors(["那々未", "木下ひまり"], ["木下ひまり", "那々未"], sites, _ctx())
    assert not screen.unsupported and screen.kept == ["那々未", "木下ひまり"]
    # 合并名单没采用、但 javbus 与 javdb 两个站点组都写过: 原始写法保护也不筛.
    protected = await screen_legacy_actors(["那々未", "木下ひまり"], ["木下ひまり"], sites, _ctx())
    assert not protected.unsupported


@pytest.mark.asyncio
async def test_bracket_old_name_is_the_same_person_not_an_extra() -> None:
    sites = {"dmm": ["木下ひまり（花沢ひまり）"], "javbus": ["花沢ひまり"]}
    screen = await screen_legacy_actors(["花沢ひまり"], ["木下ひまり（花沢ひまり）"], sites, _ctx())
    assert not screen.unsupported and screen.kept == ["花沢ひまり"]


@pytest.mark.asyncio
async def test_adopted_name_is_kept_under_drop() -> None:
    screen = await screen_legacy_actors(
        ["那々未", "木下ひまり"], ["木下ひまり"], REAL_923_SITES, _ctx(), adopted=["那々未"]
    )
    assert not screen.unsupported and screen.kept == ["那々未", "木下ひまり"]


@pytest.mark.asyncio
async def test_without_an_official_list_the_name_is_dropped_too(monkeypatch: pytest.MonkeyPatch) -> None:
    # 只有聚合站 (javbus) 给了名单、旧 NFO 多一个人: 用户 12-16 起与有官方名单时一样去掉 (旧 NFO 单独不算证据).
    sites = {"javbus": ["甲"]}
    alone = await screen_legacy_actors(["甲", "乙"], ["甲"], sites, _ctx())
    assert alone.dropped and not alone.pending and alone.kept == ["甲"] and list(alone.unsupported) == ["乙"]
    assert alone.covered and alone.notes == [f"{NOTE_DROPPED}:乙"]
    assert "采用网上名单" in alone.reason and "旧 NFO 单独不算证据" in alone.reason
    # 待审策略仍可用 (常量可改回): 名单不动、转待审.
    monkeypatch.setattr("amane.handlers.conflict_rules.LEGACY_ONLY_ACTOR_POLICY", LegacyActorPolicy.PENDING)
    kept = await screen_legacy_actors(["甲", "乙"], ["甲"], sites, _ctx())
    assert kept.pending and not kept.dropped and kept.kept == ["甲", "乙"] and kept.notes == [f"{NOTE_PENDING}:乙"]
    monkeypatch.undo()
    # 有官方名单 (片商官网) 时同样的输入去掉.
    official = await screen_legacy_actors(["甲", "乙"], ["甲"], {"official": ["甲"], **sites}, _ctx())
    assert official.dropped and official.kept == ["甲"]
    # 另有两个独立聚合站写过就不筛; 所有站都没名单: 旧 NFO 照旧采用.
    backed = await screen_legacy_actors(
        ["甲", "乙"], ["甲"], {**sites, "javdb": ["甲", "乙"], "avbase": ["甲", "乙"]}, _ctx()
    )
    assert not backed.unsupported
    none = await screen_legacy_actors(["甲", "乙"], [], {}, _ctx())
    assert none.no_site_list and none.kept == ["甲", "乙"]


# --- 「有官方名单」与主合并同一口径: 活的快照、与合并名单有交集 ---


def _snap(*names: str, identity: str | None = None, stale: bool = False) -> dict[str, object]:
    snap: dict[str, object] = {"actors": [{"name": n} for n in names]}
    if identity is not None:
        snap["_identity"] = {"state": identity}
    if stale:
        snap["_stale"] = {"reason": "x"}
    return snap


def _lists_of(raw: dict[str, dict[str, object]]) -> dict[str, list[str]]:
    return {k: [str(a["name"]) for a in cast("list[dict[str, object]]", v["actors"])] for k, v in raw.items()}


def test_live_official_lists_skip_held_demoted_stale_and_non_official() -> None:
    from amane.aggregate.actor_merge import live_official_lists

    raw = {
        "dmm": _snap("甲"),
        "r18dev": _snap("甲", identity="released"),
        "official": _snap("甲", identity="held"),
        "mgstage": _snap("甲", identity="demoted"),
        "prestige": _snap("甲", stale=True),
        "javbus": _snap("甲"),
        "aurora": _snap(),
    }
    assert sorted(live_official_lists(raw)) == ["dmm", "r18dev"]


@pytest.mark.asyncio
async def test_held_official_snapshot_does_not_count_as_an_official_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("amane.handlers.conflict_rules.LEGACY_ONLY_ACTOR_POLICY", LegacyActorPolicy.PENDING)
    from amane.aggregate.actor_merge import live_official_lists

    raw = {"dmm": _snap("甲", "乙", identity="held"), "javbus": _snap("甲")}
    lists = _lists_of(raw)
    screen = await screen_legacy_actors(["甲", "乙"], ["甲"], lists, _ctx(), official_lists=live_official_lists(raw))
    assert screen.pending and not screen.dropped and screen.kept == ["甲", "乙"]


@pytest.mark.asyncio
async def test_official_snapshot_without_overlap_does_not_count_as_an_official_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("amane.handlers.conflict_rules.LEGACY_ONLY_ACTOR_POLICY", LegacyActorPolicy.PENDING)
    from amane.aggregate.actor_merge import live_official_lists

    raw = {"dmm": _snap("另一部的人"), "javbus": _snap("甲")}
    lists = _lists_of(raw)
    screen = await screen_legacy_actors(["甲", "乙"], ["甲"], lists, _ctx(), official_lists=live_official_lists(raw))
    assert screen.pending and not screen.dropped


@pytest.mark.asyncio
async def test_live_overlapping_official_snapshot_drops() -> None:
    from amane.aggregate.actor_merge import live_official_lists

    raw = {"dmm": _snap("甲", identity="released"), "javbus": _snap("甲")}
    lists = _lists_of(raw)
    screen = await screen_legacy_actors(["甲", "乙"], ["甲"], lists, _ctx(), official_lists=live_official_lists(raw))
    assert screen.dropped and screen.kept == ["甲"]
