"""分类重名待审重审: sougouwiki 佐证够了自动合并 (可撤销、不排 NFO 同步)、名字没了 / 用户判过撤回、无快照需重刮."""

from __future__ import annotations

import threading
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from sqlmodel import select

from amane.config import ActorScrapingConfig, FacetDedupConfig, HotSettings
from amane.crawlers.actor import ActorFetcher, ActorMetadata
from amane.db.models import Actor, FacetDedupSource, FacetDedupStatus, FacetKind, Metadata
from amane.db.repo_types import FacetGroupDraft
from amane.db.repos import ActorIdentityDraft
from amane.enums import ActorGender, SiteName
from amane.handlers.actor_scrape import ActorScrapeHandler
from amane.handlers.actor_stage_name import StageNameUpdater
from amane.handlers.models import ActorScrapePayload
from amane.reviews.rejudge import facet_dedup
from amane.reviews.rejudge.protocol import RejudgeKind, RejudgeOutcome

from .helpers import assert_no_forbidden_tasks, outcome_of, preview, run

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio


class _Crawler:
    def __init__(self, meta: ActorMetadata | None) -> None:
        self._meta = meta

    async def fetch(self, name: str) -> ActorMetadata | None:
        return self._meta


class _Factory:
    def __init__(self, crawlers: dict[str, ActorFetcher]) -> None:
        self._crawlers = crawlers

    async def get_actor_crawlers(self, names: Iterable[str]) -> dict[str, ActorFetcher]:
        return {n: self._crawlers[n] for n in names if n in self._crawlers}


def _hot() -> HotSettings:
    """这个文件测旧口径 (独立作品至少两部, 其下靠第二条证据): 单一信息源关闭."""
    return HotSettings(
        actor_scraping=ActorScrapingConfig(
            profile_sites=[SiteName.SOUGOUWIKI], image_sites=[], download_images=False, auto_push=False
        ),
        facet_dedup=FacetDedupConfig(actor_single_source_min=0),
    )


async def _female(repo: Repository, name: str) -> int:
    [actor] = await repo.get_actors_by_names([name])
    assert actor.id is not None
    actor.gender = ActorGender.FEMALE
    await repo.save_actor(actor)
    return actor.id


async def _pending_pair(repo: Repository, a_name: str = "甲", b_name: str = "乙") -> tuple[int, int, int]:
    """甲 (页面所属) 与乙: 页面列了乙名下还没有的作品, 刮削时佐证 0 部 -> 待审. 返回 (甲, 乙, 待审行 id)."""
    await repo.upsert_metadata("MY-1", actors=[a_name])
    await repo.upsert_metadata("ELSE-1", actors=[b_name])
    a, b = await _female(repo, a_name), await _female(repo, b_name)
    meta = ActorMetadata(name=a_name, aliases=[a_name, b_name], film_numbers=["MY-1", "B-1", "B-2"])
    handler = ActorScrapeHandler(repo, _Factory({"sougouwiki": _Crawler(meta)}), AsyncMock(), _hot(), web_client=None)
    result = await handler.handle(ActorScrapePayload(actor_id=a))
    assert result.success
    rows, total = await repo.list_facet_dedup_reviews()
    assert total == 1 and rows[0].status is FacetDedupStatus.PENDING and rows[0].source is FacetDedupSource.SOUGOUWIKI
    assert rows[0].id is not None
    return a, b, rows[0].id


async def test_pending_becomes_auto_merge_when_evidence_grows_and_can_be_undone(repo: Repository) -> None:
    hot = _hot()
    _a, b, row = await _pending_pair(repo)
    p = await preview(repo, RejudgeKind.FACET_DEDUP, hot)
    assert outcome_of(p, row) is RejudgeOutcome.KEEP  # 现在佐证 0 部
    # 乙后来补上了页面列的两部独立作品
    await repo.upsert_metadata("B-1", actors=["乙"])
    await repo.upsert_metadata("B-2", actors=["乙"])
    p = await preview(repo, RejudgeKind.FACET_DEDUP, hot)
    assert outcome_of(p, row) is RejudgeOutcome.AUTO
    assert (await repo.list_facet_dedup_reviews())[0][0].status is FacetDedupStatus.PENDING  # 预估不写库

    result = await run(repo, RejudgeKind.FACET_DEDUP, hot, token=p.token)
    assert result.applied == {"auto": 1}
    review = (await repo.list_facet_dedup_reviews())[0][0]
    assert review.status is FacetDedupStatus.AUTO_MERGED and review.decided_canonical == "甲"
    assert await repo.get_actor(b) is None  # 乙并入甲
    await assert_no_forbidden_tasks(repo)  # 默认不排 NFO 同步
    [entry] = (await repo.list_rejudge_log(kind="facet_dedup"))[0]
    assert entry.outcome == "auto" and entry.follow_ups[0]["undo"] == "facet_group"
    undone = await repo.undo_facet_group(entry.row_id)
    assert undone is not None
    await repo.mark_rejudge_undone(entry.id, "已撤销合并")  # type: ignore[arg-type]
    assert await repo.get_actors_by_names(["乙"])


async def test_duplicate_index_is_judged_off_the_event_loop(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    """(fork) 全库判重不占事件循环."""
    loop_thread = threading.current_thread()
    seen: list[threading.Thread] = []
    real = facet_dedup.judge_actor_duplicates

    def spy(*args: Any, **kwargs: Any) -> Any:
        seen.append(threading.current_thread())
        return real(*args, **kwargs)

    monkeypatch.setattr(facet_dedup, "judge_actor_duplicates", spy)
    rejudger = facet_dedup.FacetDedupRejudger(repo, _hot())
    await rejudger._dup_index(StageNameUpdater(repo, _hot()))
    assert seen and loop_thread not in seen


async def test_sync_nfo_only_when_asked(repo: Repository) -> None:
    from amane.db.models import TaskType

    hot = _hot()
    await _pending_pair(repo)
    await repo.upsert_metadata("B-1", actors=["乙"])
    await repo.upsert_metadata("B-2", actors=["乙"])
    await run(repo, RejudgeKind.FACET_DEDUP, hot, sync_nfo=True)
    assert await repo.list_tasks(task_types=[TaskType.NFO_FIELD_SYNC], limit=5)


async def test_sync_nfo_follows_the_setting(repo: Repository) -> None:
    """设置里关了 NFO 同步时, 重审勾了同步也不改片库."""
    from amane.db.models import TaskType

    hot = _hot()
    hot = hot.model_copy(update={"facet_dedup": hot.facet_dedup.model_copy(update={"sync_nfo": False})})
    await _pending_pair(repo)
    await repo.upsert_metadata("B-1", actors=["乙"])
    await repo.upsert_metadata("B-2", actors=["乙"])
    await run(repo, RejudgeKind.FACET_DEDUP, hot, sync_nfo=True)
    assert not await repo.list_tasks(task_types=[TaskType.NFO_FIELD_SYNC], limit=5)


async def test_missing_name_and_declined_are_withdrawn_not_deleted(repo: Repository) -> None:
    hot = _hot()
    _a, _b, row = await _pending_pair(repo)
    await repo.upsert_metadata("MY-2", actors=["丙"])
    p = await preview(repo, RejudgeKind.FACET_DEDUP, hot)
    assert outcome_of(p, row) is RejudgeOutcome.KEEP
    # 用户判过不是同一个 (另一行记 REJECTED): 这行撤回
    rejected = await repo.add_pending_facet_dedup(
        FacetGroupDraft(
            kind=FacetKind.ACTOR,
            names=["乙", "甲", "丙"],
            suggested_canonical="甲",
            reason="x",
            source=FacetDedupSource.MANUAL,
        )
    )
    assert rejected is not None and rejected.id is not None
    await repo.reject_facet_dedup(rejected.id)
    p = await preview(repo, RejudgeKind.FACET_DEDUP, hot)
    assert outcome_of(p, row) is RejudgeOutcome.WITHDRAW
    await run(repo, RejudgeKind.FACET_DEDUP, hot)
    kept_row = next(r for r in (await repo.list_facet_dedup_reviews())[0] if r.id == row)
    assert kept_row.status is FacetDedupStatus.WITHDRAWN and kept_row.reason.startswith("重审撤回")
    # 撤回的不算「用户判过不是同一个」: 之后仍可再提
    assert frozenset({"甲", "乙"}) not in await repo.list_facet_dedup_declined(FacetKind.ACTOR)
    [entry] = [e for e in (await repo.list_rejudge_log(kind="facet_dedup"))[0] if e.row_id == row]
    await repo.undo_rejudge_columns(entry.id)  # type: ignore[arg-type]
    back = next(r for r in (await repo.list_facet_dedup_reviews())[0] if r.id == row)
    assert back.status is FacetDedupStatus.PENDING and not back.reason.startswith("重审撤回")


async def test_no_snapshot_needs_rescrape_and_gone_name_withdraws(repo: Repository) -> None:
    await repo.upsert_metadata("X-1", actors=["戊"])
    await repo.upsert_metadata("X-2", actors=["己"])
    draft = FacetGroupDraft(
        kind=FacetKind.ACTOR,
        names=["戊", "己"],
        suggested_canonical="戊",
        reason="r",
        source=FacetDedupSource.SOUGOUWIKI,
    )
    added = await repo.add_pending_facet_dedup(draft)
    assert added is not None and added.id is not None
    p = await preview(repo, RejudgeKind.FACET_DEDUP)
    assert outcome_of(p, added.id) is RejudgeOutcome.NEEDS_RESCRAPE
    # 名字之一被改掉: 撤回
    async with repo._session() as session:  # 绕过仓库方法直接改名 (模拟名字对不上现状)
        actor = (await session.exec(select(Actor).where(Actor.name == "己"))).one()
        actor.name = "己改"
        session.add(actor)
        await session.commit()
    p = await preview(repo, RejudgeKind.FACET_DEDUP)
    assert outcome_of(p, added.id) is RejudgeOutcome.WITHDRAW


async def test_is_short_kana() -> None:
    from amane.handlers.actor_stage_name import is_short_kana

    assert all(is_short_kana(n) for n in ("はるか", "りん", "れおな", "ミク", "ゆー"))
    assert not any(is_short_kana(n) for n in ("えりりか", "初美沙希", "みおり舞", "AKARI", "", "冨安れおな"))


async def _sougou_pair(repo: Repository, a_name: str, b_name: str, *, a_films: int, b_films: int) -> tuple[int, int]:
    """页面标题 (甲 a_name 的页面) 列了 b_name; 两边各有若干部作品, 页面列的作品里只有 1 部是 b 独有的 -> 佐证 <2 进待审的情形."""
    for i in range(a_films):
        await repo.upsert_metadata(f"A-{i}", actors=[a_name])
    for i in range(b_films):
        await repo.upsert_metadata(f"B-{i}", actors=[b_name])
    if not b_films:  # 没有作品的演员 (只有实体)
        async with repo._write_session() as session:
            session.add(Actor(name=b_name, gender=ActorGender.FEMALE))
            await session.commit()
    a, b = await _female(repo, a_name), await _female(repo, b_name)
    return a, b


async def _scrape_page(repo: Repository, actor_id: int, name: str, alias: str) -> None:
    meta = ActorMetadata(name=name, aliases=[name, alias], film_numbers=["A-0", "B-0"])  # A-0: 她自己的片, 页面确是她的
    handler = ActorScrapeHandler(repo, _Factory({"sougouwiki": _Crawler(meta)}), AsyncMock(), _hot(), web_client=None)
    assert (await handler.handle(ActorScrapePayload(actor_id=actor_id))).success


async def test_short_kana_alias_is_not_pending_at_all(repo: Repository) -> None:
    """第六批 D 路: 只靠只有名没有姓的短假名 (はるか) 连到另一个演员, 生成时就不进待审."""
    a, _b = await _sougou_pair(repo, "初美沙希", "はるか", a_films=1, b_films=1)
    await _scrape_page(repo, a, "初美沙希", "はるか")
    assert (await repo.list_facet_dedup_reviews())[1] == 0


async def test_actor_without_films_is_not_pending_and_rejudge_withdraws_old_row(repo: Repository) -> None:
    """一方在库里 0 部作品: 合并对片库没有影响. 生成时不进待审; 库里已有的旧待审行重审撤回 (写明原因)."""
    a, _b = await _sougou_pair(repo, "甲", "乙", a_films=1, b_films=0)
    await _scrape_page(repo, a, "甲", "乙")
    assert (await repo.list_facet_dedup_reviews())[1] == 0
    # 老版本留下的待审行
    row = await repo.add_pending_facet_dedup(
        FacetGroupDraft(
            kind=FacetKind.ACTOR,
            names=["甲", "乙"],
            suggested_canonical="甲",
            reason="sougouwiki 标题里的另一个艺名, 但独立作品不足以确认是同一人, 需要人工确认",
            source=FacetDedupSource.SOUGOUWIKI,
        )
    )
    assert row is not None and row.id is not None
    p = await preview(repo, RejudgeKind.FACET_DEDUP, _hot())
    assert outcome_of(p, row.id) is RejudgeOutcome.WITHDRAW
    assert "没有作品" in p.samples["withdraw"][0].reason
    await run(repo, RejudgeKind.FACET_DEDUP, _hot())
    back = next(r for r in (await repo.list_facet_dedup_reviews())[0] if r.id == row.id)
    assert back.status is FacetDedupStatus.WITHDRAWN


async def test_alias_shared_by_several_actors_is_not_evidence(repo: Repository) -> None:
    """同一个别名在库里挂在两位以上不同演员名下 (演员刮削把页面别名记到甲名下, 乙原本就挂着): 即使有 1 部独立作品也不算同一人的证据,
    生成时不进待审; 库里已有的旧待审行重审按同口径撤回."""
    a, b = await _sougou_pair(repo, "甲野花子", "乙川花子", a_films=1, b_films=1)
    await repo.add_actor_alias(b, "共用名字")
    await _scrape_page(repo, a, "甲野花子", "共用名字")
    assert (await repo.list_facet_dedup_reviews())[1] == 0
    row = await repo.add_pending_facet_dedup(
        FacetGroupDraft(
            kind=FacetKind.ACTOR,
            names=["甲野花子", "乙川花子"],
            suggested_canonical="甲野花子",
            reason="sougouwiki 标题里的另一个艺名, 但独立作品不足以确认是同一人, 需要人工确认",
            source=FacetDedupSource.SOUGOUWIKI,
        )
    )
    assert row is not None and row.id is not None
    p = await preview(repo, RejudgeKind.FACET_DEDUP, _hot())
    assert outcome_of(p, row.id) is RejudgeOutcome.WITHDRAW
    assert "共用" in p.samples["withdraw"][0].reason


async def test_short_kana_display_name_is_not_a_weak_link(repo: Repository) -> None:
    """展示名本身就是短假名的演员 (つぼみ): 页面主名与展示名一致, 不是靠别名命中, 有佐证作品时连接可靠;
    短假名只是页面别名里列的 (命中的是别人名下的别名) 时仍算弱连接."""

    await _sougou_pair(repo, "初美沙希", "つぼみ", a_films=1, b_films=1)
    [tsubomi] = await repo.get_actors_by_names(["つぼみ"])
    [hatsumi] = await repo.get_actors_by_names(["初美沙希"])
    updater = StageNameUpdater(repo, _hot())
    meta = ActorMetadata(name="つぼみ", aliases=["蕾"], film_numbers=["B-0"])
    assert await updater.link_weakness(tsubomi, meta, 1) is None  # 页面主名就是展示名本身
    # 页面把短假名当别名列, 命中的是初美沙希名下的别名 (不是 つぼみ 的展示名): 仍是弱连接
    await repo.add_actor_alias(hatsumi.id, "はるか")  # type: ignore[arg-type]
    meta2 = ActorMetadata(name="某人", aliases=["はるか"], film_numbers=["B-0"])
    weak = await updater.link_weakness(hatsumi, meta2, 1)
    # 影片侧证据采信的页面: 罗马字写的单独一个名 (Haruka) 与短假名同样对待, 姓名都写的不算
    await repo.add_actor_alias(hatsumi.id, "Haruka")  # type: ignore[arg-type]
    await repo.add_actor_alias(hatsumi.id, "Haruka Shiken")  # type: ignore[arg-type]
    only_given = ActorMetadata(name="某人", aliases=["はるか", "Haruka"], film_numbers=["B-0"])
    assert await updater.cast_link_weakness(hatsumi, only_given, "某人") is not None
    full = ActorMetadata(name="某人", aliases=["Haruka Shiken"], film_numbers=["B-0"])
    assert await updater.cast_link_weakness(hatsumi, full, "某人") is None
    assert weak is not None and "短假名" in weak


async def test_no_films_skip_is_counted(repo: Repository) -> None:
    """一方 0 部作品而没提出待审: 计入 ``no_films_skipped`` (并记日志), 不是悄悄丢掉."""

    a, _b = await _sougou_pair(repo, "甲", "乙", a_films=1, b_films=0)
    meta = ActorMetadata(name="甲", aliases=["甲", "乙"], film_numbers=["A-0"])
    outcome = await StageNameUpdater(repo, _hot()).apply(a, meta)
    assert outcome.no_films_skipped == 1 and outcome.pending == 0
    assert (await repo.list_facet_dedup_reviews())[1] == 0


async def _give_snapshot(
    repo: Repository,
    actor_id: int,
    site: str,
    meta: ActorMetadata,
    *,
    status: str = "accepted",
    common: int = 1,
    detail: dict[str, object] | None = None,
) -> None:
    """给演员存一份其它站的快照与身份核对记录 (离线判定只读这些)."""
    from amane.db.repos import ActorIdentityDraft

    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.raw = {**(actor.raw or {}), site: meta.model_dump(mode="json")}
    await repo.save_actor(actor)
    records = [
        ActorIdentityDraft(r.site, r.evidence, r.status, r.common_films, r.listed_films, r.reason, r.detail, None)
        for r in await repo.list_actor_identity_records(actor_id)
        if r.site != site
    ]
    records.append(ActorIdentityDraft(site, "confirmed", status, common, 5, "测试", detail or {}, None))
    await repo.replace_actor_identity_records(actor_id, records)


@pytest.mark.parametrize(
    "source", [FacetDedupSource.SOUGOUWIKI, FacetDedupSource.SITE_ID, FacetDedupSource.CAST_NAME, FacetDedupSource.RULE]
)
async def test_pair_that_proves_nothing_is_withdrawn_whatever_proposed_it(
    repo: Repository, source: FacetDedupSource
) -> None:
    """(fork) 只靠单独一个名连上的旧待审, 哪个来源提的都撤回; 换成全名就留给人看."""
    rows: dict[str, int] = {}
    for name in ("なつき", "乙川花子"):
        await repo.upsert_metadata(f"MY-{len(rows)}", actors=[f"甲野{name}"])
        await repo.upsert_metadata(f"ELSE-{len(rows)}", actors=[name])
        for actor_id in (await _female(repo, f"甲野{name}"), await _female(repo, name)):
            await repo.update_actor(actor_id, aliases=[name])
        row = await repo.add_pending_facet_dedup(
            FacetGroupDraft(kind=FacetKind.ACTOR, names=[f"甲野{name}", name], reason="旧", source=source)
        )
        assert row is not None and row.id is not None
        rows[name] = row.id
    p = await preview(repo, RejudgeKind.FACET_DEDUP, _hot())
    assert outcome_of(p, rows["なつき"]) is RejudgeOutcome.WITHDRAW
    assert outcome_of(p, rows["乙川花子"]) is not RejudgeOutcome.WITHDRAW


@pytest.mark.parametrize(("credited", "kept"), [("乙川月子", True), ("丙山星子", False)])
async def test_official_credit_under_the_other_name_keeps_the_pending_row(
    repo: Repository, monkeypatch: pytest.MonkeyPatch, credited: str, kept: bool
) -> None:
    """(fork) 官方出演者栏把一方的影片署成另一方的名字: 站点材料说「不构成证据」也留给人工; 署的是第三个名字就照常撤回."""

    async def settled(self: StageNameUpdater, names: object) -> str:
        return "站点把两人分开"

    monkeypatch.setattr(StageNameUpdater, "settled_names", settled)
    for number in ("AA-1", "AA-2"):
        official = {"number": number, "actors": [{"name": credited, "source_person_id": "77"}]}
        await repo.upsert_metadata(number, actors=["甲野花子"], raw={"dmm": official})
    await repo.upsert_metadata("BB-1", actors=["乙川月子"])
    row = await repo.add_pending_facet_dedup(
        FacetGroupDraft(kind=FacetKind.ACTOR, names=["甲野花子", "乙川月子"], reason="旧", source=FacetDedupSource.RULE)
    )
    assert row is not None and row.id is not None
    p = await preview(repo, RejudgeKind.FACET_DEDUP, _hot())
    assert outcome_of(p, row.id) is (RejudgeOutcome.KEEP if kept else RejudgeOutcome.WITHDRAW)


async def test_second_site_evidence_turns_pending_into_auto_merge(repo: Repository) -> None:
    """只有 sougouwiki 一条别名、独立作品 0 部: 待审. 另一个站点组的快照 (minnano 页面同时列出两边的名字) 补上后重审自动合并, 依据写进合并记录, 可撤销."""
    hot = _hot()
    a, b, row = await _pending_pair(repo, "甲野花子", "乙川花子")
    assert outcome_of(await preview(repo, RejudgeKind.FACET_DEDUP, hot), row) is RejudgeOutcome.KEEP
    await _give_snapshot(repo, a, "minnano", ActorMetadata(name="甲野花子", aliases=["乙川花子"]))
    p = await preview(repo, RejudgeKind.FACET_DEDUP, hot)
    assert outcome_of(p, row) is RejudgeOutcome.AUTO
    assert "第二条独立证据" in p.samples["auto"][0].reason and "minnano" in p.samples["auto"][0].reason
    result = await run(repo, RejudgeKind.FACET_DEDUP, hot, token=p.token)
    assert result.applied == {"auto": 1}
    review = (await repo.list_facet_dedup_reviews())[0][0]
    assert review.status is FacetDedupStatus.AUTO_MERGED and await repo.get_actor(b) is None
    [entry] = (await repo.list_rejudge_log(kind="facet_dedup"))[0]
    assert entry.follow_ups[0]["undo"] == "facet_group"  # 可撤销


async def test_site_id_contradiction_keeps_pending(repo: Repository) -> None:
    """同站 id 明确不同是反证: 即使别的站互认, 仍交人工, 理由写明."""
    hot = _hot()
    a, b, row = await _pending_pair(repo, "甲野花子", "乙川花子")
    await _give_snapshot(
        repo, a, "minnano", ActorMetadata(name="甲野花子", aliases=["乙川花子"], provider_ids={"minnano": "actress1"})
    )
    await _give_snapshot(repo, b, "minnano", ActorMetadata(name="乙川花子", provider_ids={"minnano": "actress2"}))
    p = await preview(repo, RejudgeKind.FACET_DEDUP, hot)
    assert outcome_of(p, row) is RejudgeOutcome.KEEP
    assert "反证" in p.samples["keep"][0].reason


async def test_untrusted_second_snapshot_is_not_evidence(repo: Repository) -> None:
    """身份核对没通过的 (held) 快照不当证据."""
    a, _b, row = await _pending_pair(repo, "甲野花子", "乙川花子")
    await _give_snapshot(
        repo, a, "minnano", ActorMetadata(name="甲野花子", aliases=["乙川花子"]), status="held", common=0
    )
    assert outcome_of(await preview(repo, RejudgeKind.FACET_DEDUP, _hot()), row) is RejudgeOutcome.KEEP


async def test_scrape_time_auto_merges_with_second_evidence(repo: Repository) -> None:
    """刮削时同口径: 本演员已有 minnano 快照 (页面列出两边) 时, sougouwiki 佐证不足也直接合并."""
    a, b = await _sougou_pair(repo, "甲野花子", "乙川花子", a_films=1, b_films=1)
    await _give_snapshot(repo, a, "minnano", ActorMetadata(name="甲野花子", aliases=["乙川花子"]))
    await _scrape_page(repo, a, "甲野花子", "乙川花子")
    review = (await repo.list_facet_dedup_reviews())[0][0]
    assert review.status is FacetDedupStatus.AUTO_MERGED and "第二条独立证据" in review.reason
    assert await repo.get_actor(b) is None


@pytest.mark.parametrize(
    ("name", "sites", "expected"),
    [
        pytest.param("甲野花子", ("minnano",), RejudgeOutcome.KEEP, id="one-other-site"),
        pytest.param("甲野花子", ("minnano", "javstash"), RejudgeOutcome.AUTO, id="two-other-sites-stand-on-their-own"),
        pytest.param("なつき", (), RejudgeOutcome.WITHDRAW, id="found-by-a-given-name"),
    ],
)
async def test_page_without_her_own_films_needs_other_sites(
    repo: Repository, name: str, sites: tuple[str, ...], expected: RejudgeOutcome
) -> None:
    """(审查第 3 轮) 同名另一人的页面 (列了作品却与她零重合) 提的待审, 对方的作品再多、只有一个别的站互列也不自动合并;
    (fork) 不靠这一页也有两个独立站点组互列时合并; 按通用名搜到的撤回, 刮削时也不提."""
    a, b = await _sougou_pair(repo, name, "乙川花子", a_films=1, b_films=2)
    row = await repo.add_pending_facet_dedup(
        FacetGroupDraft(kind=FacetKind.ACTOR, names=[name, "乙川花子"], reason="旧", source=FacetDedupSource.SOUGOUWIKI)
    )
    assert row is not None and row.id is not None
    meta = ActorMetadata(name=name, aliases=["乙川花子"], film_numbers=["B-0", "B-1"], source_url="https://wiki/1")
    await _give_snapshot(repo, a, "sougouwiki", meta, common=0)
    for site in sites:
        await _give_snapshot(repo, a, site, ActorMetadata(name=name, aliases=["乙川花子"]))
    p = await preview(repo, RejudgeKind.FACET_DEDUP, _hot())
    assert outcome_of(p, row.id) is expected
    if expected is RejudgeOutcome.KEEP:
        assert "作品表对不上" in p.samples["keep"][0].reason
    outcome = await StageNameUpdater(repo, _hot()).apply(a, meta)
    assert outcome.merged == int(expected is RejudgeOutcome.AUTO) and outcome.pending == 0
    assert (await repo.get_actor(b) is None) is (expected is RejudgeOutcome.AUTO)


async def _set_gender(repo: Repository, actor_id: int, gender: ActorGender) -> None:
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.gender = gender
    await repo.save_actor(actor)


async def _set_film_raw(repo: Repository, number: str, raw: dict) -> None:
    from amane.db.models import Metadata

    async with repo._write_session() as session:
        film = (await session.exec(select(Metadata).where(Metadata.number == number))).one()
        film.raw = raw
        session.add(film)
        await session.commit()


async def test_gender_contradiction_blocks_even_with_enough_films(repo: Repository) -> None:
    """一方是男优: 即使独立作品够 (老路径) 或有第二条证据都不自动合并, 理由写明性别不同."""
    hot = _hot()
    a, b, row = await _pending_pair(repo, "甲野花子", "乙川花子")
    await _give_snapshot(repo, a, "minnano", ActorMetadata(name="甲野花子", aliases=["乙川花子"]))
    await _set_gender(repo, b, ActorGender.MALE)
    p = await preview(repo, RejudgeKind.FACET_DEDUP, hot)
    assert outcome_of(p, row) is RejudgeOutcome.KEEP and "性别不同" in p.samples["keep"][0].reason
    await repo.upsert_metadata("B-1", actors=["乙川花子"])  # 独立作品够了的老路径同样挡
    await repo.upsert_metadata("B-2", actors=["乙川花子"])
    p = await preview(repo, RejudgeKind.FACET_DEDUP, hot)
    assert outcome_of(p, row) is RejudgeOutcome.KEEP and "性别不同" in p.samples["keep"][0].reason


async def test_cast_list_listing_both_apart_blocks_merge(repo: Repository) -> None:
    """某个来源的出演名单把两人分开列: 是两个人, 不自动合并 (有第二条证据也一样)."""
    hot = _hot()
    a, _b, row = await _pending_pair(repo, "甲野花子", "乙川花子")
    await _give_snapshot(repo, a, "minnano", ActorMetadata(name="甲野花子", aliases=["乙川花子"]))
    await _set_film_raw(repo, "MY-1", {"dmm": {"actors": [{"name": "甲野花子"}, {"name": "乙川花子"}]}})
    p = await preview(repo, RejudgeKind.FACET_DEDUP, hot)
    assert outcome_of(p, row) is RejudgeOutcome.KEEP and "分开列" in p.samples["keep"][0].reason


async def test_weak_name_site_id_without_film_overlap_is_not_evidence(repo: Repository) -> None:
    """乙是弱名 (不含汉字假名): 只靠站点 id 一致 (没有作品重合) 不算; 有作品重合才算."""
    hot = _hot()
    await repo.upsert_metadata("MY-1", actors=["甲野花子"])
    await repo.upsert_metadata("ELSE-1", actors=["YURI"])
    a, b = await _female(repo, "甲野花子"), await _female(repo, "YURI")
    ids = {"avbase": "4826"}
    await _give_snapshot(repo, b, "avbase", ActorMetadata(name="甲野花子", provider_ids=ids), common=0)
    handler = ActorScrapeHandler(
        repo,
        _Factory(
            {"sougouwiki": _Crawler(ActorMetadata(name="甲野花子", aliases=["YURI"], film_numbers=["MY-1", "B-1"]))}
        ),
        AsyncMock(),
        hot,
        web_client=None,
    )
    assert (await handler.handle(ActorScrapePayload(actor_id=a))).success
    row = (await repo.list_facet_dedup_reviews())[0][0]
    assert row.id is not None and row.status is FacetDedupStatus.PENDING
    await _give_snapshot(
        repo, a, "avbase", ActorMetadata(name="甲野花子", aliases=["YURI"], provider_ids=ids), common=0
    )
    assert outcome_of(await preview(repo, RejudgeKind.FACET_DEDUP, hot), row.id) is RejudgeOutcome.KEEP
    await _give_snapshot(
        repo, a, "avbase", ActorMetadata(name="甲野花子", aliases=["YURI"], provider_ids=ids), common=1
    )
    await _give_snapshot(repo, b, "avbase", ActorMetadata(name="甲野花子", provider_ids=ids), common=1)
    assert outcome_of(await preview(repo, RejudgeKind.FACET_DEDUP, hot), row.id) is RejudgeOutcome.AUTO


async def test_current_name_held_by_other_actor_uses_second_evidence(repo: Repository) -> None:
    """刮削时 sougouwiki 记载的最新艺名已是另一个演员的名字 (现名占用那一支): 佐证不足时同样看第二条证据."""
    a, b = await _sougou_pair(repo, "甲野花子", "乙川花子", a_films=1, b_films=1)
    await _give_snapshot(repo, a, "minnano", ActorMetadata(name="甲野花子", aliases=["乙川花子"]))
    meta = ActorMetadata(
        name="甲野花子", current_name="乙川花子", aliases=["甲野花子", "乙川花子"], film_numbers=["A-0", "B-0"]
    )
    handler = ActorScrapeHandler(repo, _Factory({"sougouwiki": _Crawler(meta)}), AsyncMock(), _hot(), web_client=None)
    assert (await handler.handle(ActorScrapePayload(actor_id=a))).success
    review = (await repo.list_facet_dedup_reviews())[0][0]
    assert review.status is FacetDedupStatus.AUTO_MERGED and "第二条独立证据" in review.reason
    assert (await repo.get_actor(a)) is None or (await repo.get_actor(b)) is None


async def test_scrape_time_gender_difference_goes_to_pending_with_reason(repo: Repository) -> None:
    """刮削时碰到反证: 不自动合并, 但提待审 (与重审 KEEP 同口径), 理由写具体反证, 不悄悄漏掉."""
    a, b = await _sougou_pair(repo, "甲野花子", "乙川花子", a_films=1, b_films=1)
    await _set_gender(repo, b, ActorGender.MALE)
    await _give_snapshot(repo, a, "minnano", ActorMetadata(name="甲野花子", aliases=["乙川花子"]))
    await _scrape_page(repo, a, "甲野花子", "乙川花子")
    rows, total = await repo.list_facet_dedup_reviews()
    assert total == 1 and rows[0].status is FacetDedupStatus.PENDING and "性别不同" in rows[0].reason
    assert await repo.get_actor(b) is not None


async def test_scrape_time_current_name_held_with_conflict_goes_to_pending(repo: Repository) -> None:
    """现名被另一演员占用那一支遇到反证 (出演名单分开列): 也提待审而不是合并或跳过.

    名字与展示名的联系要够两处 (页面互列 + 官方署名括号), 只有一处时这一页本身就不用了."""
    a, b = await _sougou_pair(repo, "甲野花子", "乙川花子", a_films=1, b_films=1)
    await _give_snapshot(repo, a, "minnano", ActorMetadata(name="甲野花子", aliases=["乙川花子"]))
    casts = {"dmm": ["甲野花子", "乙川花子"], "r18dev": ["甲野花子（乙川花子）"]}
    await _set_film_raw(repo, "A-0", {s: {"actors": [{"name": n} for n in names]} for s, names in casts.items()})
    meta = ActorMetadata(
        name="甲野花子", current_name="乙川花子", aliases=["甲野花子", "乙川花子"], film_numbers=["A-0", "B-0"]
    )
    handler = ActorScrapeHandler(repo, _Factory({"sougouwiki": _Crawler(meta)}), AsyncMock(), _hot(), web_client=None)
    assert (await handler.handle(ActorScrapePayload(actor_id=a))).success
    rows, total = await repo.list_facet_dedup_reviews()
    assert total == 1 and rows[0].status is FacetDedupStatus.PENDING and "分开列" in rows[0].reason
    assert await repo.get_actor(b) is not None


async def test_multi_cast_film_listed_by_other_site_is_not_evidence(repo: Repository) -> None:
    """其它站作品表列出的对方独有影片, 若库里这部片挂着多名演员 (名单可能不全), 不当作品证据."""
    hot = _hot()
    a, _b, row = await _pending_pair(repo, "甲野花子", "乙川花子")
    await repo.upsert_metadata("B-9", actors=["乙川花子", "丙丙丙"])
    await _give_snapshot(repo, a, "javdb", ActorMetadata(name="甲野花子", film_numbers=["B-9"]))
    assert outcome_of(await preview(repo, RejudgeKind.FACET_DEDUP, hot), row) is RejudgeOutcome.KEEP
    await repo.upsert_metadata("B-8", actors=["乙川花子"])  # 单人片就算
    await _give_snapshot(repo, a, "javdb", ActorMetadata(name="甲野花子", film_numbers=["B-9", "B-8"]))
    assert outcome_of(await preview(repo, RejudgeKind.FACET_DEDUP, hot), row) is RejudgeOutcome.AUTO


async def test_pair_itself_is_not_counted_as_shared_alias(repo: Repository) -> None:
    """两个重复实体互相挂着对方的别名: 这一对本身不算「多人共用」; 别的实体也挂着同一个名字才算真共用."""
    from amane.handlers.actor_stage_name import StageNameUpdater

    await _sougou_pair(repo, "甲野花子", "乙川花子", a_films=1, b_films=1)
    [a] = await repo.get_actors_by_names(["甲野花子"])
    [b] = await repo.get_actors_by_names(["乙川花子"])
    assert a.id is not None and b.id is not None
    await repo.add_actor_alias(a.id, "乙川花子")
    await repo.add_actor_alias(b.id, "甲野花子")
    await repo.upsert_metadata("C-0", actors=["丙田花子"])
    c = await _female(repo, "丙田花子")
    await repo.add_actor_alias(c, "乙川花子")  # 第三个实体也挂着: 对 乙川花子 来说 甲 + 丙 = 两个别的实体
    updater = StageNameUpdater(repo, _hot())
    meta = ActorMetadata(name="某页面", aliases=["乙川花子"], film_numbers=["B-0"])
    # 不排除这一对时 (没传 owner) 甲 + 丙 = 2 个实体挂着, 判共用; 排除甲后只剩丙, 不算
    assert await updater.link_weakness(b, meta, 1) is not None
    assert await updater.link_weakness(b, meta, 1, "甲野花子") is None
    # 真多人共用 (另有第四个实体也挂着): 排除这一对之后仍是共用
    await repo.upsert_metadata("D-0", actors=["丁山花子"])
    d = await _female(repo, "丁山花子")
    await repo.add_actor_alias(d, "乙川花子")
    assert await updater.link_weakness(b, meta, 1, "甲野花子") is not None


async def test_current_name_branch_weak_link_is_skipped_before_conflict(repo: Repository) -> None:
    """现名被占用那一支: 先看连接强弱, 弱连接 (只靠多人共用别名) 不提待审, 与重审同口径."""
    a, b = await _sougou_pair(repo, "甲野花子", "乙川花子", a_films=1, b_films=1)
    for i, name in enumerate(("丙田花子", "丁山花子")):
        await repo.upsert_metadata(f"S-{i}", actors=[name])
        await repo.add_actor_alias(await _female(repo, name), "乙川花子")
    await _set_gender(repo, b, ActorGender.MALE)
    meta = ActorMetadata(name="甲野花子", current_name="乙川花子", aliases=["乙川花子"], film_numbers=["B-0"])
    handler = ActorScrapeHandler(repo, _Factory({"sougouwiki": _Crawler(meta)}), AsyncMock(), _hot(), web_client=None)
    assert (await handler.handle(ActorScrapePayload(actor_id=a))).success
    assert (await repo.list_facet_dedup_reviews())[1] == 0


async def test_cast_list_apart_overridden_by_two_sites_auto_merges(repo: Repository) -> None:
    """名单分开列被 >=2 个独立站点组的别名互列推翻: 可自动合并, 理由写明; 只有 1 站时仍交人工."""
    hot = _hot()
    a, _b, row = await _pending_pair(repo, "甲野花子", "乙川花子")
    await _give_snapshot(repo, a, "minnano", ActorMetadata(name="甲野花子", aliases=["乙川花子"]))
    await _set_film_raw(repo, "MY-1", {"dmm": {"actors": [{"name": "甲野花子"}, {"name": "乙川花子"}]}})
    assert outcome_of(await preview(repo, RejudgeKind.FACET_DEDUP, hot), row) is RejudgeOutcome.KEEP
    await _give_snapshot(repo, a, "javdb", ActorMetadata(name="甲野花子", aliases=["乙川花子"]))
    p = await preview(repo, RejudgeKind.FACET_DEDUP, hot)
    assert outcome_of(p, row) is RejudgeOutcome.AUTO and "别名推翻" in p.samples["auto"][0].reason


@pytest.mark.parametrize(
    ("change", "outcome"),
    [
        pytest.param("none", RejudgeOutcome.KEEP, id="页面名字仍是对方展示名: 保持待审"),
        pytest.param("shared", RejudgeOutcome.WITHDRAW, id="页面名字后来成了多人共用的别名: 撤回"),
        pytest.param("no_films", RejudgeOutcome.WITHDRAW, id="对方没有作品了: 影片写入时就撤回"),
        pytest.param("gone", RejudgeOutcome.WITHDRAW, id="对方名字已不存在: 撤回"),
    ],
)
async def test_cast_name_pending_is_rejudged_with_the_stage_name_rules(
    repo: Repository, change: str, outcome: RejudgeOutcome
) -> None:
    """(fork) 影片侧证据提出的 ``cast_name`` 待审: 与生成时同一口径重判, 只撤回不合并."""
    cast: dict[str, dict[str, object]] = {
        site: {"actors": [{"name": name, "gender": "female"}]}
        for site, name in (("javbus", "有本紗世"), ("javdb", "元木小夜"))
    }
    await repo.upsert_metadata("HUNT-783", actors=["元木小夜"], release="2020-03-01", raw=cast)
    await repo.upsert_metadata("OTHER-1", actors=["有本紗世"], release="2020-03-01")
    a = await _female(repo, "元木小夜")
    b = await _female(repo, "有本紗世")
    hot = HotSettings(
        actor_scraping=ActorScrapingConfig(
            profile_sites=[SiteName.MINNANO], image_sites=[], download_images=False, auto_push=False
        )
    )
    page = ActorMetadata(name="有本紗世", current_name="有本紗世", film_numbers=["ZZZ-001"])
    handler = ActorScrapeHandler(repo, _Factory({"minnano": _Crawler(page)}), AsyncMock(), hot, web_client=None)
    assert (await handler.handle(ActorScrapePayload(actor_id=a, use_cache=set()))).success
    [row] = [r for r in (await repo.list_facet_dedup_reviews())[0] if r.source is FacetDedupSource.CAST_NAME]
    assert row.id is not None
    if change == "shared":
        for name, number in (("丙野花子", "C-1"), ("丁野花子", "D-1")):
            await repo.upsert_metadata(number, actors=[name])
            await repo.add_actor_alias(await _female(repo, name), "有本紗世")
    elif change == "no_films":
        await repo.upsert_metadata("OTHER-1", actors=["別人"])
        # 对方成了空条目, 在影片写入的同一事务里被清掉, 待审跟着撤回 (``orphans.py::prune_dropped_facets``), 不必等重审
        [after] = (await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.WITHDRAWN]))[0]
        assert after.id == row.id and await repo.get_actors_by_names(["有本紗世"]) == []
        return
    elif change == "gone":
        async with repo._write_session() as session:
            other = await session.get(Actor, b)
            assert other is not None
            other.name = "有本紗世改"
            session.add(other)
            await session.commit()
    p = await preview(repo, RejudgeKind.FACET_DEDUP, hot)
    assert outcome_of(p, row.id) is outcome
    await assert_no_forbidden_tasks(repo)


async def test_solo_credit_votes_outweigh_separate_pages_until_they_are_gone(repo: Repository) -> None:
    """(fork) 两人在 avbase、javstash 各有一页、胸围差很大, 但单人片里别的来源把一位署成另一位: 照样提, 重审不撤; 票没了才撤."""
    names = ("虚原那りく", "虚原奈りく")
    credit: dict[str, object] = {"actors": [{"name": names[1], "gender": "female"}]}
    await repo.upsert_metadata("ZZK-050", actors=[names[0]], raw={"avbase": credit, "avwiki": credit})
    await repo.upsert_metadata("ZZK-051", actors=[names[1]])
    a, b = await _female(repo, names[0]), await _female(repo, names[1])

    def pages(name: str, number: str, bust: int) -> dict[str, ActorMetadata]:
        return {
            site: ActorMetadata(name=name, provider_ids={site: number}, bust=bust) for site in ("avbase", "javstash")
        }

    other = pages(names[1], "2", 90)
    await repo.update_actor(b, raw={site: meta.model_dump() for site, meta in other.items()}, bust=90)
    await repo.replace_actor_identity_records(
        b, [ActorIdentityDraft(site, "none", "accepted", 0, 0, "", {}, None) for site in other]
    )
    hot = HotSettings(
        actor_scraping=ActorScrapingConfig(
            profile_sites=[SiteName.AVBASE, SiteName.JAVSTASH], image_sites=[], download_images=False, auto_push=False
        )
    )
    factory = _Factory({site: _Crawler(meta) for site, meta in pages(names[0], "1", 80).items()})
    handler = ActorScrapeHandler(repo, factory, AsyncMock(), hot, web_client=None)
    assert (await handler.handle(ActorScrapePayload(actor_id=a, use_cache=set()))).success
    assert await StageNameUpdater(repo, hot).settled_names(names) is not None  # 只看资料页会判「不构成证据」
    [row] = (await repo.list_facet_dedup_reviews())[0]
    assert row.id is not None and row.status is FacetDedupStatus.PENDING and row.source is FacetDedupSource.CAST_NAME
    assert outcome_of(await preview(repo, RejudgeKind.FACET_DEDUP, hot), row.id) is RejudgeOutcome.KEEP
    await repo.upsert_metadata("ZZK-052", actors=[names[0]])
    async with repo._write_session() as session:
        film = (await session.exec(select(Metadata).where(Metadata.number == "ZZK-050"))).one()
        film.raw = {}
        session.add(film)
        await session.commit()
    assert outcome_of(await preview(repo, RejudgeKind.FACET_DEDUP, hot), row.id) is RejudgeOutcome.WITHDRAW
    await assert_no_forbidden_tasks(repo)


async def test_solo_credit_row_without_any_page_is_withdrawn_once_the_votes_are_gone(repo: Repository) -> None:
    """(fork) 两人都没有资料页 (没有可供推断的材料): 凭票提的行在票没了之后靠标记撤回."""
    names = ["虚原那りく", "虚原奈りく"]
    credit: dict[str, object] = {"actors": [{"name": names[1], "gender": "female"}]}
    await repo.upsert_metadata("ZZK-053", actors=[names[0]], raw={"avbase": credit, "avwiki": credit})
    await repo.upsert_metadata("ZZK-054", actors=[names[0]])
    await repo.upsert_metadata("ZZK-055", actors=[names[1]])
    draft = FacetGroupDraft(
        kind=FacetKind.ACTOR, names=names, reason="x", source=FacetDedupSource.CAST_NAME, namesake=True
    )
    row = await repo.add_pending_facet_dedup(draft)
    assert row is not None and row.id is not None
    hot = _hot()
    assert await StageNameUpdater(repo, hot).settled_names(names) is None
    assert outcome_of(await preview(repo, RejudgeKind.FACET_DEDUP, hot), row.id) is RejudgeOutcome.KEEP
    async with repo._write_session() as session:
        film = (await session.exec(select(Metadata).where(Metadata.number == "ZZK-053"))).one()
        film.raw = {}
        session.add(film)
        await session.commit()
    assert outcome_of(await preview(repo, RejudgeKind.FACET_DEDUP, hot), row.id) is RejudgeOutcome.WITHDRAW


_GONE, _KEPT = "虚原那りく", "虚原奈りく"


async def _solo_pair(
    repo: Repository,
    *,
    page_site: str | None = "sougouwiki",
    status: str = "accepted",
    detail: dict[str, object] | None = None,
) -> tuple[int, int]:
    """甲 (``_GONE``) 的单人片里两个来源写成乙 (``_KEPT``); 乙采信着的 ``page_site`` 页面作品表列着这部片. 返回 (甲, 乙)."""
    credit: dict[str, object] = {"actors": [{"name": _KEPT, "gender": "female"}]}
    await repo.upsert_metadata("ZZK-071", actors=[_GONE], raw={"avbase": credit, "avwiki": credit})
    await repo.upsert_metadata("ZZK-072", actors=[_KEPT])
    gone, kept = await _female(repo, _GONE), await _female(repo, _KEPT)
    if page_site is not None:
        page = ActorMetadata(name=_KEPT, film_numbers=["ZZK-071"]).model_dump(mode="json")
        await repo.update_actor(kept, raw={page_site: page})
        await repo.replace_actor_identity_records(
            kept, [ActorIdentityDraft(page_site, "confirmed", status, 0, 1, "测试", detail or {}, None)]
        )
    return gone, kept


async def _propose_namesakes(repo: Repository, actor_id: int) -> int:
    handler = ActorScrapeHandler(repo, _Factory({}), AsyncMock(), _hot(), web_client=None)
    return await handler._propose_cast_namesakes(actor_id)


async def _namesake_row(repo: Repository) -> int:
    row = await repo.add_pending_facet_dedup(
        FacetGroupDraft(
            kind=FacetKind.ACTOR, names=[_GONE, _KEPT], reason="x", source=FacetDedupSource.CAST_NAME, namesake=True
        )
    )
    assert row is not None and row.id is not None
    return row.id


@pytest.mark.parametrize("scraped", [0, 1])
async def test_three_groups_merge_the_solo_credit_pair(repo: Repository, scraped: int) -> None:
    ids = await _solo_pair(repo)
    pending = await _namesake_row(repo)

    survivor = await _propose_namesakes(repo, ids[scraped])

    assert survivor == ids[1]
    assert await repo.get_actor(ids[0]) is None
    assert _GONE in await repo.get_actor_aliases(survivor)
    rows = {row.id: row for row in (await repo.list_facet_dedup_reviews())[0]}
    assert rows.pop(pending).status is FacetDedupStatus.WITHDRAWN
    [merged] = rows.values()
    assert merged.status is FacetDedupStatus.AUTO_MERGED and merged.decided_canonical == _KEPT
    assert merged.id is not None
    assert await repo.undo_facet_group(merged.id) is not None
    [restored] = await repo.get_actors_by_names([_GONE])
    assert restored.id is not None
    await _propose_namesakes(repo, restored.id)  # 撤销过: 不再合, 也不再提
    after = (await repo.list_facet_dedup_reviews())[0]
    assert len(after) == 2 and not [r for r in after if r.status is FacetDedupStatus.PENDING]


async def _split_pages(repo: Repository, ids: tuple[int, int], sites: tuple[str, ...]) -> None:
    """各站给两人各立一页 (站点编号不同), 保留已有的页面与身份记录."""
    for index, actor_id in enumerate(ids):
        actor = await repo.get_actor(actor_id)
        assert actor is not None
        for site in sites:
            meta = ActorMetadata(name=actor.name, provider_ids={site: f"id{index}"})
            await _give_snapshot(repo, actor_id, site, meta, common=0)


@pytest.mark.parametrize(
    "blocker",
    [
        "two_groups",
        "same_group",
        "copying_sites",
        "fill_only",
        "not_accepted",
        "birthday",
        "dmm",
        "r18dev",
        "listed_apart",
        "body",
        "bust_without_pages",
        "bust_pages_differ",
        "split_three_groups",
        "as_often_written_as_own",
        "two_people",
        "third_person_unlike",
    ],
)
async def test_solo_credit_pair_is_only_queued(repo: Repository, blocker: str) -> None:
    page_site = {"two_groups": None, "same_group": "avbase"}.get(blocker, "sougouwiki")
    gone, kept = await _solo_pair(
        repo,
        page_site=page_site,
        status="held" if blocker == "not_accepted" else "accepted",
        detail={"fill_only": True} if blocker == "fill_only" else None,
    )
    if blocker == "birthday":
        await repo.update_actor(gone, birthday="1990-01-01")
        await repo.update_actor(kept, birthday="1992-02-02")
    elif blocker == "dmm":
        await repo.record_actor_site_ids([(_GONE, "dmm", "11"), (_KEPT, "dmm", "22")])
    elif blocker == "r18dev":
        await repo.record_actor_site_ids([(_GONE, "r18dev", "11"), (_KEPT, "r18dev", "22")])
    elif blocker == "copying_sites":  # minnano 与 sougouwiki 互相照抄: sougouwiki 的作品表不另算一组
        credit: dict[str, object] = {"actors": [{"name": _KEPT, "gender": "female"}]}
        await _set_film_raw(repo, "ZZK-071", {"avwiki": credit, "minnano": credit})
    elif blocker in ("bust_without_pages", "bust_pages_differ"):
        for actor_id, bust, waist in ((gone, 83, 59), (kept, 93, 61)):
            await repo.update_actor(actor_id, height=157, bust=bust, waist=59, hip=87)
            if blocker == "bust_pages_differ":
                actor = await repo.get_actor(actor_id)
                assert actor is not None
                page = ActorMetadata(name=actor.name, height=157, bust=bust, waist=waist, hip=87, cup="I")
                await _give_snapshot(repo, actor_id, "av_league", page, common=0)
    elif blocker == "split_three_groups":
        await _split_pages(repo, (gone, kept), ("javdb", "javstash", "stashdb"))
    elif blocker == "as_often_written_as_own":
        theirs: dict[str, object] = {"actors": [{"name": _KEPT, "gender": "female"}]}
        own: dict[str, object] = {"actors": [{"name": _GONE, "gender": "female"}]}
        raw = {"avbase": theirs, "avwiki": theirs, "dmm": own, "javdb": own, "javbus": own}
        await _set_film_raw(repo, "ZZK-071", raw)
    elif blocker == "third_person_unlike":
        third: dict[str, object] = {"actors": [{"name": "架空花子", "gender": "female"}]}
        await repo.upsert_metadata("ZZK-075", actors=[_GONE], raw={"javdb": third})
        await repo.upsert_metadata("ZZK-076", actors=["架空花子"])
    elif blocker == "listed_apart":
        both = [{"name": name, "gender": "female"} for name in (_GONE, _KEPT)]
        await _set_film_raw(repo, "ZZK-072", {"javdb": {"actors": both}})
    elif blocker == "body":
        await repo.update_actor(gone, height=150, bust=80, waist=55, hip=80)
        await repo.update_actor(kept, height=170, bust=95, waist=65, hip=95)
    elif blocker == "two_people":
        other: dict[str, object] = {"actors": [{"name": "虚原那りこ", "gender": "female"}]}
        await repo.upsert_metadata("ZZK-073", actors=[_GONE], raw={"avbase": other, "avwiki": other})
        await repo.upsert_metadata("ZZK-074", actors=["虚原那りこ"])

    assert await _propose_namesakes(repo, gone) == gone

    assert await repo.get_actor(gone) is not None and await repo.get_actor(kept) is not None
    rows = (await repo.list_facet_dedup_reviews())[0]
    assert {_GONE, _KEPT} in [set(row.names) for row in rows]
    assert [row.status for row in rows] == [FacetDedupStatus.PENDING] * (2 if blocker == "two_people" else 1)


async def test_rejected_solo_credit_pair_is_neither_merged_nor_proposed_again(repo: Repository) -> None:
    gone, kept = await _solo_pair(repo)
    await repo.reject_facet_dedup(await _namesake_row(repo))
    await _propose_namesakes(repo, gone)
    assert await repo.get_actor(gone) is not None and await repo.get_actor(kept) is not None
    [row] = (await repo.list_facet_dedup_reviews())[0]
    assert row.status is FacetDedupStatus.REJECTED


async def test_one_wrong_bust_on_the_same_site_does_not_block_the_merge(repo: Repository) -> None:
    gone, kept = await _solo_pair(repo)
    sites = {gone: ["av_league"], kept: ["av_league", "sougouwiki"]}
    for actor_id, bust in ((gone, 83), (kept, 93)):
        actor = await repo.get_actor(actor_id)
        assert actor is not None
        page = ActorMetadata(name=actor.name, height=157, bust=bust, waist=59, hip=87, cup="I")
        raw = {**(actor.raw or {}), "av_league": page.model_dump(mode="json")}
        await repo.update_actor(actor_id, raw=raw, height=157, bust=bust, waist=59, hip=87)
        await repo.replace_actor_identity_records(
            actor_id,
            [ActorIdentityDraft(site, "confirmed", "accepted", 0, 1, "测试", {}, None) for site in sites[actor_id]],
        )

    assert await _propose_namesakes(repo, gone) == kept


async def test_two_split_page_groups_do_not_block_the_merge(repo: Repository) -> None:
    gone, kept = await _solo_pair(repo)
    await _split_pages(repo, (gone, kept), ("javdb", "javstash"))
    assert await _propose_namesakes(repo, gone) == kept


async def test_merge_undone_from_the_rejudge_log_is_not_redone(repo: Repository) -> None:
    """从重审日志撤销后行退回待审 (不算用户判过): 之后刮削与重审都不再自动合."""
    gone, _kept = await _solo_pair(repo)
    row = await _namesake_row(repo)
    hot = _hot()
    await run(repo, RejudgeKind.FACET_DEDUP, hot)
    assert await repo.get_actor(gone) is None
    [entry] = (await repo.list_rejudge_log(row_id=row))[0]
    assert entry.id is not None
    assert await repo.undo_facet_group(row, rejudge_log_id=entry.id) is not None
    [restored] = await repo.get_actors_by_names([_GONE])
    assert restored.id is not None

    assert await _propose_namesakes(repo, restored.id) == restored.id
    assert outcome_of(await preview(repo, RejudgeKind.FACET_DEDUP, hot), row) is RejudgeOutcome.KEEP
    await run(repo, RejudgeKind.FACET_DEDUP, hot)

    assert await repo.get_actors_by_names([_GONE])
    [review] = (await repo.list_facet_dedup_reviews())[0]
    assert review.id == row and review.status is FacetDedupStatus.PENDING


async def test_two_merges_sharing_an_actor_with_conflicting_sides_are_held(repo: Repository) -> None:
    """两行各自够自动合并、都并进同一位, 而被并的两位生日不同: 整块转待审."""
    other = "虚原乃りく"
    _gone, kept = await _solo_pair(repo)
    credit: dict[str, object] = {"actors": [{"name": _KEPT, "gender": "female"}]}
    await repo.upsert_metadata("ZZK-077", actors=[other], raw={"avbase": credit, "avwiki": credit})
    page = ActorMetadata(name=_KEPT, film_numbers=["ZZK-071", "ZZK-077"])
    await _give_snapshot(repo, kept, "sougouwiki", page)
    for name, birthday in ((_GONE, "1990-01-01"), (other, "1992-02-02")):
        actor_id = await _female(repo, name)
        await repo.update_actor(actor_id, birthday=birthday)
    rows: list[int] = []
    for name in (_GONE, other):
        draft = FacetGroupDraft(
            kind=FacetKind.ACTOR, names=[name, _KEPT], reason="x", source=FacetDedupSource.CAST_NAME, namesake=True
        )
        row = await repo.add_pending_facet_dedup(draft)
        assert row is not None and row.id is not None
        rows.append(row.id)

    result = await preview(repo, RejudgeKind.FACET_DEDUP, _hot())

    assert [outcome_of(result, row) for row in rows] == [RejudgeOutcome.KEEP, RejudgeOutcome.KEEP]
    assert all("整块转待审" in sample.reason for sample in result.samples["keep"])


@pytest.mark.parametrize("enough", [True, False])
async def test_solo_credit_row_is_merged_by_rejudge_only_with_three_groups(repo: Repository, enough: bool) -> None:
    gone, _kept = await _solo_pair(repo, page_site="sougouwiki" if enough else None)
    row = await _namesake_row(repo)
    hot = _hot()

    wanted = RejudgeOutcome.AUTO if enough else RejudgeOutcome.KEEP
    assert outcome_of(await preview(repo, RejudgeKind.FACET_DEDUP, hot), row) is wanted
    await run(repo, RejudgeKind.FACET_DEDUP, hot)

    [review] = (await repo.list_facet_dedup_reviews())[0]
    assert review.status is (FacetDedupStatus.AUTO_MERGED if enough else FacetDedupStatus.PENDING)
    assert (await repo.get_actor(gone) is None) is enough
    if enough:
        assert await repo.undo_facet_group(row) is not None
        assert await repo.get_actors_by_names([_GONE])


@pytest.mark.parametrize(
    ("linked", "detail", "expected"),
    [
        (True, {"rival_page": True}, RejudgeOutcome.KEEP),
        (False, {"rival_page": True}, RejudgeOutcome.KEEP),
        (True, {}, RejudgeOutcome.WITHDRAW),
    ],
    ids=["alias-linked", "names-unrelated", "page-already-given-away"],
)
async def test_q328_site_id_row_stays_only_while_a_page_waits_for_it(
    repo: Repository, linked: bool, detail: dict[str, object], expected: RejudgeOutcome
) -> None:
    """(fork, Q328) 两人同一站点编号的待审: 一方那页因它挂起 (``rival_page``) 才不撤回, 名字连不连得上都一样; 页已判给对方的照旧撤."""
    await repo.upsert_metadata("Q328-1", actors=["甲野なつき"])
    await repo.upsert_metadata("Q328-2", actors=["なつき"])
    first, second = await _female(repo, "甲野なつき"), await _female(repo, "なつき")
    if linked:
        await repo.update_actor(first, aliases=["なつき"])
    for actor_id, name, status in ((first, "甲野なつき", "accepted"), (second, "なつき", "held")):
        page = ActorMetadata(name=name, provider_ids={"javdb": "AbCdE"})
        await _give_snapshot(repo, actor_id, "javdb", page, status=status, detail=detail if status == "held" else None)
    row = await repo.add_pending_facet_dedup(
        FacetGroupDraft(
            kind=FacetKind.ACTOR,
            names=["甲野なつき", "なつき"],
            reason="两人给着同一个 javdb 编号",
            source=FacetDedupSource.SITE_ID,
        )
    )
    assert row is not None and row.id is not None
    p = await preview(repo, RejudgeKind.FACET_DEDUP, _hot())
    assert outcome_of(p, row.id) is expected, {k: [s.reason for s in v] for k, v in p.samples.items()}


async def test_q328_rerun_picks_actors_whose_held_page_lost_its_review(repo: Repository) -> None:
    """(fork, Q328) 存量: 页挂着 (``rival_page``) 而这一对已没有待审的挑出来重刮; 还有待审的不挑."""
    from amane.handlers import rule_targets

    ids: dict[str, int] = {}
    for number, name in enumerate(("甲野花子", "乙川春香", "丙田夏美", "丁山秋子")):
        await repo.upsert_metadata(f"Q328-R{number}", actors=[name])
        ids[name] = await _female(repo, name)
    for name, other in (("乙川春香", "甲野花子"), ("丁山秋子", "丙田夏美")):
        page = ActorMetadata(name=other, provider_ids={"javdb": name})
        detail: dict[str, object] = {"rival_page": True, "page_claims": [ids[other]]}
        await _give_snapshot(repo, ids[name], "javdb", page, status="held", detail=detail)
    await repo.add_pending_facet_dedup(
        FacetGroupDraft(
            kind=FacetKind.ACTOR,
            names=["丙田夏美", "丁山秋子"],
            reason="两人给着同一个 javdb 编号",
            source=FacetDedupSource.SITE_ID,
        )
    )
    assert "actor-q328-stranded-page" in rule_targets.ACTOR_TARGETS
    picked = await rule_targets.actor_targets(["actor-q328-stranded-page"], repo, sorted(ids.values()))
    assert list(picked) == [ids["乙川春香"]]


async def test_q569_pair_with_settled_and_differing_profiles_is_withdrawn(repo: Repository) -> None:
    """(fork, Q569) 两边各有三个独立站点组写定不同的生日与身高, 只有一个站把两个名字挂在同一页: 重审撤回."""
    names = ("春野さくら子", "夏川ひまわり")
    for number, name in zip(("Q569-1", "Q569-2"), names, strict=True):
        await repo.upsert_metadata(number, actors=[name])
    for name, birthday, height in ((names[0], "2001-11-08", 155), (names[1], "1998-06-30", 161)):
        actor_id = await _female(repo, name)
        for site in ("minnano", "javstash", "av_league"):
            page = ActorMetadata(name=name, birthday=birthday, height=height)
            await _give_snapshot(repo, actor_id, site, page)
        await _give_snapshot(repo, actor_id, "javdb", ActorMetadata(name=name, provider_ids={"javdb": "AbCdE"}))
    row = await repo.add_pending_facet_dedup(
        FacetGroupDraft(
            kind=FacetKind.ACTOR, names=list(names), reason="两人给着同一个 javdb 编号", source=FacetDedupSource.SITE_ID
        )
    )
    assert row is not None and row.id is not None
    p = await preview(repo, RejudgeKind.FACET_DEDUP, _hot())
    assert outcome_of(p, row.id) is RejudgeOutcome.WITHDRAW, {k: [s.reason for s in v] for k, v in p.samples.items()}


async def test_sync_nfo_needs_the_request_too(repo: Repository) -> None:
    """(Q429) 设置开着但这次重审没勾同步 NFO 时, 也不改片库."""
    from amane.db.models import TaskType

    hot = _hot()
    assert hot.facet_dedup.sync_nfo is True
    await _pending_pair(repo)
    await repo.upsert_metadata("B-1", actors=["乙"])
    await repo.upsert_metadata("B-2", actors=["乙"])
    await run(repo, RejudgeKind.FACET_DEDUP, hot, sync_nfo=False)
    assert not await repo.list_tasks(task_types=[TaskType.NFO_FIELD_SYNC], limit=5)
