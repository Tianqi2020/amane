"""(fork) 按站点结果分清「连不上」「被拦」「查无」, 并给出只重做失败站的办法."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field

from ..net.anon_wall import UNSENT_DETAILS as _ALL_UNSENT
from ..net.errors import BROWSER_PAUSED_DETAIL, FailureReason, SourceError
from ..observability.models import SiteOutcomeKind, SiteOutcomeRecord
from ..transient import NETWORK_SITE_REASONS
from .models import ActorScrapePayload, CacheKind, ScrapePayload
from .protocol import RetryPlan

NEXT_STEPS: dict[FailureReason, str] = {
    FailureReason.LOGIN_REQUIRED: "需要重新登录 (网络页)",
    FailureReason.ACCOUNT_SUSPENDED: "账号被站点停用, 等恢复时间",
    FailureReason.CLOUDFLARE_CHALLENGE: "需要过一次人机验证 (网络页)",
    FailureReason.CLOUDFLARE_BLOCKED: "被站点拦截, 换一个出口",
    FailureReason.IP_BANNED: "出口 IP 被封, 换一个出口",
    FailureReason.GEO_RESTRICTED: "出口地区被限制, 换一个出口地区",
    FailureReason.AGE_VERIFICATION: "要过年龄确认页",
}
"""要用户做点什么、自动重试没用的原因."""

_MISSING = frozenset({FailureReason.NOT_FOUND, FailureReason.NO_USABLE_METADATA})
"""站点答了「没有这部片」的原因; 其余失败不能算查无."""
_FAILED_TEXT = {
    FailureReason.API_ERROR: "接口报错",
    FailureReason.EMPTY_RESPONSE: "返回空页",
    FailureReason.PARSE_ERROR: "页面解析不了",
    FailureReason.CRAWLER_UNAVAILABLE: "来源不可用",
    FailureReason.UNEXPECTED: "出错 (见任务日志)",
}

_UNSENT_TEXT = {
    "budget_exhausted": "今天或这小时的请求额度用完",
    "backfill_share": "今天的补问份额用完",
    "queue_timeout": "排队超时",
    "cooldown": "站点还在冷却",
    "exits_cooling": "出口还在冷却",
    "circuit_open": "登录熔断中",
    "account_suspended": "账号停用中",
    "anonymous_login_wall": "匿名访问暂停中",
}
UNSENT_DETAILS = _ALL_UNSENT - {"exits_down", BROWSER_PAUSED_DETAIL}
"""请求根本没发出去: 不算连不上, 不排重试 (各站自己按额度 / 冷却再补). ``exits_down`` 与浏览器暂停照旧按连不上处理, 要排重试."""


def unsent_text(detail: str) -> str:
    return f"{_UNSENT_TEXT.get(detail, detail)}, 没发请求"


@dataclass
class SiteFailures:
    network: list[str] = field(default_factory=list)
    blocked: dict[str, FailureReason] = field(default_factory=dict)
    unsent: dict[str, str] = field(default_factory=dict)
    """没发请求的站 → 原因."""
    other: list[str] = field(default_factory=list)
    """查无、解析失败等: 站点答了话, 或原因与网络无关."""
    refused: dict[str, str] = field(default_factory=dict)
    """``other`` 里不是「没有这部片」的: 站 → 出了什么事."""
    ok: list[str] = field(default_factory=list)

    @property
    def only_network(self) -> bool:
        return bool(self.network) and not (self.blocked or self.unsent or self.other or self.ok)

    def describe(self) -> str:
        parts: list[str] = []
        if self.network:
            parts.append(f"{'、'.join(self.network)} 连不上, 稍后重试")
        parts += [f"{site} {NEXT_STEPS[reason]}" for site, reason in self.blocked.items()]
        parts += [f"{site} {unsent_text(detail)}" for site, detail in self.unsent.items()]
        parts += [f"{site} {what}" for site, what in self.refused.items()]
        return "; ".join(parts)


def classify(outcomes: Sequence[SiteOutcomeRecord], skip: Collection[str] = ()) -> SiteFailures:
    """``skip`` 里的站 (兜底站另有自己的退避) 不算."""
    found = SiteFailures()
    for row in outcomes:
        if row.site in skip:
            continue
        if row.outcome is not SiteOutcomeKind.FAILED:
            found.ok.append(row.site)
        elif row.detail in UNSENT_DETAILS and row.reason not in NEXT_STEPS:
            found.unsent[row.site] = row.detail
        elif row.reason in NETWORK_SITE_REASONS:
            found.network.append(row.site)
        elif row.reason is not None and row.reason in NEXT_STEPS:
            found.blocked[row.site] = row.reason
        else:
            found.other.append(row.site)
            if row.reason is not None and row.reason not in _MISSING:
                found.refused[row.site] = _refusal(row)
    return found


def page_failures(failed: Mapping[str, SourceError]) -> list[SiteOutcomeRecord]:
    """(fork) 影片页取到、同站另一页 (系列页) 没取到: 记成一条该站的失败交给 ``classify``, 与影片页失败同一套判法."""
    return [
        SiteOutcomeRecord(
            site=site,
            outcome=SiteOutcomeKind.FAILED,
            reason=error.reason,
            http_status=error.http_status,
            detail=error.detail,
        )
        for site, error in failed.items()
    ]


def _refusal(row: SiteOutcomeRecord) -> str:
    if row.reason is FailureReason.HTTP_ERROR:
        verb = "拒绝访问" if row.http_status in (401, 403) else "返回错误"
        return f"{verb} (HTTP {row.http_status})"
    assert row.reason is not None
    return _FAILED_TEXT.get(row.reason, str(row.reason))


def scrape_message(number: str, found: SiteFailures, not_found: str) -> str:
    """整部没刮到时的报错: 没有一个站答「查无」就不能说「未找到」."""
    answered = found.ok or len(found.other) > len(found.refused)
    if answered or not (found.network or found.blocked or found.unsent or found.refused):
        return f"{not_found}; {found.describe()}" if found.describe() else not_found
    return f"{number} 这次没能查: {found.describe()}"


def scrape_retry(payload: ScrapePayload, found: SiteFailures, *, partial: bool) -> RetryPlan | None:
    """只重做连不上的站. 离线重算和缺项补问不排 (后者有自己的份额和节奏)."""
    if not found.network or payload.offline or payload.backfill:
        return None
    if not partial and found.only_network:
        # 沿用原载荷: 图片这步还没跑到, 用户的重取图片标记要留着
        return RetryPlan("来源连不上", items=len(found.network))
    update: dict[str, object] = {
        "only_sites": sorted(found.network),
        "fresh_sites": sorted(found.network),
        "use_cache": {*payload.use_cache, CacheKind.metadata},
    }
    if partial:  # 条目已经有了: 不挂文件、不整理; 图片已按用户的要求取过一次, 自动重试不再越过再试间隔
        update |= {"media_file_id": None, "legacy_nfo": False, "no_organize": True, "refetch_images": False}
    again = payload.model_copy(update=update)
    return RetryPlan(f"{'、'.join(sorted(found.network))} 连不上", again.model_dump(mode="json"), len(found.network))


def actor_retry(payload: ActorScrapePayload, outcomes: Sequence[SiteOutcomeRecord]) -> RetryPlan | None:
    """只重做连不上的站 (答了「查无」的不再问). 离线重算和缺项补问不排 (后者有自己的份额)."""
    found = classify(outcomes)
    if not found.network or payload.offline or payload.backfill:
        return None
    sites = sorted(found.network)
    update: dict[str, object] = {"only_sites": sites, "refresh_sites": sites}
    if found.ok:  # 资料已经有了一部分: 补的这次不链整理
        update["no_organize"] = True
    again = payload.model_copy(update=update)
    return RetryPlan(f"{'、'.join(sites)} 连不上", again.model_dump(mode="json"), len(sites))
