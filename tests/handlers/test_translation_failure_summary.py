"""``summarize_translation_failures``: 按 (字段, 原因, 状态码) 合并, 重问策略只作附加信息."""

import pytest

from amane.enums import MetadataField
from amane.handlers.scrape import summarize_translation_failures
from amane.llm.failures import FailureEvent, TranslationFailureKind

PLOT = MetadataField.PLOT
TITLE = MetadataField.TITLE
INVALID = TranslationFailureKind.INVALID_OUTPUT
HTTP = TranslationFailureKind.HTTP_ERROR


@pytest.mark.parametrize(
    ("failed", "events", "expected"),
    [
        # 没有事件: 原因未知
        (["plot"], [], [("plot", TranslationFailureKind.OTHER, None, None, 1)]),
        # 同组不同重问策略合成一行, 取第一个出现的策略, 计数相加
        (
            ["plot"],
            [
                FailureEvent(PLOT, INVALID, None, None),
                FailureEvent(PLOT, INVALID, None, "a"),
                FailureEvent(PLOT, INVALID, None, "b"),
            ],
            [("plot", INVALID, None, "a", 3)],
        ),
        # 状态码不同仍分开, 各自带自己的策略
        (
            ["plot"],
            [FailureEvent(PLOT, HTTP, 502, "a"), FailureEvent(PLOT, HTTP, 500, None)],
            [("plot", HTTP, 500, None, 1), ("plot", HTTP, 502, "a", 1)],
        ),
        # 不在 failed 里的字段被丢弃; 输出按 failed 的顺序
        (
            ["title", "plot"],
            [
                FailureEvent(PLOT, INVALID, None, "a"),
                FailureEvent(TITLE, INVALID, None, None),
                FailureEvent(MetadataField.TAGS, INVALID),
            ],
            [("title", INVALID, None, None, 1), ("plot", INVALID, None, "a", 1)],
        ),
    ],
)
def test_summary_table(failed, events, expected) -> None:
    got = summarize_translation_failures(failed, events)
    assert [(f.field, f.kind, f.status_code, f.retry, f.count) for f in got] == expected


def test_keys_unique_per_field_kind_status() -> None:
    events = [FailureEvent(PLOT, INVALID, None, "a"), FailureEvent(PLOT, INVALID, None, "b")]
    got = summarize_translation_failures(["plot"], events)
    assert len({(f.field, f.kind, f.status_code) for f in got}) == len(got) == 1
