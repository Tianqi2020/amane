"""(审计 P1) 生日占位表的时间炸弹: 抄录站互相写同一个日期不能当作「真生日」; 样本小的站沿用占位; 官方档来源一致才判真."""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta

import pytest

from amane.aggregate.actor_identity import source_group
from amane.aggregate.birthday_precision import PlaceholderConfig, PlaceholderEntry, detect_placeholders
from amane.aggregate.placeholder_crosscheck import CrossCheckConfig, cross_check_placeholders
from amane.config import ActorScrapingConfig
from amane.handlers.birthday_placeholders import PLACEHOLDER_RULES_SINCE, load_placeholder_table, recompute_placeholders


def _uniform(n: int, seed: int) -> list[str]:
    rng = random.Random(seed)
    return [f"{rng.randint(1970, 2005)}-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}" for _ in range(n)]


def test_small_sample_site_inherits_placeholder_written_by_others() -> None:
    rng = random.Random(7)
    placeholders = [f"{rng.randint(1970, 2005)}-11-30" for _ in range(30)]
    samples = {
        "minnano": [*_uniform(1000, 1), *placeholders],  # 样本够, 11-30 扎堆
        "wikidata": [*_uniform(80, 2), *placeholders[:12]],  # 样本不足 200, 但 11-30 也扎堆
        "av_league": [*_uniform(280, 5), *placeholders[:5]],  # 样本过了 200, 5 次凑不够自己判的 8 次
        "clean_large": _uniform(280, 6),  # 同样的样本, 没有这个写法: 不沿用
        "tiny": [*_uniform(10, 3), *placeholders[:3]],  # 样本太小: 不沿用
        "clean_small": _uniform(90, 4),  # 样本小但没有这个写法: 不沿用
    }
    found = {(e.site, e.kind, e.value) for e in detect_placeholders(samples, PlaceholderConfig())}
    assert ("minnano", "month_day", "11-30") in found
    assert ("wikidata", "month_day", "11-30") in found
    assert ("av_league", "month_day", "11-30") in found
    assert not {s for s, _, _ in found} & {"tiny", "clean_small", "clean_large"}


def _entry(site: str, value: str, count: int = 200, sample: int = 2000) -> PlaceholderEntry:
    return PlaceholderEntry(site, "month_day", value, count, sample, sample / 365.25)


def _crowd(*, official: bool) -> dict[int, dict[str, str]]:
    """minnano 写 11-30 的 20 个人: wikipedia (另一来源组) 与 javstash 抄着写一样的日期; 只有 3 人有官方档的生日, 且与它们都不同或相同."""
    out: dict[int, dict[str, str]] = {}
    for i in range(20):
        year = 1985 + i % 10
        out[i] = {"minnano": f"{year}-11-30", "wikipedia": f"{year}-11-30", "javstash": f"{year}-11-30"}
    if official:
        for i in range(4):
            out[i]["r18dev"] = f"{1985 + i % 10}-11-30"
    return out


def test_copied_agreement_does_not_make_a_placeholder_genuine() -> None:
    entries = [
        _entry("minnano", "11-30"),
        _entry("wikipedia", "11-30"),
    ]  # wikipedia 也判了占位; javstash 样本小没判 (旧行为的盲点)
    kept, stats = cross_check_placeholders(entries, _crowd(official=False), group_of=source_group)
    assert ("minnano", "11-30") in {(e.site, e.value) for e in kept}
    assert next(s for s in stats if s.entry.site == "minnano").verdict != "genuine"


def test_strong_excess_candidate_needs_official_tier_agreement() -> None:
    entries = [_entry("minnano", "11-30")]
    cfg = CrossCheckConfig()
    kept, _ = cross_check_placeholders(
        entries, _crowd(official=False), cfg, group_of=source_group, is_official=lambda s: s == "r18dev"
    )
    assert kept, "远超均匀期望的日期只有聚合站一致: 仍是占位"
    kept, stats = cross_check_placeholders(
        entries, _crowd(official=True), cfg, group_of=source_group, is_official=lambda s: s == "r18dev"
    )
    assert not kept, "有官方档来源 (r18dev) 写同一天: 才算真生日"
    assert stats[0].official_agree == 4


def test_mild_excess_candidate_still_cleared_by_independent_agreement() -> None:
    """07-07 这类好记的日子只是略高于期望: 原来的交叉检验照常用 (一致的人多就是真生日)."""
    entry = PlaceholderEntry("minnano", "month_day", "07-07", 12, 2000, 6.0)  # 2 倍
    per_actor = {i: {"minnano": f"{1990 + i % 9}-07-07", "javdb": f"{1990 + i % 9}-07-07"} for i in range(12)}
    kept, _ = cross_check_placeholders([entry], per_actor, group_of=source_group, is_official=lambda s: False)
    assert not kept


class _Repo:
    def __init__(self, samples: dict[str, list[str]], per_actor: dict[int, dict[str, str]]) -> None:
        self.samples, self.per_actor = samples, per_actor
        self.saved: list[PlaceholderEntry] = []
        self.stamp: datetime | None = None

    async def collect_site_birthdays(self) -> dict[str, list[str]]:
        return self.samples

    async def collect_actor_site_birthdays(self) -> dict[int, dict[str, str]]:
        return self.per_actor

    async def replace_birthday_placeholders(self, entries: list[PlaceholderEntry], **_tasks: object) -> None:
        self.saved = list(entries)
        self.stamp = datetime.now(UTC)

    async def create_tasks(
        self, *args: object, **kwargs: object
    ) -> None:  # 占位写法变了时给受影响的演员排的离线重算: 这里不关心
        return None

    async def list_birthday_placeholders(self) -> tuple[list[PlaceholderEntry], datetime | None]:
        return self.saved, self.stamp


def _world() -> _Repo:
    rng = random.Random(11)
    full = [f"{rng.randint(1970, 2005)}-11-30" for _ in range(260)]
    samples = {
        "minnano": [*_uniform(2000, 1), *full],
        "wikipedia": [*_uniform(1500, 2), *full[:200]],
        "wikidata": [*_uniform(90, 3), *full[:30]],
        "javstash": [*_uniform(110, 4), *full[:25]],
    }
    per_actor = {i: {"minnano": v, "wikipedia": v, "wikidata": v, "javstash": v} for i, v in enumerate(full[:150])}
    return _Repo(samples, per_actor)


@pytest.mark.asyncio(loop_scope="function")
async def test_recompute_keeps_copied_placeholder_and_is_idempotent() -> None:
    cfg = ActorScrapingConfig()
    repo = _world()
    first = await recompute_placeholders(repo, cfg)  # type: ignore[arg-type]
    sites = {(e.site, e.value) for e in first if e.kind == "month_day"}
    assert {("minnano", "11-30"), ("wikipedia", "11-30"), ("wikidata", "11-30"), ("javstash", "11-30")} <= sites
    second = await recompute_placeholders(repo, cfg)  # type: ignore[arg-type]
    assert [(e.site, e.kind, e.value) for e in second] == [(e.site, e.kind, e.value) for e in first]


@pytest.mark.asyncio(loop_scope="function")
async def test_old_cached_table_is_recomputed_after_rule_change() -> None:
    cfg = ActorScrapingConfig()
    repo = _world()
    repo.saved = [_entry("minnano", "01-01")]
    repo.stamp = PLACEHOLDER_RULES_SINCE - timedelta(days=1)  # 旧规则时算的缓存, 离过期天数还远
    now = PLACEHOLDER_RULES_SINCE + timedelta(hours=1)
    table = await load_placeholder_table(repo, cfg, now=now)  # type: ignore[arg-type]
    assert "11-30" in table.month_days.get("minnano", ())
