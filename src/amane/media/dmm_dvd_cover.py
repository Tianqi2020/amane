"""DMM 搜不到时按图床规则直接拼 DVD 封面地址去探测 (本 fork 新增, 见 docs/dev/lineage.md「DMM 图床直取」).

DMM 已不上架 (搜不到、详情页 404) 的片, 图床上的商品图常常还在: ``pics.dmm.co.jp/mono/movie/adult/<cid>/<cid>pl.jpg`` (高清副本
``awsimgsrc.dmm.co.jp/pics_dig/mono/movie/<cid>/<cid>pl.jpg``). DVD 的 cid 是 ``店铺前缀 + 字母前缀 + 数字 (补零到 3 位) + 版次后缀``,
如 ``1sdde733`` (普通版)、``1sdde733v`` (特典版 SDDE-733-V).

cid 不能只凭番号猜, 必须有依据, 按可信度依次:

1. 别的站给出的这部片的 DMM 商品编号: r18dev 的商品编号 (``1sdde00733v``, 配信形态数字补零到 5 位)、第一层快照里的版次商品编号、
   外部 ID、别的站直接引用的 DMM 图床地址; 取其店铺前缀与字母前缀, 数字补零成 DVD 的形态;
2. 库里同厂牌 (字母前缀) 其他片已用过的 DMM 图床 cid: 取店铺前缀与补零宽度, 拼上这部片的数字.

拼出的每个候选都要探测: 状态 200、不是「没有图」占位图 (pics 缺图是 302 到 now_printing, aws 缺图是 404) 才算存在.
版次要对上: 影片是特典版 (``SDDE-733-V``) 就拼带 ``v`` 的 cid, 普通版拼不带后缀的; 版次未知按普通版. 普通版与特典版两个都探测
(``probe_editions``), 供对照; 只有与影片版次相同的那张会被采用.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import structlog

from ..crawlers.editions import (
    EditionRef,
    cid_suffix,
    image_cid,
    parse_cid,
    source_edition,
)
from ..crawlers.sites.dmm_cdn import cid_image_candidates
from .placeholders import is_placeholder_url

logger = structlog.get_logger()

if TYPE_CHECKING:
    from ..net.http import WebClient

MIN_DIGITS = 3
"""DVD cid 数字部分至少补零到几位."""

MIN_COVER_BYTES = 20_000
"""应答带长度时低于它不算封面 (占位图与错误页都很小)."""

PROBED_SOURCE = "dmm_probed"
"""探测封面在 ``item_sources`` 里的来源标签: 不带冒号, ``site_group`` 不会把它归进 dmm / r18dev 组, 多数表决不把它算 DMM 一票."""

BASIS_PRODUCT = "product_cid"
BASIS_MAKER = "maker_prefix"


@dataclass(frozen=True)
class CidChoice:
    cid: str
    basis: str
    """``product_cid`` (别的站给的这部片的商品编号) / ``maker_prefix`` (库里同厂牌其他片的 cid 规律)."""
    evidence: str
    """依据: 别的站给的商品编号 / 同厂牌的某个 cid."""


@dataclass(frozen=True)
class DvdCover:
    cid: str
    url: str
    basis: str
    evidence: str
    suffix: str
    edition_known: bool = True
    """影片的版次是来源自己标的 (不是缺省当普通版)."""

    @property
    def verified(self) -> bool:
        """身份有依据: cid 来自别的站给的这部片的商品编号, 且版次是来源标的. 只靠同厂牌规律拼的、或版次没标的, 不能自证身份."""
        return self.basis == BASIS_PRODUCT and self.edition_known


def _split_number(number: str) -> tuple[str, str] | None:
    """番号 → (小写字母前缀, 去补零数字); 拆不出返回 ``None``."""
    parts = parse_cid(number.lower().replace("-", "").replace("_", "").strip())
    if parts is None or parts.store or not parts.prefix or parts.suffix:
        return None
    return parts.prefix, parts.digits


def _padded(digits: str, width: int) -> str:
    return digits.zfill(max(width, MIN_DIGITS))


def _width_of(content_id: str) -> int:
    """cid 里数字部分 (含补零) 的位数."""
    parts = parse_cid(content_id)
    if parts is None:
        return MIN_DIGITS
    rest = content_id.lower().removeprefix(parts.store).removeprefix(parts.prefix)
    return len(rest) - len(parts.suffix)


def edition_suffixes(number: str, raw: Mapping[str, Any] | None) -> set[str]:
    """各来源第一层快照里自己标的版次的商品编号后缀 (小写, 普通版为空串) 的集合; 旧版本推断的版次不算 (见 ``source_edition``)."""
    suffixes: set[str] = set()
    for snapshot in (raw or {}).values():
        if not isinstance(snapshot, Mapping):
            continue
        ref = _edition_ref(snapshot.get("edition"))
        if ref is None or not ref.product_id:
            continue
        suffix = cid_suffix(number, ref.product_id)
        if suffix is not None:
            suffixes.add(suffix)
    return suffixes


def film_edition_suffix(number: str, raw: Mapping[str, Any] | None) -> str | None:
    """影片版次的商品编号后缀 (特典版 ``v``, 普通版空串); 来源没标版次、或各来源标的不一致时 ``None``."""
    suffixes = edition_suffixes(number, raw)
    return next(iter(suffixes)) if len(suffixes) == 1 else None


def _edition_ref(value: Any) -> EditionRef | None:
    if not isinstance(value, Mapping):
        return None
    try:
        return source_edition(EditionRef.model_validate(value))
    except ValueError:
        return None


def product_cids(
    number: str, raw: Mapping[str, Any] | None, external_ids: Mapping[str, str] | None = None
) -> list[str]:
    """别的站给出的这部片 (同号, 不论版次后缀) 的 DMM 商品编号: 第一层快照里版次的商品编号与候选、外部 ID; 去重保序."""
    found: list[str] = []
    for snapshot in (raw or {}).values():
        if not isinstance(snapshot, Mapping):
            continue
        refs = [snapshot.get("edition"), *(snapshot.get("edition_candidates") or [])]
        for value in refs:
            ref = _edition_ref(value)
            if ref is not None and ref.product_id:
                found.append(ref.product_id.lower())
    usable = {key.split(":", 1)[0] for key in (raw or {})}
    found.extend(str(v).lower() for key, v in (external_ids or {}).items() if key.split(":", 1)[0] in usable)
    return [cid for cid in dict.fromkeys(found) if cid_suffix(number, cid) is not None]


def image_cids(number: str, urls: Iterable[str]) -> list[str]:
    """别的站直接引用的 DMM 图床地址里、是这部片 (同号) 的商品编号."""
    cids = (image_cid(url) for url in urls)
    return [cid for cid in dict.fromkeys(c for c in cids if c) if cid_suffix(number, cid) is not None]


def has_edition_cover(number: str, suffix: str, urls: Iterable[str]) -> bool:
    """候选里已经有这部片、这个版次的 DMM 图床封面."""
    return any(cid_suffix(number, cid) == suffix for cid in image_cids(number, urls))


def names_edition_product(url: str, number: str, suffix: str | None) -> bool:
    """DMM 图床商品图的 cid 是这部片这个版次的商品 (``1sdde733v`` 对特典版 SDDE-733): 商品图自证身份. 版次未知不算."""
    if suffix is None:
        return False
    cid = image_cid(url)
    return cid is not None and cid_suffix(number, cid) == suffix


def dvd_cid_candidates(
    number: str,
    suffix: str,
    product: Sequence[str],
    maker: Sequence[str],
) -> list[CidChoice]:
    """按依据拼 DVD cid 候选 (可信度从高到低, 去重). ``product`` 是别的站给的这部片的商品编号, ``maker`` 是库里同厂牌其他片的 cid."""
    split = _split_number(number)
    if split is None:
        return []
    prefix, digits = split
    out: dict[str, CidChoice] = {}
    for cid in product:
        parts = parse_cid(cid)
        if parts is None or parts.prefix != prefix or parts.digits != digits:
            continue
        for width in (MIN_DIGITS, _width_of(cid)):
            built = f"{parts.store}{prefix}{_padded(digits, width)}{suffix}"
            out.setdefault(built, CidChoice(built, BASIS_PRODUCT, cid))
    shapes = Counter(
        (parts.store, _width_of(cid))
        for cid in maker
        if (parts := parse_cid(cid)) is not None and parts.prefix == prefix
    )
    for (store, width), _count in shapes.most_common():
        sample = next(c for c in maker if (p := parse_cid(c)) is not None and p.prefix == prefix and p.store == store)
        built = f"{store}{prefix}{_padded(digits, width)}{suffix}"
        out.setdefault(built, CidChoice(built, BASIS_MAKER, sample))
    return list(out.values())


Probe = Literal["alive", "gone", "error"]
Alive = Callable[[str], Awaitable[Probe]]

_JPEG_MAGIC = b"\xff\xd8"
_GONE_STATUSES = frozenset({404, 410})


def head_alive(client: WebClient, egress: Any = None) -> Alive:
    """探测图还在不在: HEAD (跟随跳转). 只有明确的 404 / 410、终址是占位图、长度小于 ``MIN_COVER_BYTES`` 才算 ``gone``;
    网络问题 / 5xx / 限速 / 没拿到应答是 ``error`` (调用方沿用上次的结果). 应答没带长度时再用 Range 取开头几个字节, 要是 JPEG 才算在."""

    async def alive(url: str) -> Probe:
        info = await client.head_info(url, egress=egress)
        if info is None or info.skipped or info.status is None:
            return "error"
        if info.status in _GONE_STATUSES:
            return "gone"
        if info.status != 200:
            return "error"
        if info.final_url and is_placeholder_url(info.final_url):
            return "gone"
        if info.length is not None:
            return "alive" if info.length >= MIN_COVER_BYTES else "gone"
        peek = await client.peek_bytes(url, 2048, egress=egress)
        if peek.status is None:
            return "error"
        if peek.status in _GONE_STATUSES:
            return "gone"
        if peek.status != 200 or peek.data is None:
            return "error"
        return "alive" if peek.data.startswith(_JPEG_MAGIC) else "gone"

    return alive


@dataclass(frozen=True)
class DvdFind:
    cover: DvdCover | None
    errored: bool = False
    """探测过程里碰到过网络问题: 没找到不等于图不在."""


async def probe_cid(cid: str, alive: Alive) -> tuple[str | None, bool]:
    """cid 的封面地址 (高清副本在前、标准在后) 里第一个还在的; 返回 (地址, 是否碰到过网络问题)."""
    thumbs, _ = cid_image_candidates("mono", cid)
    errored = False
    for url in thumbs:
        if is_placeholder_url(url):
            continue
        state = await alive(url)
        if state == "alive":
            return url, errored
        errored = errored or state == "error"
    return None, errored


async def find_dvd_cover(
    number: str,
    suffix: str,
    product: Sequence[str],
    maker: Sequence[str],
    alive: Alive,
    *,
    edition_known: bool = True,
) -> DvdFind:
    """按候选顺序探测, 第一个还在的返回."""
    errored = False
    for choice in dvd_cid_candidates(number, suffix, product, maker):
        url, failed = await probe_cid(choice.cid, alive)
        errored = errored or failed
        if url is not None:
            return DvdFind(DvdCover(choice.cid, url, choice.basis, choice.evidence, suffix, edition_known), errored)
    return DvdFind(None, errored)


async def probe_editions(
    number: str,
    product: Sequence[str],
    maker: Sequence[str],
    alive: Alive,
    suffixes: Sequence[str] = ("", "v"),
) -> dict[str, DvdCover | None]:
    """普通版与特典版都探测 (诊断 / 预演用), 按版次后缀给结果."""
    return {s: (await find_dvd_cover(number, s, product, maker, alive)).cover for s in suffixes}


NOTE_PREFIX = "dmm_dvd_cover:probed"


def trace_note(cover: DvdCover) -> str:
    """第二层 steps 的留痕: ``dmm_dvd_cover:probed:<cid>:<依据>:<依据 cid>:<verified|unverified>``."""
    return f"{NOTE_PREFIX}:{cover.cid}:{cover.basis}:{cover.evidence}:{'verified' if cover.verified else 'unverified'}"


def unverified_cids(notes: Iterable[str]) -> set[str]:
    """留痕里身份没有依据的探测封面的 cid: 封面核对不让它们自证身份, 照常与别站的图比对."""
    found: set[str] = set()
    for note in notes:
        parts = note.split(":")
        if note.startswith(f"{NOTE_PREFIX}:") and len(parts) >= 3 and parts[-1] == "unverified":
            found.add(parts[2])
    return found


MAKER_MIN_SAMPLES = 2
MAKER_DOMINANCE = 0.8
"""同一个字母前缀在库里出现多个店铺前缀 (SKSK、NSPS、BUG 都混着) 时, 只有一个店铺前缀占这么多以上、且样本不少于 ``MAKER_MIN_SAMPLES`` 才用."""


def maker_cids(number: str, urls: Iterable[str]) -> list[str]:
    """库里同厂牌其他片的 DMM 图床地址里的商品编号 (字母前缀与这部片相同, 不含这部片自己), 且只留占绝对多数的那个店铺前缀的."""
    split = _split_number(number)
    if split is None:
        return []
    prefix, digits = split
    found: dict[str, str] = {}
    for url in urls:
        cid = image_cid(url)
        parts = parse_cid(cid) if cid else None
        if cid and parts is not None and parts.prefix == prefix and parts.digits != digits:
            found[cid] = parts.store
    stores = Counter(found.values())
    if not stores:
        return []
    store, count = stores.most_common(1)[0]
    if count < MAKER_MIN_SAMPLES or count / len(found) < MAKER_DOMINANCE:
        return []
    return [cid for cid, owner in found.items() if owner == store]


FOUND_TTL = 30 * 24 * 3600
MISSING_TTL = 7 * 24 * 3600


class DvdCoverMemory:
    """探测结果记在数据目录的一个 json 里 (按番号与版次): 下次刮削直接复用, 不重探, 封面不会因为一次网络抖动来回换.

    ``found`` 记 cid / 网址 / 依据 / 时间, ``missing`` 记没探到 (较短的有效期). 过期后重探: 明确不在了才丢掉, 网络问题沿用上次的.
    """

    FILE = "dmm_dvd_cover.json"

    def __init__(self, directory: Path) -> None:
        self._path = directory / self.FILE
        self._data: dict[str, dict[str, Any]] | None = None

    def _load(self) -> dict[str, dict[str, Any]]:
        if self._data is None:
            self._data = {}
            try:
                loaded = json.loads(self._path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                return self._data
            except ValueError:
                # 坏文件: 记 warning, 改名留底 (不覆盖掉, 供查), 从空记录重来
                backup = self._path.with_name(f"{self.FILE}.bad")
                logger.warning(
                    "dmm dvd cover memory unreadable, set aside",
                    path=str(self._path),
                    backup=str(backup),
                    exc_info=True,
                )
                with suppress(OSError):
                    self._path.replace(backup)
            except OSError:
                logger.warning("dmm dvd cover memory cannot be read", path=str(self._path), exc_info=True)
            else:
                self._data = loaded if isinstance(loaded, dict) else {}
        return self._data

    def get(self, key: str) -> dict[str, Any] | None:
        record = self._load().get(key)
        return record if isinstance(record, dict) else None

    def put(self, key: str, record: dict[str, Any]) -> None:
        data = self._load()
        data[key] = record
        tmp = self._path.with_name(f"{self.FILE}.{os.getpid()}.tmp")
        try:
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self._path)
        except OSError:
            logger.warning("dmm dvd cover memory not saved", path=str(self._path), exc_info=True)
            with suppress(OSError):
                tmp.unlink(missing_ok=True)


def _from_record(record: Mapping[str, Any]) -> DvdCover | None:
    try:
        return DvdCover(
            str(record["cid"]),
            str(record["url"]),
            str(record["basis"]),
            str(record["evidence"]),
            str(record["suffix"]),
            bool(record.get("edition_known", True)),
        )
    except KeyError:
        return None


def _record_of(cover: DvdCover, now: float) -> dict[str, Any]:
    return {
        "state": "found",
        "cid": cover.cid,
        "url": cover.url,
        "basis": cover.basis,
        "evidence": cover.evidence,
        "suffix": cover.suffix,
        "edition_known": cover.edition_known,
        "at": now,
    }


async def plan_dvd_cover(
    number: str,
    raw: Mapping[str, Any] | None,
    external_ids: Mapping[str, str] | None,
    thumb_urls: Sequence[str],
    maker_urls: Iterable[str],
    alive: Alive,
    memory: DvdCoverMemory | None = None,
    now: float | None = None,
) -> DvdCover | None:
    """这部片要不要从图床直取 DVD 封面, 要的话取哪张; ``None`` 是不用 / 没有依据 / 图不在.

    ``raw`` 只给能当依据的来源 (没被身份排除、没被搁置、没被降级的). 各来源标的版次不一致就不探测; 都没标版次的按普通版拼
    (``edition_known`` 为假, 调用方不把它放最前也不让它自证). 候选里已经有这部片这个版次的 DMM 图床封面 (别的站给的) 就不用;
    没有任何依据 (别的站的商品编号、库里同厂牌的 cid) 不猜. 结果记进 ``memory``, 过期前直接复用.
    """
    suffixes = edition_suffixes(number, raw)
    if len(suffixes) > 1:
        return None
    known = len(suffixes) == 1
    suffix = next(iter(suffixes)) if known else ""
    if known and has_edition_cover(number, suffix, thumb_urls):
        return None
    if not known and image_cids(number, thumb_urls):
        return None
    product = list(dict.fromkeys([*product_cids(number, raw, external_ids), *image_cids(number, thumb_urls)]))
    maker = maker_cids(number, maker_urls)
    if not product and not maker:
        return None
    clock = time.time() if now is None else now
    digest = hashlib.sha1(
        "|".join([*sorted(product), "#", *sorted(maker)]).encode(), usedforsecurity=False
    ).hexdigest()[:10]
    key = f"{number.upper()}|{suffix}|{int(known)}|{digest}"
    record = memory.get(key) if memory is not None else None
    if record is not None:
        age = clock - float(record.get("at", 0))
        if record.get("state") == "found" and age < FOUND_TTL:
            return _from_record(record)
        if record.get("state") == "missing" and age < MISSING_TTL:
            return None
    found = await find_dvd_cover(number, suffix, product, maker, alive, edition_known=known)
    if found.cover is not None:
        if memory is not None:
            memory.put(key, _record_of(found.cover, clock))
        return found.cover
    if found.errored:
        # 网络问题: 没探到不等于图不在. 沿用上次的结果, 不写缓存 (下次再试).
        return _from_record(record) if record is not None and record.get("state") == "found" else None
    if memory is not None:
        memory.put(key, {"state": "missing", "at": clock})
    return None
