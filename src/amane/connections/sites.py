"""哪些来源需要登录 / 密钥: 一律从代码里的声明推出来, 不写死站点清单.

- 要登录的站: 影片或演员来源的 ``CrawlerProfile.login_probe`` / ``login_form`` 声明了的站.
- 要密钥的站: 站点设置 ``api_token`` 字段声明了可见的站 (``x-visible-keys``); ``api_user`` 同理.
- 「在用」: 站点出现在影片路由、兜底路由或演员资料来源里.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ..config import SiteConfig
from ..crawlers.actor import actor_registry
from ..crawlers.registry import registry

if TYPE_CHECKING:
    from ..config import HotSettings
    from ..crawlers.login_form import LoginForm
    from ..crawlers.login_probe import LoginProbe


@dataclass(frozen=True, slots=True)
class LoginSite:
    site: str
    probe: LoginProbe | None
    form: LoginForm | None

    @property
    def cookie_names(self) -> tuple[str, ...]:
        """表示「已登录」的 cookie 名: 声明的登录 cookie, 没声明用登录窗口成功后认的 cookie; 都没有为空 (任何 cookie 都算)."""
        if self.probe is not None and self.probe.login_cookie_names:
            return self.probe.login_cookie_names
        if self.form is not None:
            return tuple(self.form.success_cookie_names)
        return ()


def login_sites() -> list[LoginSite]:
    found: dict[str, LoginSite] = {}
    for site in registry.sites():
        cls = registry.get(site)
        if cls is None:
            continue
        profile = cls.profile()
        if profile.login_probe is not None or profile.login_form is not None:
            found[site] = LoginSite(site, profile.login_probe, profile.login_form)
    for cls in actor_registry.classes():
        profile = cls.profile()
        name = str(profile.name)
        if name not in found and (profile.login_probe is not None or profile.login_form is not None):
            found[name] = LoginSite(name, profile.login_probe, profile.login_form)
    return sorted(found.values(), key=lambda s: s.site)


def _visible_keys(field: str) -> list[str]:
    extra: Any = SiteConfig.model_fields[field].json_schema_extra
    keys = extra.get("x-visible-keys") if isinstance(extra, dict) else None
    return [str(k) for k in keys] if isinstance(keys, list) else []


def key_sites() -> list[str]:
    return _visible_keys("api_token")


def needs_api_user(site: str) -> bool:
    return site in _visible_keys("api_user")


def used_sites(hot: HotSettings) -> set[str]:
    used: set[str] = set()
    for routes in (hot.scraping.content_routes, hot.scraping.rescue_routes):
        for sites in routes.values():
            used.update(str(s) for s in sites)
    used.update(str(s) for s in hot.actor_scraping.profile_sites)
    return used


def missing_key(site: str, cfg: SiteConfig | None) -> str | None:
    """缺的设置项名; 都填了为 ``None``."""
    if cfg is None or not (cfg.api_token or "").strip():
        return "api_token"
    if needs_api_user(site) and not (cfg.api_user or "").strip():
        return "api_user"
    return None
