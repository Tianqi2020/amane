"""(fork) 解析远程应答的 JSON, 一律用标准库, 不经 orjson.

curl_cffi 在装了 orjson 时 (camoufox 带进来) 让 ``Response.json()`` 走 ``orjson.loads``. 它的键名缓存只比哈希、
同进程跨请求共用 (GHSA-8w9h-qcf8-jg86, 没有修复版), 一个来源能让之后解析的别的来源字段错位.
所以 curl_cffi 的应答不调 ``.json()``, 一律经 :func:`response_json`. httpx2 与 ``cloud115.web_api.RawReply``
本来就用标准库, 不受影响.

失败一律抛 ``json.JSONDecodeError`` (``ValueError`` 的子类), 与 orjson 一致; 标准库放行而 orjson 拒收的
``NaN`` / ``Infinity``、不成对的代理项同样拒收.
"""

import json
import re
from typing import Any, Protocol

from curl_cffi.requests import Response


class _Response(Protocol):
    @property
    def content(self) -> bytes: ...
    @property
    def text(self) -> str: ...


# 标准库能自己按字节认出来的编码; 应答声明了别的编码时先按声明解成文本 (与 curl_cffi 相同).
_NATIVE_ENCODINGS = frozenset(
    f"{family}{suffix}"
    for family, suffixes in (
        ("utf-8", ("", "-sig")),
        ("utf-16", ("", "-be", "-le", "be", "le")),
        ("utf-32", ("", "-be", "-le", "be", "le")),
    )
    for suffix in suffixes
) | {"utf8", "utf16", "utf32"}
_SURROGATE_ESCAPE = re.compile(r"\\u[dD][89a-fA-F]")


def _reject_constant(name: str) -> Any:
    raise ValueError(f"{name} is not valid JSON")


def loads(content: bytes | str) -> Any:
    try:
        text = content if isinstance(content, str) else content.decode(json.detect_encoding(content))
        data = json.loads(text, parse_constant=_reject_constant)
        if _SURROGATE_ESCAPE.search(text):  # 成对的 (表情符号) 合成一个字符; 落单的到写库时才会出错
            json.dumps(data, ensure_ascii=False).encode()
    except json.JSONDecodeError:
        raise
    except (ValueError, RecursionError) as exc:  # 编码不对、嵌套过深、超长整数等
        raise json.JSONDecodeError(str(exc), "", 0) from exc
    return data


def response_json(resp: _Response) -> Any:
    """curl_cffi ``Response`` (或同样带 ``content`` / ``text`` 的对象) 的 JSON."""
    charset = resp.charset_encoding if isinstance(resp, Response) else None
    if charset is not None and charset.lower().replace("_", "-") not in _NATIVE_ENCODINGS:
        return loads(resp.text)
    return loads(resp.content)
