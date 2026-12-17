"""stash-box 站点规则的请求前校验: 只允许 ``queryScenes`` / ``queryPerformers`` 两个根字段.

JAVStash 与 StashDB 的站点规则禁止 ``search*`` 查询、变更操作与内省. 违反会被封号, 因此校验在发出请求之前
执行, 且不依赖 GraphQL 解析库: 词法切分后检查操作类型、根字段与禁用名.
"""

import re

ALLOWED_ROOT_FIELDS: frozenset[str] = frozenset({"queryScenes", "queryPerformers"})

# 出现在查询文本任何位置 (别名、变量名、嵌套字段) 都拒绝.
_FORBIDDEN_NAMES: frozenset[str] = frozenset(
    {
        "searchScenes",
        "searchPerformers",
        "searchScene",
        "searchPerformer",
        "mutation",
        "subscription",
        "fragment",
        "__schema",
        "__type",
    }
)

_TOKEN = re.compile(
    r'''
      (?P<space>[\s,﻿]+)
    | (?P<comment>\#[^\n\r]*)
    | (?P<block>"""(?:\\"""|[\s\S])*?""")
    | (?P<string>"(?:\\.|[^"\\\n])*")
    | (?P<spread>\.\.\.)
    | (?P<name>[A-Za-z_][A-Za-z0-9_]*)
    | (?P<number>-?\d[\d.eE+\-]*)
    | (?P<punct>[{}()\[\]:!$=@|&])
    ''',
    re.VERBOSE,
)


class StashBoxQueryRejected(ValueError):
    """查询不符合 stash-box 站点规则; 请求未发出."""


def _tokenize(query: str) -> list[tuple[str, str]]:
    tokens: list[tuple[str, str]] = []
    pos = 0
    while pos < len(query):
        match = _TOKEN.match(query, pos)
        if match is None or match.lastgroup is None:
            msg = f"查询含无法识别的字符, 位置 {pos}"
            raise StashBoxQueryRejected(msg)
        if match.lastgroup not in {"space", "comment"}:
            tokens.append((match.lastgroup, match.group()))
        pos = match.end()
    return tokens


def _skip_parens(tokens: list[tuple[str, str]], start: int) -> int:
    """``tokens[start]`` 是 ``(``; 返回匹配的 ``)`` 之后的下标. 参数里的对象值带花括号, 只按圆括号配对."""
    depth = 0
    for index in range(start, len(tokens)):
        text = tokens[index][1] if tokens[index][0] == "punct" else ""
        if text == "(":
            depth += 1
        elif text == ")":
            depth -= 1
            if depth == 0:
                return index + 1
    msg = "查询的圆括号不成对"
    raise StashBoxQueryRejected(msg)


def _is_punct(tokens: list[tuple[str, str]], index: int, text: str) -> bool:
    return index < len(tokens) and tokens[index] == ("punct", text)


def _header_end(tokens: list[tuple[str, str]]) -> int:
    """跳过 ``query Name($v: T!) @directive`` 头部, 返回根选择集 ``{`` 的下标; 只接受 query 操作."""
    index = 0
    if tokens and tokens[0][0] == "name":
        if tokens[0][1] != "query":
            msg = f"只允许 query 操作, 收到 {tokens[0][1]}"
            raise StashBoxQueryRejected(msg)
        index = 1
        if index < len(tokens) and tokens[index][0] == "name":
            index += 1
        if _is_punct(tokens, index, "("):
            index = _skip_parens(tokens, index)
        while _is_punct(tokens, index, "@"):
            index += 2
            if _is_punct(tokens, index, "("):
                index = _skip_parens(tokens, index)
    if not _is_punct(tokens, index, "{"):
        msg = "查询缺少根选择集"
        raise StashBoxQueryRejected(msg)
    return index


def root_fields(query: str) -> list[str]:
    """单个 query 操作的根字段名 (别名取真实字段); 多操作、片段、非 query 操作与禁用名一律抛 ``StashBoxQueryRejected``."""
    tokens = _tokenize(query)
    for kind, text in tokens:
        if kind == "spread":
            msg = "不允许片段展开"
            raise StashBoxQueryRejected(msg)
        if kind == "name" and text in _FORBIDDEN_NAMES:
            msg = f"查询含禁用名 {text}"
            raise StashBoxQueryRejected(msg)
    index = _header_end(tokens)
    fields: list[str] = []
    depth = 0
    while index < len(tokens):
        kind, text = tokens[index]
        if kind == "punct" and text == "(":
            index = _skip_parens(tokens, index)
            continue
        if kind == "punct" and text == "{":
            depth += 1
        elif kind == "punct" and text == "}":
            depth -= 1
            if depth == 0:
                if index + 1 != len(tokens):
                    msg = "查询在根选择集之后还有内容"
                    raise StashBoxQueryRejected(msg)
                return fields
        elif kind == "punct" and text == "@":
            index += 2  # 指令名不是字段
            continue
        elif kind == "name" and depth == 1:
            if _is_punct(tokens, index + 1, ":") and index + 2 < len(tokens):
                index += 2  # 别名: 取冒号后的真实字段
                text = tokens[index][1]
            fields.append(text)
        index += 1
    msg = "查询的花括号不成对"
    raise StashBoxQueryRejected(msg)


def validate_query(query: str) -> None:
    """发请求前调用: 根字段须非空且都在白名单内, 否则抛 ``StashBoxQueryRejected``."""
    fields = root_fields(query)
    if not fields:
        msg = "查询没有根字段"
        raise StashBoxQueryRejected(msg)
    rejected = sorted(set(fields) - ALLOWED_ROOT_FIELDS)
    if rejected:
        msg = f"根字段不在白名单内: {', '.join(rejected)}"
        raise StashBoxQueryRejected(msg)
