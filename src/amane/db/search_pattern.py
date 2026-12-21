"""(fork) 搜索框文字转成 ``LIKE`` 模式.

用户输入里的 ``%`` ``_`` 是普通字符, 不转义时会当成通配符: 搜 ``_`` 列出全部条目, 搜带下划线的番号多出不相干的结果.
用法: ``col(X).ilike(contains_pattern(text), escape=LIKE_ESCAPE)``; 漏写 ``escape`` 时反斜杠会按字面匹配, 两者必须成对.
"""

LIKE_ESCAPE = "\\"


def contains_pattern(text: str) -> str:
    """「包含 ``text``」的 LIKE 模式, 通配符按字面匹配."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"
