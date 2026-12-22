"""Claude 型号名: 「最新型号」写法与「同一档」判定."""

import pytest

from amane.utils.claude_models import latest_line, model_line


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
