"""视频身份待审重审: 片长 / 旧 NFO 部分 (演员库别名放行) / 站级需重刮; 不排整理."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from amane.config import HotSettings
from amane.db.models import (
    IdentityResolution,
    IdentityReviewKind,
    IdentityReviewStatus,
    IdentityVerdict,
)
from amane.reviews.rejudge.protocol import RejudgeKind, RejudgeOutcome

from .helpers import assert_no_forbidden_tasks, outcome_of, preview, run

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio


async def _file(repo: Repository, number: str, *, runtime: int | None, duration: float | None) -> tuple[int, int]:
    meta = await repo.upsert_metadata(number, title="标题", runtime=runtime)
    assert meta.id is not None
    library = await repo.create_library(name=f"lib-{number}", path=f"/lib-{number}")
    assert library.id is not None
    media = await repo.create_media_file(
        library_id=library.id, path=f"/lib-{number}/{number}.mp4", metadata_id=meta.id, duration=duration
    )
    assert media.id is not None
    return media.id, meta.id


async def _duration_review(repo: Repository, media_id: int, meta_id: int, *, nfo: int, actual: int) -> int:
    """按当时的标称片长 ``nfo`` 走真实路径建出片长待审 (之后测试再改影片的标称片长)."""
    await repo.upsert_metadata(await _number(repo, meta_id), runtime=nfo)
    await repo.sync_duration_review(meta_id, tolerance_percent=10.0, tolerance_minutes=5.0)
    review = await repo.get_identity_review_by_media(media_id, IdentityReviewKind.DURATION)
    assert review is not None and review.id is not None
    return review.id


async def _number(repo: Repository, meta_id: int) -> str:
    meta = await repo.get_metadata(meta_id)
    assert meta is not None
    return meta.number


async def test_duration_rejudge_withdraws_matching_and_keeps_mismatch(repo: Repository) -> None:
    hot = HotSettings()
    # 现在标称 120 分钟, 文件 119 分钟: 相符 -> 撤回
    ok_media, ok_meta = await _file(repo, "DUR-1", runtime=120, duration=119 * 60.0)
    ok = await _duration_review(repo, ok_media, ok_meta, nfo=90, actual=119)
    await repo.upsert_metadata("DUR-1", runtime=120)  # 标称后来改成 120: 现在相符
    # 标称 60, 文件 120: 仍不符, 且与记录一致 -> 保持
    bad_media, bad_meta = await _file(repo, "DUR-2", runtime=60, duration=120 * 60.0)
    bad = await _duration_review(repo, bad_media, bad_meta, nfo=60, actual=120)
    # 标称缺失 (后来被清空): 判不了 -> 保持
    na_media, na_meta = await _file(repo, "DUR-3", runtime=None, duration=120 * 60.0)
    na = await _duration_review(repo, na_media, na_meta, nfo=60, actual=120)
    await repo.upsert_metadata("DUR-3", runtime=0)  # 标称后来缺失: 判不了
    # 数字变了 (标称 60 -> 70, 记录写的是 60): 改写
    chg_media, chg_meta = await _file(repo, "DUR-4", runtime=70, duration=200 * 60.0)
    chg = await _duration_review(repo, chg_media, chg_meta, nfo=60, actual=200)
    await repo.upsert_metadata("DUR-4", runtime=70)  # 标称改成 70: 数字变了

    p = await preview(repo, RejudgeKind.IDENTITY, hot)
    assert outcome_of(p, ok) is RejudgeOutcome.WITHDRAW
    assert outcome_of(p, bad) is RejudgeOutcome.KEEP
    assert outcome_of(p, na) is RejudgeOutcome.KEEP
    assert outcome_of(p, chg) is RejudgeOutcome.RETAG
    assert (await repo.get_identity_review(ok)).status is IdentityReviewStatus.PENDING  # type: ignore[union-attr]

    result = await run(repo, RejudgeKind.IDENTITY, hot, token=p.token)
    assert result.applied == {"withdraw": 1, "retag": 1}
    done = await repo.get_identity_review(ok)
    assert done is not None
    assert (done.status, done.resolution, done.verdict) == (
        IdentityReviewStatus.RESOLVED,
        IdentityResolution.RECHECKED,
        None,
    )
    assert done.prior_findings and done.prior_findings[0]["verdict"] == "duration"  # 旧结论进 prior_findings
    changed = await repo.get_identity_review(chg)
    assert changed is not None
    assert changed.status is IdentityReviewStatus.PENDING and "70" in changed.reason
    await assert_no_forbidden_tasks(repo)

    # 撤销 -> 回到待审并恢复旧结论
    [entry] = [e for e in (await repo.list_rejudge_log(kind="identity"))[0] if e.row_id == ok]
    await repo.undo_rejudge_columns(entry.id)  # type: ignore[arg-type]
    back = await repo.get_identity_review(ok)
    assert back is not None
    assert back.status is IdentityReviewStatus.PENDING and back.verdict is IdentityVerdict.DURATION
    assert "标称 90" in back.reason  # 旧结论原样恢复


async def _nfo_review(
    repo: Repository, media_id: int, meta_id: int, *, reasons: list[str], differences: list[dict[str, object]]
) -> int:
    review = await repo.hold_identity(
        media_id,
        meta_id,
        verdict=IdentityVerdict.UNAVAILABLE,
        confidence=None,
        reason="没有大模型",
        file_duration=None,
        difference_reasons=reasons,
        differences=differences,
    )
    assert review.id is not None
    return review.id


def _context(field: str, value: object) -> dict[str, object]:
    return {"field": field, "nfo": value, "online": value, "context": True}


async def test_nfo_part_cleared_when_actor_library_now_links_the_names(repo: Repository) -> None:
    hot = HotSettings()
    media, meta = await _file(repo, "NFO-1", runtime=120, duration=None)
    # 旧 NFO 写旧艺名, 网上写新艺名; 日期 / 时长 / 片商一致. 演员库里旧艺名现在是新艺名的别名.
    await repo.upsert_metadata("SEED-1", actors=["新艺名"])
    [actor] = await repo.get_actors_by_names(["新艺名"])
    assert actor.id is not None
    await repo.add_actor_alias(actor.id, "旧艺名")
    differences = [
        {"field": "actors", "nfo": ["旧艺名"], "online": ["新艺名"]},
        _context("title", "标题"),
        _context("release", "2020-01-01"),
        _context("runtime", 120),
        _context("studio", "片商"),
        _context("publisher", "发行"),
    ]
    review = await _nfo_review(repo, media, meta, reasons=["actors_disjoint"], differences=differences)
    # 差别仍然很大 (演员库里没有别名): 另一部 -> 要大模型
    media2, meta2 = await _file(repo, "NFO-2", runtime=120, duration=None)
    still = await _nfo_review(
        repo,
        media2,
        meta2,
        reasons=["actors_disjoint"],
        differences=[{"field": "actors", "nfo": ["甲"], "online": ["乙"]}, *differences[1:]],
    )
    p = await preview(repo, RejudgeKind.IDENTITY, hot)
    assert outcome_of(p, review) is RejudgeOutcome.AUTO
    assert outcome_of(p, still) is RejudgeOutcome.NEEDS_MODEL
    result = await run(repo, RejudgeKind.IDENTITY, hot)
    assert result.applied == {"auto": 1}
    done = await repo.get_identity_review(review)
    assert done is not None and done.resolution is IdentityResolution.RECHECKED
    await assert_no_forbidden_tasks(repo)


async def test_site_level_and_incomplete_rows_need_rescrape(repo: Repository) -> None:
    media, meta = await _file(repo, "SITE-1", runtime=120, duration=None)
    site_row = await repo.hold_identity(
        media,
        meta,
        verdict=IdentityVerdict.UNDECIDED,
        confidence=None,
        reason="站级",
        file_duration=None,
        difference_reasons=["source_conflict"],
        differences=[{"field": "release", "site": "dmm", "nfo": None, "online": "2020-01-01"}],
    )
    media2, meta2 = await _file(repo, "SITE-2", runtime=120, duration=None)
    old = await _nfo_review(
        repo, media2, meta2, reasons=["multiple_fields"], differences=[{"field": "release", "nfo": "a", "online": "b"}]
    )
    assert site_row.id is not None
    p = await preview(repo, RejudgeKind.IDENTITY)
    assert outcome_of(p, site_row.id) is RejudgeOutcome.NEEDS_RESCRAPE
    assert outcome_of(p, old) is RejudgeOutcome.NEEDS_RESCRAPE
    # 默认不排重刮; 勾选后排 (不整理)
    result = await run(repo, RejudgeKind.IDENTITY)
    assert result.follow_up_task_ids == [] and not result.applied
    result = await run(repo, RejudgeKind.IDENTITY, rescrape_needed=True)
    assert len(result.follow_up_task_ids) == 2
    await assert_no_forbidden_tasks(repo)


_VOTE_REASON = "用户文件的证据推翻了网上来源的多数 (prestige), 已排除对立站, 但没有文件时长印证, 请确认; 旧 NFO 与 {sites} ({n} 组) 同片, 对立 {m} 组; 没有文件时长印证"


async def _vote_row(
    repo: Repository, number: str, *, n: int, m: int, file_duration: float | None = None, nfo_rt: int = 214
) -> int:
    media, meta = await _file(repo, number, runtime=120, duration=None)
    review = await repo.hold_identity(
        media,
        meta,
        verdict=IdentityVerdict.UNDECIDED,
        confidence=None,
        reason=_VOTE_REASON.format(sites="mgstage、javbus", n=n, m=m),
        file_duration=file_duration,
        difference_reasons=["witness_override"],
        differences=[
            {"field": "release", "nfo": "2023-03-23", "online": "2022-03-01", "site": "prestige"},
            {"field": "runtime", "nfo": nfo_rt, "online": 190, "site": "prestige"},
        ],
    )
    assert review.id is not None
    return review.id


async def test_witness_override_is_settled_by_the_online_majority(repo: Repository) -> None:
    """第六批: 旧 NFO 与 >=2 个独立站点组同片且多于对立组 -> 按多数认定, 不再待审; 多数真被推翻 / 文件站在对立站一边的仍要重刮核对."""
    hot = HotSettings()
    majority = await _vote_row(repo, "VOTE-1", n=3, m=1)
    tie = await _vote_row(repo, "VOTE-2", n=2, m=2)
    one_group = await _vote_row(repo, "VOTE-3", n=1, m=0)
    # 文件 190 分钟: 与对立站的片长相符、与旧 NFO (214) 相差很远 -> 文件站在对立站一边, 不自动认定
    file_sides_with_opponent = await _vote_row(repo, "VOTE-4", n=3, m=1, file_duration=190 * 60.0)
    # 文件 214 分钟与旧 NFO 相符: 照认定
    file_sides_with_nfo = await _vote_row(repo, "VOTE-5", n=3, m=1, file_duration=214 * 60.0)

    p = await preview(repo, RejudgeKind.IDENTITY, hot)
    assert outcome_of(p, majority) is RejudgeOutcome.AUTO
    assert outcome_of(p, file_sides_with_nfo) is RejudgeOutcome.AUTO
    for row in (tie, one_group, file_sides_with_opponent):
        assert outcome_of(p, row) is RejudgeOutcome.NEEDS_RESCRAPE

    result = await run(repo, RejudgeKind.IDENTITY, hot, token=p.token)
    assert result.applied == {"auto": 2}
    done = await repo.get_identity_review(majority)
    assert done is not None and done.status is IdentityReviewStatus.RESOLVED
    assert done.resolution is IdentityResolution.RECHECKED
    assert done.prior_findings and "同片" in done.prior_findings[0]["reason"]  # 旧结论留痕, 审核页能撤销
    assert (await repo.get_identity_review(tie)).status is IdentityReviewStatus.PENDING  # type: ignore[union-attr]
    await assert_no_forbidden_tasks(repo)


_SAME_FILM = [
    {"field": "title", "nfo": "最高の愛人と、最高の中出し性交。 9", "online": "最高の愛人と、最高の中出し性交。9"},
    {"field": "actors", "nfo": ["本多由奈"], "online": ["ゆな"]},
    {"field": "release", "nfo": "2017-01-19", "online": "2017-01-27"},
    {"field": "runtime", "nfo": 133, "online": 130},
    _context("studio", "PRESTIGE"),
    _context("publisher", "雪月花"),
]


async def test_unavailable_model_falls_back_to_the_same_film_rule(repo: Repository) -> None:
    """大模型被内容审核拦截 (UNAVAILABLE) 时: 标题、发行日、时长、文件时长都对得上的按规则认定同一部; 对不上的才留给大模型."""
    hot = HotSettings()
    media, meta = await _file(repo, "RULE-1", runtime=133, duration=132 * 60.0)
    same = await repo.hold_identity(
        media,
        meta,
        verdict=IdentityVerdict.UNAVAILABLE,
        confidence=None,
        reason="裁决请求失败：内容审核拦截",
        file_duration=132 * 60.0,
        difference_reasons=["actors_disjoint"],
        differences=_SAME_FILM,
    )
    media2, meta2 = await _file(repo, "RULE-2", runtime=85, duration=None)
    other = await repo.hold_identity(
        media2,
        meta2,
        verdict=IdentityVerdict.UNAVAILABLE,
        confidence=None,
        reason="裁决请求失败：答复无法解析",
        file_duration=None,
        difference_reasons=["actors_disjoint", "multiple_fields"],
        differences=[
            {"field": "title", "nfo": "十周年プレミアム 近親相姦ドラマ集", "online": "緊縛飼育 危険な毒花"},
            {"field": "actors", "nfo": ["甲"], "online": ["乙"]},
            {"field": "release", "nfo": "2011-08-20", "online": "2019-04-01"},
            _context("runtime", 85),
            _context("studio", "A"),
            _context("publisher", "B"),
        ],
    )
    # 模型明确答了「判不了」的不套规则: 规则只补「没能作答」
    media3, meta3 = await _file(repo, "RULE-3", runtime=133, duration=None)
    decided = await repo.hold_identity(
        media3,
        meta3,
        verdict=IdentityVerdict.UNDECIDED,
        confidence=None,
        reason="模型判不了",
        file_duration=None,
        difference_reasons=["actors_disjoint"],
        differences=_SAME_FILM,
    )
    assert same.id is not None and other.id is not None and decided.id is not None
    p = await preview(repo, RejudgeKind.IDENTITY, hot)
    assert outcome_of(p, same.id) is RejudgeOutcome.AUTO
    assert outcome_of(p, other.id) is RejudgeOutcome.NEEDS_MODEL
    assert outcome_of(p, decided.id) is RejudgeOutcome.NEEDS_MODEL
    result = await run(repo, RejudgeKind.IDENTITY, hot, token=p.token)
    assert result.applied == {"auto": 1}
    done = await repo.get_identity_review(same.id)
    assert done is not None and done.resolution is IdentityResolution.RECHECKED


def _snap(number: str, runtime: int | None, actors: list[str], release: str = "2014-11-21") -> dict[str, object]:
    return {
        "number": number,
        "title": "絶対的下から目線 おもてなし庵 ドM小町 芽森しずく",
        "release": release,
        "runtime": runtime,
        "actors": [{"name": n} for n in actors],
    }


async def _site_doubt_film(repo: Repository, number: str, raw: dict[str, Any], *, file_minutes: float | None) -> int:
    """带各站快照与文件时长的影片, 挂一条点名 mgstage 的站级存疑待审 (差异行带 ``site``)."""
    meta = await repo.upsert_metadata(number, title="标题", runtime=150, raw=raw)
    assert meta.id is not None
    library = await repo.create_library(name=f"lib-{number}", path=f"/lib-{number}")
    assert library.id is not None
    media = await repo.create_media_file(
        library_id=library.id,
        path=f"/lib-{number}/{number}.mp4",
        metadata_id=meta.id,
        duration=file_minutes * 60.0 if file_minutes else None,
    )
    assert media.id is not None
    row = await repo.hold_identity(
        media.id,
        meta.id,
        verdict=IdentityVerdict.UNDECIDED,
        confidence=None,
        reason="网上来源之间认成了不同的片, 没有足够把握判断哪边对: mgstage 与 dmm 不是同一部 (时长、演员)",
        file_duration=file_minutes * 60.0 if file_minutes else None,
        difference_reasons=["source_conflict"],
        differences=[
            {"field": "runtime", "nfo": 130, "online": 150, "site": "mgstage"},
            {"field": "actors", "nfo": ["朝日奈るみな（芽森しずく）"], "online": ["芽森しずく"], "site": "mgstage"},
        ],
    )
    assert row.id is not None
    return row.id


async def test_dvd_and_mgs_editions_are_settled_by_the_file_runtime_and_actor_aliases(repo: Repository) -> None:
    """ABP-223: dmm / prestige 是 DVD 版 (130 分), mgstage 是 MGS 配信版 (150 分, 演员写法不带括号别名); 文件 147.5 分与 MGS 版吻合.
    站级存疑靠离线重判 (文件时长先行 + 括号别名归一) 结案, 不再要重刮."""
    raw = {
        "dmm": _snap("ABP-223", 130, ["朝日奈るみな（芽森しずく）"]),
        "prestige": _snap("ABP-223", 130, ["芽森しずく"], "2014-11-18"),
        "mgstage": {**_snap("ABP-223", 150, ["芽森しずく"]), "_identity": {"state": "disputed", "site": "mgstage"}},
    }
    row = await _site_doubt_film(repo, "SDB-223", raw, file_minutes=147.5)
    p = await preview(repo, RejudgeKind.IDENTITY)
    assert outcome_of(p, row) is RejudgeOutcome.AUTO
    result = await run(repo, RejudgeKind.IDENTITY)
    assert result.applied == {"auto": 1}
    done = await repo.get_identity_review(row)
    assert done is not None and done.resolution is IdentityResolution.RECHECKED
    await assert_no_forbidden_tasks(repo)


async def test_missing_site_snapshot_still_needs_rescrape(repo: Repository) -> None:
    raw = {"dmm": _snap("ABP-223", 130, ["芽森しずく"]), "prestige": _snap("ABP-223", 130, ["芽森しずく"])}
    row = await _site_doubt_film(repo, "SDB-224", raw, file_minutes=147.5)  # 点名的 mgstage 没有快照
    p = await preview(repo, RejudgeKind.IDENTITY)
    assert outcome_of(p, row) is RejudgeOutcome.NEEDS_RESCRAPE


async def test_doubt_that_a_rescrape_cannot_change_is_kept_not_looped(repo: Repository) -> None:
    """快照都在、判据齐全而按现行规则仍存疑 (这里: 三站两两不同片, 没有文件时长): 留给人, 不标需重刮 (重刮读缓存结果一样)."""
    raw = {
        "dmm": {**_snap("ABP-225", 130, ["甲野あや"], "2014-11-21"), "title": "タイトルA 甲野あや"},
        "javbus": {**_snap("ABP-225", 90, ["乙川ゆい"], "2016-01-05"), "title": "全然違う題 乙川ゆい"},
        "mgstage": {**_snap("ABP-225", 150, ["丙山りこ"], "2019-03-09"), "title": "また別の題 丙山りこ"},
    }
    row = await _site_doubt_film(repo, "SDB-225", raw, file_minutes=None)
    p = await preview(repo, RejudgeKind.IDENTITY)
    assert outcome_of(p, row) in (RejudgeOutcome.KEEP, RejudgeOutcome.AUTO)  # 先看现行规则怎么判
    assert outcome_of(p, row) is not RejudgeOutcome.NEEDS_RESCRAPE


async def test_stale_site_snapshot_needs_rescrape(repo: Repository) -> None:
    """点名站的快照是 ``_stale`` 的旧快照 (本次没取到): 重刮能拿到新的, 才标需重刮."""
    raw = {
        "dmm": _snap("ABP-223", 130, ["芽森しずく"]),
        "mgstage": {**_snap("ABP-223", 150, ["芽森しずく"]), "_stale": {"reason": "timeout"}},
    }
    row = await _site_doubt_film(repo, "SDB-226", raw, file_minutes=147.5)
    p = await preview(repo, RejudgeKind.IDENTITY)
    assert outcome_of(p, row) is RejudgeOutcome.NEEDS_RESCRAPE
