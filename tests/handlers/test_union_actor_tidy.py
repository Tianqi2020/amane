"""Q178 复审: 大模型判「并集」(UNION) 时, 最终名单也要过 女演员 / 同一人去重 / 「写过」筛选; 「写过」按原始写法数, 不经演员库换名.

实例来自开发库 16 部重刮: AP-604 (别名重复、无站写过)、PFES-050 / FSDSS-865 (同一人新旧艺名)、MIMK-196 / NIMA-020 (男演员)、
PRED-715 / STSK-076 / MIGD-636 / MKMP-649 (旧 NFO 文件本身就是那些名字, 不是被换名)、AP-718 (兜底站写过).
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import TYPE_CHECKING

import pytest

from amane.aggregate.actor_merge import ActorEntity
from amane.aggregate.reconcile import FieldComparison, Verdict
from amane.aggregate.rescue import written_raw
from amane.crawlers.models import MediaMetadata
from amane.db.models import NfoReviewChoice, NfoReviewStatus
from amane.enums import ActorGender, MetadataField
from amane.handlers.conflict_rules import (
    LegacyActorPolicy,
    RuleContext,
    screen_legacy_actors,
    tidy_actor_decision,
)
from amane.handlers.legacy_nfo import DROPPED_ACTORS_KEY, effective_nfo_value
from amane.llm.adjudicator import Choice, Ruling
from tests.handlers.test_legacy_nfo_import import FakeAdjudicator, _handler
from tests.handlers.test_legacy_only_actors import NFO_TEMPLATE, _actor_state, _media, _payload

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.media import ResourceStore

F = MetadataField
UNION = Ruling(choice=Choice.UNION, confidence=0.9, reason="合并")


def _ctx(
    table: Mapping[str, Collection[int]] | None = None,
    males: Collection[str] = (),
    links: Mapping[tuple[str, str], str] | None = None,
) -> RuleContext:
    """名字 -> 演员库实体 id (展示名与别名命中的 id 合并); ``males`` 是有男性证据的名字."""
    ids = {k: frozenset(v) for k, v in (table or {}).items()}

    async def lookup(names: Collection[str]) -> Mapping[str, ActorEntity]:
        return {n: ActorEntity(ids=ids[n]) for n in names if n in ids}

    async def male(names: Sequence[str]) -> Collection[str]:
        return [n for n in names if n in males]

    async def strong(pairs: Sequence[tuple[str, str]]) -> Mapping[tuple[str, str], str]:
        return {pair: links[pair] for pair in pairs if links and pair in links}

    return RuleContext(actor_identity=lookup, actor_males=male, actor_links=strong)


def _conflict(nfo: list[str], online: list[str]) -> FieldComparison:
    return FieldComparison(F.ACTORS, Verdict.CONFLICT, nfo, online)


async def _tidy(nfo, online, sites, ctx, ruling=UNION, **kw):
    return await tidy_actor_decision(
        _conflict(nfo, online), ruling, ctx, sites, min_confidence=0.5, policy=LegacyActorPolicy.PENDING, **kw
    )


# --- H1: 并集带入的人 ---


@pytest.mark.asyncio
async def test_union_drops_a_second_spelling_of_the_same_person() -> None:
    """AP-604: 旧 NFO 的 斎藤ミオリ 与网上的 皆瀬杏樹 在演员库里是同一人 (互为别名), 并集只留网上的写法; 小川桃果 与 月島花 同理."""
    ctx = _ctx({"斎藤ミオリ": {756, 760}, "皆瀬杏樹": {756}, "小川桃果": {758, 790}, "月島花": {790}})
    nfo = ["小川桃果", "真白ここ", "斎藤ミオリ", "観月やよい"]
    online = ["真白ここ", "皆瀬杏樹", "観月やよい", "月島花"]
    sites = {"javlibrary": online, "javbus": ["小川桃果", "真白ここ", "皆瀬杏樹", "観月やよい"]}
    tidy = await _tidy(nfo, online, sites, ctx)
    # 只有别名表认作同一人 (没有 provider_ids / 身份核对 / 括号旧名的强证据): 名单里只写网上的写法, 两人都记疑似重复.
    assert tidy.removed == ["小川桃果", "斎藤ミオリ"] and tidy.ruling is None and tidy.screen is None
    assert tidy.suspects == {"小川桃果": "月島花", "斎藤ミオリ": "皆瀬杏樹"} and not tidy.merged


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("nfo_name", "online_name", "ids"),
    [
        ("有栖るる", "るるちゃ。", {"有栖るる": {350}, "るるちゃ。": {229, 350}}),  # PFES-050
        ("善場まみ", "茉城まみ", {"善場まみ": {632, 633}, "茉城まみ": {632, 633}}),  # FSDSS-865
        ("みひな", "永井みひな", {"みひな": {27}, "永井みひな": {27}}),  # STSK-078 (同一实体)
    ],
)
async def test_union_keeps_one_spelling_for_old_and_new_stage_names(nfo_name, online_name, ids) -> None:
    tidy = await _tidy([nfo_name], [online_name], {"dmm": [online_name]}, _ctx(ids))
    assert tidy.removed == [nfo_name]


@pytest.mark.asyncio
async def test_union_keeps_a_different_person_written_by_two_site_groups() -> None:
    """不是同一人、又有两个站点组写过的旧 NFO 演员照常并进来 (去重只去同一人, 筛选只拦没人写过的)."""
    sites = {"javbus": ["甲", "丙"], "javdb": ["丙"]}
    tidy = await _tidy(["丙"], ["甲"], sites, _ctx({"甲": {1}, "丙": {2}}))
    assert tidy.empty


# --- UNION 去重分两级: 强证据直接去重, 只靠别名表的记待审 ---


@pytest.mark.asyncio
async def test_alias_table_alone_is_not_strong_evidence_the_name_goes_to_review() -> None:
    """别名表把 A 挂在 B 名下、两人 provider_ids 不同 (没有强证据): 最终名单先只写网上的 B, 但 A 不能无声消失 -> 记成疑似重复."""
    ctx = _ctx({"斎藤ミオリ": {756, 760}, "皆瀬杏樹": {756}})  # 没有 links = 没有 provider_ids 相同 / 身份核对的证据
    tidy = await _tidy(["斎藤ミオリ", "真白ここ"], ["皆瀬杏樹", "真白ここ"], {"dmm": ["皆瀬杏樹", "真白ここ"]}, ctx)
    assert tidy.removed == ["斎藤ミオリ"] and tidy.suspects == {"斎藤ミオリ": "皆瀬杏樹"} and not tidy.merged


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["provider_id", "identity_record"])
async def test_same_provider_id_or_accepted_identity_record_dedupes_directly(kind: str) -> None:
    ctx = _ctx({"善場まみ": {633, 632}, "茉城まみ": {632, 633}}, links={("善場まみ", "茉城まみ"): kind})
    tidy = await _tidy(["善場まみ"], ["茉城まみ"], {"dmm": ["茉城まみ"]}, ctx)
    assert tidy.removed == ["善場まみ"] and tidy.merged == {"善場まみ": ("茉城まみ", kind)} and not tidy.suspects


@pytest.mark.asyncio
async def test_bracket_old_name_written_by_a_site_dedupes_directly() -> None:
    """站点写了「B（A）」: 站点自己说的同一人, 即使别名表是空的也直接去重."""
    ctx = _ctx({"善場まみ": {1}, "茉城まみ": {1}})  # 同一实体只是别名表; 强证据只来自括号
    sites = {"dmm": ["善場まみ（茉城まみ）"], "javbus": ["茉城まみ"]}
    tidy = await _tidy(["善場まみ"], ["茉城まみ"], sites, ctx)
    assert tidy.merged == {"善場まみ": ("茉城まみ", "bracket")} and not tidy.suspects


@pytest.mark.asyncio
async def test_suspect_pairs_are_dropped_from_the_value_but_reach_the_costar_review(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """经 ScrapeHandler: 只靠别名表认作同一人的旧 NFO 演员, 名单里只有网上写法, 共演表里多一条待审 duplicate_suspect."""
    await _make_actor(repo, "新艺名", ActorGender.FEMALE, aliases=["旧艺名"])
    video = tmp_path / "ABC-123" / "ABC-123.mp4"
    video.parent.mkdir()
    video.write_bytes(b"")
    names = ["共同演员", "旧艺名"]
    (video.parent / "ABC-123.nfo").write_text(
        NFO_TEMPLATE.format(actors="".join(f"<actor><name>{n}</name></actor>" for n in names)), encoding="utf-8"
    )
    media = await repo.create_media_file(library_id=1, path=str(video))
    assert media.id is not None
    handler = _handler(repo, resource_store, _Crawler(["共同演员", "新艺名", "另一人"]), FakeAdjudicator(Choice.UNION))
    await handler.handle(_payload(media.id))
    meta, row = await _actor_state(repo)
    assert meta.actors == ["共同演员", "新艺名", "另一人"] and row is not None and meta.id is not None
    suspects = [r for r in await repo.list_costar_records(meta.id) if r.reason == "duplicate_suspect"]
    assert [(r.name, r.status.value) for r in suspects] == [("旧艺名", "pending")]
    assert row.evidence["_legacy_actors_duplicate_suspect"] == ["旧艺名 ≈ 新艺名"]


@pytest.mark.asyncio
async def test_actor_strong_links_reads_provider_ids_and_accepted_records_but_not_alias_tables(
    repo: Repository,
) -> None:
    from amane.db.models import ActorIdentityRecord

    for name in ("甲", "乙", "丙", "丁", "戊"):
        await repo.upsert_metadata(f"X-{ord(name) % 1000:03d}", actors=[name])
    actors = {n: (await repo.lookup_actors_by_name(n))[0] for n in ("甲", "乙", "丙", "丁", "戊")}
    # 甲 / 乙: provider_ids 相同的重复实体; 丙 挂在 丁 的别名里 (没有别的证据); 戊 的 javdb 结果身份核对通过, 里面有别名 己
    actors["甲"].provider_ids = {"javdb": "k1"}
    actors["乙"].provider_ids = {"javdb": "k1"}
    actors["丙"].provider_ids = {"javdb": "k2"}
    actors["丁"].provider_ids = {"javdb": "k3"}
    for a in actors.values():
        await repo.save_actor(a)
    await repo.save_actor(actors["丁"], aliases=["丙"])
    async with repo._write_session() as session:
        session.add(
            ActorIdentityRecord(
                actor_id=actors["戊"].id or 0,
                site="javdb",
                evidence="confirmed",
                status="accepted",
                detail={},
            )
        )
        await session.commit()
    actors["戊"].raw = {"javdb": {"name": "戊", "aliases": ["己"], "fetched_at": "2026-12-01T00:00:00"}}
    await repo.save_actor(actors["戊"])
    links = await repo.actor_strong_links([("甲", "乙"), ("丙", "丁"), ("戊", "己")])
    assert links.get(("甲", "乙")) == "provider_id"
    assert ("丙", "丁") not in links  # 只有别名表: 不是强证据
    assert links.get(("戊", "己")) == "identity_record"  # 身份核对通过的 javdb 结果里记着 己


@pytest.mark.asyncio
async def test_union_drops_male_actors() -> None:
    """MIMK-196: 輝大 (演员库标男, 大模型理由里也说很可能是男优) 不进名单; NIMA-020 的 ニック 同理."""
    tidy = await _tidy(["輝大"], ["都月るいさ"], {"javlibrary": ["都月るいさ"]}, _ctx(males={"輝大"}))
    assert tidy.removed == ["輝大"] and tidy.males == ["輝大"] and tidy.ruling is None and tidy.screen is None


@pytest.mark.asyncio
async def test_union_sends_a_name_nobody_wrote_to_review_even_when_lists_do_not_overlap() -> None:
    """NIMA-020: 旧 NFO [松本ケン, ニック] 与网上 [弥生みづき] 完全没有交集 (原筛选此时不筛, 留给身份核对), 大模型判并集后:
    男演员去掉, 没有任何站写过的 松本ケン 转待审 (期间沿用旧 NFO, 不放进并集)."""
    sites = {"javlibrary": ["弥生みづき"], "avwiki": ["弥生みづき"]}
    tidy = await _tidy(["松本ケン", "ニック"], ["弥生みづき"], sites, _ctx(males={"ニック"}))
    assert tidy.removed == ["ニック"]
    assert tidy.ruling is not None and tidy.ruling.choice is Choice.UNDECIDED and tidy.ruling.rule
    assert tidy.screen is not None and tidy.screen.pending and list(tidy.screen.unsupported) == ["松本ケン"]
    assert tidy.screen.original == ["松本ケン", "ニック"]


@pytest.mark.asyncio
async def test_union_nobody_wrote_with_drop_policy_removes_the_name() -> None:
    tidy = await tidy_actor_decision(
        _conflict(["甲", "无人写"], ["甲", "乙"]),
        UNION,
        _ctx({"甲": {1}}),
        {"dmm": ["甲", "乙"], "javbus": ["甲", "乙"]},
        min_confidence=0.5,
        policy=LegacyActorPolicy.DROP,
    )
    # 甲 与网上写法相同, 并集本来只留一份; 无人写 没过筛选, 去掉策略下一并去掉.
    assert tidy.removed == ["无人写"] and tidy.ruling is None


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", [Choice.ONLINE, Choice.MAJORITY])
async def test_online_and_majority_choices_need_no_tidy(choice: Choice) -> None:
    ruling = Ruling(choice=choice, confidence=0.9, reason="")
    assert (await _tidy(["輝大"], ["甲"], {"dmm": ["甲"]}, _ctx(males={"輝大"}), ruling)).empty


@pytest.mark.asyncio
async def test_nfo_choice_still_leaves_out_males_and_falls_back_to_online_when_nothing_is_left() -> None:
    nfo = Ruling(choice=Choice.NFO, confidence=0.9, reason="")
    tidy = await _tidy(["甲", "男"], ["甲", "乙"], {"dmm": ["甲"]}, _ctx(males={"男"}), nfo)
    assert tidy.removed == ["男"] and tidy.ruling is None
    only_male = await _tidy(["男"], ["乙"], {"dmm": ["乙"]}, _ctx(males={"男"}), nfo)
    assert only_male.ruling is not None and only_male.ruling.choice is Choice.ONLINE


@pytest.mark.asyncio
async def test_raw_gender_labels_count_without_the_library() -> None:
    """演员库没有这个人时, 站点快照标的性别也算 (``RuleContext.raw_genders``)."""
    ctx = RuleContext(raw_genders={"輝大": ActorGender.MALE})
    assert (await _tidy(["輝大"], ["甲"], {"dmm": ["甲"]}, ctx)).males == ["輝大"]


# --- H2: 「写过」按原始写法 ---


@pytest.mark.asyncio
async def test_old_nfo_names_are_judged_by_their_own_spelling_not_the_library_display_name() -> None:
    """PRED-715 / MIGD-636 / MKMP-649 / STSK-076: 旧 NFO 文件里本来就是 久留木玲 / 元木小夜 / 三喜本のぞみ / 乙葉つむぎ;
    站点写的是别的人或别的写法. 判定只看旧 NFO 与站点的原始写法, 演员库把某个站点的名字挂成别人的别名, 也不能让没人写过的名字过关."""
    nfo = ["星宮一花", "木下ひまり", "久留木玲"]
    online = ["星宮一花", "木下ひまり", "森日向子"]
    sites = {"dmm": online, "javbus": online, "javlibrary": online}
    ctx = _ctx({"久留木玲": {456}, "森日向子": {213}, "星宮一花": {152}, "木下ひまり": {5}})  # 两个不同的实体
    screen = await screen_legacy_actors(nfo, online, sites, ctx)
    assert list(screen.unsupported) == ["久留木玲"] and screen.written_notes == {"久留木玲": "没有任何站写过"}
    # 站点把写法挂成了别人的别名也一样: 乙葉つむぎ 只有 javdb 一个站点组按原样写过.
    screen = await screen_legacy_actors(
        ["宮沢ちはる", "乙葉つむぎ"],
        ["宮沢ちはる", "角名つむぎ"],
        {"javlibrary": ["宮沢ちはる", "角名つむぎ"], "javdb": ["宮沢ちはる", "乙葉つむぎ"]},
        _ctx({"乙葉つむぎ": {801}, "角名つむぎ": {801}, "宮沢ちはる": {70}}),
    )
    assert screen.kept == ["宮沢ちはる", "乙葉つむぎ"]  # 演员库把两个写法认作同一人: 照旧受保护
    bare = await screen_legacy_actors(
        ["宮沢ちはる", "乙葉つむぎ"],
        ["宮沢ちはる", "角名つむぎ"],
        {"javlibrary": ["宮沢ちはる", "角名つむぎ"], "javdb": ["宮沢ちはる", "乙葉つむぎ"]},
        _ctx({"宮沢ちはる": {70}}),
    )
    assert bare.written_notes == {"乙葉つむぎ": "只有一个站点组写过（javdb）"}


@pytest.mark.asyncio
async def test_a_name_written_by_two_groups_in_its_original_spelling_is_protected_whatever_the_library_says() -> None:
    nfo, online = ["甲", "久留木玲"], ["甲", "森日向子"]
    sites = {"dmm": ["甲", "久留木玲"], "javbus": ["甲", "久留木玲"]}
    ctx = _ctx({"久留木玲": {456}, "森日向子": {456, 213}})  # 库里把它认成别人 (认人错了) 也不影响原始写法的计数
    screen = await screen_legacy_actors(nfo, online, sites, ctx)
    assert not screen.unsupported


@pytest.mark.asyncio
async def test_rescue_site_original_list_counts_as_written() -> None:
    """AP-718: 兜底站 (avbase) 没被采用, 它的快照在证据里被削掉; 但它写过 森沢かな 是事实, 说明里不能写「没有任何站写过」."""
    raw = {
        "javlibrary": {"actors": [{"name": "饭冈加奈子"}, {"name": "橘メアリー"}]},
        "avbase": {"actors": [{"name": "森沢かな"}, {"name": "橘メアリー"}]},
        "local_nfo": {"actors": [{"name": "森沢かな"}]},
        "dmm": {"actors": [{"name": "別部"}], "_identity": {"state": "excluded"}},
    }
    written = written_raw(raw)
    assert set(written) == {"javlibrary", "avbase"}
    lists = {k: [a["name"] for a in v["actors"]] for k, v in written.items()}
    nfo, online = ["森沢かな", "橘メアリー"], ["饭冈加奈子", "橘メアリー"]
    plain = await screen_legacy_actors(nfo, online, {"javlibrary": lists["javlibrary"]}, _ctx())
    assert plain.written_notes == {"森沢かな": "没有任何站写过"}
    full = await screen_legacy_actors(nfo, online, {"javlibrary": lists["javlibrary"]}, _ctx(), written_lists=lists)
    assert full.written_notes == {"森沢かな": "只有一个站点组写过（avbase）"}


# --- 经 ScrapeHandler: 大模型判并集 ---


class _Crawler:
    def __init__(self, actors: list[str]) -> None:
        self._actors = actors

    async def fetch(self, query, options=None) -> MediaMetadata | None:
        return MediaMetadata.model_validate(
            {"number": "ABC-123", "title": "日本語タイトル", "studio": "片商", "actors": self._actors, "runtime": 120}
        )


async def _make_actor(repo: Repository, name: str, gender: ActorGender, aliases: Sequence[str] = ()) -> None:
    await repo.upsert_metadata(f"X-{abs(hash(name)) % 1000:03d}", actors=[name])
    actor = (await repo.lookup_actors_by_name(name))[0]
    actor.gender = gender
    await repo.save_actor(actor, aliases=list(aliases))


@pytest.mark.asyncio
async def test_pipeline_union_leaves_out_the_male_and_the_second_spelling(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """大模型判并集: 演员库标男的 男優 与 旧写法 (网上写法的别名) 都不进最终名单; 判定行存完整旧 NFO 名单, 去掉的人记在证据里;
    重刮 (带文件) 与普通刮削程序自己算出同一个结果."""
    await _make_actor(repo, "男優", ActorGender.MALE)
    await _make_actor(repo, "新艺名", ActorGender.FEMALE, aliases=["旧艺名"])
    video = tmp_path / "ABC-123" / "ABC-123.mp4"
    video.parent.mkdir()
    video.write_bytes(b"")
    names = ["共同演员", "旧艺名", "男優"]
    (video.parent / "ABC-123.nfo").write_text(
        NFO_TEMPLATE.format(actors="".join(f"<actor><name>{n}</name></actor>" for n in names)), encoding="utf-8"
    )
    media = await repo.create_media_file(library_id=1, path=str(video))
    assert media.id is not None
    # 站点名单里写了 旧艺名 的站点组不足两个, 它仍是「旧 NFO 独有」; 但它是 新艺名 的别名, 认作同一人 -> 原筛选放行, 交给大模型.
    handler = _handler(repo, resource_store, _Crawler(["共同演员", "新艺名", "另一人"]), FakeAdjudicator(Choice.UNION))
    results = []
    for step in ("file", "plain", "file"):
        from tests.handlers.test_nfo_snapshot_scrape import _plain

        await handler.handle(_payload(media.id) if step == "file" else _plain())
        meta, row = await _actor_state(repo)
        assert row is not None
        results.append((meta.actors, row.status, row.choice, row.evidence.get(DROPPED_ACTORS_KEY)))
    assert results[0][0] == ["共同演员", "新艺名", "另一人"]
    assert results[0][1:3] == (NfoReviewStatus.LLM, NfoReviewChoice.UNION)
    assert sorted(results[0][3] or []) == ["旧艺名", "男優"]
    assert len({str(r) for r in results}) == 1
    assert row is not None and row.nfo_value == names
    assert effective_nfo_value(row) == ["共同演员"]


@pytest.mark.asyncio
async def test_pipeline_union_with_a_name_nobody_wrote_waits_for_review(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """与兜底规则同一语义: 并进来的旧 NFO 独有演员没过「写过」筛选, 名单沿用旧 NFO、转待审, 不是并集."""
    media_id = await _media(repo, tmp_path, ["丙", "无人写"])
    handler = _handler(repo, resource_store, _Crawler(["甲", "乙"]), FakeAdjudicator(Choice.UNION))
    await handler.handle(_payload(media_id))
    meta, row = await _actor_state(repo)
    assert row is not None and row.status is NfoReviewStatus.PENDING
    assert meta.actors == ["丙", "无人写"]


@pytest.mark.asyncio
async def test_review_retry_applies_the_same_tidy(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """审核页重试重建比对时也先去掉男演员 (与刮削同一套): 旧 NFO [甲, 男優] 对网上 [甲] -> 去掉男優后两边一致, 取网上的 (并集也不带男優)."""
    from amane.handlers.review_retry import ReviewRetryService, _Sink

    media_id = await _media(repo, tmp_path, ["甲", "男優"])
    await _handler(repo, resource_store, _Crawler(["甲", "乙"]), None).handle(_payload(media_id))
    meta, row = await _actor_state(repo)
    assert row is not None and meta.id is not None
    await _make_actor(repo, "男優", ActorGender.MALE)
    asked = FakeAdjudicator(Choice.UNION)
    service = ReviewRetryService(repo, lambda: asked, lambda: 0.5)
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id)
    await service._retry_fields(asked, meta.id, [r.review for r in rows if r.review.field is F.ACTORS], _Sink(), [])
    after, after_row = await _actor_state(repo)
    assert after_row is not None and after.actors == ["甲", "乙"]
