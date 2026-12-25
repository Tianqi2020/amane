"""(fork) 报错换成一句中文说明, 原文另存."""

import httpx
import pytest

from amane.error_text import describe


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (httpx.ReadTimeout(""), "连接超时"),
        (ConnectionRefusedError(1225, "refused"), "连不上"),
        (FileNotFoundError(2, "no such file"), "找不到文件"),
        (RuntimeError("boom"), "内部出错"),
    ],
)
def test_raw_errors_get_a_chinese_sentence(error: BaseException, expected: str) -> None:
    line, raw = describe(error)
    assert expected in line
    assert raw is not None and type(error).__name__ in raw


def test_our_own_chinese_message_is_kept() -> None:
    assert describe(ValueError("番号不能为空")) == ("番号不能为空", None)
