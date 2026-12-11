"""HotSettings 脱敏与任务记录用配置切片."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from ..secret_scrub import is_secret_key, redact_dsn, redact_proxy, redact_url
from .models import REDACTION_PLACEHOLDER

# scrape 回放只需这些 section; watcher/worker/logging/sr 对解析无贡献
_SCRAPE_HOT_KEYS: tuple[str, ...] = ("scraping", "network", "llm", "nfo_import", "r18", "plugins")


def hot_slice_for_task(hot_dump: dict[str, Any], task_type: str) -> dict[str, Any]:
    """去掉与回放无关的噪声 section."""
    if task_type == "scrape":
        return {k: deepcopy(hot_dump[k]) for k in _SCRAPE_HOT_KEYS if k in hot_dump}
    drop = {"watcher", "worker", "logging"}
    return {k: deepcopy(v) for k, v in hot_dump.items() if k not in drop}


def redact_hot(data: dict[str, Any]) -> dict[str, Any]:
    """返回 HotSettings model_dump 的脱敏副本.

    空值保持 null/{}; 有值的密钥类字段替换为 ``***``.
    """
    out = deepcopy(data)

    scraping = out.get("scraping")
    if isinstance(scraping, dict):
        site_config = scraping.get("site_config")
        if isinstance(site_config, dict):
            for site_cfg in site_config.values():
                if not isinstance(site_cfg, dict):
                    continue
                cookie = site_cfg.get("cookie")
                if isinstance(cookie, dict) and cookie:
                    site_cfg["cookie"] = dict.fromkeys(cookie, REDACTION_PLACEHOLDER)
                if site_cfg.get("api_token"):
                    site_cfg["api_token"] = REDACTION_PLACEHOLDER
                if site_cfg.get("proxy"):
                    site_cfg["proxy"] = redact_proxy(str(site_cfg["proxy"]))

    for section in ("llm", "nfo_import"):
        llm = out.get(section)
        if isinstance(llm, dict) and llm.get("api_key"):
            llm["api_key"] = REDACTION_PLACEHOLDER

    media_server = out.get("media_server")
    if isinstance(media_server, dict) and media_server.get("api_key"):
        media_server["api_key"] = REDACTION_PLACEHOLDER

    agent = out.get("agent")
    if isinstance(agent, dict) and agent.get("api_key"):
        agent["api_key"] = REDACTION_PLACEHOLDER

    discard = out.get("discard")
    if isinstance(discard, dict) and discard.get("password"):
        discard["password"] = REDACTION_PLACEHOLDER
    if isinstance(discard, dict) and discard.get("previous_passwords"):
        discard["previous_passwords"] = [REDACTION_PLACEHOLDER for _ in discard["previous_passwords"]]

    network = out.get("network")
    if isinstance(network, dict) and network.get("proxy"):
        network["proxy"] = redact_proxy(str(network["proxy"]))
    browser = network.get("browser") if isinstance(network, dict) else None
    if isinstance(browser, dict) and browser.get("solver_reuse_proxy"):
        browser["solver_reuse_proxy"] = redact_proxy(str(browser["solver_reuse_proxy"]))

    r18 = out.get("r18")
    if isinstance(r18, dict):
        if r18.get("read_password"):
            r18["read_password"] = REDACTION_PLACEHOLDER
        if r18.get("dsn"):
            r18["dsn"] = redact_dsn(str(r18["dsn"]))

    plugins = out.get("plugins")
    if isinstance(plugins, dict):
        for plugin in plugins.values():
            if isinstance(plugin, dict):
                plugin["config"] = _redact_secret_values(plugin.get("config"))

    # 模型上标了 ``x-secret`` 的字段 (含 llm.local_service.env 等自由格式字典) 按标注统一遮蔽, 新增凭据字段不必在此登记.
    from ..config import HotSettings
    from ..config.secrets import redact_secrets

    out = redact_secrets(HotSettings, out, placeholder=REDACTION_PLACEHOLDER)

    # 兜底: 其余 URL 类字段 (solver_url / solver_reuse_proxy / media_server.url / download_url / base_url ...)
    # 统一去掉 userinfo 并遮蔽密钥类 query 参数; 新增 URL 字段不必逐个登记.
    result = _redact_urls(out)
    assert isinstance(result, dict)
    return result


_URL_SCHEMES = ("http://", "https://", "socks4://", "socks4a://", "socks5://", "socks5h://", "ws://", "wss://")


def _redact_urls(value: object, *, key: object | None = None, secret_ctx: bool = False) -> object:
    ctx = secret_ctx or (key is not None and is_secret_key(key))
    if isinstance(value, dict):
        return {k: _redact_urls(v, key=k, secret_ctx=ctx) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_urls(v, secret_ctx=ctx) for v in value]
    if isinstance(value, str) and value:
        if value.lower().startswith(_URL_SCHEMES):
            return redact_url(value)
        # 名字像密钥却没被上面逐段登记处理的字符串字段: 整体打码 (复合值如 dsn 已保留结构, 含 "://" 的不动).
        if ctx and "://" not in value:
            return REDACTION_PLACEHOLDER
    return value


_is_secret_key = is_secret_key


def _redact_secret_values(value: object, *, key: object | None = None) -> object:
    if key is not None and _is_secret_key(key):
        return REDACTION_PLACEHOLDER if value else value
    if isinstance(value, dict):
        return {key: _redact_secret_values(item, key=key) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_secret_values(item) for item in value]
    return value
