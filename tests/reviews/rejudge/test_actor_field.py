"""演员字段待审的重审: 独立来源多数表决 / 生日与身体数据平票按来源顺序 / 库内值参与表决 / 身份未核实的作品表复核."""

from __future__ import annotations

import contextlib
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from amane.aggregate.actor_basis import KIND_MULTI, encode_basis
from amane.aggregate.actor_identity import FILL_ONLY, TIEBREAK_FIELDS
from amane.aggregate.birthday_precision import PlaceholderTable
from amane.config import HotSettings
from amane.db.models import ActorFieldReviewKind, ActorFieldReviewStatus, TaskType
from amane.db.repos.actor_field_reviews import ActorFieldReviewDraft, ActorIdentityDraft
from amane.enums import ActorField
from amane.reviews.rejudge import service
from amane.reviews.rejudge.actor_field import ActorFieldRejudger, vote_for_candidates
from amane.reviews.rejudge.frozen import run_frozen
from amane.reviews.rejudge.protocol import RejudgeContext, RejudgeKind, RejudgeOutcome, RejudgeScope
from amane.reviews.rejudge.registry import build_rejudger

from .helpers import assert_no_forbidden_tasks, outcome_of, preview, run

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio

ORDER = ["minnano", "avbase", "wikipedia", "javdb", "sougouwiki"]


def test_vote_strict_majority_by_independent_groups() -> None:
    # avbase 与 wikipedia 同组只算一票: minnano + javdb 两票对一票
    vote = vote_for_candidates(
        "birthday",
        {"1990-01-01": ["minnano", "javdb"], "1991-01-01": ["avbase", "wikipedia"]},
        order=ORDER,
    )
    assert vote is not None and vote.winner == "1990-01-01" and vote.tiebreak == ""


def test_vote_copying_group_ties_with_a_single_site() -> None:
    vote = vote_for_candidates(
        "birthday", {"1990-03-01": ["minnano"], "1991-03-01": ["avbase", "wikipedia"]}, order=ORDER
    )
    assert vote is not None and not vote.conflict and vote.tiebreak == "priority"  # 生日平票按来源顺序


def test_vote_treats_the_day_before_a_placeholder_as_a_placeholder() -> None:
    vote = vote_for_candidates(
        "birthday",
        {"1990-11-30": ["minnano", "avbase"], "1990-11-29": ["javdb"]},
        order=ORDER,
        placeholders=PlaceholderTable({"minnano": frozenset({"11-30"}), "avbase": frozenset({"11-30"})}),
    )
    assert vote is not None and vote.winner == "1990-00-00"


@pytest.mark.parametrize(
    ("candidates", "expected"),
    [
        pytest.param({"1990-07-06": ["xslist"]}, "1990-07-06", id="挪后撞上它自己的占位写法"),
        pytest.param({"1990-07-07": ["xslist"]}, "1990-00-00", id="原值是它自己的占位写法"),
        pytest.param({"1991-01-01": ["xslist"]}, "1991-00-00", id="挪后是只有它写的1月1日"),
        pytest.param({"1991-01-01": ["xslist", "javdb"]}, "1991-00-00", id="另一家单独写的1月1日-它原值是前一天"),
        pytest.param({"1991-01-01": ["xslist", "javdb", "minnano"]}, "1991-01-01", id="另有两家写同一天"),
    ],
)
def test_q538_rejudge_checks_placeholders_on_the_xslist_page_value(
    candidates: dict[str, list[str]], expected: str
) -> None:
    """(fork, Q538 第四轮) 待审候选里 xslist 是挪后一天的值: 重审与刮削一样按页面原值 (挪前) 查占位, 不拿挪后的月日查按原值统计的占位表."""
    vote = vote_for_candidates(
        "birthday",
        candidates,
        order=[*ORDER, "xslist"],
        placeholders=PlaceholderTable({"xslist": frozenset({"07-06"})}),
    )
    assert vote is not None and vote.winner == expected


def test_vote_body_data_tie_uses_source_order() -> None:
    cand = {"88": ["javdb"], "92": ["minnano"]}
    vote = vote_for_candidates("hip", cand, order=ORDER)
    assert vote is not None and vote.winner == 92 and vote.winner_site == "minnano" and vote.tiebreak == "priority"
    # 来源顺序换了, 取值跟着换
    flipped = vote_for_candidates("hip", cand, order=["javdb", "minnano"])
    assert flipped is not None and flipped.winner == 88
    # 差得太多 (超过上限) 不按顺序取, 仍是冲突
    wide = vote_for_candidates("hip", {"86": ["javdb"], "92": ["minnano"]}, order=ORDER)
    assert wide is not None and wide.conflict


def test_vote_skips_the_stored_value_pseudo_site() -> None:
    vote = vote_for_candidates("bust", {"90": ["minnano"], "86": ["库内现值"], "85": ["javdb"]}, order=ORDER)
    assert vote is not None and vote.tiebreak == "priority" and set(vote.candidates) == {"90", "85"}


def test_vote_work_evidence_breaks_the_tie_before_order() -> None:
    cand = {"88": ["javdb"], "99": ["minnano"]}
    vote = vote_for_candidates("hip", cand, order=ORDER, confirmed_sites=frozenset({"javdb"}))
    assert vote is not None and vote.winner == 88 and vote.tiebreak == ""


def test_vote_unknown_field_or_bad_value() -> None:
    assert vote_for_candidates("cup", {"E": ["a"]}, order=ORDER) is None
    assert vote_for_candidates("hip", {"abc": ["minnano"]}, order=ORDER) is None
    assert "birthday" in TIEBREAK_FIELDS


async def _actor(repo: Repository, name: str, **fields: object) -> int:
    await repo.upsert_metadata(f"RJ-{name}", actors=[name])
    [actor] = await repo.get_actors_by_names([name])
    assert actor.id is not None
    for key, value in fields.items():
        setattr(actor, key, value)
    await repo.save_actor(actor)
    return actor.id


def _nz(counts: dict[str, int]) -> dict[str, int]:
    return {k: v for k, v in counts.items() if v}


def _raw(*sites: str) -> dict[str, dict[str, object]]:
    return {site: {"name": "x"} for site in sites}


async def test_conflict_majority_is_adopted_and_resolved(repo: Repository) -> None:
    actor_id = await _actor(repo, "甲", birthday="1980-03-01", raw=_raw("minnano", "javstash", "av_league"))
    await repo.replace_actor_field_reviews(
        actor_id,
        [
            ActorFieldReviewDraft(
                "birthday",
                ActorFieldReviewKind.CONFLICT,
                {"1980-03-01": ["minnano"], "1990-05-05": ["javstash", "av_league"]},
                "1980-03-01",
                "冲突",
            )
        ],
    )
    p = await preview(repo, RejudgeKind.ACTOR_FIELD)
    assert _nz(p.counts) == {"auto": 1}
    result = await run(repo, RejudgeKind.ACTOR_FIELD, token=p.token)
    assert result.applied == {"auto": 1}
    (row,) = await repo.list_actor_field_reviews(actor_id=actor_id)
    assert (row.status, row.resolution) == (ActorFieldReviewStatus.RESOLVED, "auto_majority")
    assert row.candidates == {"1980-03-01": ["minnano"], "1990-05-05": ["javstash", "av_league"]}  # 各方候选保留
    actor = await repo.get_actor(actor_id)
    assert (
        actor is not None and actor.birthday == "1990-05-05" and actor.field_sources["birthday"] == "av_league"
    )  # 同在高可信档 (用户 12-19; Wikidata 12-20 起在最低档, 不再同档): 2 票对 1 票取多数; 同值的站里按资料来源顺序取第一个
    await assert_no_forbidden_tasks(repo)


async def test_conflict_body_and_birthday_ties_adopt_priority_site(repo: Repository) -> None:
    actor_id = await _actor(repo, "乙", hip=88, birthday="1980-03-01", raw=_raw("minnano", "javdb"))
    await repo.replace_actor_field_reviews(
        actor_id,
        [
            ActorFieldReviewDraft(
                "hip", ActorFieldReviewKind.CONFLICT, {"88": ["javdb"], "92": ["minnano"]}, None, "冲突"
            ),
            ActorFieldReviewDraft(
                "birthday",
                ActorFieldReviewKind.CONFLICT,
                {"1980-03-01": ["javdb"], "1981-03-01": ["minnano"]},
                "1980-03-01",
                "冲突",
            ),
        ],
    )
    p = await preview(repo, RejudgeKind.ACTOR_FIELD)
    assert _nz(p.counts) == {"auto": 2}  # 库内值没有来源记录, 不算一票
    await run(repo, RejudgeKind.ACTOR_FIELD, token=p.token)
    rows = {r.field: r for r in await repo.list_actor_field_reviews(actor_id=actor_id)}
    assert (rows["hip"].status, rows["hip"].resolution) == (ActorFieldReviewStatus.RESOLVED, "auto_priority")
    # 生日按可信度分档 (用户 12-19): minnano 高可信、javdb 低可信, 高档的取值直接胜出 (不是平票)
    assert (rows["birthday"].status, rows["birthday"].resolution) == (
        ActorFieldReviewStatus.RESOLVED,
        "auto_majority",
    )
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.hip == 92 and actor.birthday == "1981-03-01"


async def _bust_row(repo: Repository, name: str, stored: int, candidates: dict[str, list[str]]) -> int:
    actor_id = await _actor(repo, name, bust=stored, raw=_raw("minnano", "javdb"), field_sources={"bust": "manual"})
    await repo.replace_actor_field_reviews(
        actor_id, [ActorFieldReviewDraft("bust", ActorFieldReviewKind.CONFLICT, candidates, stored, "冲突")]
    )
    return actor_id


async def test_conflict_body_tie_keeps_stored_value_when_it_is_one_side(repo: Repository) -> None:
    """梨杏なつ bust: 候选 90 (minnano) / 86 (javdb), 库内 86: 重审后仍是 86, 来源不变, 行按自动结案."""
    actor_id = await _bust_row(repo, "梨杏なつ", 86, {"90": ["minnano"], "86": ["javdb"]})
    p = await preview(repo, RejudgeKind.ACTOR_FIELD)
    assert _nz(p.counts) == {"auto": 1}
    await run(repo, RejudgeKind.ACTOR_FIELD, token=p.token)
    (row,) = await repo.list_actor_field_reviews(actor_id=actor_id)
    # 库内值 (手填) 与 javdb 同值: 库内一票加 javdb 一票胜过 minnano, 按多数结案, 不写演员
    assert (row.status, row.resolution) == (ActorFieldReviewStatus.RESOLVED, "auto_majority")
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.bust == 86 and actor.field_sources["bust"] == "manual"


async def test_conflict_body_tie_stays_pending_when_stored_value_is_on_neither_side(repo: Repository) -> None:
    actor_id = await _bust_row(repo, "丙", 80, {"90": ["minnano"], "86": ["javdb"]})
    p = await preview(repo, RejudgeKind.ACTOR_FIELD)
    assert _nz(p.counts) == {"keep": 1}
    await run(repo, RejudgeKind.ACTOR_FIELD, token=p.token)
    (row,) = await repo.list_actor_field_reviews(actor_id=actor_id)
    assert row.status is ActorFieldReviewStatus.PENDING
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.bust == 80


async def test_single_source_birthday_row_with_stored_pseudo_site_follows_the_library_rule(
    repo: Repository,
) -> None:
    """242 时记的单源生日行 (候选带旧假站点「库内现值」): 现在按 Q207 重判, 库内生日来源是手填时仍待审; 来源不明 / 旧 NFO 时不算一票, 按来源采用."""
    cand = {"1993-11-11": ["minnano"], "1987-12-25": ["库内现值"]}
    manual = await _actor(repo, "丁", birthday="1987-12-25", raw=_raw("minnano"), field_sources={"birthday": "manual"})
    unknown = await _actor(repo, "戊", birthday="1987-12-25", raw=_raw("minnano"))
    for actor_id in (manual, unknown):
        await repo.replace_actor_field_reviews(
            actor_id, [ActorFieldReviewDraft("birthday", ActorFieldReviewKind.CONFLICT, cand, "1987-12-25", "冲突")]
        )
    p = await preview(repo, RejudgeKind.ACTOR_FIELD)
    assert _nz(p.counts) == {"keep": 1, "auto": 1}
    await run(repo, RejudgeKind.ACTOR_FIELD, token=p.token)
    (kept,) = await repo.list_actor_field_reviews(actor_id=manual)
    assert kept.status is ActorFieldReviewStatus.PENDING
    (done,) = await repo.list_actor_field_reviews(actor_id=unknown)
    assert done.status is ActorFieldReviewStatus.RESOLVED


async def test_locked_field_is_withdrawn_not_overwritten(repo: Repository) -> None:
    actor_id = await _actor(repo, "丙", hip=70, raw=_raw("minnano", "javdb"))
    await repo.set_actor_locks(actor_id, [ActorField.HIP])
    await repo.replace_actor_field_reviews(
        actor_id,
        [ActorFieldReviewDraft("hip", ActorFieldReviewKind.CONFLICT, {"88": ["javdb"], "99": ["minnano"]}, 70, "冲突")],
    )
    p = await preview(repo, RejudgeKind.ACTOR_FIELD)
    assert _nz(p.counts) == {"withdraw": 1}
    await run(repo, RejudgeKind.ACTOR_FIELD, token=p.token)
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.hip == 70


async def test_unverified_site_with_new_overlap_needs_rescrape(repo: Repository) -> None:
    actor_id = await _actor(
        repo,
        "丁",
        raw={
            "javdb": {"name": "别人", "film_numbers": ["RJ-丁"]},
            "minnano": {"name": "别人", "film_numbers": ["ZZZ-1"]},
        },
    )
    await repo.replace_actor_field_reviews(
        actor_id,
        [
            ActorFieldReviewDraft("source:javdb", ActorFieldReviewKind.UNVERIFIED, {}, None, "未核实"),
            ActorFieldReviewDraft("source:minnano", ActorFieldReviewKind.UNVERIFIED, {}, None, "未核实"),
        ],
    )
    p = await preview(repo, RejudgeKind.ACTOR_FIELD)
    rows = {r.field: r for r in await repo.list_actor_field_reviews(actor_id=actor_id)}
    assert outcome_of(p, rows["source:javdb"].id or 0) is RejudgeOutcome.NEEDS_RESCRAPE
    assert outcome_of(p, rows["source:minnano"].id or 0) is RejudgeOutcome.AUTO
    result = await run(repo, RejudgeKind.ACTOR_FIELD, token=p.token)
    assert result.applied == {"auto": 1}  # 没证据的结案; 有重合的行留给重算改
    after = {r.field: r for r in await repo.list_actor_field_reviews(actor_id=actor_id)}
    assert after["source:minnano"].resolution == "auto_no_evidence" and "没有证据" in after["source:minnano"].reason
    assert after["source:javdb"].status is ActorFieldReviewStatus.PENDING
    (task,) = await repo.list_tasks(task_types=[TaskType.ACTOR_SCRAPE], limit=10)
    assert task.payload["offline"] is True and task.payload["actor_id"] == actor_id


async def test_frozen_run_queues_offline_actor_recompute(repo: Repository) -> None:
    """冻结范围执行 (默认设置) 同样给「有证据了」的演员排离线重算."""
    actor_id = await _actor(repo, "丁冻", raw={"javdb": {"name": "别人", "film_numbers": ["RJ-丁冻"]}})
    await repo.replace_actor_field_reviews(
        actor_id, [ActorFieldReviewDraft("source:javdb", ActorFieldReviewKind.UNVERIFIED, {}, None, "未核实")]
    )
    hot = HotSettings()
    rejudger = build_rejudger(RejudgeKind.ACTOR_FIELD, repo, hot)
    assert rejudger is not None
    p = await service.preview(rejudger, RejudgeScope())
    assert _nz(p.counts) == {"needs_rescrape": 1}
    await run_frozen(rejudger, RejudgeContext(repo=repo, hot=hot, task_id=None), p.frozen_rows)
    (task,) = await repo.list_tasks(task_types=[TaskType.ACTOR_SCRAPE], limit=10)
    assert task.payload["offline"] is True and task.payload["actor_id"] == actor_id
    await assert_no_forbidden_tasks(repo)


async def _birthday_row(
    repo: Repository,
    name: str,
    library_source: str | None,
    candidates: dict[str, list[str]],
    *,
    verified: bool = False,
) -> int:
    """``verified``: 库内生日带「多源核对采用」的依据记录 (没有它的真实站点来源只是单一来源, 不算一票, Q207)."""
    actor_id = await _actor(repo, name, birthday="1980-03-01", raw=_raw("minnano", "javdb"))
    if library_source is not None:
        actor = await repo.get_actor(actor_id)
        assert actor is not None
        actor.field_sources = {"birthday": library_source}
        if verified:
            actor.field_sources["birthday#basis"] = encode_basis(KIND_MULTI, library_source, "1980-03-01", 2)
        await repo.save_actor(actor)
    await repo.replace_actor_field_reviews(
        actor_id, [ActorFieldReviewDraft("birthday", ActorFieldReviewKind.CONFLICT, candidates, "1980-03-01", "冲突")]
    )
    return actor_id


async def test_library_birthday_from_multi_source_adoption_breaks_tie_and_is_kept(repo: Repository) -> None:
    """库内值 (来源 av_league、多源核对采用过, 本次不在场) 与 javstash 一致 (同在高可信档): 2 票对 1 票, 保留库内值, 行结案, 不写纠正."""
    actor_id = await _birthday_row(
        repo, "戊", "av_league", {"1980-03-01": ["javstash"], "1990-05-05": ["minnano"]}, verified=True
    )
    p = await preview(repo, RejudgeKind.ACTOR_FIELD)
    assert _nz(p.counts) == {"auto": 1}
    await run(repo, RejudgeKind.ACTOR_FIELD, token=p.token)
    (row,) = await repo.list_actor_field_reviews(actor_id=actor_id)
    assert (row.status, row.resolution) == (ActorFieldReviewStatus.RESOLVED, "auto_majority")
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.birthday == "1980-03-01"


async def test_library_value_from_a_copying_site_that_spoke_again_does_not_let_minnano_win_silently(
    repo: Repository,
) -> None:
    """库内值来源 sougouwiki (抄 minnano, 与 minnano 同组), 本次 minnano 又给出别的值: 库内值作废, 不能因此悄悄取 minnano, 转人工审."""
    actor_id = await _birthday_row(
        repo, "戊抄", "sougouwiki", {"1980-03-01": ["javdb"], "1990-05-05": ["minnano"]}, verified=True
    )
    p = await preview(repo, RejudgeKind.ACTOR_FIELD)
    assert _nz(p.counts) == {"keep": 1}
    await run(repo, RejudgeKind.ACTOR_FIELD, token=p.token)
    (row,) = await repo.list_actor_field_reviews(actor_id=actor_id)
    assert row.status is ActorFieldReviewStatus.PENDING
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.birthday == "1980-03-01"


async def test_birthday_year_is_not_switched_by_age_offline(repo: Repository) -> None:
    """离线改判不按作品发行日算年龄换年份 (与刮削路径一致): minnano / javdb 都给 2001, avbase 给 1998, 最早作品 2018-06-01, 仍取 2001."""
    actor_id = await _actor(repo, "己", birthday="1980-03-01", raw=_raw("minnano", "javdb", "avbase"))
    await repo.upsert_metadata(number="AGE-001", actors=["己"], release="2018-06-01")
    await repo.replace_actor_field_reviews(
        actor_id,
        [
            ActorFieldReviewDraft(
                "birthday",
                ActorFieldReviewKind.CONFLICT,
                {"2001-05-05": ["minnano", "javdb"], "1998-05-05": ["avbase"]},
                "1980-03-01",
                "冲突",
            )
        ],
    )
    p = await preview(repo, RejudgeKind.ACTOR_FIELD)
    await run(repo, RejudgeKind.ACTOR_FIELD, token=p.token)
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.birthday == "2001-05-05"


async def test_library_birthday_from_a_single_real_site_is_not_a_vote_and_far_new_value_stays_pending(
    repo: Repository,
) -> None:
    """库内值只是单一站点 (sougouwiki) 的话、没核对过: 不算一票. 平票里胜出的新值 (minnano, 单一来源) 与它差一年以上 -> 转人工审, 不自动改判."""
    actor_id = await _birthday_row(repo, "戊单", "sougouwiki", {"1980-03-01": ["javdb"], "1990-05-05": ["minnano"]})
    p = await preview(repo, RejudgeKind.ACTOR_FIELD)
    assert _nz(p.counts) == {"keep": 1}
    await run(repo, RejudgeKind.ACTOR_FIELD, token=p.token)
    (row,) = await repo.list_actor_field_reviews(actor_id=actor_id)
    assert row.status is ActorFieldReviewStatus.PENDING
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.birthday == "1980-03-01"


async def test_library_birthday_far_from_both_sources_stays_pending(repo: Repository) -> None:
    """库内值 (手填来源) 与两个来源都差很多: 三方各一票, 库内值卷在平票里, 不让来源按顺序覆盖, 仍待人工审."""
    actor_id = await _birthday_row(repo, "己", "manual", {"1985-01-01": ["javdb"], "1990-05-05": ["minnano"]})
    p = await preview(repo, RejudgeKind.ACTOR_FIELD)
    assert _nz(p.counts) == {"keep": 1}
    await run(repo, RejudgeKind.ACTOR_FIELD, token=p.token)
    (row,) = await repo.list_actor_field_reviews(actor_id=actor_id)
    assert row.status is ActorFieldReviewStatus.PENDING


@pytest.mark.parametrize("source", ["local_nfo", None])
async def test_library_birthday_from_legacy_nfo_or_unknown_is_not_a_vote(repo: Repository, source: str | None) -> None:
    actor_id = await _birthday_row(repo, f"庚{source}", source, {"1985-01-01": ["javdb"], "1990-05-05": ["minnano"]})
    p = await preview(repo, RejudgeKind.ACTOR_FIELD)
    assert _nz(p.counts) == {"auto": 1}  # 不算一票: 两站平票按来源顺序 (minnano)
    await run(repo, RejudgeKind.ACTOR_FIELD, token=p.token)
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.birthday == "1990-05-05"


async def test_auto_write_is_one_transaction(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    """写纠正行失败时审核行不结案、不记日志 (同一个写事务回滚)."""
    from amane.reviews.rejudge import actor_field

    async def boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(actor_field, "apply_corrections_in_session", boom)
    actor_id = await _birthday_row(repo, "辛", None, {"1985-01-01": ["javdb"], "1990-05-05": ["minnano"]})
    p = await preview(repo, RejudgeKind.ACTOR_FIELD)
    with contextlib.suppress(RuntimeError):
        await run(repo, RejudgeKind.ACTOR_FIELD, token=p.token)
    (row,) = await repo.list_actor_field_reviews(actor_id=actor_id)
    assert row.status is ActorFieldReviewStatus.PENDING
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.birthday == "1980-03-01"
    logs, _ = await repo.list_rejudge_log(kind=RejudgeKind.ACTOR_FIELD.value)
    assert logs == []


async def test_library_values_rules() -> None:
    from amane.aggregate.actor_identity import LibraryValue, library_values

    cur = {"birthday": "1980-03-01", "hip": 88, "height": None}
    multi = encode_basis(KIND_MULTI, "sougouwiki", "1980-03-01", 2)
    # 单一来源 (没有依据记录) 的真实站点值不算票; 多源核对采用的、手填 (manual) 的算
    assert library_values(cur, {"birthday": "sougouwiki", "hip": "javdb"}) == {}
    assert library_values(cur, {"birthday": "sougouwiki", "birthday#basis": multi, "hip": "manual"}) == {
        "birthday": LibraryValue("1980-03-01", "sougouwiki"),
        "hip": LibraryValue(88, "manual"),
    }
    assert library_values(cur, {"birthday": "local_nfo", "hip": "manual"}) == {"hip": LibraryValue(88, "manual")}
    assert library_values(cur, {}) == {}
    assert library_values(cur, {"birthday": "manual"}, locked=["birthday"]) == {}


async def test_auto_write_rolls_back_after_the_correction_row_was_written(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """纠正行与演员的值已经写进事务之后再抛错: 演员值、纠正行、审核行结案、日志全部回滚."""
    from sqlmodel import select

    from amane.db.models import ActorCorrection
    from amane.reviews.rejudge import actor_field

    real = actor_field.apply_corrections_in_session

    async def write_then_fail(*args: object, **kwargs: object) -> None:
        await real(*args, **kwargs)  # type: ignore[arg-type]
        raise RuntimeError("boom after write")

    monkeypatch.setattr(actor_field, "apply_corrections_in_session", write_then_fail)
    actor_id = await _birthday_row(repo, "壬", None, {"1985-01-01": ["javdb"], "1990-05-05": ["minnano"]})
    p = await preview(repo, RejudgeKind.ACTOR_FIELD)
    with contextlib.suppress(RuntimeError):
        await run(repo, RejudgeKind.ACTOR_FIELD, token=p.token)
    (row,) = await repo.list_actor_field_reviews(actor_id=actor_id)
    assert row.status is ActorFieldReviewStatus.PENDING
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.birthday == "1980-03-01"
    async with repo._session() as session:
        assert (await session.exec(select(ActorCorrection))).all() == []
    logs, _ = await repo.list_rejudge_log(kind=RejudgeKind.ACTOR_FIELD.value)
    assert logs == []


async def test_height_gap_under_10cm_from_the_old_threshold_is_cleared_by_rejudge(repo: Repository) -> None:
    """用户 12-18 #7: 身高差 10cm 以上才进审核. 旧规则留下的 5cm 差待审行, 重审后按来源可信度取值并结案 (记依据、能撤销), 不再待审."""
    actor_id = await _actor(repo, "辛", height=160, raw=_raw("minnano", "javdb"))
    await repo.replace_actor_field_reviews(
        actor_id,
        [
            ActorFieldReviewDraft(
                "height", ActorFieldReviewKind.CONFLICT, {"160": ["minnano"], "165": ["javdb"]}, 160, "冲突"
            )
        ],
    )
    p = await preview(repo, RejudgeKind.ACTOR_FIELD)
    assert _nz(p.counts) == {"auto": 1}
    await run(repo, RejudgeKind.ACTOR_FIELD, token=p.token)
    (row,) = await repo.list_actor_field_reviews(actor_id=actor_id)
    assert row.status is ActorFieldReviewStatus.RESOLVED
    assert row.candidates == {"160": ["minnano"], "165": ["javdb"]}  # 各方候选保留, 依据可查


async def test_height_gap_of_10cm_or_more_is_resolved_by_source_tier(repo: Repository) -> None:
    actor_id = await _actor(repo, "壬", height=150, raw=_raw("minnano", "avbase"))
    await repo.replace_actor_field_reviews(
        actor_id,
        [
            ActorFieldReviewDraft(
                "height", ActorFieldReviewKind.CONFLICT, {"150": ["minnano"], "165": ["avbase"]}, 150, "冲突"
            )
        ],
    )
    p = await preview(repo, RejudgeKind.ACTOR_FIELD)
    assert _nz(p.counts) == {"auto": 1}  # 差 15cm 但高低可信度不同 (minnano 高、avbase 低): 取高档, 结案
    await run(repo, RejudgeKind.ACTOR_FIELD, token=p.token)
    (row,) = await repo.list_actor_field_reviews(actor_id=actor_id)
    assert row.status is ActorFieldReviewStatus.RESOLVED


@pytest.mark.asyncio
async def test_split_row_is_left_for_a_person(repo: Repository) -> None:
    """(fork) 「可能混了两个人」不是来源页面待审: 重审不撤它."""
    actor_id = await _actor(repo, "架空混同", raw=_raw("minnano"))
    await repo.replace_actor_field_reviews(
        actor_id,
        [ActorFieldReviewDraft("identity:split", ActorFieldReviewKind.UNVERIFIED, {}, None, "合成")],
    )
    rows = await repo.list_actor_field_reviews(actor_id=actor_id)
    rejudger = ActorFieldRejudger(repo, HotSettings())
    (verdict,) = await rejudger.judge_all([r.id for r in rows if r.id is not None])
    assert verdict.outcome is RejudgeOutcome.KEEP


async def test_fill_only_page_is_not_a_vote(repo: Repository) -> None:
    """(fork) 只填空采用的页不参与定值: 它的可信档再高, 库里的值也不换成它的."""
    raw = {"minnano": {"name": "x", "birthday": "1990-05-05"}, "javdb": {"name": "x", "birthday": "1980-03-01"}}
    actor_id = await _actor(repo, "只填", birthday="1980-03-01", raw=raw)
    await repo.replace_actor_identity_records(
        actor_id, [ActorIdentityDraft("minnano", "confirmed", "accepted", 0, 0, "", {FILL_ONLY: True}, None)]
    )
    await repo.replace_actor_field_reviews(
        actor_id,
        [
            ActorFieldReviewDraft(
                "birthday",
                ActorFieldReviewKind.CONFLICT,
                {"1980-03-01": ["javdb"], "1990-05-05": ["minnano"]},
                "1980-03-01",
                "冲突",
            )
        ],
    )

    await run(repo, RejudgeKind.ACTOR_FIELD, token=(await preview(repo, RejudgeKind.ACTOR_FIELD)).token)

    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.birthday == "1980-03-01"


@pytest.mark.parametrize(
    ("candidates", "outcome"),
    [
        pytest.param(
            {"1994-03-13": ["wikipedia"], "1994-11-17": ["tmdb"]}, {"keep": 1}, id="胜出值出自维基条目: 留给人工"
        ),
        pytest.param(
            {"1990-05-05": ["minnano", "av_league"], "1994-03-13": ["wikipedia"]},
            {"auto": 1},
            id="胜出值出自别的组: 照常重判",
        ),
    ],
)
async def test_contradicting_wiki_entry_only_holds_a_winner_from_the_wiki_group(
    repo: Repository, candidates: dict[str, list[str]], outcome: dict[str, int]
) -> None:
    raw = _raw("minnano", "av_league", "tmdb")
    raw["wikipedia"] = {"name": "x", "birthday": "1994-03-13", "overview": "x（えっくす、1994年11月17日- ）は"}
    actor_id = await _actor(repo, f"维基{len(candidates['1994-03-13'])}{min(candidates)}", raw=raw)
    await repo.replace_actor_field_reviews(
        actor_id, [ActorFieldReviewDraft("birthday", ActorFieldReviewKind.CONFLICT, candidates, None, "冲突")]
    )
    assert _nz((await preview(repo, RejudgeKind.ACTOR_FIELD)).counts) == outcome


async def test_q538_rejudge_settles_with_the_shifted_xslist_birthday(repo: Repository) -> None:
    """(fork, Q538 第四轮) 重审按各站快照定生日时, xslist 和刮削一样先挪一天再计票 (快照里是页面原值)."""
    pages = {"xslist": "1995-01-30", "wikipedia": "1995-01-30", "avwiki_perfect": "1995-01-31"}
    raw = {site: {"name": "x", "birthday": day} for site, day in pages.items()}
    raw["javdb"] = {"name": "x", "birthday": "1995-01-31"}  # 只填空的页: 候选只剩它时计票没有票, 走按快照定值
    actor_id = await _actor(repo, "挪一天", raw=raw)
    await repo.replace_actor_identity_records(
        actor_id,
        [
            *(ActorIdentityDraft(site, "confirmed", "accepted", 1, 0, "", {}, None) for site in pages),
            ActorIdentityDraft("javdb", "confirmed", "accepted", 0, 0, "", {FILL_ONLY: True}, None),
        ],
    )
    await repo.replace_actor_field_reviews(
        actor_id,
        [ActorFieldReviewDraft("birthday", ActorFieldReviewKind.CONFLICT, {"1995-01-31": ["javdb"]}, None, "冲突")],
    )
    (row,) = await repo.list_actor_field_reviews(actor_id=actor_id)
    assert row.id is not None
    (verdict,) = await ActorFieldRejudger(repo, HotSettings()).judge_all([row.id])
    assert (verdict.outcome, verdict.detail.get("winner")) == (RejudgeOutcome.AUTO, "1995-01-31"), verdict.reason


async def test_q538_settle_does_not_shift_a_day_before_another_sites_placeholder(repo: Repository) -> None:
    """(fork, Q538 第四轮) xslist 写着别站占位日期的前一天: 与刮削一样降成年份, 不挪成那个占位日期当确切生日."""
    raw = {
        "xslist": {"name": "x", "birthday": "1995-07-05"},
        "minnano": {"name": "x", "birthday": "1995-07-06"},
    }
    actor = SimpleNamespace(raw=raw, birthday=None)
    row = SimpleNamespace(field="birthday")
    settled = ActorFieldRejudger(repo, HotSettings())._settle(
        row,  # type: ignore[arg-type]
        actor,
        [],
        ["minnano", "xslist"],
        None,
        False,
        PlaceholderTable({"minnano": frozenset({"07-06"})}),
    )
    assert settled is None or settled.winner == "1995-00-00", settled


def test_q538_group_contradiction_still_found_with_a_placeholder_table() -> None:
    """(fork, Q538 第五轮) 占位表非空时, 没命中占位的站照常参与判维基条目自相矛盾."""
    raw = {"wikipedia": {"name": "x", "birthday": "1994-03-13", "overview": "x（えっくす、1994年11月17日- ）は"}}
    table = PlaceholderTable({"minnano": frozenset({"11-30"})})
    assert ActorFieldRejudger._group_contradiction(raw, [], table)


async def test_q538_settle_demotes_any_site_writing_the_day_before_a_placeholder(repo: Repository) -> None:
    """(fork, Q538 第五轮) javdatabase 写着别站占位日期的前一天: 与刮削一样降成年份, 不当确切生日."""
    raw = {
        "javdatabase": {"name": "x", "birthday": "1995-07-05"},
        "minnano": {"name": "x", "birthday": "1995-07-06"},
    }
    settled = ActorFieldRejudger(repo, HotSettings())._settle(
        SimpleNamespace(field="birthday"),  # type: ignore[arg-type]
        SimpleNamespace(raw=raw, birthday=None),
        [],
        ["minnano", "javdatabase"],
        None,
        False,
        PlaceholderTable({"minnano": frozenset({"07-06"})}),
    )
    assert settled is None or settled.winner == "1995-00-00", settled
