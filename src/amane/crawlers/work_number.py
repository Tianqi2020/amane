"""系列作品番号的规范化与限定版判定 (纯函数)."""

import re
from collections.abc import Iterable

_STORE_PREFIX = re.compile(r"^[a-z]_\d+")
_NUMBER_PARTS = re.compile(r"^\d*([a-z]+)[-_ ]?(\d+)(?:so|sp|tk|hd)?$")


#: 带分隔符的番号: 前缀可含数字 (``T28-595`` 的 ``T28``), 开头的纯数字门店段 (``1SDDE`` 的 ``1``) 不计入.
_SEPARATED = re.compile(r"^\d*([a-z][a-z\d_]*)[-_ ](\d+)")
#: 没有分隔符时只能从数字起点切: 前缀只取字母 (``MIDE824``).
_UNSEPARATED = re.compile(r"([a-z]+)(\d+)")


def split_cid_number(number: str) -> tuple[str, str] | None:
    """番号 → (小写前缀, 数字段原样); 拆不出返回 ``None``.

    有分隔符时前缀是分隔符前的整段, 数字也算前缀的一部分 (``T28-595`` → ``t28`` 与 ``595``,
    DMM 的 cid 是 ``t2800595``); 开头的纯数字门店码丢掉 (``1SDDE-123`` → ``sdde``). 没有分隔符时数字起点
    前的字母是前缀 (``MIDE824``). DMM / r18dev 生成 cid 与检索串都走这里, 不要各自写正则.
    """
    text = number.strip().lower()
    match = _SEPARATED.match(text) or _UNSEPARATED.search(text)
    if match is None:
        return None
    return match.group(1), match.group(2)


_DIGITAL_CID = re.compile(r"^(\d*[a-z][a-z\d]*?)(\d{1,5})[a-z]*$")


def split_digital_cid(cid: str) -> tuple[str, str] | None:
    """配信 cid (``ssis00497`` / ``t2800595`` / ``13dsvr01968``) → (小写前缀, 数字段); 拆不出返回 ``None``.

    配信 cid 的编号是 5 位补零, 数字段超过 5 位时最后 5 位是编号, 前面的数字并进前缀 (``t2800595`` → ``t28`` 与 ``00595``).
    数字段补零原样返回, 由调用方按需去零. 不处理 ``h_1324`` 一类前缀与 so / sp 等后缀.
    """
    match = _DIGITAL_CID.match(cid.strip().lower())
    return (match.group(1), match.group(2)) if match else None


def canonical_number(raw: str) -> str:
    """cid / dvd_id / 任意写法 → 规范番号 ``字母-数字`` (数字去前导零后补足 3 位).

    去掉 ``h_1324`` 之类的前缀、开头的数字门店码与 so / sp / tk / hd 后缀; 拆不出字母与数字两部分时原样大写.
    """
    text = raw.strip().lower()
    match = _NUMBER_PARTS.match(_STORE_PREFIX.sub("", text))
    if match is None:
        return raw.strip().upper()
    return f"{match.group(1).upper()}-{int(match.group(2)):03d}"


_LIMITED_PREFIXES = ("DK", "TK")


def limited_edition_numbers(numbers: Iterable[str]) -> set[str]:
    """从同一清单的番号里挑出 FANZA 限定版: 字母部分以 DK / TK 开头, 去掉这两个字母后的番号也在清单里.

    例: 清单有 XVSR-886 时, DKXVSR-886 与 TKXVSR-886 是它的限定版; 单独出现的 DKXXX-1 仍是独立作品.
    """
    canon = {canonical_number(n) for n in numbers}
    limited: set[str] = set()
    for number in canon:
        letters, sep, digits = number.partition("-")
        if sep and letters[:2] in _LIMITED_PREFIXES and f"{letters[2:]}-{digits}" in canon and len(letters) > 2:
            limited.add(number)
    return limited
