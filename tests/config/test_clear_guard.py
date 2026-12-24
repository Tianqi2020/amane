"""(fork) 设置写入防护: 已保存的凭据与站点出口被清空时要确认 (``config/clear_guard.py``). 全部用自造假值."""

from __future__ import annotations

from typing import Any

import pytest
from structlog.testing import capture_logs

from amane.config import ConfigManager, HotSettings
from amane.config.clear_guard import ClearConfirmRequired, check_clears, cleared_paths

JAVDB = "scraping.site_config.javdb"


def _site(**fields: Any) -> dict[str, Any]:
    return {"scraping": {"site_config": {"javdb": fields}}}


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        pytest.param(
            _site(cookie={"sid": "A", "remember": "B"}),
            _site(cookie={"sid": "A"}),
            [f"{JAVDB}.cookie"],
            id="cookie 少了一项",
        ),
        pytest.param(_site(cookie={"sid": "A"}), _site(cookie={"sid": "NEW"}), [], id="cookie 换了新值不算"),
        pytest.param(_site(cookie={"sid": "A"}), _site(cookie={"sid": "A", "x": "B"}), [], id="cookie 多了一项不算"),
        pytest.param(_site(cookie={}), _site(cookie={}), [], id="原来就空"),
        pytest.param(_site(login_password="P"), _site(login_password=None), [f"{JAVDB}.login_password"], id="密码清空"),
        pytest.param(_site(login_username=None), _site(login_username="U"), [], id="新填账号不算"),
        pytest.param(_site(proxy="http://h:1"), _site(proxy=""), [f"{JAVDB}.proxy"], id="站点代理清空"),
        pytest.param(_site(proxy_exits=["jp"]), _site(proxy_exits=[]), [f"{JAVDB}.proxy_exits"], id="站点出口清空"),
        pytest.param(_site(proxy_exits=["jp"]), _site(proxy_exits=["us"]), [], id="换出口不算"),
        pytest.param(
            _site(cookie={"sid": "A"}, proxy="http://h:1", base_url="https://x.test"),
            {"scraping": {"site_config": {}}},
            [f"{JAVDB}.cookie", f"{JAVDB}.proxy"],
            id="整条站点没了: 有值的项都算",
        ),
        pytest.param(_site(base_url="https://x.test"), _site(base_url=None), [], id="地址不受保护"),
        pytest.param(
            {"llm": {"local_service": {"env": {"OLLAMA_MODELS": "D", "OLLAMA_NUM_PARALLEL": "4"}}}},
            {"llm": {"local_service": {"env": {"OLLAMA_NUM_PARALLEL": "4"}}}},
            ["llm.local_service.env"],
            id="环境变量整段替换丢了一项",
        ),
        pytest.param(
            {"network": {"proxy": "http://h:1"}}, {"network": {"proxy": None}}, ["network.proxy"], id="全局代理"
        ),
        pytest.param(
            {"network": {"proxy_exits": {"us": {"url": "http://h:1"}, "jp": {"url": "http://h:2"}}}},
            {"network": {"proxy_exits": {"us": {"url": ""}}}},
            ["network.proxy_exits.us.url", "network.proxy_exits.jp.url"],
            id="代理池出口地址清空或整个出口没了",
        ),
        pytest.param(
            {"network": {"proxy_exits": {"us": {"url": "http://h:1"}}}},
            {"network": {"proxy_exits": {"us": {"url": "http://h:3"}, "jp": {"url": ""}}}},
            [],
            id="出口换地址、新加空出口不算",
        ),
        pytest.param(
            {"discard": {"previous_passwords": ["OLD"]}}, {"discard": {"previous_passwords": []}}, [], id="列表字段不管"
        ),
        pytest.param({"plugins": {"p": {"config": {"k": "v"}}}}, {"plugins": {}}, [], id="插件配置不管"),
    ],
)
def test_cleared_paths(before: dict[str, Any], after: dict[str, Any], expected: list[str]) -> None:
    assert cleared_paths(HotSettings, before, after) == expected


@pytest.mark.parametrize(
    ("confirmed", "raises"),
    [
        pytest.param([], True, id="没确认"),
        pytest.param([f"{JAVDB}.proxy"], True, id="只确认了一项"),
        pytest.param([f"{JAVDB}.cookie", f"{JAVDB}.proxy"], False, id="逐项确认"),
        pytest.param([JAVDB], False, id="确认上级路径"),
        pytest.param(["scraping.site_config.jav"], True, id="前缀不是上级路径"),
    ],
)
def test_check_clears_needs_every_path_confirmed(confirmed: list[str], raises: bool) -> None:
    before = _site(cookie={"sid": "SECRET-FAKE"}, proxy="http://h:1")
    after = _site(cookie={}, proxy="")
    if raises:
        with pytest.raises(ClearConfirmRequired) as info:
            check_clears(HotSettings, before, after, confirmed)
        assert "SECRET-FAKE" not in str(info.value)
        assert set(info.value.paths) - set(confirmed)
    else:
        assert check_clears(HotSettings, before, after, confirmed) == [f"{JAVDB}.cookie", f"{JAVDB}.proxy"]


def test_manager_refuses_unconfirmed_clear_and_logs_confirmed_one(mgr: ConfigManager) -> None:
    mgr.update(_site(cookie={"sid": "SECRET-FAKE"}, proxy_exits=["direct"]))
    with pytest.raises(ClearConfirmRequired):
        mgr.update(_site(cookie={}))
    with pytest.raises(ClearConfirmRequired):
        mgr.preview(_site(proxy_exits=[]))
    assert mgr.hot.scraping.site_config["javdb"].cookie == {"sid": "SECRET-FAKE"}
    assert "SECRET-FAKE" in mgr.cold.config_path.read_text(encoding="utf-8")

    mgr.update(_site(hourly_limit=100))  # 不清空的改动照常
    with capture_logs() as logs:
        mgr.update(_site(cookie={}), confirm_clear=[f"{JAVDB}.cookie"])
    assert mgr.hot.scraping.site_config["javdb"].cookie == {}
    assert mgr.hot.scraping.site_config["javdb"].proxy_exits == ["direct"]
    cleared = [e for e in logs if e["event"] == "saved settings cleared"]
    assert cleared == [{"event": "saved settings cleared", "paths": [f"{JAVDB}.cookie"], "log_level": "warning"}]


def test_partial_site_patch_keeps_cookie_proxy_and_limits(mgr: ConfigManager) -> None:
    """(fork) 只改 javdb 一个字段不动它的 cookie / 代理 / 其它限额."""

    def patch(**fields: Any) -> dict[str, Any]:
        return {"scraping": {"site_config": {"javdb": fields}}}

    mgr.update(patch(cookie={"_jdb_session": "v"}, proxy="http://127.0.0.1:1"))
    mgr.update(patch(daily_limit=0))
    cfg = mgr.hot.scraping.site_config["javdb"]
    assert cfg.daily_limit == 0 and cfg.hourly_limit == 240 and cfg.proxy and cfg.cookie
