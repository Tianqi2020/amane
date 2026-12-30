"""Claude 型号名: 「最新型号」写法与「同一档」判定."""

import pytest

from amane.utils.claude_models import (
    CLAUDE_LINES,
    KNOWN_VERSIONS,
    latest_line,
    model_line,
    previous_line,
    previous_version,
    version_of,
)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("claude-opus-latest", "opus"),
        (" Claude-Sonnet-Latest ", "sonnet"),
        ("claude-haiku-latest", "haiku"),
        ("claude-fable-latest", "fable"),
        ("claude-opus-5-6", None),
        ("claude-3-5-sonnet-latest", None),
        ("claude-gpt-latest", None),
        ("opus", None),
        ("", None),
    ],
)
def test_latest_line(name: str, expected: str | None) -> None:
    assert latest_line(name) == expected


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("claude-opus-5-5", "claude-opus"),
        ("claude-opus-5-6", "claude-opus"),
        ("claude-opus-latest", "claude-opus"),
        ("claude-opus-4-5-20251101", "claude-opus"),
        ("claude-opus-4-5@20251101", "claude-opus"),
        ("claude-3-5-sonnet-20241022", "claude-sonnet"),
        ("anthropic/claude-sonnet-5.6", "claude-sonnet"),
        ("us.anthropic.claude-haiku-5-5", "claude-haiku"),
        ("opus", "claude-opus"),
        ("opus[1m]", "claude-opus"),
        ("qwen3:14b", "qwen3:14b"),
        ("claude-opusish-1", "claude-opusish-1"),
        ("my-opus", "my-opus"),
        (" sakura ", "sakura"),
        ("", ""),
    ],
)
def test_model_line(name: str, expected: str) -> None:
    assert model_line(name) == expected


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("claude-opus-previous", "opus"),
        (" Claude-Sonnet-Previous ", "sonnet"),
        ("claude-opus-latest", None),
        ("claude-opus-5-5", None),
        ("", None),
    ],
)
def test_previous_line(name: str, expected: str | None) -> None:
    assert previous_line(name) == expected


@pytest.mark.parametrize(
    ("current", "ids", "expected"),
    [
        ("claude-opus-5-6", KNOWN_VERSIONS["opus"], "claude-opus-5-5"),
        ("claude-opus-5-5", KNOWN_VERSIONS["opus"], "claude-opus-5"),
        ("claude-opus-5", KNOWN_VERSIONS["opus"], "claude-opus-4-8"),
        ("claude-opus-5-7", KNOWN_VERSIONS["opus"], "claude-opus-5-6"),
        ("claude-opus-4-8", KNOWN_VERSIONS["opus"], None),
        ("claude-haiku-5-5", KNOWN_VERSIONS["haiku"], None),
        (
            "claude-opus-5-6",
            ["claude-opus-5-5-20260101", "claude-opus-5-5", "claude-opus-5-5-fast", "claude-sonnet-5-5"],
            "claude-opus-5-5",
        ),
        ("claude-opus-5-6-20260301", ["claude-opus-5-6", "claude-opus-5-5-20260101"], "claude-opus-5-5-20260101"),
        ("claude-opus-latest", KNOWN_VERSIONS["opus"], None),
        ("sakura", KNOWN_VERSIONS["opus"], None),
    ],
)
def test_previous_version(current: str, ids: list[str], expected: str | None) -> None:
    assert previous_version(current, ids) == expected


def test_known_versions_cover_every_line() -> None:
    assert set(KNOWN_VERSIONS) == set(CLAUDE_LINES)
    assert all(version_of(name) is not None for names in KNOWN_VERSIONS.values() for name in names)
