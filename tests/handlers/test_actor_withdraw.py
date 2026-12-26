"""(fork) 站点被判不可信后, 回撤它此前写进演员档案的别名与字段 (台账 Q181 / PR 206 后续)."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from amane.aggregate.actor_identity import Assessment, Evidence, PriorVerdict, Resolution, SiteStatus
from amane.aggregate.actor_withdraw import plan_withdrawal
from amane.config import ActorScrapingConfig, HotSettings
from amane.crawlers.actor import ActorMetadata
from amane.db.models import FacetKind
from amane.db.repos import ActorCorrectionDraft
from amane.enums import ActorField, ActorGender, SiteName
from amane.handlers.actor_scrape import ActorScrapeHandler
from amane.handlers.actor_withdraw import APPLIED_BY, untrusted_sites_of
from amane.handlers.models import ActorScrapePayload

from .test_actor_scrape import _FakeActorCrawler, _FakeFactory

if TYPE_CHECKING:
    from amane.db.repository import Repository

_WRONG = ActorMetadata(name="桃谷りり", aliases=["アンナ"], birthday="1999-01-01", height=150, overview="別人の紹介")


def _plan(**kw: object):
    base = {
        "display_name": "アンナ",
        "aliases": ["桃谷りり", "手動"],
        "field_sources": {"birthday": "minnano", "height": "gfriends"},
        "values": {"birthday": "1999-01-01", "height": 150},
        "untrusted": {"minnano": "held"},
        "display_shared": True,
        "snapshots": {"minnano": _WRONG, "gfriends": ActorMetadata(name="アンナ")},
        "order": ["minnano", "gfriends"],
        "locked": (),
    }
    return plan_withdrawal(**{**base, **kw})  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("kw", "aliases", "fields"),
    [
        pytest.param({}, ["桃谷りり"], ["birthday"], id="只撤不可信站出的别名与字段, 手工别名与别站字段不动"),
        pytest.param({"untrusted": {}}, [], [], id="没有不可信的站"),
        pytest.param(
            {"display_shared": False},
            [],
            ["birthday"],
            id="held 的站: 展示名不是多人共用的短名就不撤别名 (页面主名多半只是译名 / 异体); 字段照撤",
        ),
        pytest.param(
            {"untrusted": {"minnano": "unused"}, "display_shared": False},
            [],
            ["birthday"],
            id="unused 的站同样撤字段, 别名照 held 的口径",
        ),
        pytest.param(
            {"untrusted": {"minnano": "foreign"}, "display_shared": False},
            ["桃谷りり"],
            ["birthday"],
            id="有正面证据 (作品零重合) 的站照撤, 不看展示名",
        ),
        pytest.param(
            {"untrusted": {"minnano": "suspect"}, "display_shared": False},
            ["桃谷りり"],
            ["birthday"],
            id="suspect 同样照撤",
        ),
        pytest.param(
            {"untrusted": {"minnano": "unchecked"}}, ["桃谷りり"], ["birthday"], id="unchecked 与 held 同口径"
        ),
        pytest.param(
            {"snapshots": {"minnano": _WRONG}},
            ["桃谷りり"],
            ["birthday"],
            id="没有可信站可比对 (アンナ: 站全是 held) 也照撤: 展示名是共用短名, 且没有共同名字可证明是同一人",
        ),
        pytest.param({"locked": {ActorField.ALIASES, ActorField.BIRTHDAY}}, [], [], id="锁定的别名与字段不动"),
        pytest.param(
            {"snapshots": {"minnano": _WRONG, "avbase": ActorMetadata(name="アンナ", aliases=["桃谷りり"])}},
            [],
            ["birthday"],
            id="页面与可信站除展示名外还有共同名字 (多半就是同一个人): held 的别名不撤, 字段按当前规则照撤",
        ),
        pytest.param({"aliases": ["アンナ"]}, [], ["birthday"], id="展示名本身不当别名撤"),
        pytest.param(
            {"untrusted": {"minnano": "suspect"}, "values": {"birthday": "1990-02-02", "height": 150}},
            ["桃谷りり"],
            ["birthday"],
            id="库里值与这一页快照对不上 (该站以前的另一页给的) 也照撤: 值出自这个站",
        ),
        pytest.param(
            {
                "field_sources": {"overview": "minnano", "birthplace": "minnano"},
                "values": {"overview": "别人的介绍 (译文)", "birthplace": "东京都"},
            },
            ["桃谷りり"],
            ["birthplace", "overview"],
            id="译文与快照原文对不上也照撤",
        ),
        pytest.param(
            {"untrusted": {"minnano": "held"}, "snapshots": {"gfriends": ActorMetadata(name="アンナ")}},
            [],
            ["birthday"],
            id="库里没有这个站的快照 (只有判定记录): 字段照撤",
        ),
    ],
)
def test_plan_withdrawal(kw: dict[str, object], aliases: list[str], fields: list[str]) -> None:
    plan = _plan(**kw)
    assert [a.name for a in plan.aliases] == aliases
    assert [f.field for f in plan.fields] == fields


def test_mixed_site_alias_needs_every_site_to_qualify() -> None:
    """一个别名两个不可信站都列着: 其中一个站不够格 (与可信站有共同名字) 就不撤."""
    page2 = ActorMetadata(name="桃谷りり", aliases=["アンナ", "共通名"])
    snaps = {
        "minnano": _WRONG,
        "wikipedia": page2,
        "gfriends": ActorMetadata(name="アンナ", aliases=["共通名"]),
    }
    plan = _plan(untrusted={"minnano": "held", "wikipedia": "held"}, snapshots=snaps)
    assert [a.name for a in plan.aliases] == []  # wikipedia 与可信的 gfriends 共有「共通名」


def test_plan_falls_back_to_trusted_site_or_clears() -> None:
    kept = {"gfriends": ActorMetadata(name="アンナ", birthday="2001-02-03")}
    plan = _plan(kept=kept)
    (item,) = plan.fields
    assert (item.new_value, item.new_site) == ("2001-02-03", "gfriends")
    (item,) = _plan().fields
    assert (item.new_value, item.new_site) == (None, None)
    gender = _plan(
        field_sources={"gender": "minnano"},
        values={"gender": ActorGender.FEMALE},
        snapshots={"minnano": ActorMetadata(name="桃谷りり", gender=ActorGender.FEMALE)},
    )
    assert [(f.field, f.new_value) for f in gender.fields] == [("gender", "female")]


@pytest.mark.parametrize(
    ("current", "kept", "expected"),
    [
        pytest.param(["https://a/1.jpg"], {}, ([], None), id="only-the-untrusted-page-had-it-clears"),
        pytest.param(
            ["https://a/1.jpg"],
            {"gfriends": ActorMetadata(name="アンナ", image_urls=["https://g/1.jpg"])},
            (["https://g/1.jpg"], "gfriends"),
            id="falls-back-to-a-kept-site",
        ),
        pytest.param(["/api/resources/abc"], {}, ([], None), id="materialized-local-path-is-withdrawn-too"),
    ],
)
def test_plan_withdraws_images_from_an_untrusted_site(
    current: list[str], kept: dict[str, ActorMetadata], expected: tuple[list[str], str | None] | None
) -> None:
    """(fork) 头像整份按来源站回退 (库里存的是物化后的本地地址, 与快照里的网址对不上也照撤)."""
    page = ActorMetadata(name="桃谷りり", image_urls=["https://a/1.jpg", "https://a/2.jpg"])
    plan = _plan(
        field_sources={"image_urls": "javdb"},
        values={"image_urls": current},
        untrusted={"javdb": "held"},
        display_shared=False,
        snapshots={"javdb": page},
        kept=kept,
    )
    got = [(f.new_value, f.new_site) for f in plan.fields if f.field == "image_urls"]
    assert got == ([] if expected is None else [expected])


def test_untrusted_sites_of_uses_prior_verdict_for_absent_sites() -> None:
    resolution = Resolution(status={"minnano": SiteStatus.HELD, "javdb": SiteStatus.ACCEPTED})
    prior = {
        "javdb": PriorVerdict("held", "none", None),  # 本次在场: 以本次为准
        "wikipedia": PriorVerdict("held", "none", None),
        "avbase": PriorVerdict("accepted", "confirmed", None),
    }
    assert untrusted_sites_of(resolution, prior) == {"minnano": "held", "wikipedia": "held"}
    # 用户认定可信的站不算
    assert untrusted_sites_of(resolution, prior, user_trusted={"minnano"}) == {"wikipedia": "held"}


@pytest.mark.parametrize(
    ("detail", "expected"),
    [
        ({"two_people": "乙野みく"}, {"javdb": "foreign"}),
        ({"misfiled_page": "乙野みく"}, {"javdb": "foreign"}),
        ({"generic_chain": "架空別人"}, {"javdb": "foreign"}),
        ({"excluded_actor_ids": [2]}, {"javdb": "unused"}),
    ],
)
def test_page_of_someone_else_is_withdrawn_as_foreign(detail: dict[str, object], expected: dict[str, str]) -> None:
    """页面归错人、混着两个人的: 只有它列过的别名照撤, 不看展示名是不是短名; 别的原因没用上的页面仍按收窄后的口径."""
    assessments = {
        "javdb": Assessment(Evidence.NONE, detail=detail),
        "minnano": Assessment(Evidence.CONFIRMED, detail=detail),
    }
    status = {"javdb": SiteStatus.UNUSED, "minnano": SiteStatus.ACCEPTED}
    assert untrusted_sites_of(Resolution(status=status, assessments=assessments), {}) == expected


def test_aliases_of_a_generic_chain_page_are_withdrawn() -> None:
    """通用名链认不得的页面: 只有它列过的别名撤掉, 展示名不是多人共用的短名也撤."""
    resolution = Resolution(
        status={"minnano": SiteStatus.HELD},
        assessments={"minnano": Assessment(Evidence.NONE, detail={"generic_chain": "桃谷りり"})},
    )
    untrusted = untrusted_sites_of(resolution, {})

    plan = _plan(untrusted=untrusted, display_shared=False)

    assert [a.name for a in plan.aliases] == ["桃谷りり"]


async def _seed(repo: Repository) -> int:
    await repo.upsert_metadata(number="AN-1", actors=["アンナ"])
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    actor_id = next(a.id for a in actors if a.name == "アンナ")
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.gender = ActorGender.FEMALE
    actor.birthday = "1999-01-01"
    actor.overview = "別人の紹介"
    actor.field_sources = {"birthday": "minnano", "overview": "minnano", "gender": "gfriends"}
    actor.raw = {"minnano": _WRONG.model_dump()}
    await repo.save_actor(actor, aliases=["桃谷りり", "手動"])
    # 「アンナ」是多人共用的短名: 另外两位演员也挂着这个别名
    await repo.upsert_metadata(number="AN-2", actors=["安奈", "杏奈"])
    for other in ("安奈", "杏奈"):
        found = next(a for a in (await repo.list_facets(FacetKind.ACTOR))[0] if a.name == other)
        row = await repo.get_actor(found.id)
        assert row is not None
        await repo.save_actor(row, aliases=["アンナ"])
    return actor_id


def _hot(*, withdraw: bool) -> HotSettings:
    return HotSettings(
        actor_scraping=ActorScrapingConfig(
            profile_sites=[SiteName.MINNANO, SiteName.WIKIPEDIA],
            image_sites=[SiteName.GFRIENDS],
            download_images=False,
            withdraw_untrusted=withdraw,
        )
    )


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("withdraw", [True, False])
async def test_scrape_withdraws_held_site_data_and_can_revert(repo: Repository, withdraw: bool) -> None:
    """アンナ: minnano 页面是别人 (没有作品证据, 主名不是展示名) → 未采用; 它此前写的别名 / 生日 / 简介撤回, 手工别名不动; 可按批次还原."""
    actor_id = await _seed(repo)
    factory = _FakeFactory(
        {
            "minnano": _FakeActorCrawler({"アンナ": _WRONG}),
            "wikipedia": _FakeActorCrawler(
                {"アンナ": _WRONG}
            ),  # 两个没锚定的页面互相报同一个人不算佐证 (用户 12-18 #9 只放行唯一来源)
            "gfriends": _FakeActorCrawler({"アンナ": ActorMetadata(name="アンナ")}),
        }
    )
    handler = ActorScrapeHandler(repo, factory, AsyncMock(), _hot(withdraw=withdraw), web_client=None)
    result = await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))
    assert result.success
    saved = await repo.get_actor(actor_id)
    assert saved is not None
    aliases = await repo.get_actor_aliases(actor_id)
    if not withdraw:
        assert "桃谷りり" in aliases
        assert saved.birthday == "1999-01-01"
        return
    assert aliases == ["手動"]
    assert result.result is not None and result.result.withdraw_batch_id is not None  # 批次号记进任务结果
    assert result.result.withdrawn_aliases == 1 and result.result.withdrawn_fields == 2
    assert saved.birthday is None
    assert saved.overview is None
    assert "minnano" not in saved.field_sources.values()
    assert saved.field_sources.get("gender") == "gfriends"  # 可信站的来源不动
    async with repo._session() as session:
        from sqlmodel import select

        from amane.db.models import ActorCorrection

        rows = (await session.exec(select(ActorCorrection))).all()
    assert {(r.kind, r.target) for r in rows} == {("alias", "桃谷りり"), ("field", "birthday"), ("field", "overview")}
    assert {r.applied_by for r in rows} == {APPLIED_BY}
    for batch in {r.batch_id for r in rows}:
        reverted = await repo.revert_actor_corrections(batch)
        assert reverted.skipped == []
    saved = await repo.get_actor(actor_id)
    assert saved is not None
    assert saved.birthday == "1999-01-01"
    assert saved.field_sources["birthday"] == "minnano"
    assert "桃谷りり" in await repo.get_actor_aliases(actor_id)


@pytest.mark.asyncio(loop_scope="function")
async def test_user_trusted_site_is_not_withdrawn_and_trusting_restores(repo: Repository) -> None:
    """采信: 认定后此前被撤的内容按站还原, 之后的刮削不再撤; 不影响别的站."""
    actor_id = await _seed(repo)
    factory = _FakeFactory(
        {
            "minnano": _FakeActorCrawler({"アンナ": _WRONG}),
            "wikipedia": _FakeActorCrawler(
                {"アンナ": _WRONG}
            ),  # 两个没锚定的页面互相报同一个人不算佐证 (用户 12-18 #9 只放行唯一来源)
            "gfriends": _FakeActorCrawler({"アンナ": ActorMetadata(name="アンナ")}),
        }
    )
    handler = ActorScrapeHandler(repo, factory, AsyncMock(), _hot(withdraw=True), web_client=None)
    first = await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))
    assert first.result is not None and first.result.withdrawn_aliases == 1
    assert await repo.get_actor_aliases(actor_id) == ["手動"]

    reverted = await repo.revert_site_withdrawals(actor_id, "minnano")
    assert reverted.done == 3 and reverted.skipped == []
    assert await repo.trust_actor_site(actor_id, "minnano") is True
    assert await repo.trust_actor_site(actor_id, "minnano") is False
    assert "桃谷りり" in await repo.get_actor_aliases(actor_id)
    assert (await repo.revert_site_withdrawals(actor_id, "gfriends")).done == 0  # 别的站没有被撤的内容

    again = await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))
    assert again.result is not None and again.result.withdraw_batch_id is None
    assert "桃谷りり" in await repo.get_actor_aliases(actor_id)
    assert await repo.untrust_actor_site(actor_id, "minnano") is True


@pytest.mark.asyncio(loop_scope="function")
async def test_withdrawing_overview_clears_its_translation(repo: Repository) -> None:
    """撤回简介时对应原文的译文一并清掉 (译文按原文哈希存)."""
    from amane.db.actor_overview import source_hash
    from amane.db.models import ActorOverviewTranslation, OverviewTranslationStatus

    actor_id = await _seed(repo)
    async with repo._write_session() as session:
        session.add(
            ActorOverviewTranslation(
                actor_id=actor_id,
                source_hash=source_hash(_WRONG.overview),
                status=OverviewTranslationStatus.OK,
                translated_text="别人的介绍",
            )
        )
        await session.commit()
    factory = _FakeFactory(
        {
            "minnano": _FakeActorCrawler({"アンナ": _WRONG}),
            "wikipedia": _FakeActorCrawler(
                {"アンナ": _WRONG}
            ),  # 两个没锚定的页面互相报同一个人不算佐证 (用户 12-18 #9 只放行唯一来源)
            "gfriends": _FakeActorCrawler({"アンナ": ActorMetadata(name="アンナ")}),
        }
    )
    handler = ActorScrapeHandler(repo, factory, AsyncMock(), _hot(withdraw=True), web_client=None)
    await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))
    async with repo._session() as session:
        left = await session.get(ActorOverviewTranslation, (actor_id, source_hash(_WRONG.overview)))
    assert left is None


@pytest.mark.asyncio
async def test_image_withdrawal_applies_and_reverts(repo: Repository) -> None:
    """(fork) 头像走同一张纠正表: 回退成空列表并删来源记录, 按批次还原回原地址与来源."""
    await repo.upsert_metadata("IMG-001", actors=["頭像テスト"])
    [actor] = await repo.get_actors_by_names(["頭像テスト"])
    assert actor.id is not None
    actor.image_urls = ["https://a/1.jpg"]
    actor.field_sources = {"image_urls": "javdb"}
    await repo.save_actor(actor)
    draft = ActorCorrectionDraft(
        kind="field",
        actor_id=actor.id,
        target="image_urls",
        new_value=[],
        reason="来源站点身份不可信, 字段回退",
        evidence={"source": "javdb", "fallback": None},
        sync_source=True,
    )

    assert (await repo.apply_actor_corrections("b1", [draft], applied_by=APPLIED_BY)).done == 1
    after = await repo.get_actor(actor.id)
    assert after is not None and after.image_urls == [] and "image_urls" not in (after.field_sources or {})
    assert (await repo.revert_actor_corrections("b1")).done == 1
    back = await repo.get_actor(actor.id)
    assert back is not None and back.image_urls == ["https://a/1.jpg"]
    assert (back.field_sources or {}).get("image_urls") == "javdb"


@pytest.mark.parametrize(
    ("current", "kept", "expected"),
    [
        pytest.param({"wikidata": "Q2426408"}, {}, ["wikidata"], id="only-an-untrusted-page-gave-it"),
        pytest.param(
            {"wikidata": "https://www.wikidata.org/wiki/Q2426408"}, {}, ["wikidata"], id="url-and-bare-id-are-one"
        ),
        pytest.param(
            {"wikidata": "Q2426408"},
            {"avbase": ActorMetadata(name="展示名", provider_ids={"wikidata": "Q2426408"})},
            [],
            id="a-kept-site-gives-it-too",
        ),
        pytest.param({"wikidata": "Q999"}, {}, [], id="not-from-any-snapshot-stays"),
        pytest.param(
            {"imdb": "nm17330617"},
            {"avbase": ActorMetadata(name="展示名")},
            [],
            id="no-snapshot-ever-gave-it-stays",
        ),
        pytest.param(
            {"imdb": "nm17330617"},
            {"avbase": ActorMetadata(name="展示名", provider_ids={"imdb": "nm17330617"})},
            [],
            id="adopted-snapshot-supports-it",
        ),
    ],
)
def test_plan_withdraws_provider_ids_only_untrusted_pages_gave(
    current: dict[str, str], kept: dict[str, ActorMetadata], expected: list[str]
) -> None:
    """(fork) 同一外部编号被两位演员采用: 错页 (判成整条不用) 带来的编号一起撤."""
    wrong = ActorMetadata(name="Rio", provider_ids={"wikidata": "Q2426408", "imdb": "nm1"})
    snapshots = {"wikipedia": wrong, **kept}
    plan = _plan(
        untrusted={"wikipedia": "held"},
        display_shared=False,
        snapshots=snapshots,
        kept=kept,
        provider_ids=current,
        field_sources={},
    )
    assert [p.key for p in plan.provider_ids] == expected


@pytest.mark.asyncio
async def test_provider_id_withdrawal_applies_and_reverts(repo: Repository) -> None:
    await repo.upsert_metadata("PID-001", actors=["編号テスト"])
    [actor] = await repo.get_actors_by_names(["編号テスト"])
    assert actor.id is not None
    actor.provider_ids = {"wikidata": "Q1", "minnano": "123"}
    await repo.save_actor(actor)
    draft = ActorCorrectionDraft(
        kind="provider_id",
        actor_id=actor.id,
        target="wikidata",
        new_value=None,
        reason="来源站点身份不可信, 外部编号回撤",
        evidence={"sites": ["wikipedia"], "value": "Q1"},
    )
    stale = ActorCorrectionDraft(
        kind="provider_id",
        actor_id=actor.id,
        target="minnano",
        new_value=None,
        reason="x",
        evidence={"sites": ["minnano"], "value": "999"},
    )

    result = await repo.apply_actor_corrections("p1", [draft, stale], applied_by=APPLIED_BY)
    assert result.done == 1 and any("已不是当时的值" in s for s in result.skipped)
    after = await repo.get_actor(actor.id)
    assert after is not None and after.provider_ids == {"minnano": "123"}
    assert (await repo.revert_site_withdrawals(actor.id, "wikipedia")).done == 1
    back = await repo.get_actor(actor.id)
    assert back is not None and back.provider_ids == {"minnano": "123", "wikidata": "Q1"}


def test_blocked_site_aliases_are_withdrawn_but_manual_ones_stay() -> None:
    """(用户 12-21 第 2 轮) 写入前被拦下的别名 (另一位的展示名 / 生日差 5 年以上的页面主名): 站点列过的撤, 手工加的不动;
    第 1 轮「只有弱页面列过的别名也撤」已取消."""
    weak = ActorMetadata(name="展示名", aliases=["混进来的人", "只有弱页面有的读音"])
    plan = plan_withdrawal(
        display_name="展示名",
        aliases=["混进来的人", "只有弱页面有的读音", "手工加的人"],
        field_sources={},
        values={},
        untrusted={},
        snapshots={"minnano": weak},
        blocked_aliases=["混进来的人", "手工加的人"],
    )
    assert [a.name for a in plan.aliases] == ["混进来的人"]


def test_blocked_aliases_alone_do_not_withdraw_provider_ids() -> None:
    """拦下的别名只撤别名; 没有整条不用的站时, 快照以外来源的外部编号不动."""
    plan = plan_withdrawal(
        display_name="展示名",
        aliases=[],
        field_sources={},
        values={},
        untrusted={},
        snapshots={"minnano": ActorMetadata(name="展示名")},
        kept={"minnano": ActorMetadata(name="展示名")},
        provider_ids={"fanza": "1045817"},
        blocked_aliases=["別人"],
    )
    assert not plan.provider_ids


@pytest.mark.parametrize(
    ("archived", "expected"),
    [({"imdb": {"nm17330617": "wikipedia"}}, ["imdb"]), ({"imdb": {"nm9": "wikipedia"}}, [])],
    ids=["an-archived-snapshot-gave-it", "archive-has-another-value"],
)
def test_leftover_id_needs_archived_proof(archived: dict[str, dict[str, str]], expected: list[str]) -> None:
    """(审查第 3 轮) 现存快照都没给过的编号: 归档证明是站点写进来的才清, 手填的不动."""
    kept = {"avbase": ActorMetadata(name="展示名")}
    plan = _plan(
        untrusted={"wikipedia": "held"},
        display_shared=False,
        snapshots={"wikipedia": ActorMetadata(name="Rio"), **kept},
        kept=kept,
        provider_ids={"imdb": "nm17330617"},
        field_sources={},
        archived_ids=archived,
    )
    assert [p.key for p in plan.provider_ids] == expected
