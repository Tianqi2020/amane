#!/usr/bin/env python3
"""重新生成 ``src/amane/crawlers/number_prefix_data.py`` (片商专属站的内置番号前缀表; 台账 Q103).

前缀表是离线导出的, 新厂牌上线后会过期; 本脚本可重复运行, 输出确定 (各表排序, 同一输入同一输出).

数据来源 (全部离线给出, 脚本本身不联网):

- r18dev 镜像 (只读 PostgreSQL): 连接串从环境变量 ``AMANE_R18DEV_URL`` 取 (``postgresql+asyncpg://user:pass@host/db``,
  不写进命令行, 不打印). 用于 giga / deeps / gloryquest / nagae / waap / mousouzoku / aurora.
- ``--mgstage-sitemap``: mgstage 商品目录分片 (``product_detail_sitemap{1,2,3}.xml.gz``, 可多个).
- ``--prestige-sitemap``: prestige ``/api/sku/sitemap`` 的 JSON 正文.
- ``--faleno-slugs`` / ``--dahlia-slugs``: 站点 WP REST ``/wp-json/wp/v2/works`` 分页导出的 slug, 一行一个.

不给某个来源时, 该表沿用现有文件里的内容 (不会被清空). 默认只打印与现有表的差异 (dry-run); ``--write`` 才写文件.

用法 (PowerShell)::

    $env:AMANE_R18DEV_URL = "postgresql+asyncpg://..."
    uv run python -m scripts.refresh_number_prefixes --mgstage-sitemap s1.xml.gz s2.xml.gz s3.xml.gz `
        --prestige-sitemap sku.json --faleno-slugs faleno.txt --dahlia-slugs dahlia.txt
    uv run python -m scripts.refresh_number_prefixes --write ...   # 确认差异后落盘

选取口径见 ``number_prefix_data`` 的模块文档串 (片商归属占比 / 最少部数 / 3 字母及以下须 95% 以上 / 逐表排除项).
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import os
import re
import sys
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from amane.crawlers.number_routing import number_prefix

ROOT = Path(__file__).resolve().parent.parent
DATA_PATH = ROOT / "src" / "amane" / "crawlers" / "number_prefix_data.py"
ENV_DSN = "AMANE_R18DEV_URL"

#: 表在数据文件里的顺序 (变量名 = ``<站>_PREFIXES``).
TABLE_ORDER: tuple[str, ...] = (
    "GIGA",
    "PRESTIGE",
    "MGSTAGE",
    "FALENO",
    "DAHLIA",
    "DEEPS",
    "GLORYQUEST",
    "NAGAE",
    "WAAP",
    "MOUSOUZOKU",
    "AURORA",
)

_MGSTAGE_LOC = re.compile(rb"<loc>\s*https?://[^<]*?/product/product_detail/([^/\s<]+)/\s*</loc>")


#: 配信行没有 dvd_id 时用 content_id (``h_1234abc00001`` / ``1abc00001`` / ``abc00001``) 取字母部分.
_CONTENT_LETTERS = re.compile(r"^(?:[A-Z]_)?\d*([A-Z]+)\d+$")


def content_id_prefix(content_id: str) -> str:
    match = _CONTENT_LETTERS.match(content_id.strip().upper())
    return match.group(1) if match else ""


def letters_prefix(number: str) -> str:
    """番号的字母前缀 (大写, 去掉开头数字段); 与路由判定同一实现 (``number_routing.number_prefix``)."""
    return number_prefix(number)


@dataclass(frozen=True)
class MakerRule:
    """r18dev 里某站的片商归属口径."""

    names: frozenset[str] = frozenset()
    """片商名 (``derived_maker.name_ja``) 精确匹配."""
    patterns: tuple[str, ...] = ()
    """片商名正则 (``re.search``)."""
    min_titles: int = 3
    min_share: float = 0.8
    """前缀里属于该站片商的占比下限."""
    short_share: float = 0.95
    """3 字母及以下的前缀占比下限 (短前缀容易与别家撞)."""
    include: frozenset[str] = frozenset()
    exclude: frozenset[str] = frozenset()
    """人工加入 / 移出 (如 mgstage 同名素人系 GANA, 同号撞片的 HAME / MGMR)."""
    all_of_maker: bool = False
    """True = 该片商的全部前缀都收, 不看占比与部数 (giga)."""

    def owns(self, maker: str | None) -> bool:
        if not maker:
            return False
        return maker in self.names or any(re.search(p, maker) for p in self.patterns)


#: r18dev 口径; ``names`` / ``patterns`` 与模块文档串里的片商清单一致.
MAKER_RULES: Mapping[str, MakerRule] = {
    "GIGA": MakerRule(names=frozenset({"GIGA"}), all_of_maker=True),
    "DEEPS": MakerRule(names=frozenset({"ディープス"})),
    "GLORYQUEST": MakerRule(names=frozenset({"グローリークエスト"})),
    "NAGAE": MakerRule(names=frozenset({"ながえスタイル"}), include=frozenset({"BNSR"})),
    "WAAP": MakerRule(
        names=frozenset({"ワープエンタテインメント", "ドリームチケット", "NON", "光夜蝶", "WAAPサロン"}),
    ),
    "MOUSOUZOKU": MakerRule(
        patterns=("/妄想族", "/エマニエル", "AVS collector", "素人ホイホイ"),
        exclude=frozenset({"GANA", "HAME", "MGMR"}),
    ),
    "AURORA": MakerRule(names=frozenset({"オーロラプロジェクト・アネックス"})),
}


@dataclass
class MakerStats:
    """前缀 → 总部数 / 各站归属部数, 一次扫描 r18dev 全库累积."""

    total: Counter[str] = field(default_factory=Counter)
    own: dict[str, Counter[str]] = field(default_factory=dict)

    def add(self, dvd_id: str | None, content_id: str | None, maker: str | None) -> None:
        prefix = letters_prefix(dvd_id or "") if dvd_id else content_id_prefix(content_id or "")
        if not prefix:
            return
        self.total[prefix] += 1
        for table, rule in MAKER_RULES.items():
            if rule.owns(maker):
                self.own.setdefault(table, Counter())[prefix] += 1

    def select(self, table: str) -> frozenset[str]:
        rule = MAKER_RULES[table]
        counts = self.own.get(table, Counter())
        chosen: set[str] = set()
        for prefix, own in counts.items():
            if rule.all_of_maker:
                chosen.add(prefix)
                continue
            share = own / self.total[prefix]
            if own < rule.min_titles or share < rule.min_share:
                continue
            if len(prefix) <= 3 and share < rule.short_share:
                continue
            chosen.add(prefix)
        return frozenset((chosen | rule.include) - rule.exclude)


def stats_from_rows(rows: Iterable[tuple[str | None, str | None, str | None]]) -> MakerStats:
    """``(dvd_id, content_id, maker 名)`` 行 → 统计; dvd_id 缺失 (配信行) 时用 content_id."""
    stats = MakerStats()
    for dvd_id, content_id, maker in rows:
        stats.add(dvd_id, content_id, maker)
    return stats


def prefixes_from_numbers(numbers: Iterable[str]) -> frozenset[str]:
    return frozenset(prefix for number in numbers if (prefix := letters_prefix(number)))


#: mgstage 前缀的长度下限与短前缀最少部数: 站点目录里 1~2 字母的前缀 (T / R / M / SP 等) 多是杂项条目,
#: 一旦收进表, 每个带这些前缀的番号都会去查 mgstage. 短于 ``MGSTAGE_MIN_LETTERS`` 的前缀须有至少
#: ``MGSTAGE_SHORT_MIN_TITLES`` 部才收. 只作用于脚本重新生成, 不改现有表.
MGSTAGE_MIN_LETTERS = 3
MGSTAGE_SHORT_MIN_TITLES = 20


def prefixes_with_floor(
    numbers: Iterable[str], *, min_letters: int = MGSTAGE_MIN_LETTERS, short_min_titles: int = MGSTAGE_SHORT_MIN_TITLES
) -> frozenset[str]:
    counts = Counter(prefix for number in numbers if (prefix := letters_prefix(number)))
    return frozenset(p for p, n in counts.items() if len(p) >= min_letters or n >= short_min_titles)


def mgstage_numbers(payloads: Iterable[bytes]) -> list[str]:
    """商品目录分片 (gzip 或已解压) → 站点上的番号."""
    out: list[str] = []
    for payload in payloads:
        raw = gzip.decompress(payload) if payload[:2] == b"\x1f\x8b" else payload
        out.extend(m.group(1).decode("utf-8", "replace") for m in _MGSTAGE_LOC.finditer(raw))
    return out


def prestige_numbers(payload: bytes, strip: Callable[[str], str]) -> list[str]:
    """``/api/sku/sitemap`` 正文 → 剥离同捆特典前缀后的番号."""
    data = json.loads(payload)
    return [strip(item["deliveryItemId"]) for item in data if isinstance(item, dict) and item.get("deliveryItemId")]


def drop_one_off_overlaps(own: Iterable[str], other: Iterable[str]) -> frozenset[str]:
    """faleno / dahlia 两站互相出现的前缀里, 只在对方站出现 1 次的不收 (偶然混入, 如 dahlia 上的 FSDSS)."""
    other_counts = Counter(other)
    return frozenset(p for p, n in Counter(own).items() if not (n == 1 and other_counts[p] > 1))


def render_module(doc: str, tables: Mapping[str, Iterable[str]]) -> str:
    """生成数据文件正文: 模块文档串原样保留, 各表排序输出 (与 ``ruff format`` 的形态一致, 重复生成无差异)."""
    parts = [f'"""{doc}"""\n\nfrom __future__ import annotations\n']
    for table in TABLE_ORDER:
        items = sorted(set(tables[table]))
        body = "".join(f'        "{item}",\n' for item in items)
        parts.append(f"{table}_PREFIXES: frozenset[str] = frozenset(\n    {{\n{body}    }}\n)\n")
    return "\n".join(parts)


def diff_summary(old: Mapping[str, Iterable[str]], new: Mapping[str, Iterable[str]]) -> list[str]:
    """逐表的增减摘要 (表内容已排序, 增减各列前 20 个)."""
    lines: list[str] = []
    for table in TABLE_ORDER:
        before, after = set(old.get(table, ())), set(new[table])
        added, removed = sorted(after - before), sorted(before - after)
        head = f"{table}: {len(before)} -> {len(after)}"
        if not added and not removed:
            lines.append(f"{head} (无变化)")
            continue
        lines.append(f"{head} (+{len(added)} / -{len(removed)})")
        if added:
            lines.append(f"  + {' '.join(added[:20])}{' ...' if len(added) > 20 else ''}")
        if removed:
            lines.append(f"  - {' '.join(removed[:20])}{' ...' if len(removed) > 20 else ''}")
    return lines


def build_tables(
    current: Mapping[str, Iterable[str]],
    *,
    stats: MakerStats | None = None,
    mgstage: Sequence[str] | None = None,
    prestige: Sequence[str] | None = None,
    faleno: Sequence[str] | None = None,
    dahlia: Sequence[str] | None = None,
) -> dict[str, frozenset[str]]:
    """合成各表: 给了来源的表重新计算, 没给的沿用 ``current``."""
    tables = {name: frozenset(current.get(name, ())) for name in TABLE_ORDER}
    if stats is not None:
        for name in MAKER_RULES:
            tables[name] = stats.select(name)
    if mgstage is not None:
        tables["MGSTAGE"] = prefixes_with_floor(mgstage)
    if prestige is not None:
        tables["PRESTIGE"] = prefixes_from_numbers(prestige)
    f_prefixes = [letters_prefix(s) for s in faleno] if faleno is not None else None
    d_prefixes = [letters_prefix(s) for s in dahlia] if dahlia is not None else None
    if f_prefixes is not None:
        tables["FALENO"] = drop_one_off_overlaps(filter(None, f_prefixes), filter(None, d_prefixes or ()))
    if d_prefixes is not None:
        tables["DAHLIA"] = drop_one_off_overlaps(filter(None, d_prefixes), filter(None, f_prefixes or ()))
    return tables


async def load_r18dev_stats(dsn: str) -> MakerStats:
    """只读扫描 r18dev: 每部片的 dvd_id / content_id 与片商名."""
    from sqlalchemy import text

    from amane.crawlers.r18dev.database import R18Database

    db = R18Database(dsn, pool_size=1, max_overflow=0)
    try:
        async with db.session() as session:
            # 本脚本只读: 事务级只读, 即使连的不是只读角色也写不了库.
            await session.execute(text("SET TRANSACTION READ ONLY"))
            result = await session.stream(
                text(
                    "SELECT v.dvd_id, v.content_id, m.name_ja "
                    "FROM derived_video v LEFT JOIN derived_maker m ON m.id = v.maker_id"
                )
            )
            stats = MakerStats()
            async for dvd_id, content_id, maker in result:
                stats.add(dvd_id, content_id, maker)
            return stats
    finally:
        await db.close()


def _read_lines(path: Path) -> list[str]:
    return [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--mgstage-sitemap", nargs="+", type=Path, default=None)
    parser.add_argument("--prestige-sitemap", type=Path, default=None)
    parser.add_argument("--faleno-slugs", type=Path, default=None)
    parser.add_argument("--dahlia-slugs", type=Path, default=None)
    parser.add_argument("--no-r18dev", action="store_true", help=f"不读 r18dev (默认有 {ENV_DSN} 时读)")
    parser.add_argument("--output", type=Path, default=DATA_PATH)
    parser.add_argument("--write", action="store_true", help="写文件 (默认只打印差异)")
    args = parser.parse_args(argv)

    sys.path.insert(0, str(ROOT / "src"))
    from amane.crawlers import number_prefix_data as data
    from amane.crawlers.sites.prestige import strip_sku_prefix

    current = {name: getattr(data, f"{name}_PREFIXES") for name in TABLE_ORDER}
    dsn = os.environ.get(ENV_DSN)
    stats = asyncio.run(load_r18dev_stats(dsn)) if dsn and not args.no_r18dev else None
    tables = build_tables(
        current,
        stats=stats,
        mgstage=mgstage_numbers(p.read_bytes() for p in args.mgstage_sitemap) if args.mgstage_sitemap else None,
        prestige=prestige_numbers(args.prestige_sitemap.read_bytes(), strip_sku_prefix)
        if args.prestige_sitemap
        else None,
        faleno=_read_lines(args.faleno_slugs) if args.faleno_slugs else None,
        dahlia=_read_lines(args.dahlia_slugs) if args.dahlia_slugs else None,
    )
    for line in diff_summary(current, tables):
        print(line)  # noqa: T201
    if args.write:
        args.output.write_text(render_module(data.__doc__ or "", tables), encoding="utf-8", newline="\n")
        print(f"已写入 {args.output}")  # noqa: T201
    else:
        print("dry-run: 加 --write 落盘")  # noqa: T201
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
