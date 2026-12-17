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
from amane.handlers.scrape import ScrapeHandler
from amane.llm.adjudicator import Choice, Ruling
from tests.handlers.test_legacy_nfo_import import FakeAdjudicator, _handler
from tests.handlers.test_legacy_only_actors import NFO_TEMPLATE, _actor_state, _media, _payload
from tests.handlers.test_nfo_snapshot_scrape import _plain

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.models import CostarRecord
    from amane.db.repository import Repository
    from amane.media import ResourceStore

F = MetadataField


@pytest.fixture(autouse=True)
def _pending_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    """本文件测的是「转待审」这条路 (``PENDING`` 策略); 默认策略 12-16 起是去掉, 去掉的路径见 test_legacy_only_actors."""
    monkeypatch.setattr("amane.handlers.conflict_rules.LEGACY_ONLY_ACTOR_POLICY", LegacyActorPolicy.PENDING)


@pytest.fixture(autouse=True)
def _without_online_only_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    """用户 12-17 起演员冲突只看网上来源 (``actor_online``): 网上有名单, 或整理后为空 (只有占位名 / 男演员) 时都按网上定, 大模型不再选并集 / 保留 NFO,
    网上一侧什么都没有时是 NFO_ONLY (不进冲突). 本文件测的是收口 (``tidy_actor_decision``) 对并集 / 保留 NFO 裁决的处理 (函数仍在, 流水线里只有
    绕过那条规则才走到), 所以这里的流水线测试关掉它, 保留这条路径的覆盖; 新规则下三条路径 (刮削 / 重试 / 重审) 的一致性见 ``test_actors_online_only.py``."""

    async def off(*args, **kwargs):
        return None

    monkeypatch.setattr("amane.handlers.scrape.online_only_decision", off)
    monkeypatch.setattr("amane.handlers.review_retry.online_only_decision", off)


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


async def _seed_legacy_suspect(repo: Repository, metadata_id: int) -> CostarRecord:
    """刮削不再产生 ``duplicate_suspect`` 共演待审; 用户在旧版本里已经有的这类行直接写一条, 验证采纳 / 撤回对存量行仍然有效 (重审会撤回, 见 test_costar_unmask)."""
    existing = [
        {
            "name": r.name,
            "status": r.status.value,
            "reason": r.reason,
            "sources": r.sources,
            "groups": r.groups,
            "written": r.written,
        }
        for r in await repo.list_costar_records(metadata_id)
    ]
    await repo.replace_costar_records(
        metadata_id,
        [
            *existing,
            {
                "name": "旧艺名",
                "status": "pending",
                "reason": "duplicate_suspect",
                "sources": ["local_nfo"],
                "groups": [],
                "written": {"local_nfo": "旧艺名", "_duplicate_of": "新艺名"},
            },
        ],
    )
    return next(r for r in await repo.list_costar_records(metadata_id) if r.reason == "duplicate_suspect")


@pytest.mark.asyncio
async def test_suspect_pairs_are_dropped_from_the_value_but_reach_the_costar_review(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, no_superset_rule: None
) -> None:
    """经 ScrapeHandler: 只靠别名表认作同一人的旧 NFO 演员, 名单里只有网上写法, 共演表里不再记待审 duplicate_suspect (证据里仍留痕)."""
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
    # Q207 同批: 旧 NFO 不是可靠来源, 疑似同一人的旧 NFO 演员不再进共演待审 (只在裁决记录的证据里留痕)
    suspects = [r for r in await repo.list_costar_records(meta.id) if r.reason == "duplicate_suspect"]
    assert suspects == []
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
    actors["甲"].provider_ids = {"javdb": "k1", "avbase": "a1"}
    actors["乙"].provider_ids = {"javdb": "k1", "avbase": "a1"}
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
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, no_superset_rule: None
) -> None:
    """大模型判并集: 演员库标男的 男優 与 旧写法 (网上写法的别名) 都不进最终名单; 判定行存完整旧 NFO 名单, 去掉的人记在证据里;
    重刮 (带文件) 与普通刮削程序自己算出同一个结果."""
    await _make_actor(repo, "男優甲", ActorGender.MALE)
    await _make_actor(repo, "新艺名", ActorGender.FEMALE, aliases=["旧艺名"])
    video = tmp_path / "ABC-123" / "ABC-123.mp4"
    video.parent.mkdir()
    video.write_bytes(b"")
    names = ["共同演员", "旧艺名", "男優甲"]
    (video.parent / "ABC-123.nfo").write_text(
        NFO_TEMPLATE.format(actors="".join(f"<actor><name>{n}</name></actor>" for n in names)), encoding="utf-8"
    )
    media = await repo.create_media_file(library_id=1, path=str(video))
    assert media.id is not None
    # 站点名单里写了 旧艺名 的站点组不足两个, 它仍是「旧 NFO 独有」; 但它是 新艺名 的别名, 认作同一人 -> 原筛选放行, 交给大模型.
    handler = _handler(repo, resource_store, _Crawler(["共同演员", "新艺名", "另一人"]), FakeAdjudicator(Choice.UNION))
    results = []
    for step in ("file", "plain", "file"):
        await handler.handle(_payload(media.id) if step == "file" else _plain())
        meta, row = await _actor_state(repo)
        assert row is not None
        results.append((meta.actors, row.status, row.choice, row.evidence.get(DROPPED_ACTORS_KEY)))
    assert results[0][0] == ["共同演员", "新艺名", "另一人"]
    assert results[0][1:3] == (NfoReviewStatus.LLM, NfoReviewChoice.UNION)
    assert sorted(results[0][3] or []) == ["旧艺名", "男優甲"]
    assert len({str(r) for r in results}) == 1
    assert row is not None and row.nfo_value == names
    assert effective_nfo_value(row) == ["共同演员"]


@pytest.mark.asyncio
async def test_pipeline_rule_1b_still_records_the_removed_male_and_old_spelling(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """规则 1b 开着: 旧 NFO 去掉男演员与旧写法后被网上完整包含 -> 直接采用网上 (不问大模型), 证据里仍记下被去掉的人,
    判定行存完整旧 NFO 名单; 带文件重刮与普通刮削结果一致."""
    await _make_actor(repo, "男優甲", ActorGender.MALE)
    await _make_actor(repo, "新艺名", ActorGender.FEMALE, aliases=["旧艺名"])
    video = tmp_path / "ABC-123" / "ABC-123.mp4"
    video.parent.mkdir()
    video.write_bytes(b"")
    names = ["共同演员", "旧艺名", "男優甲"]
    (video.parent / "ABC-123.nfo").write_text(
        NFO_TEMPLATE.format(actors="".join(f"<actor><name>{n}</name></actor>" for n in names)), encoding="utf-8"
    )
    media = await repo.create_media_file(library_id=1, path=str(video))
    assert media.id is not None
    asked = FakeAdjudicator(Choice.UNION)
    handler = _handler(repo, resource_store, _Crawler(["共同演员", "新艺名", "另一人"]), asked)
    results = []
    for step in ("file", "plain", "file"):
        await handler.handle(_payload(media.id) if step == "file" else _plain())
        meta, row = await _actor_state(repo)
        assert row is not None
        results.append((meta.actors, row.status, row.choice, row.evidence.get(DROPPED_ACTORS_KEY)))
    assert F.ACTORS not in [f for call in asked.calls for f in call]  # 没问大模型
    assert results[0][0] == ["共同演员", "新艺名", "另一人"]
    assert results[0][1:3] == (NfoReviewStatus.LLM, NfoReviewChoice.ONLINE)
    assert results[0][3] == ["男優甲"]  # 去掉的男演员留痕
    assert row is not None and "旧艺名 = 新艺名" in row.reason  # 旧写法与网上写法是同一人, 留在理由里
    assert len({str(r) for r in results}) == 1
    assert row.nfo_value == names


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

    media_id = await _media(repo, tmp_path, ["甲", "男優甲"])
    await _handler(repo, resource_store, _Crawler(["甲", "乙"]), None).handle(_payload(media_id))
    meta, row = await _actor_state(repo)
    assert row is not None and meta.id is not None
    await _make_actor(repo, "男優甲", ActorGender.MALE)
    asked = FakeAdjudicator(Choice.UNION)
    service = ReviewRetryService(repo, lambda: asked, lambda: 0.5)
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id)
    await service._retry_fields(asked, meta.id, [r.review for r in rows if r.review.field is F.ACTORS], _Sink(), [])
    after, after_row = await _actor_state(repo)
    assert after_row is not None and after.actors == ["甲", "乙"]


# --- M1: provider_ids 当强证据的口径 ---

REAL_IDS = {  # 开发库实例 (演员实体 id -> provider_ids)
    12: {"minnano": "https://www.minnano-av.com/actress747858.html", "avbase": "3424"},
    595: {
        "minnano": "https://www.minnano-av.com/actress709271.html",
        "wikidata": "Q139589265",
        "tmdb": "3782140",
        "avbase": "3424",
    },
    756: {
        "minnano": "https://www.minnano-av.com/actress705602.html",
        "wikidata": "Q55525669",
        "imdb": "nm10317310",
        "tmdb": "3656208",
        "fanza": "1045823",
        "avbase": "859",
    },
    760: {
        "minnano": "https://www.minnano-av.com/actress705602.html",
        "wikidata": "Q139624245",
        "fanza": "1063843",
        "avbase": "859",
    },
    516: {"minnano": "https://www.minnano-av.com/actress831340.html", "avbase": "70552"},
    769: {
        "minnano": "https://www.minnano-av.com/actress831340.html",
        "wikidata": "Q22127989",
        "fanza": "1024647",
        "avbase": "68140",
    },
}


@pytest.mark.parametrize(
    ("a", "b", "strong"),
    [
        ({"javdb": "1", "avbase": "2"}, {"javdb": "1", "avbase": "3"}, False),  # 一站相同、另一站矛盾 -> 疑似
        ({"javdb": "1"}, {"javdb": "1"}, False),  # 只有一站相同 -> 疑似
        ({"javdb": "1"}, {"javdb": "1", "avbase": "3"}, False),  # 只有一站相同, 另一站只一方有 -> 疑似
        ({"javdb": "1", "avbase": "2"}, {"javdb": "1", "avbase": "2"}, True),  # 两站相同、没有矛盾 -> 强证据
        (
            {"javdb": "1", "avbase": "2", "minnano": "m"},
            {"javdb": "1", "avbase": "2"},
            True,
        ),  # 多出的站只一方有: 不算矛盾
        ({"gfriends": "甲", "javdb": "1"}, {"gfriends": "甲", "javdb": "1"}, False),  # 名字当 id 的站不算独立站
        ({"javdb": "1", "avbase": "2"}, {"javdb": "1", "avbase": "2", "gfriends": "x"}, True),
        ({}, {}, False),
        (REAL_IDS[12], REAL_IDS[595], False),  # 共用 avbase 3424, minnano 不同
        (REAL_IDS[756], REAL_IDS[760], False),  # 共用 minnano + avbase, wikidata / fanza 不同
        (REAL_IDS[516], REAL_IDS[769], False),  # 共用 minnano, avbase 不同
    ],
)
def test_provider_ids_are_strong_only_with_two_agreeing_sites_and_no_contradiction(a, b, strong: bool) -> None:
    from amane.db.repos.costars import provider_ids_same_person

    assert provider_ids_same_person(a, b) is strong
    assert provider_ids_same_person(b, a) is strong


@pytest.mark.asyncio
async def test_actor_strong_links_downgrades_one_site_or_contradicted_provider_ids(repo: Repository) -> None:
    names = ["子", "丑", "寅", "卯", "辰", "巳"]
    for i, name in enumerate(names):
        await repo.upsert_metadata(f"Y-{i:03d}", actors=[name])
    actors = {n: (await repo.lookup_actors_by_name(n))[0] for n in names}
    actors["子"].provider_ids = {"javdb": "k1", "avbase": "a1"}
    actors["丑"].provider_ids = {"javdb": "k1", "avbase": "a2"}  # 一站相同、一站矛盾
    actors["寅"].provider_ids = {"javdb": "k5"}
    actors["卯"].provider_ids = {"javdb": "k5"}  # 只有一站相同
    actors["辰"].provider_ids = {"javdb": "k6", "avbase": "a6"}
    actors["巳"].provider_ids = {"javdb": "k6", "avbase": "a6"}  # 两站相同、没有矛盾
    for a in actors.values():
        await repo.save_actor(a)
    links = await repo.actor_strong_links([("子", "丑"), ("寅", "卯"), ("辰", "巳")])
    assert links == {("辰", "巳"): "provider_id"}


# --- H1: 用户采纳的疑似重复要补进名单 ---


def _write_nfo(tmp_path: Path, names: Sequence[str]) -> Path:
    video = tmp_path / "ABC-123" / "ABC-123.mp4"
    video.parent.mkdir(exist_ok=True)
    video.write_bytes(b"")
    (video.parent / "ABC-123.nfo").write_text(
        NFO_TEMPLATE.format(actors="".join(f"<actor><name>{n}</name></actor>" for n in names)), encoding="utf-8"
    )
    return video


@pytest.mark.asyncio
async def test_tidy_puts_adopted_names_into_the_list_instead_of_dedupe_or_screen() -> None:
    """采纳 = 他是另一个人: 即使别名表认作同一人 / 没有站写过, 也不去重、不过筛选、不记疑似."""
    ctx = _ctx({"旧艺名": {1}, "新艺名": {1}})
    sites = {"dmm": ["新艺名", "共同演员"]}
    plain = await _tidy(["共同演员", "旧艺名"], ["新艺名", "共同演员"], sites, ctx)
    assert plain.suspects == {"旧艺名": "新艺名"}
    adopted = await _tidy(["共同演员", "旧艺名"], ["新艺名", "共同演员"], sites, ctx, adopted=["旧艺名"])
    assert adopted.empty
    # 没有任何站写过的采纳者也直接并进来 (不转待审)
    nobody = await _tidy(["共同演员", "无人写"], ["新艺名", "共同演员"], sites, ctx, adopted=["无人写"])
    assert nobody.empty


@pytest.mark.asyncio
async def test_adopted_duplicate_suspect_survives_a_rescrape(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """刮 -> 采纳 -> 重刮: 名单里有旧艺名, 共演记录仍是采纳 (界面的「已补入」是真的)."""
    from amane.db.models import CostarStatus

    await _make_actor(repo, "旧艺名", ActorGender.FEMALE)  # 库里有两个实体 (重复实体): 写库时不会把旧艺名并成新艺名
    await _make_actor(repo, "新艺名", ActorGender.FEMALE, aliases=["旧艺名"])
    video = _write_nfo(tmp_path, ["共同演员", "旧艺名"])
    media = await repo.create_media_file(library_id=1, path=str(video))
    assert media.id is not None
    handler = _handler(repo, resource_store, _Crawler(["共同演员", "新艺名", "另一人"]), FakeAdjudicator(Choice.UNION))
    await handler.handle(_payload(media.id))
    meta, _ = await _actor_state(repo)
    assert meta.id is not None and "旧艺名" not in meta.actors
    record = await _seed_legacy_suspect(repo, meta.id)
    assert record.id is not None
    await repo.set_costar_decision(record.id, CostarStatus.ADOPTED)

    for payload in (_payload(media.id), _plain()):
        await handler.handle(payload)
        meta, row = await _actor_state(repo)
        assert meta.id is not None
        assert meta.actors == ["共同演员", "新艺名", "另一人", "旧艺名"]
        records = [r for r in await repo.list_costar_records(meta.id) if r.name == "旧艺名"]
        assert [(r.status, r.reason) for r in records] == [(CostarStatus.ADOPTED, "approved")]
        assert row is not None
        assert "_legacy_actors_duplicate_suspect" not in row.evidence


@pytest.mark.asyncio
async def test_revoked_duplicate_suspect_stays_out_of_the_list(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    from amane.db.models import CostarStatus

    await _make_actor(repo, "旧艺名", ActorGender.FEMALE)
    await _make_actor(repo, "新艺名", ActorGender.FEMALE, aliases=["旧艺名"])
    media = await repo.create_media_file(library_id=1, path=str(_write_nfo(tmp_path, ["共同演员", "旧艺名"])))
    assert media.id is not None
    handler = _handler(repo, resource_store, _Crawler(["共同演员", "新艺名", "另一人"]), FakeAdjudicator(Choice.UNION))
    await handler.handle(_payload(media.id))
    meta, _ = await _actor_state(repo)
    assert meta.id is not None
    record = await _seed_legacy_suspect(repo, meta.id)
    assert record.id is not None
    await repo.set_costar_decision(record.id, CostarStatus.REVOKED)
    await handler.handle(_payload(media.id))
    meta, _ = await _actor_state(repo)
    assert "旧艺名" not in meta.actors


# --- L: U15 转待审时名单退回为只去掉男演员 ---


@pytest.mark.asyncio
async def test_pending_screen_falls_back_to_the_old_list_minus_only_the_males() -> None:
    """并进来的人没过「写过」筛选转待审: 名单沿用旧 NFO, 只去掉男演员; 同一人的另一种写法 (疑似) 照旧留在里面, 不另记疑似."""
    ctx = _ctx({"旧艺名": {1}, "新艺名": {1}}, males={"男優甲"})
    tidy = await _tidy(["男優甲", "旧艺名", "无人写"], ["新艺名", "乙"], {"dmm": ["新艺名", "乙"]}, ctx)
    assert tidy.ruling is not None and tidy.ruling.choice is Choice.UNDECIDED
    assert tidy.removed == ["男優甲"] and tidy.males == ["男優甲"]
    assert not tidy.suspects and not tidy.merged


# --- M2: 刮削与审核页重试的结论、留痕一致 ---


async def _provider_pair(repo: Repository, old_ids: dict[str, str], new_ids: dict[str, str]) -> None:
    """库里有两个实体 旧艺名 / 新艺名 (新艺名的别名表里有旧艺名, 所以认作同一人), 各带 provider_ids."""
    await _make_actor(repo, "旧艺名", ActorGender.FEMALE)
    await _make_actor(repo, "新艺名", ActorGender.FEMALE, aliases=["旧艺名"])
    for name, ids in (("旧艺名", old_ids), ("新艺名", new_ids)):
        actor = next(a for a in await repo.lookup_actors_by_name(name) if a.name == name)
        actor.provider_ids = ids
        await repo.save_actor(actor)


STRONG = {"javdb": "1", "avbase": "2"}
SCENARIOS = {
    # 两个独立站 id 相同、没有矛盾: 强证据, 直接去重 (MERGED), 不记疑似
    "strong": {
        "nfo": ["共同演员", "旧艺名"],
        "online": ["共同演员", "新艺名", "另一人"],
        "ids": (STRONG, STRONG),
        "males": (),
        "expect": {
            "actors": ["共同演员", "新艺名", "另一人"],
            "status": NfoReviewStatus.LLM,
            "choice": NfoReviewChoice.UNION,
            "dropped": ["旧艺名"],
            "merged": ["旧艺名 = 新艺名 (provider_id)"],
            "suspect": None,
            "costars": [],
            "reason_has": "旧艺名 与网上名单是同一人 (强证据)",
        },
    },
    # 一站相同、另一站矛盾: 疑似, 只写网上写法, 记共演待审
    "weak": {
        "nfo": ["共同演员", "旧艺名"],
        "online": ["共同演员", "新艺名", "另一人"],
        "ids": (STRONG, {"javdb": "1", "avbase": "9"}),
        "males": (),
        "expect": {
            "actors": ["共同演员", "新艺名", "另一人"],
            "status": NfoReviewStatus.LLM,
            "choice": NfoReviewChoice.UNION,
            "dropped": ["旧艺名"],
            "merged": None,
            "suspect": ["旧艺名 ≈ 新艺名"],
            "costars": [],
            "reason_has": "旧艺名 疑似与网上名单是同一人",
        },
    },
    # 并进来的人没人写过: 转待审, 名单退回旧 NFO 去掉男演员 (U15)
    "screened": {
        "nfo": ["男優甲", "共同演员", "无人写"],
        "online": ["共同演员", "新艺名"],
        "ids": ({}, {}),
        "males": ("男優甲",),
        "expect": {
            "actors": ["共同演员", "无人写"],
            "status": NfoReviewStatus.PENDING,
            "choice": None,
            "dropped": ["男優甲"],
            "merged": None,
            "suspect": None,
            "costars": [],
            "written": ["无人写: 没有任何站写过"],
            "reason_has": "待人工确认",
        },
    },
    # 旧 NFO 的人一个都对不上网上名单: 比对前的筛选不动手, 大模型判并集后收口再筛一次 -> 转待审, 名单沿用旧 NFO
    "forced": {
        "nfo": ["丙", "无人写"],
        "online": ["甲", "乙"],
        "ids": ({}, {}),
        "males": (),
        "expect": {
            "actors": ["丙", "无人写"],
            "status": NfoReviewStatus.PENDING,
            "choice": None,
            "dropped": None,
            "merged": None,
            "suspect": None,
            "costars": [],
            "written": ["丙: 没有任何站写过", "无人写: 没有任何站写过"],
            "reason_has": "待人工确认",
        },
    },
}


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["scrape", "retry"])
@pytest.mark.parametrize("scenario", list(SCENARIOS))
async def test_scrape_and_review_retry_reach_the_same_actor_conclusion_and_evidence(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, scenario: str, path: str
) -> None:
    """同一个输入走刮削 (大模型判并集) 与走审核页重试 (先没判、再重试), 名单、判定行状态、证据、疑似共演记录都一样."""
    from amane.handlers.review_retry import ReviewRetryService, _Sink

    case = SCENARIOS[scenario]
    await _provider_pair(repo, *case["ids"])
    for name in case["males"]:
        await _make_actor(repo, name, ActorGender.MALE)
    media = await repo.create_media_file(library_id=1, path=str(_write_nfo(tmp_path, case["nfo"])))
    assert media.id is not None
    asked = FakeAdjudicator(Choice.UNION)
    if path == "scrape":
        await _handler(repo, resource_store, _Crawler(case["online"]), asked).handle(_payload(media.id))
    else:
        await _handler(repo, resource_store, _Crawler(case["online"]), None).handle(_payload(media.id))
        meta, row = await _actor_state(repo)
        assert row is not None and row.status is NfoReviewStatus.PENDING and meta.id is not None
        service = ReviewRetryService(repo, lambda: asked, lambda: 0.5)
        await service._retry_fields(asked, meta.id, [row], _Sink(), [])
    meta, row = await _actor_state(repo)
    assert row is not None and meta.id is not None
    got = {
        "actors": meta.actors,
        "status": row.status,
        "choice": row.choice,
        "dropped": row.evidence.get(DROPPED_ACTORS_KEY),
        "merged": row.evidence.get("_legacy_actors_merged"),
        "suspect": row.evidence.get("_legacy_actors_duplicate_suspect"),
        "costars": [r.name for r in await repo.list_costar_records(meta.id) if r.reason == "duplicate_suspect"],
        "written": row.evidence.get("_legacy_actors_written"),
    }
    expect = {"written": None, **case["expect"]}
    assert expect.pop("reason_has") in (row.reason or "")
    assert got == expect
    assert row.nfo_value == case["nfo"]


# --- 用户采纳的人在任何裁决下都进名单 ---


def test_adopted_extras_pick_nfo_names_missing_from_the_final_list_and_skip_males() -> None:
    from amane.handlers.conflict_rules import adopted_extras

    nfo = ["共同演员", "旧艺名", "男優甲", "没采纳"]
    extra, blocked = adopted_extras(["旧艺名", "男優甲"], nfo, ["男優甲"], ["共同演员", "新艺名"])
    assert (extra, blocked) == (["旧艺名"], ["男優甲"])
    # 已在最终名单里 (比对键相同) 的不重复补
    assert adopted_extras(["旧艺名"], nfo, [], ["旧艺名"]) == ([], [])


@pytest.mark.asyncio
# MAJORITY 不适用于演员字段 (``MAJORITY_FIELDS`` 不含它, apply_import 会报「没有候选」), 补进名单的逻辑与裁决无关, 只看取值之后的名单.
@pytest.mark.parametrize("choice", [Choice.ONLINE, Choice.NFO, Choice.UNION])
async def test_adopted_costar_is_in_the_list_whatever_the_ruling(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, choice: Choice
) -> None:
    """刮 (并集, 旧艺名被去重记疑似) -> 采纳 -> 换成别的裁决重刮: 名单里照样有旧艺名."""
    from amane.db.models import CostarStatus

    await _make_actor(repo, "旧艺名", ActorGender.FEMALE)
    await _make_actor(repo, "新艺名", ActorGender.FEMALE, aliases=["旧艺名"])
    media = await repo.create_media_file(library_id=1, path=str(_write_nfo(tmp_path, ["共同演员", "旧艺名"])))
    assert media.id is not None
    crawler = _Crawler(["共同演员", "新艺名", "另一人"])
    await _handler(repo, resource_store, crawler, FakeAdjudicator(Choice.UNION)).handle(_payload(media.id))
    meta, _ = await _actor_state(repo)
    assert meta.id is not None
    record = await _seed_legacy_suspect(repo, meta.id)
    assert record.id is not None
    await repo.set_costar_decision(record.id, CostarStatus.ADOPTED)
    await _handler(repo, resource_store, crawler, FakeAdjudicator(choice)).handle(_payload(media.id))
    meta, _ = await _actor_state(repo)
    assert "旧艺名" in meta.actors and ("新艺名" in meta.actors or choice is Choice.NFO)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["scrape", "retry"])
async def test_adopted_costar_with_male_evidence_is_not_added_and_says_why(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, path: str, no_superset_rule: None
) -> None:
    from amane.db.models import CostarRecord, CostarStatus
    from amane.handlers.review_retry import ReviewRetryService, _Sink

    await _make_actor(repo, "男優甲", ActorGender.MALE)
    media = await repo.create_media_file(library_id=1, path=str(_write_nfo(tmp_path, ["共同演员", "男優甲"])))
    assert media.id is not None
    crawler = _Crawler(["共同演员", "另一人"])
    first = FakeAdjudicator(Choice.ONLINE) if path == "scrape" else None
    await _handler(repo, resource_store, crawler, first).handle(_payload(media.id))
    meta, _ = await _actor_state(repo)
    assert meta.id is not None
    async with repo._write_session() as session:
        session.add(
            CostarRecord(
                metadata_id=meta.id,
                name="男優甲",
                status=CostarStatus.ADOPTED,
                reason="approved",
                sources=[],
                groups=[],
            )
        )
        await session.commit()
    if path == "scrape":
        await _handler(repo, resource_store, crawler, FakeAdjudicator(Choice.ONLINE)).handle(_payload(media.id))
    else:
        meta, row = await _actor_state(repo)
        assert row is not None and meta.id is not None
        asked = FakeAdjudicator(Choice.ONLINE)
        await ReviewRetryService(repo, lambda: asked, lambda: 0.5)._retry_fields(asked, meta.id, [row], _Sink(), [])
    meta, row = await _actor_state(repo)
    assert "男優甲" not in meta.actors and "共同演员" in meta.actors
    assert row is not None
    assert row.evidence.get("_legacy_actors_adopted_male") == ["男優甲: 采纳过, 但有男性证据, 不补入"]


@pytest.mark.asyncio
async def test_adopted_costar_joins_the_list_on_review_retry_with_online_choice(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    from amane.db.models import CostarRecord, CostarStatus
    from amane.handlers.review_retry import ReviewRetryService, _Sink

    media = await repo.create_media_file(library_id=1, path=str(_write_nfo(tmp_path, ["共同演员", "旧艺名"])))
    assert media.id is not None
    await _handler(repo, resource_store, _Crawler(["甲", "新艺名"]), None).handle(_payload(media.id))
    meta, row = await _actor_state(repo)
    assert row is not None and row.status is NfoReviewStatus.PENDING and meta.id is not None
    async with repo._write_session() as session:
        session.add(
            CostarRecord(
                metadata_id=meta.id,
                name="旧艺名",
                status=CostarStatus.ADOPTED,
                reason="approved",
                sources=[],
                groups=[],
            )
        )
        await session.commit()
    asked = FakeAdjudicator(Choice.ONLINE)
    await ReviewRetryService(repo, lambda: asked, lambda: 0.5)._retry_fields(asked, meta.id, [row], _Sink(), [])
    meta, _ = await _actor_state(repo)
    assert meta.actors == ["甲", "新艺名", "旧艺名"]


# --- H1 第二轮: 旧艺名只是新艺名的别名 (演员库里没有自己的实体; 开发库 6287 个别名里 6222 个是这种) ---


async def _adopt_alias_only_suspect(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> tuple[int, int, ScrapeHandler]:
    """库里只有 新艺名 一个实体, 旧艺名 是它的别名; 刮 (并集) -> 旧艺名 记疑似 -> 用户采纳. 返回 (media id, 新艺名实体 id, 处理器)."""
    from amane.db.models import CostarStatus

    await _make_actor(repo, "新艺名", ActorGender.FEMALE, aliases=["旧艺名"])
    [new] = await repo.lookup_actors_by_name("新艺名")
    assert new.id is not None
    assert [a.id for a in await repo.lookup_actors_by_name("旧艺名")] == [new.id]  # 没有独立实体
    media = await repo.create_media_file(library_id=1, path=str(_write_nfo(tmp_path, ["共同演员", "旧艺名"])))
    assert media.id is not None
    handler = _handler(repo, resource_store, _Crawler(["共同演员", "新艺名", "另一人"]), FakeAdjudicator(Choice.UNION))
    await handler.handle(_payload(media.id))
    meta, _ = await _actor_state(repo)
    assert meta.id is not None and "旧艺名" not in meta.actors
    record = await _seed_legacy_suspect(repo, meta.id)
    assert record.id is not None
    await repo.set_costar_decision(record.id, CostarStatus.ADOPTED)
    return media.id, new.id, handler


async def _linked_actor_ids(repo: Repository, metadata_id: int) -> list[int]:
    from sqlmodel import col, select

    from amane.db.models import MetadataActor

    async with repo._session() as session:
        rows = await session.exec(
            select(MetadataActor.actor_id)
            .where(col(MetadataActor.metadata_id) == metadata_id)
            .order_by(col(MetadataActor.position))
        )
        return list(rows.all())


async def _assert_alias_untouched(repo: Repository, new_id: int) -> None:
    """演员库不动: 旧艺名 仍只是 新艺名 的别名, 没有为它建展示名实体; 别的片里的 旧艺名 照常归到 新艺名."""
    assert [a.id for a in await repo.lookup_actors_by_name("旧艺名")] == [new_id]
    assert "旧艺名" in await repo.get_actor_aliases(new_id)
    other = await repo.upsert_metadata("OTHER-001", actors=["旧艺名"])
    assert other.actors == ["新艺名"]


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", [Choice.UNION, Choice.ONLINE])
async def test_adopted_alias_only_name_reaches_the_list_on_rescrape_and_stays(
    repo: Repository,
    resource_store: ResourceStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    choice: Choice,
) -> None:
    """H1: 采纳后重刮 (并集 / 取网上都一样) 名单里有旧艺名, 再刮一次仍在; 共演记录「已补入」是真的; 判定行与第二层留痕;
    这部片的关联行只挂 新艺名 一次 (旧艺名 没有自己的实体, 不新建); 别的片里这个别名的归并不变."""
    from amane.db.models import CostarStatus
    from amane.handlers.legacy_nfo import ADOPTED_KEY

    media_id, new_id, _ = await _adopt_alias_only_suspect(repo, resource_store, tmp_path)
    captured: list[dict[str, list[str]]] = []
    real = ScrapeHandler._record_lineage

    async def spy(self, meta, result, bound, payload, *rest, **kw):
        captured.append({k: list(v) for k, v in result.field_notes.items()})
        return await real(self, meta, result, bound, payload, *rest, **kw)

    monkeypatch.setattr(ScrapeHandler, "_record_lineage", spy)
    handler = _handler(repo, resource_store, _Crawler(["共同演员", "新艺名", "另一人"]), FakeAdjudicator(choice))
    for payload in (_payload(media_id), _plain(), _payload(media_id)):
        await handler.handle(payload)
        meta, row = await _actor_state(repo)
        assert meta.id is not None
        assert meta.actors == ["共同演员", "新艺名", "另一人", "旧艺名"]
        records = [r for r in await repo.list_costar_records(meta.id) if r.name == "旧艺名"]
        assert [(r.status, r.reason) for r in records] == [(CostarStatus.ADOPTED, "approved")]
        assert row is not None and row.evidence.get(ADOPTED_KEY) == ["旧艺名: 用户采纳过 (另一个人), 收进名单"]
        assert "adopted:旧艺名" in captured[-1].get("actors", [])
        linked = await _linked_actor_ids(repo, meta.id)
        assert linked.count(new_id) == 1 and len(linked) == 3
    await _assert_alias_untouched(repo, new_id)


@pytest.mark.asyncio
async def test_adopted_alias_only_name_reaches_the_list_on_review_retry_and_survives_a_rescrape(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """H1 (重试那条路): 采纳后在审核页重试, settle_nfo_review 的自动写入也不把旧艺名并成新艺名; 之后再刮一次仍在."""
    from amane.handlers.legacy_nfo import ADOPTED_KEY
    from amane.handlers.review_retry import ReviewRetryService, _Sink

    media_id, new_id, handler = await _adopt_alias_only_suspect(repo, resource_store, tmp_path)
    # 判定行回到待审 (重试只处理待审的行), 名单仍是第一次刮的结果.
    meta, row = await _actor_state(repo)
    assert row is not None and meta.id is not None
    async with repo._write_session() as session:
        row.status = NfoReviewStatus.PENDING
        session.add(row)
        await session.commit()
    asked = FakeAdjudicator(Choice.UNION)
    await ReviewRetryService(repo, lambda: asked, lambda: 0.5)._retry_fields(asked, meta.id, [row], _Sink(), [])
    meta, row = await _actor_state(repo)
    assert meta.actors == ["共同演员", "新艺名", "另一人", "旧艺名"]
    assert row is not None and row.evidence.get(ADOPTED_KEY) == ["旧艺名: 用户采纳过 (另一个人), 收进名单"]
    await handler.handle(_payload(media_id))
    meta, _ = await _actor_state(repo)
    assert meta.actors == ["共同演员", "新艺名", "另一人", "旧艺名"]
    await _assert_alias_untouched(repo, new_id)


@pytest.mark.asyncio
async def test_revoking_an_adopted_alias_only_name_leaves_nothing_behind(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """撤回采纳 = 确是同一人: 下一次刮削名单只剩 新艺名, 演员库里没有留下 旧艺名 的实体或别的痕迹."""
    from amane.db.models import CostarStatus

    media_id, new_id, handler = await _adopt_alias_only_suspect(repo, resource_store, tmp_path)
    await handler.handle(_payload(media_id))
    meta, _ = await _actor_state(repo)
    assert meta.id is not None and "旧艺名" in meta.actors
    record = next(r for r in await repo.list_costar_records(meta.id) if r.name == "旧艺名")
    assert record.id is not None
    await repo.set_costar_decision(record.id, CostarStatus.REVOKED)
    await handler.handle(_payload(media_id))
    meta, _ = await _actor_state(repo)
    assert meta.id is not None and meta.actors == ["共同演员", "新艺名", "另一人"]
    assert (await _linked_actor_ids(repo, meta.id)).count(new_id) == 1
    await _assert_alias_untouched(repo, new_id)


@pytest.mark.asyncio
async def test_adopted_alias_only_name_survives_an_actor_refresh_and_a_merge(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """演员资料刷新 (别名整组重写) 后再刮仍保留; 新艺名 被合并进另一个实体时, 批量重建关联行也不为 旧艺名 建实体."""
    from amane.db.models import FacetKind

    media_id, new_id, handler = await _adopt_alias_only_suspect(repo, resource_store, tmp_path)
    await handler.handle(_payload(media_id))
    [new] = await repo.lookup_actors_by_name("新艺名")
    await repo.save_actor(new, aliases=["旧艺名", "第三个写法"])  # 资料刷新照站点重写别名
    await handler.handle(_payload(media_id))
    meta, _ = await _actor_state(repo)
    assert meta.id is not None and meta.actors == ["共同演员", "新艺名", "另一人", "旧艺名"]

    await _make_actor(repo, "合并目标", ActorGender.FEMALE)
    [target] = await repo.lookup_actors_by_name("合并目标")
    assert target.id is not None
    await repo.merge_facets(FacetKind.ACTOR, target.id, [new_id])
    meta, _ = await _actor_state(repo)
    assert meta.id is not None and meta.actors == ["共同演员", "合并目标", "另一人", "旧艺名"]
    assert [a.id for a in await repo.lookup_actors_by_name("旧艺名")] == [target.id]
    assert (await _linked_actor_ids(repo, meta.id)).count(target.id) == 1
    await handler.handle(_payload(media_id))
    meta, _ = await _actor_state(repo)
    assert meta.actors == ["共同演员", "合并目标", "另一人", "旧艺名"]


# --- L1 / L4: 采纳的人在筛选、收口、窄化重做、held 试判里都要认得 ---


def _dropped(row) -> list[str]:
    value = row.evidence.get(DROPPED_ACTORS_KEY)
    return [str(n) for n in value] if isinstance(value, list) else []


async def _adopt(repo: Repository, metadata_id: int, name: str) -> None:
    from amane.db.models import CostarRecord, CostarStatus

    async with repo._write_session() as session:
        session.add(
            CostarRecord(
                metadata_id=metadata_id,
                name=name,
                status=CostarStatus.ADOPTED,
                reason="approved",
                sources=[],
                groups=[],
            )
        )
        await session.commit()


async def _reopen(repo: Repository, row) -> None:
    """判定行回到待审 (重试只处理待审的行)."""
    async with repo._write_session() as session:
        row.status = NfoReviewStatus.PENDING
        session.add(row)
        await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["scrape", "retry"])
async def test_adopted_name_nobody_wrote_is_neither_screened_nor_sent_back_to_review(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, path: str
) -> None:
    """L1 + L4「重试收口不传 adopted」: 采纳过、没有任何站写过的人, 比对前的筛选不转待审 / 不算去掉, 并集后的收口也不转待审;
    判定按大模型的并集落下, 名单里有他, 去掉的名单里没有他."""
    from amane.handlers.review_retry import ReviewRetryService, _Sink

    media = await repo.create_media_file(library_id=1, path=str(_write_nfo(tmp_path, ["共同演员", "无人写"])))
    assert media.id is not None
    crawler = _Crawler(["共同演员", "甲"])
    await _handler(repo, resource_store, crawler, None).handle(_payload(media.id))
    meta, row = await _actor_state(repo)
    assert row is not None and row.status is NfoReviewStatus.PENDING and meta.id is not None
    await _adopt(repo, meta.id, "无人写")
    asked = FakeAdjudicator(Choice.UNION)
    if path == "scrape":
        await _handler(repo, resource_store, crawler, asked).handle(_payload(media.id))
    else:
        await ReviewRetryService(repo, lambda: asked, lambda: 0.5)._retry_fields(asked, meta.id, [row], _Sink(), [])
    meta, row = await _actor_state(repo)
    assert row is not None
    assert (row.status, row.choice) == (NfoReviewStatus.LLM, NfoReviewChoice.UNION)
    assert meta.actors == ["共同演员", "甲", "无人写"]
    assert "无人写" not in _dropped(row)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["scrape", "retry"])
async def test_adopted_name_is_not_dropped_by_the_screen_under_drop_policy(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """L2: 去掉策略下, 采纳过的人不再被筛选记成「去掉」又被补回 (留痕不自相矛盾)."""
    from amane.handlers.legacy_nfo import ADOPTED_KEY
    from amane.handlers.review_retry import ReviewRetryService, _Sink

    monkeypatch.setattr("amane.handlers.conflict_rules.LEGACY_ONLY_ACTOR_POLICY", LegacyActorPolicy.DROP)
    media = await repo.create_media_file(library_id=1, path=str(_write_nfo(tmp_path, ["共同演员", "无人写"])))
    assert media.id is not None
    crawler = _Crawler(["共同演员", "甲"])
    await _handler(repo, resource_store, crawler, FakeAdjudicator(Choice.ONLINE)).handle(_payload(media.id))
    meta, row = await _actor_state(repo)
    assert row is not None and meta.id is not None
    await _adopt(repo, meta.id, "无人写")
    asked = FakeAdjudicator(Choice.ONLINE)
    if path == "scrape":
        await _handler(repo, resource_store, crawler, asked).handle(_payload(media.id))
    else:
        await _reopen(repo, row)
        await ReviewRetryService(repo, lambda: asked, lambda: 0.5)._retry_fields(asked, meta.id, [row], _Sink(), [])
    meta, row = await _actor_state(repo)
    assert row is not None and meta.actors == ["共同演员", "甲", "无人写"]
    assert "无人写" not in _dropped(row)
    assert row.evidence.get(ADOPTED_KEY) == ["无人写: 用户采纳过 (另一个人), 收进名单"]


def test_clear_tidy_evidence_removes_every_tidy_key_including_adopted() -> None:
    from amane.handlers.actor_final import TIDY_EVIDENCE_KEYS, clear_tidy_evidence
    from amane.handlers.legacy_nfo import ADOPTED_KEY

    assert ADOPTED_KEY in TIDY_EVIDENCE_KEYS
    evidence = {"javdb": ["甲"], **{key: ["x"] for key in TIDY_EVIDENCE_KEYS}}
    assert clear_tidy_evidence(evidence) == {"javdb": ["甲"]}


@pytest.mark.asyncio
async def test_review_retry_drops_stale_adopted_evidence_after_a_revoke(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """L4「clear_tidy_evidence 不清理」: 采纳时的留痕在撤回后重试时清掉, 名单也不再带他 (去掉策略: 撤回后他照常被筛掉)."""
    from amane.db.models import CostarStatus
    from amane.handlers.legacy_nfo import ADOPTED_KEY
    from amane.handlers.review_retry import ReviewRetryService, _Sink

    monkeypatch.setattr("amane.handlers.conflict_rules.LEGACY_ONLY_ACTOR_POLICY", LegacyActorPolicy.DROP)

    media = await repo.create_media_file(library_id=1, path=str(_write_nfo(tmp_path, ["共同演员", "无人写"])))
    assert media.id is not None
    crawler = _Crawler(["共同演员", "甲"])
    await _handler(repo, resource_store, crawler, None).handle(_payload(media.id))
    meta, _ = await _actor_state(repo)
    assert meta.id is not None
    await _adopt(repo, meta.id, "无人写")
    await _handler(repo, resource_store, crawler, FakeAdjudicator(Choice.ONLINE)).handle(_payload(media.id))
    meta, row = await _actor_state(repo)
    assert row is not None and ADOPTED_KEY in row.evidence
    assert await repo.revoke_costar(meta.id or 0, "无人写")
    await _reopen(repo, row)
    asked = FakeAdjudicator(Choice.ONLINE)
    await ReviewRetryService(repo, lambda: asked, lambda: 0.5)._retry_fields(asked, meta.id or 0, [row], _Sink(), [])
    meta, row = await _actor_state(repo)
    assert row is not None and row.status is NfoReviewStatus.LLM
    assert meta.actors == ["共同演员", "甲"]
    assert ADOPTED_KEY not in row.evidence
    assert CostarStatus.REVOKED in {r.status for r in await repo.list_costar_records(meta.id or 0)}


BIG_NFO_TWO = """<?xml version="1.0" encoding="UTF-8"?>
<movie>
  <num>ABC-123</num>
  <title>ABC-123 中文标题 ㊥</title>
  <runtime>100</runtime>
  <actor><name>演员甲</name></actor>
  <actor><name>采纳者</name></actor>
</movie>
"""


async def _prepared_film(repo: Repository, tmp_path: Path, nfo: str, adopted: str) -> int:
    """库里已有这部片 (采纳过 ``adopted``), 视频读不到时长 (用户文件证据定不下)."""
    meta = await repo.upsert_metadata("ABC-123", title="旧标题")
    assert meta.id is not None
    await _adopt(repo, meta.id, adopted)
    video = tmp_path / "ABC-123" / "ABC-123.mp4"
    video.parent.mkdir()
    video.write_bytes(b"")
    (video.parent / "ABC-123.nfo").write_text(nfo, encoding="utf-8")
    media = await repo.create_media_file(library_id=1, path=str(video), duration=None)
    assert media.id is not None
    return media.id


@pytest.mark.asyncio
async def test_held_release_trial_keeps_the_adopted_name(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """L4「_try_release_held 不带 adopted」: held 被试判解除、采用试判的结果时, 采纳过的人照样补进名单."""
    from amane.llm.adjudicator import SameFilm
    from tests.handlers.test_legacy_nfo_import import BIG_NFO, IdentityFake, OtherFilmCrawler

    media_id = await _prepared_film(repo, tmp_path, BIG_NFO, "演员甲")
    handler = _handler(repo, resource_store, OtherFilmCrawler(), IdentityFake(SameFilm.YES))
    result = await handler.handle(_payload(media_id))
    assert result.result is not None and result.result.held_sources == []
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.raw["javdb"]["_identity"]["state"] == "released"
    assert meta.actors == ["别人", "演员甲"]


@pytest.mark.asyncio
async def test_narrowed_redo_keeps_the_adopted_name(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """L4「窄化重做不带 adopted」: 按与旧 NFO 一致的站窄化后重新比对, 采纳过的人照样补进名单 (去掉策略: 不认采纳就会被筛掉)."""
    from amane.config import HotSettings, NfoImportConfig
    from amane.llm.adjudicator import SameFilm
    from tests.handlers.test_legacy_nfo_import import (
        BundleCrawler,
        FirstNoThenYes,
        MultiFactory,
        SameFilmCrawler,
        _force_assessment,
    )

    monkeypatch.setattr("amane.handlers.conflict_rules.LEGACY_ONLY_ACTOR_POLICY", LegacyActorPolicy.DROP)
    _force_assessment(monkeypatch, large=True)
    adjudicator = FirstNoThenYes(SameFilm.NO)
    handler = ScrapeHandler(
        repo=repo,
        factory=MultiFactory(
            {
                "dmm": BundleCrawler(),
                "mgstage": BundleCrawler(),
                "javdb": SameFilmCrawler(),
                "javbus": SameFilmCrawler(),
            }
        ),
        resource_store=resource_store,
        pipeline_config=HotSettings(nfo_import=NfoImportConfig(order_fields=[])),
        adjudicator=adjudicator,
    )
    media_id = await _prepared_film(repo, tmp_path, BIG_NFO_TWO, "采纳者")
    result = await handler.handle(_payload(media_id))
    assert result.result is not None and {"dmm", "mgstage"} <= {e.site for e in result.result.excluded_sources}
    assert len(adjudicator.questions) == 2  # 窄化后重做了一次比对
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.actors == ["演员甲", "采纳者"]


def test_source_gone_adopted_costar_becomes_adopted_when_the_legacy_nfo_put_him_in_the_list() -> None:
    """聚合时 (旧 NFO 导入之前) 来源里找不到用户采纳过的人 -> ``source_gone``; 导入已把他从旧 NFO 补进最终名单 (``adopted:<名字>``) 就改回
    ``adopted``. 有兜底 / 按需来源可请求时 (如 HMV 进了默认路由) 会走到这一步, 没有时聚合根本不会记 ``source_gone``."""
    from types import SimpleNamespace

    from amane.handlers.scrape import ScrapeHandler

    gone = {"name": "旧艺名", "status": "source_gone", "reason": "approved"}
    other = {"name": "别人", "status": "source_gone", "reason": "approved"}
    pending = {"name": "旧艺名", "status": "pending", "reason": "single_source"}
    result = SimpleNamespace(costars=[gone, other, pending], metadata=SimpleNamespace(actors=[]))
    outcome = SimpleNamespace(field_notes={"actors": ["adopted:旧艺名"]})
    ScrapeHandler._add_duplicate_costars(result, outcome)  # type: ignore[arg-type]
    assert [c["status"] for c in result.costars] == ["adopted", "source_gone", "pending"]


def test_duplicate_suspects_no_longer_produce_costar_entries() -> None:
    """旧 NFO 疑似同一人的演员不再记共演待审 (旧 NFO 不是可靠来源)."""
    from types import SimpleNamespace

    from amane.handlers.scrape import ScrapeHandler

    result = SimpleNamespace(costars=[], metadata=SimpleNamespace(actors=[]))
    outcome = SimpleNamespace(field_notes={})
    ScrapeHandler._add_duplicate_costars(result, outcome)  # type: ignore[arg-type]
    assert result.costars == []
