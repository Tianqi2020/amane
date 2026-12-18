"""(fork) 演员标量字段「采用依据」记录 (台账 Q207): 库里已有的值只有经过核对采用的, 才在下一次表决里算一票.

记在 ``Actor.field_sources`` 的保留键 ``<字段>#basis`` 里 (``birthday#basis``), 值是 ``<依据>|<来源>|<取值>``:

- ``multi:N``: 采用时有 N (>= 2) 个独立来源组给出同一个值 (含当时就算票的库内值), 即多源核对采用的;
- ``age18``: 官方 / 默认年份按最早作品算不满 18 岁, 改用别的来源的年份 (只记依据, 不算核对过);
- ``manual``: 用户在待审里人工确认保留 (「保留库里现值」), 来源可以是任何站 / 旧 NFO.

取值一并记下, 之后值被别的途径改过 (回撤、纠正、重导) 记录自动失效, 不会把换掉的值当成核对过的. 没有记录的值 (单一来源、旧 NFO、来源不明、存量)
不算票; 存量靠一次用缓存重算 (``ACTOR_SCRAPE use_cache=[metadata]``, 不联网) 补上: 重算时凡有 >= 2 个独立来源给出同一个值的会记上依据.

纯函数, 不依赖别的模块 (``db`` 层的待审结案也用它).
"""

from __future__ import annotations

from collections.abc import Mapping

VOTE_FIELDS: tuple[str, ...] = ("birthday", "height", "bust", "waist", "hip")
"""参与多来源计票的字段. 出身地与罩杯各站写法 (``東京`` 与 ``東京都``) 不统一, 不计票, 仍按资料来源顺序填空."""
BASIS_SUFFIX = "#basis"
KIND_MULTI = "multi"
KIND_MANUAL = "manual"
KIND_AGE18 = "age18"
"""按「最早已知作品发行时须满 18 岁」改选年份记的依据 (不算多源核对, 不当库内一票)."""
MANUAL_ORIGIN = "manual"
"""``field_sources`` 里来源直接记为 ``manual`` 的值 (人工写入) 同样算人工审定."""
LEGACY_NFO_SOURCE = "local_nfo"
"""``field_sources`` 里旧 NFO 导入的记法."""


def basis_key(field: str) -> str:
    return f"{field}{BASIS_SUFFIX}"


def encode_basis(kind: str, origin: str, value: object, groups: int = 0) -> str:
    head = f"{kind}:{groups}" if kind == KIND_MULTI and groups else kind
    return f"{head}|{origin}|{value}"


def parse_basis(text: str | None) -> tuple[str, str, str] | None:
    """``(依据, 来源, 取值)``; 格式不对返回 ``None``."""
    if not text:
        return None
    parts = text.split("|", 2)
    if len(parts) != 3:
        return None
    return parts[0].split(":", 1)[0], parts[1], parts[2]


def is_verified(field: str, value: object, field_sources: Mapping[str, str]) -> bool:
    """库里这个字段的当前值是不是经过多源核对或人工审定采用的 (可以当「库内」一票)."""
    origin = field_sources.get(field) or ""
    if origin.split(":", 1)[0] == MANUAL_ORIGIN:
        return True
    basis = parse_basis(field_sources.get(basis_key(field)))
    if basis is None:
        return False
    kind, basis_origin, basis_value = basis
    if basis_value != str(value):
        return False
    if kind == KIND_MANUAL:
        return True
    # 多源核对: 来源记录也得对得上 (来源被改过就不再是当时核对的那一版), 旧 NFO 不是可靠来源
    return (
        kind == KIND_MULTI and bool(origin) and basis_origin == origin and origin.split(":", 1)[0] != LEGACY_NFO_SOURCE
    )
