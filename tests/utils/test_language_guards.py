"""标题候选的两道判据: 解码替换字符 (乱码) 与「只可能是中文」的写法."""

import pytest

from amane.utils.language import is_garbled, looks_chinese_not_japanese


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("正常的标题", False),
        ("乱码�标题", True),
        ("�", True),
        ("", False),
    ],
)
def test_is_garbled(text: str, expected: bool) -> None:
    assert is_garbled(text) is expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("跟踪这个标题们说", True),  # 简体专有字形, 日文字符集里没有
        ("这是一个测试", True),
        ("日本語のタイトル", False),  # 有假名
        ("東京の夜景", False),  # 纯汉字日文标题: 全在日文字符集内
        ("図書館の本", False),
        ("学校の話 ABC-123", False),
        ("ABC-123", False),
        ("", False),
        ("这是标题かな", False),  # 有假名一律按日文
    ],
)
def test_looks_chinese_not_japanese(text: str, expected: bool) -> None:
    assert looks_chinese_not_japanese(text) is expected
