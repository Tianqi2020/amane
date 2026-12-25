"""(fork) 助理出错的原因归类: 页面显示看得懂的说明, 原文放详情 (审计翻译组 6)."""

from __future__ import annotations

import pytest

from amane.agent.rows import error_row


@pytest.mark.parametrize(
    ("message", "kind"),
    [
        ("status_code: 401, model_name: m, body: {'message': 'invalid api key'}", "auth"),
        ("status_code: 403, model_name: m, body: None", "auth"),
        ("status_code: 404, model_name: m, body: None", "not_found"),
        ("status_code: 429, model_name: m, body: None", "rate_limit"),
        ("status_code: 502, model_name: m, body: None", "server"),
        ("status_code: 400, model_name: m, body: {'message': 'context too long'}", "bad_request"),
        ("Connection error.", "unreachable"),
        ("Request timed out.", "timeout"),
        ("模型炸了", "other"),
    ],
)
def test_error_row_keeps_the_original_and_classifies(message: str, kind: str) -> None:
    row = error_row(message)
    assert (row.message, row.kind) == (message, kind)
