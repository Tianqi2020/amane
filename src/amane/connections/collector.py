"""收集各来源的事实、套规则 (``rules``)、汇成状态页的响应. 只读: 不改设置、不改凭据存储、不改熔断状态.

本机服务 (r18dev、媒体服务器) 的探测结果进程内缓存 ``PROBE_TTL_S`` 秒, 界面轮询不会反复打服务; 手动「重新检查」绕过缓存.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any, cast

import structlog

from .. import failures  # (fork)
from ..crawlers.r18dev_version import (  # (fork)
    BASIS_DB_META,
    R18Version,
    import_key,
    load_state,
    mirror_version,
    read_instance_id,
)
from ..db.models import RoutineType
from ..forum.hub import TARGET_KEY
from ..media_server import MediaServerAuthError, MediaServerClient, MediaServerError
from ..net.anon_wall import anon_walls
from ..net.proxy_pool import login_exit
from ..release import ReleaseSnapshot
from ..version import get_version
from .log import KEY_INVALID, KEY_OK, connection_log
from .models import ConnectionCheck, ConnectionCounts, ConnectionItem, ConnectionsResponse
from .rules import (
    KeyFacts,
    LoginFacts,
    Verdict,
    count_levels,
    judge_forum,
    judge_key_source,
    judge_llm,
    judge_login_site,
    judge_media_server,
    judge_r18,
    judge_upstream,
    r18_other_instance,
)
from .sites import LoginSite, key_sites, login_targets, missing_key, used_sites

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from ..app.runtime import AppRuntime
    from ..config import ConfigManager, R18Config, SiteConfig
    from ..config.manager import SiteAccount
    from ..db.repository import Repository

logger = structlog.get_logger()

PROBE_TTL_S = 60.0
PROBE_TIMEOUT_S = 5.0
RELEASE_TTL_S = 600.0
"""没查到官方版本时隔多久再查; 查到的另由 ``ReleaseChecker`` 缓存一小时."""
FORUM_ID = TARGET_KEY

_probe_cache: dict[str, tuple[float, object]] = {}


def reset_probe_cache() -> None:
    _probe_cache.clear()


def _checks(site: str) -> list[ConnectionCheck]:
    return [
        ConnectionCheck(at=o.at, trigger=o.trigger, state=o.state, detail=o.detail)
        for o in connection_log().history(site)
    ]


def _item(
    item_id: str,
    group: str,
    name: str,
    verdict: Verdict,
    *,
    enabled: bool,
    actions: list[str],
    **extra: object,
) -> ConnectionItem:
    return ConnectionItem.model_validate(
        {
            "id": item_id,
            "group": group,
            "name": name,
            "level": verdict.level,
            "code": verdict.code,
            "params": dict(verdict.params),
            "paused": verdict.paused,
            "until": verdict.until,
            "enabled": enabled,
            "actions": actions,
            **extra,
        }
    )


# -- 登录站 --------------------------------------------------------------------


def login_cookie_state(
    site: LoginSite, cfg: SiteConfig | SiteAccount | None, now: float
) -> tuple[bool, bool, float | None]:
    """``(有可用的登录 cookie, 登录 cookie 全部过期, 最早到期时间)``; 只看名字与过期记录."""
    if cfg is None or not cfg.cookie:
        return False, False, None
    names = [n for n in cfg.cookie if not site.cookie_names or n in site.cookie_names]
    if not names:
        return False, False, None
    live = [n for n in names if cfg.cookie_expires.get(n) is None or cfg.cookie_expires[n] > now]
    expiries = [cfg.cookie_expires[n] for n in live if n in cfg.cookie_expires]
    return bool(live), not live, min(expiries) if expiries else None


def _login_item(
    site: LoginSite, runtime: AppRuntime, cfg: SiteConfig | None, used: set[str], now: float
) -> ConnectionItem:
    log = connection_log()
    entry, key = site.entry(cfg), site.key  # (fork) 多账号: 其他账号各看各的
    has_cookie, all_expired, expires_at = login_cookie_state(site, entry, now)
    if has_cookie:
        log.note_cookie_present(key)
    sessions = runtime.sessions
    session = sessions.get(key) if sessions is not None else None
    suspended = sessions.suspension(key) if sessions is not None else None
    circuit = session is not None and session.circuit_open()
    detail = None
    if circuit and session is not None:
        detail = "logged_out" if (session.login_lost_detail or "").startswith("logged_out:") else "login_required"
    anon_until = next((s.until for s in anon_walls().status() if s.site == key and s.paused), None)
    budget = sessions.budget_status(key) if sessions is not None else None
    day_limit = session.daily_limit if session is not None else None
    latest = log.latest(key)
    credentials = bool(entry and entry.login_username and entry.login_password)
    facts = LoginFacts(
        now=now,
        in_use=site.site in used,
        enabled=site.enabled,
        extra_account=site.account is not None,
        exit_missing=site.account is not None and login_exit(runtime.config.hot, site.site, site.account) is None,
        has_cookie=has_cookie,
        had_cookie_before=log.had_cookie(key) or credentials,
        cookie_expires_at=expires_at,
        cookie_all_expired=all_expired,
        circuit_open=circuit,
        circuit_detail=detail,
        suspended_until=suspended,
        anon_paused_until=anon_until,
        last_state=latest.state if latest is not None else None,
        last_state_detail=latest.detail if latest is not None else None,
        last_ok_at=log.last_ok_at(key),
        budget_day=budget[1] if budget is not None else None,
        budget_day_limit=day_limit,
    )
    verdict = judge_login_site(facts)
    actions = ["import_cookie"]
    if site.probe is not None and site.enabled:
        actions.insert(0, "test")
    if site.form is not None and site.probe is not None:
        actions.insert(0, "login")
    return _item(
        f"site:{key}",
        "login",
        site.site,
        verdict,
        enabled=verdict.level != "off",
        actions=actions,
        account=site.account,
        account_set=credentials or has_cookie,
        cookie_set=has_cookie,
        last_verified_at=facts.last_ok_at,
        cookie_expires_at=expires_at,
        requests_day=facts.budget_day,
        requests_day_limit=day_limit,
        checks=_checks(key),
    )


# -- 论坛 ----------------------------------------------------------------------


async def _forum_item(runtime: AppRuntime, config: ConfigManager, repo: Repository) -> ConnectionItem | None:
    hub = runtime.forum
    if hub is None:
        return None
    cfg = config.hot.forum
    state = hub.state.get()
    try:
        tracking = (await repo.forum_tracking_counts())["active"]
    except Exception:  # 统计失败不影响登录状态的显示
        logger.warning("forum tracking count failed", exc_info=True)
        tracking = 0
    credentials = bool(cfg.login_username and cfg.login_password)
    verdict = judge_forum(enabled=cfg.enabled, status=str(state.status), has_credentials=credentials, tracking=tracking)
    actions = ["open_verify"] if verdict.level in ("warn", "error") else []
    return _item(
        FORUM_ID,
        "login",
        "x999x",
        verdict,
        enabled=cfg.enabled,
        actions=actions,
        account_set=credentials,
        last_verified_at=state.last_login_at,
    )


# -- 密钥来源 ------------------------------------------------------------------


def _key_item(site: str, cfg: SiteConfig | None, used: set[str]) -> ConnectionItem:
    latest = connection_log().latest(site)
    state = latest.state if latest is not None and latest.state in (KEY_OK, KEY_INVALID) else None
    missing = missing_key(site, cfg)
    verdict = judge_key_source(KeyFacts(in_use=site in used, credential_missing=missing, last_state=state))
    return _item(
        f"key:{site}",
        "key",
        site,
        verdict,
        enabled=verdict.level != "off",
        actions=["fill_key"] if verdict.code in ("key_missing", "key_invalid", "disabled") else ["settings"],
        account_set=missing is None,
        last_verified_at=connection_log().last_ok_at(site),
        checks=_checks(site),
    )


def _dmm_affiliate_item(config: ConfigManager) -> ConnectionItem:
    cfg = config.hot.actor_scraping
    filled = bool(cfg.dmm_affiliate_api_id and cfg.dmm_affiliate_id)
    verdict = Verdict("ok", "key_set") if filled else Verdict("off", "reserved")
    return _item(
        "key:dmm_affiliate",
        "key",
        "dmm_affiliate",
        verdict,
        enabled=filled,
        actions=["settings"],
        account_set=filled,
    )


# -- 本机服务 ------------------------------------------------------------------


async def _cached[T](key: str, force: bool, probe: Callable[[], Awaitable[T]], ttl: float = PROBE_TTL_S) -> T:
    now = time.monotonic()
    hit = _probe_cache.get(key)
    if hit is not None and not force and now - hit[0] < ttl:
        return cast("T", hit[1])  # 同一个 key 只由同一个探测写入
    value = await probe()
    _probe_cache[key] = (time.monotonic(), value)
    return value


async def _llm_item(runtime: AppRuntime) -> ConnectionItem | None:
    service = runtime.llm_service
    if service is None:
        return None
    status = await service.status()
    verdict = judge_llm(
        llm_enabled=status.llm_enabled,
        running=status.running,
        model_listed=status.model_listed,
        models_dir_set=status.models_dir_set,
        pause=status.translation_pause,
    )
    params = dict(verdict.params)
    if status.model:
        params["model"] = status.model
    verdict = Verdict(verdict.level, verdict.code, params, verdict.paused, verdict.until)
    return _item(
        "service:llm",
        "local",
        "llm",
        verdict,
        enabled=status.llm_enabled,
        actions=["settings"],
        last_verified_at=time.time() if status.running else None,
    )


def _r18_notices(config: ConfigManager, version: R18Version | None, *, scheduled: bool, now: float) -> dict[str, Any]:
    """(fork) 连接页 r18 行的更新提示所需事实: 状态文件与库里的导入记录."""
    cfg = config.hot.r18
    data_dir = config.cold.data_dir
    state = load_state(data_dir)
    facts: dict[str, Any] = {"no_url": not cfg.download_url, "stale_days": cfg.stale_days}
    dump_date = version.dump_date if version else None
    if dump_date is None and isinstance(state.get("dump_date"), str):
        dump_date = state["dump_date"]
    if dump_date:
        with contextlib.suppress(ValueError):
            facts["data_age_days"] = (datetime.fromtimestamp(now, UTC).date() - date.fromisoformat(dump_date)).days
    # (fork) 外部程序导入的库: 远端 / 自带导入的那几条提示不适用
    if (
        not cfg.download_url
        and version is not None
        and version.basis == BASIS_DB_META
        and version.instance_id != read_instance_id(data_dir)
    ):
        facts["no_url"] = False
        facts["external"] = _r18_external(cfg, version, state)
        return facts
    current_etag = version.etag if version else None
    available = state.get("available")
    if isinstance(available, dict) and (current_etag is None or available.get("etag") != current_etag):
        facts["available"] = str(available.get("dump_date") or available.get("filename") or "?")
    if state.get("last_status") == "remote_late":
        facts["remote_late"] = str(state.get("remote_latest") or "?")
    affected = state.get("affected")
    if isinstance(affected, dict) and (affected.get("changed") or affected.get("newly") or affected.get("lost")):
        facts["affected"] = {key: str(affected.get(key)) for key in ("file", "changed", "newly", "lost")}
    if version is not None and version.imported_at is not None:
        facts["other_instance"] = r18_other_instance(
            scheduled=scheduled,
            importer_id=version.instance_id,
            own_id=read_instance_id(data_dir),
            imported_ago_s=now - version.imported_at.timestamp(),
            within_days=cfg.other_instance_days,
        )
    return facts


def _r18_external(cfg: R18Config, version: R18Version, state: dict[str, Any]) -> dict[str, str]:
    """(fork) 外部导入那一版现在的状况: 还没核对 / 核对没做成 / 查不到超过门槛 / 有查不到 / 已核对.
    核对过而本次清单里有变化或新查到的, ``state`` 加 ``_changes`` 并带计数与清单文件名."""
    facts = {"state": "pending", "date": str(version.dump_date or "?")}
    checked = state.get("external")
    if not isinstance(checked, dict) or checked.get("seen") != import_key(
        version.etag, version.imported_at, version.filename
    ):
        return {**facts, "state": "failed"} if state.get("last_status") == "failed" else facts
    lost = checked.get("lost") or 0
    facts["state"] = "checked"
    if lost:
        numbers = [str(number) for number in checked.get("lost_numbers") or []]
        facts |= {
            "state": "over_limit" if checked.get("over_limit") else "lost",
            "lost": str(lost),
            "limit": str(checked.get("limit")),
            "numbers": ", ".join(numbers[:10]) + (" …" if lost > 10 else ""),
            "db": cfg.db_name,
            "etag": str(version.etag or version.filename or "?"),
        }
    affected = state.get("affected")
    # 只记了版本 (``checked`` 为假) 时状态里的清单是更早那次的
    if checked.get("checked") and isinstance(affected, dict) and (affected.get("changed") or affected.get("newly")):
        facts["state"] += "_changes"
        facts |= {key: str(affected.get(key)) for key in ("file", "changed", "newly")}
    return facts


async def _r18_item(
    runtime: AppRuntime, config: ConfigManager, repo: Repository, force: bool, now: float
) -> ConnectionItem:
    db = runtime.r18_db

    async def probe() -> R18Version | None:
        if db is None:
            return None
        try:
            version = await mirror_version(db, config.cold.data_dir)
        except Exception as exc:  # (fork) Q413: 状态页照常显示不可用, 但要往外说
            failures.note("r18_probe", "r18.dev 本地库状态读不出", exc)
            logger.warning("r18 mirror probe failed", exc_info=True)
            return None
        failures.ok("r18_probe")
        return version

    version = await _cached("r18", force, probe)
    reachable = version is not None and version.fingerprint is not None
    imported_at = (
        version.imported_at.isoformat(timespec="seconds") if version is not None and version.imported_at else None
    )
    notices: dict[str, Any] = {}
    if db is not None and reachable:
        scheduled = any(
            item.enabled and item.task_type == RoutineType.R18_IMPORT for item in await repo.list_schedules()
        )
        notices = await asyncio.to_thread(_r18_notices, config, version, scheduled=scheduled, now=now)
    verdict = judge_r18(enabled=db is not None, reachable=reachable, imported=imported_at is not None, **notices)
    params = dict(verdict.params)
    if imported_at:
        params["imported_at"] = imported_at
    verdict = Verdict(verdict.level, verdict.code, params, verdict.paused, verdict.until)
    return _item(
        "service:r18dev",
        "local",
        "r18dev",
        verdict,
        enabled=db is not None,
        actions=["recheck", "settings"],
        last_verified_at=time.time() if reachable else None,
    )


async def _media_server_item(config: ConfigManager, force: bool) -> ConnectionItem:
    cfg = config.hot.media_server

    async def probe() -> str:
        try:
            async with asyncio.timeout(PROBE_TIMEOUT_S), MediaServerClient(cfg) as client:
                await client.ping()
        except MediaServerAuthError:
            return "auth"
        except MediaServerError, TimeoutError:
            return "unreachable"
        except Exception:
            logger.warning("media server probe failed", exc_info=True)
            return "unreachable"
        return "ok"

    outcome = await _cached("media_server", force, probe) if cfg.enabled else None
    verdict = judge_media_server(enabled=cfg.enabled, outcome=outcome)
    return _item(
        "service:media_server",
        "local",
        "media_server",
        verdict,
        enabled=cfg.enabled,
        actions=["recheck", "settings"],
        account_set=bool(cfg.api_key),
        last_verified_at=time.time() if outcome == "ok" else None,
    )


async def _upstream_item(runtime: AppRuntime, config: ConfigManager, force: bool) -> ConnectionItem:
    """官方 amane 的最新版. 合并由大模型在仓库里做, 这里只提醒并给出更新请求 (前端 ``upstream-update.tsx``)."""

    async def probe() -> ReleaseSnapshot:
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(PROBE_TIMEOUT_S):
                return await runtime.release_checker.fetch(
                    proxy=config.hot.network.proxy or None, url=config.cold.update_url, force=force
                )
        return ReleaseSnapshot(None, None)

    snapshot = await _cached("amane", force, probe, RELEASE_TTL_S)
    verdict = judge_upstream(current=get_version(), latest=snapshot.latest)
    params = dict(verdict.params)
    if snapshot.html_url:
        params["url"] = snapshot.html_url
    return _item(
        "service:amane",
        "local",
        "amane",
        Verdict(verdict.level, verdict.code, params),
        enabled=True,
        actions=["copy_update", "recheck"] if verdict.code == "upstream_newer" else ["recheck"],
        last_verified_at=snapshot.checked_at,
    )


# -- 汇总 ----------------------------------------------------------------------


async def collect(
    runtime: AppRuntime, config: ConfigManager, repo: Repository, *, force: bool = False, now: float | None = None
) -> ConnectionsResponse:
    stamp = time.time() if now is None else now
    hot = config.hot
    used = used_sites(hot)
    configs = hot.scraping.site_config
    items: list[ConnectionItem] = [
        _login_item(site, runtime, configs.get(site.site), used, stamp) for site in login_targets(configs)
    ]
    forum = await _forum_item(runtime, config, repo)
    if forum is not None:
        items.append(forum)
    items.extend(_key_item(site, configs.get(site), used) for site in key_sites())
    items.append(_dmm_affiliate_item(config))
    llm = await _llm_item(runtime)
    if llm is not None:
        items.append(llm)
    items.append(await _r18_item(runtime, config, repo, force, stamp))
    items.append(await _media_server_item(config, force))
    items.append(await _upstream_item(runtime, config, force))
    counts = count_levels([item.level for item in items])
    return ConnectionsResponse(generated_at=stamp, counts=ConnectionCounts(**counts), items=items)
