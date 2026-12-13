"""旧 NFO 独有的演员 (台账 Q178): 网上有名单却没有这个人 -> 去掉 (或转待审); 所有站都没名单 -> 保留并标低把握; 旧艺名按别名表认同一人."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import TYPE_CHECKING

import pytest

from amane.aggregate.actor_merge import ActorEntity
from amane.aggregate.models import AggregatedMetadata
from amane.crawlers.models import FilmActor, MediaMetadata
from amane.db.models import RULE_REASON_PREFIX, NfoReviewChoice, NfoReviewStatus
from amane.enums import MetadataField
from amane.handlers import ScrapePayload
from amane.handlers.conflict_rules import (
    NOTE_DROPPED,
    NOTE_NO_SITE_LIST,
    NOTE_PENDING,
    LegacyActorPolicy,
    RuleContext,
    screen_legacy_actors,
)
from amane.parsing import ContentType
from tests.handlers.test_legacy_nfo_import import _handler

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
async def test_site_list_without_the_name_drops_it() -> None:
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
    assert (await screen_legacy_actors(["旧艺名", "甲"], ["新艺名", "甲"], {"dmm": ["新艺名", "甲"]}, _ctx())).dropped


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
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    media_id = await _media(repo, tmp_path, ["演员甲", "那々未"])
    handler = _handler(repo, resource_store, ActorsCrawler(["演员甲"]), None)

    await handler.handle(_payload(media_id))

    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    assert meta.actors == ["演员甲"] and meta.field_sources["actors"] == "javdb"
    assert meta.raw["local_nfo"]["actors"][1]["name"] == "那々未"  # 第一层的旧 NFO 快照原样
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id)
    [row] = [r.review for r in rows if r.review.field is F.ACTORS]
    assert row.status is NfoReviewStatus.LLM and row.choice is NfoReviewChoice.ONLINE and row.confidence is None
    assert row.reason.startswith(RULE_REASON_PREFIX) and "那々未" in row.reason

    # 重刮 (带旧 NFO) 程序自己算出同一个结果.
    await handler.handle(_payload(media_id))
    again = await repo.get_metadata_by_number("ABC-123")
    assert again is not None and again.actors == ["演员甲"]


@pytest.mark.asyncio
async def test_judge_records_field_notes_for_each_case(repo: Repository, resource_store: ResourceStore) -> None:
    handler = _handler(repo, resource_store, ActorsCrawler([]), None)

    async def judge(nfo_names: list[str], online: list[str], site_actors: dict[str, list[str]]):
        nfo = MediaMetadata(number="ABC-123", actors=[FilmActor(name=n) for n in nfo_names])
        metadata = AggregatedMetadata(number="ABC-123", actors=[FilmActor(name=n) for n in online])
        site_raw = {
            site: {"number": "ABC-123", "actors": [{"name": n} for n in names]} for site, names in site_actors.items()
        }
        return await handler._judge_against_nfo("ABC-123", nfo, metadata, site_raw, None, 0.8)

    _, _, dropped = await judge(["甲", "那々未"], ["甲"], {"javbus": ["甲", "那々未"], "dmm": ["甲"]})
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
    ).dropped


@pytest.mark.asyncio
async def test_bracket_old_name_with_several_people() -> None:
    # 多人名单里括号旧名认同一人 (只有一个人时会被「一个都对不上不筛」挡掉, 测不出来).
    screen = await screen_legacy_actors(
        ["共同演员", "旧艺名", "路人甲"],
        ["共同演员", "新艺名（旧艺名）"],
        {"dmm": ["共同演员", "新艺名（旧艺名）"]},
        _ctx(),
    )
    assert screen.unsupported == {"路人甲": []} and screen.kept == ["共同演员", "旧艺名"]


@pytest.mark.asyncio
async def test_no_online_names_and_no_site_lists_are_separate_no_list_branches() -> None:
    # 合并名单为空 (站点快照里却有名单, 如全是男优): 不筛.
    assert (await screen_legacy_actors(["甲"], [], {"dmm": ["男优"]}, _ctx())).no_site_list
    # 有合并名单, 但各站快照都没有名单 (名单来自别处): 同样不筛.
    assert (await screen_legacy_actors(["甲"], ["乙"], {"dmm": [], "javbus": []}, _ctx())).no_site_list
