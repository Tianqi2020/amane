"""特典版进入聚合: 标签、站级身份核对不因版次误判、第二层记录里带版次与商品编号."""

from collections import defaultdict
from pathlib import Path
from typing import Any

import aiosqlite
import pytest

from amane.aggregate import aggregate
from amane.aggregate.models import AggregatedMetadata, AggregateResult
from amane.aggregate.special_edition import SPECIAL_EDITION_TAG, apply_special_edition_tag, unfound_special_edition
from amane.crawlers.editions import EditionBasis, EditionKind, EditionRef
from amane.crawlers.models import FileDuration, MediaMetadata, SearchQuery
from amane.enums import Language
from amane.lineage.append_only import table_sql
from amane.lineage.product import product_key_of_snapshot
from amane.lineage.recorder import build_verdicts
from amane.lineage.store import _VERDICT_COLUMNS, VERDICTS, LineageStore
from amane.parsing.genre_canon import GenreCanonicalizer, Outcome
from tests.aggregate.test_engine import MockCrawler

_TITLE = "おいでよ！ 日本女子○生博覧会-ジョシ博！！- 6種のパビリオン"
_SP_TITLE = "【SP特典版】おいでよ！ 日本女子○生博覧会-ジョシ博！！- 6種＋1のパビリオン"
_ACTORS = ["甲", "乙"]


def _film(title: str, runtime: int, release: str, **extra: Any) -> MediaMetadata:
    return MediaMetadata.model_validate(
        {
            "number": "SDDE-733",
            "title": title,
            "runtime": runtime,
            "release": release,
            "actors": _ACTORS,
            "tags": ["企画"],
            **extra,
        }
    )


def _ref(kind: EditionKind = EditionKind.SPECIAL) -> EditionRef:
    return EditionRef(kind=kind, product_id="1sdde00733v", dvd_id="SDDE-733-V", runtime=164)


def _crawlers(**sites: MediaMetadata) -> dict[str, MockCrawler]:
    return {site: MockCrawler(meta) for site, meta in sites.items()}


def _file(minutes: float) -> FileDuration:
    return FileDuration(minutes * 60, tolerance_percent=10.0, tolerance_minutes=5.0)


@pytest.mark.asyncio
async def test_special_edition_site_gives_title_runtime_and_the_tag() -> None:
    """SDDE-733: r18dev / dmm 选中配信特典版 (164 分), javbus 只有普通版 (149 分): 标题与片长跟特典版, 标签加「特典版」, 普通版站不被排除."""
    special = _film(
        _SP_TITLE,
        164,
        "2024-08-06",
        edition=_ref(),
        poster_urls=["https://pics.dmm.co.jp/digital/video/1sdde00733v/1sdde00733vps.jpg"],
    )
    standard = _film(_TITLE, 149, "2024-08-06")
    crawlers = _crawlers(dmm=special, r18dev=special, javbus=standard)
    order = defaultdict(lambda: ["dmm", "r18dev", "javbus"])
    result = await aggregate(SearchQuery("SDDE-733", file_duration=_file(164)), crawlers, order)
    meta = result.metadata
    assert (meta.title, meta.runtime) == (_SP_TITLE, 164)
    assert meta.tags == ["企画", SPECIAL_EDITION_TAG]
    assert result.excluded_sources == [] and result.held_sources == []
    assert result.raw["dmm"]["edition"]["kind"] == "special"
    assert result.raw["javbus"]["edition"] is None


@pytest.mark.asyncio
async def test_no_tag_for_standard_pick_or_without_edition() -> None:
    order = defaultdict(lambda: ["dmm", "javbus"])
    standard = _film(_TITLE, 149, "2024-08-06")
    plain = await aggregate(
        SearchQuery("SDDE-733", file_duration=_file(149)), _crawlers(dmm=standard, javbus=standard), order
    )
    assert SPECIAL_EDITION_TAG not in plain.metadata.tags
    picked = standard.model_copy(update={"edition": _ref(EditionKind.STANDARD)})
    marked = await aggregate(
        SearchQuery("SDDE-733", file_duration=_file(149)), _crawlers(dmm=picked, javbus=standard), order
    )
    assert SPECIAL_EDITION_TAG not in marked.metadata.tags


def test_tag_is_not_duplicated_and_follows_the_source_that_gave_the_title() -> None:
    result = AggregatedMetadata(number="SDDE-733", tags=["企画", SPECIAL_EDITION_TAG], field_sources={"title": "dmm"})
    special = _film(_SP_TITLE, 164, "2024-08-06", edition=_ref())
    assert apply_special_edition_tag(result, {"dmm": special}) is False
    assert result.tags == ["企画", SPECIAL_EDITION_TAG]
    # 标题 / 片长不是特典版站给的 (特典版站只在别的字段被用到): 不加.
    other = AggregatedMetadata(number="SDDE-733", field_sources={"title": "javbus", "runtime": "javbus"})
    assert apply_special_edition_tag(other, {"dmm": special, "javbus": _film(_TITLE, 149, "2024-08-06")}) is False
    assert other.tags == []


def test_lineage_verdict_records_product_key_and_edition() -> None:
    """第二层: 逐站结论的 product_key 是特典版 cid, 版次 (JSON) 单独一列."""
    snapshot = _film(
        _SP_TITLE,
        164,
        "2024-08-06",
        edition=_ref(),
        poster_urls=["https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/1sdde00733v/1sdde00733vps.jpg"],
    ).model_dump()
    assert product_key_of_snapshot(snapshot) == "1:sdde:733:v"
    standard = _film(_TITLE, 149, "2024-08-06").model_dump()
    rows = build_verdicts(
        {"r18dev": snapshot, "javbus": standard},
        excluded=[],
        held=[],
        disputes=[],
        demoted=[],
        durations={},
        failed_sites=[],
        task_id=1,
    )
    by_site = {row["site_key"]: row for row in rows}
    assert by_site["r18dev"]["product_key"] == "1:sdde:733:v"
    assert '"kind": "special"' in by_site["r18dev"]["edition"] and '"1sdde00733v"' in by_site["r18dev"]["edition"]
    assert by_site["javbus"]["edition"] is None


def test_special_edition_tag_is_a_fixed_category() -> None:
    """标签「特典版」在内置种子里登记为固定类别: 类别收敛原样保留, 不翻译、不记待判."""
    canon = GenreCanonicalizer(Language.ZH_CN)
    decision = canon.decide(SPECIAL_EDITION_TAG)
    assert (decision.outcome, decision.name, decision.translate) == (Outcome.KEPT, SPECIAL_EDITION_TAG, False)


@pytest.mark.asyncio
async def test_old_lineage_db_gets_the_edition_column(tmp_path: Path) -> None:
    """旧库的逐站结论表没有 ``edition`` 列: 打开时只追加这一列, 旧行不动."""
    path = tmp_path / "lineage.db"
    old_columns = _VERDICT_COLUMNS.replace(", edition TEXT", "")
    assert old_columns != _VERDICT_COLUMNS
    async with aiosqlite.connect(path) as conn:
        await conn.execute(table_sql(VERDICTS, old_columns))
        await conn.execute(
            f"INSERT INTO {VERDICTS} (judgment_id, number, variant, site_key, verdict, created_at, code_version) "
            "VALUES (1, 'A-1', '', 'dmm', 'accepted', 't', 'v')"
        )
        await conn.commit()
    store = LineageStore(path)
    try:
        conn = await store.connection()
        async with conn.execute(f"PRAGMA table_info({VERDICTS})") as cur:
            columns = {row[1] for row in await cur.fetchall()}
        async with conn.execute(f"SELECT site_key, edition FROM {VERDICTS}") as cur:
            rows = await cur.fetchall()
    finally:
        await store.close()
    assert "edition" in columns and list(rows) == [("dmm", None)]


# --- 找不到商品的特典版: 片长改写成文件实测, 不进片长待审 ---


def _agg(runtime: int | None, raw: dict[str, dict] | None = None, source: str = "dmm") -> AggregateResult:
    return AggregateResult(
        metadata=AggregatedMetadata(number="SDDE-733", runtime=runtime),
        field_sources={"title": source, "runtime": source},
        failed_sites=[],
        sites_queried=[source],
        raw=raw or {source: {"edition": None}},
        log="",
    )


_MIRROR_SPECIAL = {"kind": "special", "product_id": "1sdde00733v", "basis": "mirror_sibling"}


@pytest.mark.parametrize(
    ("seconds", "file_name", "nfo_title", "nfo_url", "raw_extra", "expected"),
    [
        # 文件名带特典标记
        (180 * 60, "D:/v/SDDE-733-V.mp4", None, None, {}, (180, EditionBasis.FILENAME_MARKER)),
        # 旧 NFO 标题带特典标记
        (180 * 60, "D:/v/SDDE-733.mp4", "【特典版】おいでよ", None, {}, (180, EditionBasis.LEGACY_NFO_CID)),
        # 旧 NFO 的商品编号带特典后缀
        (
            180 * 60,
            "D:/v/SDDE-733.mp4",
            None,
            "https://video.dmm.co.jp/av/content/?id=1sdde00733v",
            {},
            (180, EditionBasis.LEGACY_NFO_CID),
        ),
        # 镜像里确有特典版商品
        (
            180 * 60,
            "D:/v/SDDE-733.mp4",
            None,
            None,
            {"edition_candidates": [_MIRROR_SPECIAL]},
            (180, EditionBasis.MIRROR_SIBLING),
        ),
        # 只是更长, 没有任何证据: 照旧待审
        (180 * 60, "D:/v/SDDE-733.mp4", "おいでよ", "https://x/?id=1sdde00733", {}, None),
        # 镜像里只有分割版: 不算特典版证据
        (180 * 60, "D:/v/SDDE-733.mp4", None, None, {"edition_candidates": [{"kind": "split"}]}, None),
        # 文件比标称短 (有标记也不改: 特典版只会更长)
        (100 * 60, "D:/v/SDDE-733-V.mp4", None, None, {}, None),
        # 文件与标称吻合: 不改
        (150 * 60, "D:/v/SDDE-733-V.mp4", None, None, {}, None),
        # 文件名里的 V 不是特典标记
        (180 * 60, "D:/v/SDDE-733-VR.mp4", None, None, {}, None),
    ],
)
def test_unfound_special_edition_cases(
    seconds: float,
    file_name: str,
    nfo_title: str | None,
    nfo_url: str | None,
    raw_extra: dict[str, Any],
    expected: tuple[int, EditionBasis] | None,
) -> None:
    result = _agg(149, {"dmm": {"edition": None, **raw_extra}})
    found = unfound_special_edition(
        result,
        FileDuration(seconds, tolerance_percent=10.0, tolerance_minutes=5.0),
        file_name=file_name,
        nfo_title=nfo_title,
        nfo_source_url=nfo_url,
    )
    assert (None if found is None else (found.minutes, found.basis)) == expected


def test_unfound_special_edition_needs_file_duration_and_runtime() -> None:
    fd = FileDuration(180 * 60, tolerance_percent=10.0, tolerance_minutes=5.0)
    assert (
        unfound_special_edition(_agg(149), None, file_name="SDDE-733-V.mp4", nfo_title=None, nfo_source_url=None)
        is None
    )
    assert (
        unfound_special_edition(_agg(None), fd, file_name="SDDE-733-V.mp4", nfo_title=None, nfo_source_url=None) is None
    )
    assert unfound_special_edition(_agg(0), fd, file_name="SDDE-733-V.mp4", nfo_title=None, nfo_source_url=None) is None


def test_unfound_special_edition_skips_when_a_special_site_already_gave_the_values() -> None:
    fd = FileDuration(180 * 60, tolerance_percent=10.0, tolerance_minutes=5.0)
    result = _agg(149, {"dmm": {"edition": {"kind": "special"}}})
    assert unfound_special_edition(result, fd, file_name="SDDE-733-V.mp4", nfo_title=None, nfo_source_url=None) is None
