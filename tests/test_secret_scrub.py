"""secret_scrub: 键名判定、URL 脱敏、已知密钥值替换与日志处理器; token 日志指纹."""

import hashlib
import json
from pathlib import Path

import pytest

from amane.app.bootstrap import _token_log_fields
from amane.config import HotSettings
from amane.observability.redact import redact_hot
from amane.secret_scrub import (
    is_secret_key,
    redact_proxy,
    redact_url,
    register_secrets,
    scrub_event_dict,
    scrub_text,
)


@pytest.fixture(autouse=True)
def _clean_registry():
    register_secrets({})
    yield
    register_secrets({})


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("api_key", True),
        ("key", True),
        ("access_key", True),
        ("Authorization", True),
        ("auth", True),
        ("bearer_token", True),
        ("db_pwd", True),
        ("passwd", True),
        ("author", False),
        ("key_name", False),
        ("monkey", False),
        ("model", False),
        ("authors_count", False),
    ],
)
def test_is_secret_key(key: str, expected: bool) -> None:
    assert is_secret_key(key) is expected


def test_redact_url_strips_userinfo_and_secret_query() -> None:
    out = redact_url("https://u:pw1234@h.example:8191/x?token=abc123&page=2&api_key=k99")
    assert "pw1234" not in out and "abc123" not in out and "k99" not in out
    assert "page=2" in out and "h.example:8191" in out
    assert redact_url("https://h.example/x?page=2") == "https://h.example/x?page=2"
    assert redact_proxy("http://u:pw@h:1") == "http://***@h:1"


def test_redact_hot_covers_browser_solver_fields() -> None:
    hot = HotSettings()
    hot.network.browser.solver_reuse_proxy = "http://u:FAKE-SOLVER-PW@127.0.0.1:1"
    hot.network.browser.solver_url = "http://x:FAKE-SOLVER-URL-PW@127.0.0.1:8191?token=FAKE-SOLVER-TOK"
    hot.media_server.url = "https://admin:FAKE-MS-PW@emby.example/emby?api_key=FAKE-MS-KEY"
    hot.r18.download_url = "https://dl.example/dump.gz?token=FAKE-DL-TOKEN"
    text = str(redact_hot(hot.model_dump(mode="json")))
    assert "FAKE-" not in text


def test_scrub_text_and_event_dict() -> None:
    hot = HotSettings()
    hot.llm.api_key = "FAKE-LLM-KEY-123456"
    hot.network.proxy = "http://user:FAKE-PROXY-PW@127.0.0.1:1"
    register_secrets(hot.model_dump(mode="json"))
    assert scrub_text("a FAKE-LLM-KEY-123456 b") == "a *** b"
    assert "FAKE-PROXY-PW" not in scrub_text("proxy http://user:FAKE-PROXY-PW@127.0.0.1:1 down")
    event = {
        "event": "x FAKE-LLM-KEY-123456",
        "exception": "Traceback ... FAKE-PROXY-PW",
        "token": "anything",
        "headers": {"Authorization": "Bearer zzz"},
        "max_tokens": 5,
        "n": 3,
    }
    out = scrub_event_dict(None, "info", dict(event))
    assert out["event"] == "x ***" and "FAKE" not in out["exception"]
    assert out["token"] == "***" and out["headers"] == {"Authorization": "***"}
    assert out["max_tokens"] == 5 and out["n"] == 3


def test_scrub_is_noop_without_registered_secrets() -> None:
    assert scrub_text("plain text") == "plain text"
    event = {"event": "hello", "user": "u"}
    assert scrub_event_dict(None, "info", dict(event)) == event


def test_short_values_are_not_registered() -> None:
    hot = HotSettings()
    hot.scraping.site_config["javdb"].cookie = {"a": "1", "b": "yes"}
    register_secrets(hot.model_dump(mode="json"))
    assert scrub_text("a=1 yes") == "a=1 yes"


def test_token_log_fields_never_contain_token() -> None:
    token = "FAKE-API-TOKEN-abcdef"
    from_file = _token_log_fields(None, Path("data/token"), token)
    from_env = _token_log_fields("env-value", Path("data/token"), token)
    fp = hashlib.sha256(token.encode()).hexdigest()[:8]
    assert from_file == {"source": "file", "path": str(Path("data/token")), "fingerprint": fp}
    assert from_env == {"source": "env", "fingerprint": fp}
    assert token not in str(from_file) + str(from_env)


@pytest.mark.parametrize("bad", ["https://[::1", "http://[::1]:x", "socks5://u:p@[::1"])
def test_malformed_urls_do_not_raise(bad: str) -> None:
    """N1: 括号不成对的地址不能让脱敏抛 ValueError (否则每个任务启动都失败)."""
    redact_url(bad)
    if bad.count("[") != bad.count("]"):
        assert redact_proxy(bad) == "***" and redact_url(bad) == "***"
    else:
        redact_proxy(bad)
    hot = HotSettings()
    hot.network.proxy = bad
    redact_hot(hot.model_dump(mode="json"))
    register_secrets({"network": {"proxy": bad}})


def test_plain_word_values_and_credential_free_urls_are_not_registered() -> None:
    """N2: 普通词 cookie / 无凭据代理地址 / 默认 read_password 不登记, 日志与记录原样保留."""
    hot = HotSettings()
    hot.scraping.site_config["javdb"].cookie = {"theme": "dark", "lang": "english"}
    hot.network.proxy = "http://127.0.0.1:1083"
    register_secrets(hot.model_dump(mode="json"))
    text = "theme=dark lang=english via http://127.0.0.1:1083 role r18dev_readonly"
    assert scrub_text(text) == text
    # 带凭据的代理只登记凭据, 不登记整串地址
    register_secrets({"network": {"proxy": "http://user:Pa55word-xyz@127.0.0.1:1083"}})
    assert scrub_text("http://127.0.0.1:1083 / Pa55word-xyz") == "http://127.0.0.1:1083 / ***"


@pytest.mark.parametrize(
    ("value", "expected"),
    [("abcdefgh", False), ("12345678", False), ("Ab3dEf", True), ("abcdefghijkl", True), ("abc", False)],
)
def test_registration_threshold(value: str, expected: bool) -> None:
    from amane.secret_scrub import worth_registering

    assert worth_registering(value) is expected


def test_raw_cache_json_is_not_value_scrubbed(tmp_path: Path) -> None:
    from amane.db.models import Task, TaskStatus, TaskType
    from amane.observability.recorder import Recorder, task_dir_for

    hot = HotSettings()
    hot.scraping.site_config["javdb"].cookie = {"k": "Secret1234"}  # 会登记
    register_secrets(hot.model_dump(mode="json"))
    task = Task(id=5, type=TaskType.SCRAPE, status=TaskStatus.RUNNING, payload={"number": "A-1"})
    rec = Recorder.begin(tmp_path, task, hot)
    raw = {"title": "contains Secret1234 literally", "n": 1}
    rec.write_raw_cache(raw)
    rec.close()
    saved = json.loads((task_dir_for(tmp_path, 5) / "raw_cache.json").read_text(encoding="utf-8"))
    assert saved == raw


def test_key_masking_only_for_str_and_allowlist() -> None:
    """N3: list / dict 只按值替换; 名单内的键不打码."""
    out = scrub_event_dict(
        None,
        "info",
        {
            "event": "e",
            "cookie_names": ["a", "b"],
            "cookies": ["a", "b"],
            "item_key": "x",
            "cache_key": "y",
            "sort_key": "z",
            "primary_key": "p",
            "max_tokens": 5,
            "use_proxy": True,
            "api_key": "v",
            "token": ["t"],
        },
    )
    assert out["cookie_names"] == ["a", "b"] and out["cookies"] == ["a", "b"] and out["token"] == ["t"]
    assert (out["item_key"], out["cache_key"], out["sort_key"], out["primary_key"]) == ("x", "y", "z", "p")
    assert out["max_tokens"] == 5 and out["use_proxy"] is True and out["api_key"] == "***"
    assert not is_secret_key("cookie_names") and not is_secret_key("item_key")


def test_cookie_warning_logs_use_cookie_names() -> None:
    import inspect

    from amane.crawlers import http as http_module

    src = inspect.getsource(http_module)
    assert "cookie_names=sorted(" in src and "cookies=sorted(" not in src


def test_rotation_old_value_no_longer_masked_new_one_is() -> None:
    """L-e: 配置更新后登记随之轮换."""
    import tempfile

    from amane.config import ColdSettings, ConfigManager

    with tempfile.TemporaryDirectory() as d:
        cfg = ConfigManager.with_cold(ColdSettings(data_dir=Path(d) / "data", log_dir=Path(d) / "logs"))
        cfg.update({"llm": {"api_key": "OLD-KEY-aaaaaa111"}})
        assert scrub_text("x OLD-KEY-aaaaaa111") == "x ***"
        cfg.update({"llm": {"api_key": "NEW-KEY-bbbbbb222"}})
        assert scrub_text("x OLD-KEY-aaaaaa111") == "x OLD-KEY-aaaaaa111"
        assert scrub_text("x NEW-KEY-bbbbbb222") == "x ***"


def test_credential_fields_register_digits_and_cjk_but_cookies_stay_conservative() -> None:
    """L1: 凭据字段只要 >= 6 字符就登记 (纯数字 / 中文也是); 普通词检查只留给 cookie 值."""
    hot = HotSettings()
    hot.discard.password = "84629173"
    hot.discard.previous_passwords = ["中文密码测试"]
    hot.llm.api_key = "abcdefgh"
    hot.network.proxy = "http://user:12345678@127.0.0.1:1"
    hot.scraping.site_config["javdb"].cookie = {"theme": "dark", "n": "12345678"}
    register_secrets(hot.model_dump(mode="json"))
    assert scrub_text("err 84629173 / 中文密码测试 / abcdefgh / 12345678 end") == "err *** / *** / *** / *** end"
    register_secrets(hot.model_dump(mode="json") | {"network": {"proxy": ""}, "discard": {}, "llm": {}})
    assert scrub_text("dark 12345678") == "dark 12345678"  # cookie 里的纯数字 / 普通词不登记
    assert scrub_text("a 5-digit 12345") == "a 5-digit 12345"


def test_pool_exit_url_query_token_is_scrubbed_but_plain_address_is_kept() -> None:
    hot = HotSettings.model_validate(
        {
            "network": {
                "proxy_exits": {
                    "a": {"url": "http://a.exit.test:1/?token=FAKE-QTOKEN-1"},
                    "b": {"url": "http://b.exit.test:2"},
                }
            }
        }
    )
    register_secrets(hot.model_dump(mode="json"))
    assert "FAKE-QTOKEN-1" not in scrub_text("via http://a.exit.test:1/?token=FAKE-QTOKEN-1 failed")
    assert scrub_text("via http://b.exit.test:2 failed") == "via http://b.exit.test:2 failed"


@pytest.mark.parametrize("key", ["passkey", "authkey", "rsskey"])
def test_redact_url_masks_feed_credentials(key: str) -> None:
    """(fork) PT 站订阅地址里的凭据参数同样遮掉, 订阅源的日志才不带令牌."""
    out = redact_url(f"https://tracker.example/rss?{key}=abc123def456&cat=4")
    assert "abc123def456" not in out
    assert "cat=4" in out


def test_feed_logs_never_carry_raw_url() -> None:
    """(fork) 订阅源的日志一律记脱敏后的地址."""
    root = Path(__file__).resolve().parents[1] / "src" / "amane"
    for rel in ("api/routes/feeds.py", "scheduler/feeds.py"):
        text = (root / rel).read_text(encoding="utf-8")
        assert "url=feed.url" not in text, rel
