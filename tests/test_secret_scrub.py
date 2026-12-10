"""secret_scrub: 键名判定、URL 脱敏、已知密钥值替换与日志处理器; token 日志指纹."""

import hashlib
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
