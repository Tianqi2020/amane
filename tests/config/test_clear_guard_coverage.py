"""(fork) 代理、出口、密钥、Cookie 类设置都要受「清空须确认」保护: 新增这类设置漏登记时这里失败."""

import re

import pytest
from pydantic import BaseModel

from amane.config.clear_guard import ClearConfirmRequired, check_clears, protected_patterns
from amane.config.manager import HotSettings
from amane.config.secrets import iter_field_extras

_NAME = re.compile(r"proxy|exits|cookie|passw|token$|secret|(^|_)keys?$|^dsn$|^env$")

#: 名字像、其实不用确认的项, 各写理由.
_EXEMPT = {
    "scraping.site_config.*.use_proxy": "开关, 不是值",
    "scraping.site_config.*.cookie_expires": "由 cookie 带出来的到期时间, 随 cookie 增删",
    "scraping.site_config.*.accounts.*.cookie_expires": "同上",
    "network.proxy_exits": "丢的是各出口的地址 (network.proxy_exits.*.url 已保护, 删整个出口同样要确认)",
    "discard.keys": "服务端维护的解密钥匙表, 删除走钥匙接口 (带确认)",
    "discard.keys[].password": "同上",
    "discard.previous_passwords": "启动时并进钥匙表后清空的过渡字段",
}


def _unprotected(model: type[BaseModel]) -> list[str]:
    patterns = protected_patterns(model)
    out = []
    for path, extra, _owner, name in iter_field_extras(model):
        if not (extra.get("x-secret") in (True, "dsn", "env") or _NAME.search(name)):
            continue
        if path not in _EXEMPT and not any(path == p or path.startswith(f"{p}.") for p in patterns):
            out.append(path)
    return sorted(out)


def test_every_proxy_secret_and_cookie_setting_is_protected() -> None:
    assert _unprotected(HotSettings) == []


def test_new_unregistered_setting_is_caught() -> None:
    class Added(BaseModel):
        upload_proxy: str = ""
        api_token: str = ""
        max_tokens: int = 0

    class Root(BaseModel):
        added: Added = Added()

    assert _unprotected(Root) == ["added.api_token", "added.upload_proxy"]


@pytest.mark.parametrize(
    ("patch", "path"),
    [
        ({"cloud115": {"proxy": None}}, "cloud115.proxy"),
        ({"cloud115": {"repack_proxy": None}}, "cloud115.repack_proxy"),
        ({"network": {"browser": {"solver_reuse_proxy": ""}}}, "network.browser.solver_reuse_proxy"),
    ],
)
def test_clearing_a_proxy_needs_confirmation(patch: dict, path: str) -> None:
    before = HotSettings.model_validate(
        {
            "cloud115": {"proxy": "http://127.0.0.1:1", "repack_proxy": "http://127.0.0.1:2"},
            "network": {"browser": {"solver_reuse_proxy": "http://127.0.0.1:3"}},
        }
    ).model_dump()
    section, values = next(iter(patch.items()))
    after = {**before, section: {**before[section]}}
    for key, value in values.items():
        after[section][key] = {**after[section][key], **value} if isinstance(value, dict) else value
    with pytest.raises(ClearConfirmRequired) as caught:
        check_clears(HotSettings, before, after, ())
    assert caught.value.paths == [path]


def test_changing_a_proxy_needs_no_confirmation() -> None:
    before = HotSettings.model_validate({"cloud115": {"proxy": "http://127.0.0.1:1"}}).model_dump()
    after = {**before, "cloud115": {**before["cloud115"], "proxy": "http://127.0.0.1:9"}}
    assert check_clears(HotSettings, before, after, ()) == []
