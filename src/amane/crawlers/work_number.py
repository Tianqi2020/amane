"""系列作品番号的规范化与限定版判定 (纯函数)."""

import re
from collections.abc import Iterable

_STORE_PREFIX = re.compile(r"^[a-z]_\d+")
_NUMBER_PARTS = re.compile(r"^\d*([a-z]+)[-_ ]?(\d+)(?:so|sp|tk|hd)?$")


#: 带分隔符的番号: 前缀可含数字 (``T28-595`` 的 ``T28``), 开头的纯数字门店段 (``1SDDE`` 的 ``1``) 不计入.
_SEPARATED = re.compile(r"^\d*([a-z][a-z\d_]*)[-_ ](\d+)")
#: 多个字母段时 (``XXX-AV-12345``, ``S-CUTE-123``) 取最后一对「字母段-数字」.
_ANY_SEPARATED = re.compile(r"([a-z][a-z\d]*)[-_ ](\d+)")
#: 没有分隔符时只能从数字起点切: 前缀只取字母 (``MIDE824``).
_UNSEPARATED = re.compile(r"([a-z]+)(\d+)")
#: DMM 的门店前缀 (``h_1234abc00123`` 的 ``h_1234``): 不是番号的一部分.
_STORE_PREFIX = re.compile(r"^[a-z]_\d+(?=[a-z])")
#: FC2 的商品 ID 不是「前缀 + 编号」, 拆了只会得到错的结果.
_FC2 = re.compile(r"^fc2\b")
_DIGIT_LABEL = re.compile(r"^\d*([a-z][a-z\d]*)[-_ ](\d+)$")
#: 配信 cid 末尾的商品尾巴 (``ssis00195re01`` 拆成 ``SSIS00195RE-1``, ``1svvrt00041rejo01`` 拆成 ``1SVVRT00041REJO-1``): 字母标签 + 补零编号 + 字母尾巴 + 序号.
_PRODUCT_TAIL = re.compile(r"^(\d*[a-z]+)(\d{3,5})([a-z]+)[-_ ](\d{1,2})$")
#: (fork) 带门店码的番号末尾的商品字母 (MGStage 的 ``107SDJS-344V`` / ``107SDMM-192Z``): 门店码 + 字母标签 + 编号 + 1~2 个字母.
_STORE_TAIL = re.compile(r"^\d+([a-z]+)[-_ ]?(\d+)[a-z]{1,2}$")


def split_cid_number(number: str) -> tuple[str, str] | None:
    """番号 → (小写前缀, 数字段原样); 拆不出返回 ``None``.

    有分隔符时前缀是分隔符前的整段, 数字也算前缀的一部分 (``T28-595`` → ``t28`` 与 ``595``,
    DMM 的 cid 是 ``t2800595``); 开头的纯数字门店码丢掉 (``1SDDE-123`` → ``sdde``), ``h_1234`` 一类门店前缀也丢掉.
    有多个字母段时取最后一对 (``XXX-AV-12345`` → ``av``). 没有分隔符时数字起点前的字母是前缀 (``MIDE824``).
    FC2 番号不拆. DMM / r18dev 生成 cid 与检索串都走这里, 不要各自写正则.
    """
    text = _STORE_PREFIX.sub("", number.strip().lower())
    if _FC2.match(text):
        return None
    match = _SEPARATED.match(text)
    if match is None:
        found = list(_ANY_SEPARATED.finditer(text))
        match = found[-1] if found else _UNSEPARATED.search(text)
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
    text = _STORE_PREFIX.sub("", raw.strip().lower())
    match = _NUMBER_PARTS.match(text)
    if match is None:
        # 标签里带数字的番号 (``T28-582``), 配信 cid 会在前面多出门店码 (``55T28-582``): 去掉门店码, 编号补足 3 位.
        match = _DIGIT_LABEL.match(text)
        if match is None:
            return raw.strip().upper()
        return f"{match.group(1).upper()}-{int(match.group(2)):03d}"
    return f"{match.group(1).upper()}-{int(match.group(2)):03d}"


def repair_number(raw: str) -> str:
    """系列清单里的番号修正: 从 cid 拆出的番号带着门店码或商品尾巴时还原成正规番号, 其余原样规范化 (``canonical_number``).

    ``55T28-582`` / ``55T38-64`` → ``T28-582`` / ``T38-064`` (门店码 55 不是番号的一部分);
    ``SSIS00195RE-1`` → ``SSIS-195``, ``1SVVRT00041REJO-1`` → ``SVVRT-041`` (``RE`` / ``REJO-1`` 是商品尾巴, 不是版本号);
    (fork) 带门店码的 ``107SDJS-344V`` → ``SDJS-344``: 与 DMM 配信 cid 拆番号同口径 (``1sdjs00344v`` 也是 ``SDJS-344``), 特典版等商品记作这部作品.
    只动这几类, 其余写法只去空白转大写; BOD / DOD / EC 一类写法不在这里处理 (见 ``work_editions``).
    """
    text = raw.strip().lower()
    match = _PRODUCT_TAIL.match(text) or _STORE_TAIL.match(text)
    if match is not None:
        return canonical_number(f"{match.group(1)}-{int(match.group(2))}")
    if text[:1].isdigit() or (_NUMBER_PARTS.match(_STORE_PREFIX.sub("", text)) is None and _DIGIT_LABEL.match(text)):
        return canonical_number(raw)
    return raw.strip().upper()  # 其余写法不动 (不补零, 版本写法归 work_editions)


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
