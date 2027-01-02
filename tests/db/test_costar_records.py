"""共演处置记录 (第二层 ``costar_records``): 仓库层、演员库同一人查询、身份核对、迁移 (台账 Q142)."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, text
from sqlmodel import select

from amane.aggregate.actor_merge import ActorEntity
from amane.aggregate.cast_ruling import PagePerson, rule_cast
from amane.config import HotSettings
from amane.crawlers.models import FilmActor
from amane.db.models import Actor, ActorIdentityRecord, CostarStatus
from amane.enums import ActorGender
from tests.helpers import alembic_config

if TYPE_CHECKING:
    from amane.db.repository import Repository


def _entry(name: str, status: str, reason: str | None = None) -> dict:
    return {"name": name, "status": status, "reason": reason, "sources": ["javdb"], "groups": ["javdb"], "written": {}}


@pytest.mark.asyncio
async def test_display_name_and_alias_hits_are_merged_into_one_person(repo: Repository) -> None:
    """Nia 是 A 的展示名、又是 B (伊東める) 的别名: 两个实体算一个人, 不是同名异人."""
    await repo.upsert_metadata(number="NN-1", actors=["Nia"])
    await repo.upsert_metadata(number="NN-2", actors=["伊東める(Nia)"])
    found = await repo.actor_entities_with_ambiguity(["Nia", "伊東める"])
    ids, _, ambiguous = found["Nia"]
    assert len(ids) == 2 and not ambiguous
    assert found["伊東める"][2] is False
    assert found["伊東める"][0] <= ids


@pytest.mark.asyncio
async def test_shared_alias_of_unrelated_people_is_ambiguous(repo: Repository) -> None:
    await repo.upsert_metadata(number="EE-1", actors=["Alpha(Shared)", "Beta(Shared)"])
    ids, _, ambiguous = (await repo.actor_entities_with_ambiguity(["Shared"]))["Shared"]
    assert ids == frozenset() and ambiguous
    assert (await repo.actor_entities_by_names(["Shared"]))["Shared"][0] == frozenset()


@pytest.mark.asyncio
async def test_romaji_single_credit_stays_closed_and_waits_on_a_new_film(repo: Repository) -> None:
    """认不出的罗马字单名: 以前结过案的 (来源与写法没变) 不重开; 新片记待审; 两种都不为它新建演员."""
    four = ["弥生みづき", "斎藤みなみ"]
    sources = [("dmm", [FilmActor(name="MINAMI")]), ("avbase", [FilmActor(name=n) for n in four])]
    spelled = {"弥生みづき": "Mizuki", "斎藤みなみ": "Minami"}
    identity = {
        n: ActorEntity(ids=frozenset({i}), established=True, identity_verified=True, known_names=(n, spelled[n]))
        for i, n in enumerate(four, 1)
    }
    pages = [PagePerson(n, ("sougouwiki",), (n, spelled[n]), confirmed=("sougouwiki",)) for n in four]
    ruled = rule_cast(
        [FilmActor(name="MINAMI")], [], sources, {k: [a.name for a in v] for k, v in sources}, identity, pages=pages
    )
    pending = next(e for e in ruled.entries if e["name"] == "MINAMI")
    assert (pending["status"], pending["reason"]) == ("pending", "short_name")

    old = await repo.upsert_metadata(number="RM-1", actors=four)
    new = await repo.upsert_metadata(number="RM-2", actors=four)
    assert old.id is not None and new.id is not None
    await repo.replace_costar_records(old.id, [{**pending, "status": "withdrawn", "reason": "unverified_credit"}])
    for meta_id in (old.id, new.id):
        await repo.replace_costar_records(meta_id, ruled.entries)
    states = {
        meta_id: {r.name: (r.status.value, r.reason) for r in await repo.list_costar_records(meta_id)}["MINAMI"]
        for meta_id in (old.id, new.id)
    }
    assert states == {old.id: ("withdrawn", "unverified_credit"), new.id: ("pending", "short_name")}
    assert await repo.actor_entities_by_names(["MINAMI"]) == {}


@pytest.mark.asyncio
async def test_replace_keeps_user_decisions_and_pending_listing(repo: Repository) -> None:
    meta = await repo.upsert_metadata(number="ABC-123", title="t")
    other = await repo.upsert_metadata(number="ABC-124", title="u")
    assert meta.id is not None and other.id is not None
    await repo.replace_costar_records(meta.id, [_entry("甲", "adopted"), _entry("乙", "pending", "single_source")])
    await repo.replace_costar_records(other.id, [_entry("丙", "pending", "single_source")])
    rows, total = await repo.list_costar_rows(status=CostarStatus.PENDING, offset=0, limit=1)
    assert total == 2 and len(rows) == 1 and rows[0].number == "ABC-123"
    page2, _ = await repo.list_costar_rows(status=CostarStatus.PENDING, offset=1, limit=1)
    assert page2[0].number == "ABC-124"

    pending = next(r for r in await repo.list_costar_records(meta.id) if r.name == "乙")
    assert pending.id is not None
    await repo.set_costar_decision(pending.id, CostarStatus.ADOPTED)
    assert await repo.approved_costar_names(meta.id) == ["乙"]
    # 重刮: 采纳过的行保留, 同名新行不再写 (不变回待审)
    await repo.replace_costar_records(meta.id, [_entry("乙", "pending", "single_source"), _entry("丁", "pending")])
    after = {r.name: (r.status.value, r.reason) for r in await repo.list_costar_records(meta.id)}
    assert after == {"甲": ("withdrawn", "no_longer_conflict"), "乙": ("adopted", "approved"), "丁": ("pending", None)}

    # 撤回再撤销撤回: 记录转历史, 重刮按规则重判
    assert await repo.revoke_costar(meta.id, "丁")
    revoked = next(r for r in await repo.list_costar_records(meta.id) if r.name == "丁")
    assert revoked.id is not None and await repo.revoked_costar_names(meta.id) == ["丁"]
    assert await repo.unrevoke_costar(revoked.id) is True
    assert await repo.unrevoke_costar(revoked.id) is False
    assert await repo.revoked_costar_names(meta.id) == []


@pytest.mark.asyncio
async def test_identity_check_uses_accepted_site_film_list(repo: Repository) -> None:
    await repo.upsert_metadata(number="OLD-001", actors=["確認花子", "疑惑花子", "不明花子", "占位花子"])
    async with repo._write_session() as session:
        actors = {a.name: a for a in (await session.exec(select(Actor))).all()}
        ok, bad, unknown = actors["確認花子"], actors["疑惑花子"], actors["不明花子"]
        assert ok.id and bad.id and unknown.id
        blank = actors["占位花子"]
        assert blank.id
        ids = {"ok": ok.id, "bad": bad.id, "unknown": unknown.id, "blank": blank.id}
        ok.raw = {"avbase": {"film_numbers": ["ABC-123", "XYZ-001"]}}
        unknown.raw = {"avbase": {"film_numbers": ["XYZ-001"]}}
        session.add_all(
            [
                ActorIdentityRecord(actor_id=ok.id, site="avbase", evidence="confirmed", status="accepted"),
                ActorIdentityRecord(actor_id=bad.id, site="minnano", evidence="foreign", status="foreign"),
                ActorIdentityRecord(actor_id=unknown.id, site="avbase", evidence="confirmed", status="accepted"),
            ]
        )
        session.add_all([ok, unknown])
        await session.commit()
    verdicts = await repo.costar_identity_check(
        {
            "確認花子": {ids["ok"]},
            "疑惑花子": {ids["bad"]},
            "不明花子": {ids["unknown"]},
            "占位花子": {ids["blank"]},
            "没有此人": set(),
        },
        "abc-123",
    )
    assert verdicts == {
        "確認花子": ("confirmed", frozenset({"avbase"})),
        "疑惑花子": ("suspect", frozenset()),
        # (fork, 用户 12-19) 被接受的资料站列了作品、却没有本片, 且本片没有发行日期: 不判反证 (覆盖期无从比), 退回「有资料不是占位」: profiled.
        # 有发行日期时的反证条件 (所有被接受并列了作品表的站都没有本片, 且至少一站的作品表覆盖本片发行日所在时期) 见下面 test_missing_film_*
        "不明花子": ("profiled", frozenset()),
        "占位花子": ("unknown", frozenset()),  # 占位 (没有资料、头像、站点记录, 库里只有这部): 仍是 unknown
        "没有此人": ("unknown", frozenset()),
    }
    _ = ActorGender  # 保持导入 (性别口径见聚合测试)


async def _missing_film_verdict(
    repo: Repository, release: str, sites: dict[str, dict[str, str]], extra: dict[str, dict[str, Any]] | None = None
) -> str:
    """sites: 站 -> {库里能对上的作品番号: 发行日}; 本片 (NOW-001, 发行日 ``release``) 一律不在任何站的作品表里 (除非 sites 里写了)."""
    cur = await repo.upsert_metadata(number="NOW-001", release=release, actors=["老演员"])
    works = {n: d for site in sites.values() for n, d in site.items() if n != "NOW-001"}
    for n, d in works.items():
        await repo.upsert_metadata(number=n, release=d, actors=["老演员"])
    async with repo._write_session() as session:
        actor = (await session.exec(select(Actor).where(Actor.name == "老演员"))).one()
        assert actor.id
        actor.raw = {
            site: {"film_numbers": list(works_of), **((extra or {}).get(site) or {})}
            for site, works_of in sites.items()
        }
        session.add(actor)
        session.add_all(
            ActorIdentityRecord(actor_id=actor.id, site=site, evidence="confirmed", status="accepted") for site in sites
        )
        await session.commit()
        actor_id = actor.id
    verdicts = await repo.costar_identity_check({"老演员": {actor_id}}, "NOW-001", exclude_metadata_id=cur.id)
    return verdicts["老演员"][0]


@pytest.mark.asyncio
async def test_missing_film_is_counter_evidence_only_when_the_list_covers_the_period(repo: Repository) -> None:
    # 作品表只有 2013~2015 年的作品, 本片 2010 年没列: 覆盖不到本片的时期, 不算反证 (老演员的作品表常只列一部分)
    late = {"LATE-001": "2013-01-01", "LATE-002": "2015-01-01"}
    assert await _missing_film_verdict(repo, "2010-05-01", {"avbase": late}) != "unknown"


@pytest.mark.asyncio
async def test_missing_film_inside_the_covered_period_is_counter_evidence(repo: Repository) -> None:
    span = {"SPAN-001": "2009-01-01", "SPAN-002": "2020-01-01"}
    assert await _missing_film_verdict(repo, "2012-05-01", {"avbase": span}) == "unknown"


@pytest.mark.asyncio
async def test_missing_film_is_not_counter_evidence_when_another_site_lists_it(repo: Repository) -> None:
    span = {"SPAN-001": "2009-01-01", "SPAN-002": "2020-01-01"}
    assert (
        await _missing_film_verdict(
            repo, "2012-05-01", {"avbase": span, "sougouwiki": {**span, "NOW-001": "2012-05-01"}}
        )
        == "confirmed"
    )


@pytest.mark.asyncio
async def test_hand_edited_film_table_is_not_counter_evidence(repo: Repository) -> None:
    """编辑手录的站 (列不全、films_complete 为假) 缺一部不算反证, 即使有最早日期."""
    span = {"SPAN-001": "2009-01-01", "SPAN-002": "2020-01-01"}
    verdict = await _missing_film_verdict(
        repo, "2012-05-01", {"sougouwiki": span}, {"sougouwiki": {"films_oldest": "2009-01-01"}}
    )
    assert verdict != "unknown"


@pytest.mark.asyncio
async def test_hand_edited_film_table_marked_complete_is_still_not_counter_evidence(repo: Repository) -> None:
    """页面解析得完整 (films_complete) 也一样: 手录站不等于收齐了作品."""
    span = {"SPAN-001": "2009-01-01", "SPAN-002": "2020-01-01"}
    verdict = await _missing_film_verdict(
        repo, "2012-05-01", {"sougouwiki": span}, {"sougouwiki": {"films_oldest": "2009-01-01", "films_complete": True}}
    )
    assert verdict != "unknown"


@pytest.mark.asyncio
async def test_complete_table_of_any_site_is_counter_evidence(repo: Repository) -> None:
    span = {"SPAN-001": "2009-01-01", "SPAN-002": "2020-01-01"}
    verdict = await _missing_film_verdict(
        repo, "2012-05-01", {"minnano": span}, {"minnano": {"films_complete": True, "films_oldest": "2009-01-01"}}
    )
    assert verdict == "unknown"


@pytest.mark.asyncio
async def test_film_released_after_the_snapshot_is_not_counter_evidence(repo: Repository) -> None:
    """库里对上的最晚一部是 2020 年 (之后补进的), 但快照 2015 年取回: 2018 年的片本来就不会在表里."""
    span = {"SPAN-001": "2009-01-01", "SPAN-002": "2020-01-01"}
    after = await _missing_film_verdict(
        repo, "2018-05-01", {"avbase": span}, {"avbase": {"fetched_at": "2015-01-01T00:00:00+00:00"}}
    )
    assert after != "unknown"


@pytest.mark.asyncio
async def test_identity_check_ignores_a_number_listed_only_after_the_film(repo: Repository) -> None:
    """(fork) 作品表只记番号: 表里最早的作品都比本片晚, 那个番号是同号的另一部片, 不算本片证据."""
    cur = await repo.upsert_metadata(number="NOW-002", release="2012-05-01", actors=["老演员"])
    async with repo._write_session() as session:
        actor = (await session.exec(select(Actor).where(Actor.name == "老演员"))).one()
        assert actor.id
        actor.raw = {"javdb": {"film_numbers": ["NOW-002"], "films_oldest": "2020-01-01"}}
        session.add(actor)
        session.add(ActorIdentityRecord(actor_id=actor.id, site="javdb", evidence="confirmed", status="accepted"))
        await session.commit()
        actor_id = actor.id
    verdicts = await repo.costar_identity_check({"老演员": {actor_id}}, "NOW-002", exclude_metadata_id=cur.id)
    assert verdicts["老演员"][1] == frozenset()
    # 余量按设置: 调到比相差的还大就照样算
    settings = HotSettings().actor_scraping.model_copy(update={"costar_oldest_margin_days": 3650})
    repo.set_actor_rules(lambda: settings)
    verdicts = await repo.costar_identity_check({"老演员": {actor_id}}, "NOW-002", exclude_metadata_id=cur.id)
    assert verdicts["老演员"][1] == frozenset({"javdb"})


@pytest.mark.parametrize(
    ("records", "expected"),
    [
        pytest.param(
            [("avbase", "accepted"), ("sougouwiki", "unchecked")],
            ("confirmed", frozenset({"avbase", "sougouwiki"})),
            id="放行未核对的站作品表里有本片: 也算",
        ),
        pytest.param(
            [("sougouwiki", "unchecked")], ("confirmed", frozenset({"sougouwiki"})), id="只有放行未核对的站也算"
        ),
        pytest.param(
            [("avbase", "accepted"), ("sougouwiki", "unchecked"), ("minnano", "foreign")],
            ("confirmed", frozenset({"avbase"})),
            id="有站判成不是他: 放行的站不算",
        ),
        pytest.param(
            [("sougouwiki", "unchecked"), ("minnano", "suspect")],
            ("suspect", frozenset()),
            id="只剩放行的站又有存疑: 存疑",
        ),
        pytest.param([("sougouwiki", "held")], ("suspect", frozenset()), id="主名对不上 (held) 的站不算"),
    ],
)
@pytest.mark.asyncio
async def test_identity_check_counts_unchecked_pages_listing_the_film(
    repo: Repository, records: list[tuple[str, str]], expected: tuple[str, frozenset[str]]
) -> None:
    """性别未知、库里还没有她的片 (站点结果只能放行未核对) 时, 演员页作品表里列着本片仍是这一部的证据."""
    await repo.upsert_metadata(number="OTHER-001", actors=["新人花子"])
    async with repo._write_session() as session:
        actor = (await session.exec(select(Actor).where(Actor.name == "新人花子"))).one()
        assert actor.id is not None
        actor_id = actor.id
        actor.raw = {site: {"film_numbers": ["HUNT-797", "ZZZ-001"]} for site, _ in records}
        session.add(actor)
        session.add_all(
            ActorIdentityRecord(actor_id=actor_id, site=site, evidence="none", status=status)
            for site, status in records
        )
        await session.commit()
    verdicts = await repo.costar_identity_check({"新人花子": {actor_id}}, "hunt-797")
    assert verdicts["新人花子"] == expected


def test_migration_upgrade_and_downgrade(tmp_path: Path) -> None:
    cfg = alembic_config(tmp_path / "migrate.db")
    command.upgrade(cfg, "d0a4b621e0f5")
    engine = create_engine(cfg.get_main_option("sqlalchemy.url") or "")
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO metadata (number, variant, content_type, created_at, updated_at) VALUES ('A-1', '', 'censored', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
        )
    assert "costar_records" not in inspect(engine).get_table_names()

    command.upgrade(cfg, "head")
    insp = inspect(engine)
    assert {"id", "metadata_id", "name", "status", "reason", "sources", "groups", "written"} <= {
        c["name"] for c in insp.get_columns("costar_records")
    }
    with engine.connect() as conn:  # 已有影片原样
        assert conn.execute(text("SELECT count(*) FROM metadata")).scalar_one() == 1

    command.downgrade(cfg, "d0a4b621e0f5")
    assert "costar_records" not in inspect(engine).get_table_names()
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM metadata")).scalar_one() == 1


@pytest.mark.asyncio
async def test_adopted_row_follows_the_latest_scrape_and_is_not_duplicated_by_a_new_spelling(repo: Repository) -> None:
    meta = await repo.upsert_metadata(number="ABC-125", title="t")
    assert meta.id is not None
    await repo.replace_costar_records(meta.id, [_entry("深月めい", "pending", "single_source")])
    row = (await repo.list_costar_records(meta.id))[0]
    assert row.id is not None
    await repo.set_costar_decision(row.id, CostarStatus.ADOPTED)
    # 重刮: 来源已无 -> 同一行改成「采纳后来源已无」; 换了写法 (括号别名) 也不新增一行
    await repo.replace_costar_records(meta.id, [_entry("深月めい（深月）", "source_gone", "approved")])
    rows = await repo.list_costar_records(meta.id)
    assert [(r.name, r.status.value, r.reason) for r in rows] == [("深月めい", "source_gone", "approved")]
    assert await repo.approved_costar_names(meta.id) == ["深月めい"]
    # 来源又列了他 -> 回到已补入
    await repo.replace_costar_records(meta.id, [_entry("深月めい", "adopted", "approved")])
    assert (await repo.list_costar_records(meta.id))[0].status is CostarStatus.ADOPTED
    # 撤回的行不被采纳条目改回去
    assert await repo.revoke_costar(meta.id, "深月めい")
    await repo.replace_costar_records(meta.id, [_entry("深月めい", "adopted", "approved")])
    assert (await repo.list_costar_records(meta.id))[0].status is CostarStatus.REVOKED


def test_same_person_ignores_notes_like_the_aggregation() -> None:
    from amane.db.repos.costars import _same_person

    assert not _same_person("ひな（仮名）", "ゆい（仮名）")
    assert not _same_person("みゆ（20）", "あや（20）")
    assert _same_person("葵つかさ（葵司）", "葵司")
    assert _same_person("波多野結衣", "波多野结衣")


@pytest.mark.asyncio
async def test_a_revoked_placeholder_name_does_not_swallow_another_person(repo: Repository) -> None:
    meta = await repo.upsert_metadata(number="ABC-126", title="t")
    assert meta.id is not None
    await repo.replace_costar_records(meta.id, [_entry("ひな（仮名）", "pending", "single_source")])
    assert await repo.revoke_costar(meta.id, "ひな（仮名）")
    await repo.replace_costar_records(meta.id, [_entry("ゆい（仮名）", "pending", "single_source")])
    rows = {r.name: r.status for r in await repo.list_costar_records(meta.id)}
    assert rows == {"ひな（仮名）": CostarStatus.REVOKED, "ゆい（仮名）": CostarStatus.PENDING}


@pytest.mark.asyncio
async def test_source_gone_row_can_be_revoked_and_unrevoked(repo: Repository) -> None:
    meta = await repo.upsert_metadata(number="ABC-127", title="t")
    assert meta.id is not None
    await repo.replace_costar_records(meta.id, [_entry("深月めい", "pending", "single_source")])
    row = (await repo.list_costar_records(meta.id))[0]
    assert row.id is not None
    await repo.set_costar_decision(row.id, CostarStatus.ADOPTED)
    await repo.replace_costar_records(meta.id, [_entry("深月めい", "source_gone", "approved")])
    assert (await repo.list_costar_records(meta.id))[0].status is CostarStatus.SOURCE_GONE
    assert await repo.approved_costar_names(meta.id) == ["深月めい"]
    # 来源已无的采纳行撤回: 不再算采纳, 重刮也不补
    revoked = await repo.set_costar_decision(row.id, CostarStatus.REVOKED)
    assert revoked is not None and revoked.reason is None
    assert await repo.approved_costar_names(meta.id) == []
    assert await repo.revoked_costar_names(meta.id) == ["深月めい"]
    await repo.replace_costar_records(meta.id, [_entry("深月めい", "pending", "single_source")])
    assert (await repo.list_costar_records(meta.id))[0].status is CostarStatus.REVOKED
    # 撤销撤回: 行删掉, 下次重刮按规则重判
    assert await repo.unrevoke_costar(row.id)
    assert [(r.status.value, r.reason) for r in await repo.list_costar_records(meta.id)] == [("withdrawn", "unrevoked")]
    await repo.replace_costar_records(meta.id, [_entry("深月めい", "pending", "single_source")])
    assert [(r.status, r.reason) for r in await repo.list_costar_records(meta.id)] == [
        (CostarStatus.PENDING, "single_source")
    ]


@pytest.mark.asyncio
async def test_identity_check_film_count_ignores_this_film_and_nfo_lists(repo: Repository) -> None:
    """「库里出演 >=2 部」不数本片, 也不数名单是旧 NFO 并进来的影片 (只数网上来源列出的作品)."""
    cur = await repo.upsert_metadata(number="NEW-001", actors=["常客花子"])
    await repo.upsert_metadata(number="WEB-001", actors=["常客花子"], field_sources={"actors": "javdb"})
    await repo.upsert_metadata(number="OLD-001", actors=["常客花子"], field_sources={"actors": "local_nfo"})
    async with repo._session() as session:
        actor = (await session.exec(select(Actor).where(Actor.name == "常客花子"))).one()
    assert actor.id and cur.id
    ids = {"常客花子": {actor.id}}
    # 含本片也含旧 NFO: 3 部; 排除本片、旧 NFO 并进来的不算 -> 只剩 1 部网上来源的, 不够
    assert (await repo.costar_identity_check(ids, "NEW-001", exclude_metadata_id=cur.id))["常客花子"][0] == "unknown"
    await repo.upsert_metadata(number="WEB-002", actors=["常客花子"], field_sources={"actors": "avbase"})
    assert (await repo.costar_identity_check(ids, "NEW-001", exclude_metadata_id=cur.id))["常客花子"][0] == "profiled"


@pytest.mark.asyncio
async def test_identity_check_established_needs_a_profile_and_five_web_films(repo: Repository) -> None:
    """有资料的演员库实体、库里网上来源列出的出演 (不含本片) 至少 5 部 -> established (短名规则不适用); 没资料只有出演 -> 仍 profiled."""
    cur = await repo.upsert_metadata(number="EST-000", actors=["ゆい"])
    for i in range(1, 6):
        await repo.upsert_metadata(number=f"EST-00{i}", actors=["ゆい"], field_sources={"actors": "javdb"})
    async with repo._session() as session:
        actor = (await session.exec(select(Actor).where(Actor.name == "ゆい"))).one()
    assert actor.id and cur.id
    ids = {"ゆい": {actor.id}}
    assert (await repo.costar_identity_check(ids, "EST-000", exclude_metadata_id=cur.id))["ゆい"][0] == "profiled"
    actor.height = 160
    async with repo._session() as session:
        session.add(actor)
        await session.commit()
    assert (await repo.costar_identity_check(ids, "EST-000", exclude_metadata_id=cur.id))["ゆい"][0] == "established"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("listed", "number", "expected"),
    [
        pytest.param(["SBNR-012（SBNS-012）"], "SBNS-012", {"sougouwiki"}, id="错号（正号）: 正号对得上"),
        pytest.param(["SBNR-012（SBNS-012）"], "SBNR-012", {"sougouwiki"}, id="错号本身也留着"),
        pytest.param(["SBNR-012（SBNS-012）"], "SBNS-021", set(), id="别的番号对不上"),
    ],
)
async def test_page_film_sites_split_bracketed_numbers(
    repo: Repository, listed: list[str], number: str, expected: set[str]
) -> None:
    """(fork) 演员页作品表把一条写成「错号（正号）」: 库里旧快照整串存着, 比对时两个都当候选."""
    async with repo._write_session() as session:
        actor = Actor(name="括号番号", raw={"sougouwiki": {"name": "括号番号", "film_numbers": listed}})
        session.add(actor)
        await session.flush()
        assert actor.id is not None
        session.add(ActorIdentityRecord(actor_id=actor.id, site="sougouwiki", evidence="confirmed", status="accepted"))
        await session.commit()
        actor_id = actor.id
    found = await repo.get_actor_page_film_sites([actor_id], number)
    assert found == ({actor_id: frozenset(expected)} if expected else {})


@pytest.mark.asyncio
async def test_fill_only_page_film_list_is_not_evidence(repo: Repository) -> None:
    """(fork) 只填空采用的页, 它的作品列表不当佐证."""
    await repo.upsert_metadata(number="ZZF-001", actors=["只填花子"])
    [actor] = await repo.get_actors_by_names(["只填花子"])
    assert actor.id is not None
    await repo.update_actor(actor.id, raw={"avbase": {"film_numbers": ["ABC-123"]}})
    async with repo._write_session() as session:
        record = ActorIdentityRecord(actor_id=actor.id, site="avbase", evidence="confirmed", status="accepted")
        session.add(record)
        await session.commit()
    assert await repo.get_actor_page_film_sites([actor.id], "ABC-123") == {actor.id: frozenset({"avbase"})}

    async with repo._write_session() as session:
        record.detail = {"fill_only": True}
        session.add(record)
        await session.commit()

    assert await repo.get_actor_page_film_sites([actor.id], "ABC-123") == {}
    verdicts = await repo.costar_identity_check({"只填花子": {actor.id}}, "ABC-123")
    assert verdicts["只填花子"][0] != "confirmed"


@pytest.mark.asyncio
async def test_fill_only_film_table_is_not_counter_evidence(repo: Repository) -> None:
    """(fork) 只填空采用的页缺了本片, 不当反证."""
    cur = await repo.upsert_metadata(number="NOW-001", release="2012-05-01", actors=["老演员"])
    for number, date in (("SPAN-001", "2009-01-01"), ("SPAN-002", "2020-01-01")):
        await repo.upsert_metadata(number=number, release=date, actors=["老演员"])
    async with repo._write_session() as session:
        actor = (await session.exec(select(Actor).where(Actor.name == "老演员"))).one()
        assert actor.id
        actor.raw = {"avbase": {"film_numbers": ["SPAN-001", "SPAN-002"]}}
        session.add(actor)
        record = ActorIdentityRecord(actor_id=actor.id, site="avbase", evidence="confirmed", status="accepted")
        record.detail = {"fill_only": True}
        session.add(record)
        await session.commit()
        actor_id = actor.id
    verdicts = await repo.costar_identity_check({"老演员": {actor_id}}, "NOW-001", exclude_metadata_id=cur.id)
    assert verdicts["老演员"][0] != "unknown"


def test_pending_costar_changes_compares_what_a_rewrite_would_leave() -> None:
    """(fork) 重算比待审: 用户撤回过的不算新增, 这次没取到的来源给出的不算没了."""
    from amane.db.models import CostarRecord, CostarStatus
    from amane.db.repos.costars import pending_costar_changes

    def row(name: str, status: CostarStatus, reason: str, sources: list[str]) -> CostarRecord:
        return CostarRecord(metadata_id=1, name=name, status=status, reason=reason, sources=sources, written={})

    rows = [
        row("甲野花子", CostarStatus.PENDING, "page_counter", ["sougouwiki"]),
        row("乙川桜", CostarStatus.REVOKED, "single_source", ["javbus"]),
        row("丙田泉", CostarStatus.PENDING, "single_source", ["javbus"]),
    ]
    entries = [
        {"name": "甲野花子", "status": "withdrawn", "reason": "other_film"},
        {"name": "乙川桜", "status": "pending", "reason": "single_source"},
    ]
    assert pending_costar_changes(rows, entries, None, {"javbus"}) == ["-甲野花子|page_counter"]
    assert pending_costar_changes(rows, entries) == ["-丙田泉|single_source", "-甲野花子|page_counter"]


@pytest.mark.asyncio
async def test_actor_work_spans_skip_this_film_and_nfo_lists(repo: Repository) -> None:
    """(fork) 年代核对用的作品日期范围: 不含本片、旧 NFO 并进来的名单不算; 没有日期的不出现."""
    cur = await repo.upsert_metadata(number="ERA-NEW", release="2026-01-01", actors=["年代花子"])
    await repo.upsert_metadata(
        number="ERA-1", release="2015-03-01", actors=["年代花子"], field_sources={"actors": "javdb"}
    )
    await repo.upsert_metadata(
        number="ERA-2", release="2017-05-02", actors=["年代花子"], field_sources={"actors": "javdb"}
    )
    await repo.upsert_metadata(
        number="ERA-3", release="2001-01-01", actors=["年代花子"], field_sources={"actors": "local_nfo"}
    )
    async with repo._session() as session:
        actor = (await session.exec(select(Actor).where(Actor.name == "年代花子"))).one()
    assert actor.id and cur.id
    found = await repo.get_actor_work_spans([actor.id], exclude_metadata_id=cur.id, number="ERA-NEW")
    assert found == {actor.id: ("2015-03-01", "2017-05-02")}


@pytest.mark.asyncio
async def test_q563_identity_check_marks_works_listed_by_independent_sources(repo: Repository) -> None:
    """(fork, Q563) 别的片的名单来自独立来源才算「她的作品别的来源也署她」; 只有 JavLibrary / HMV / 旧 NFO 的不算."""
    cur = await repo.upsert_metadata(number="JL-000", actors=["参考花子"])
    for i, site in enumerate(("javlibrary", "hmv", "local_nfo"), 1):
        await repo.upsert_metadata(number=f"JL-00{i}", actors=["参考花子"], field_sources={"actors": site})
    async with repo._session() as session:
        actor = (await session.exec(select(Actor).where(Actor.name == "参考花子"))).one()
    actor.height = 160
    async with repo._session() as session:
        session.add(actor)
        await session.commit()
    assert actor.id and cur.id
    ids = {"参考花子": {actor.id}}
    verdict, sites = (await repo.costar_identity_check(ids, "JL-000", exclude_metadata_id=cur.id))["参考花子"]
    assert verdict == "profiled" and "independent_works" not in sites
    await repo.upsert_metadata(number="JL-009", actors=["参考花子"], field_sources={"actors": "avbase"})
    _, sites = (await repo.costar_identity_check(ids, "JL-000", exclude_metadata_id=cur.id))["参考花子"]
    assert "independent_works" in sites


@pytest.mark.asyncio
async def test_q563_independent_listing_ignores_reference_sites_and_legacy_nfo(repo: Repository) -> None:
    """(fork, Q563) 作品表里的片, 只有独立来源署了她才算."""
    for number, source in (("W-1", "dmm"), ("W-2", "javlibrary"), ("W-3", "local_nfo"), ("W-4", "dmm")):
        name = "別人" if number == "W-4" else "女優丙"
        await repo.upsert_metadata(number, actors=[name], raw={source: {"number": number, "actors": [{"name": name}]}})
    found = await repo.costar_independent_listing(["w-1", "W-2", "W-3", "W-4", "W-5"], ["女優丙"])
    assert found == ("W-1",)
