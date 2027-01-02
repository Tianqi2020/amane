"""特典版进入聚合: 标签、站级身份核对不因版次误判、第二层记录里带版次与商品编号."""

import inspect
from collections import defaultdict
from pathlib import Path
from typing import Any

import aiosqlite
import pytest

from amane.aggregate import aggregate
from amane.aggregate.edition_decision import decide
from amane.aggregate.engine import compile_priority
from amane.aggregate.identity import WitnessDecision
from amane.aggregate.models import AggregatedMetadata, AggregateResult
from amane.aggregate.special_edition import (
    COMPILATION_TAG,
    SPECIAL_EDITION_TAG,
    SPECIAL_EDITION_VARIANT_TAGS,
    apply_special_edition_tag,
    apply_unfound_special_edition,
    is_compilation,
    special_edition_variant,
    unfound_special_edition,
)
from amane.crawlers.editions import EditionBasis, EditionKind, EditionRef
from amane.crawlers.models import FileDuration, MediaMetadata, SearchQuery
from amane.enums import Language, MetadataField
from amane.lineage import store as store_module
from amane.lineage.append_only import table_sql
from amane.lineage.product import product_key_of_snapshot
from amane.lineage.recorder import build_verdicts
from amane.lineage.store import _VERDICT_COLUMNS, VERDICTS, LineageStore
from amane.parsing.genre_canon import GenreCanonicalizer, Outcome
from tests.aggregate.test_engine import MockCrawler

_TITLE = "サンプル作品 6種のパビリオン"
_SP_TITLE = "【SP特典版】サンプル作品 6種＋1のパビリオン"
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
    """SDDE-733: r18dev / dmm 选中配信特典版 (164 分), javbus 只有普通版 (149 分): 标题与片长跟特典版 (标题去掉【SP特典版】标注), 标签加「特典版」, 普通版站不被排除."""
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
    # 标题跟特典版那件商品 (「6種＋1」), 开头的【SP特典版】由标题清洗词表去掉, 版次靠标签记
    assert (meta.title, meta.runtime) == ("サンプル作品 6種＋1のパビリオン", 164)
    assert meta.tags == ["企画", SPECIAL_EDITION_TAG, SPECIAL_EDITION_VARIANT_TAGS["dmm"]]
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
    result = AggregatedMetadata(
        number="SDDE-733",
        tags=["企画", SPECIAL_EDITION_TAG, SPECIAL_EDITION_VARIANT_TAGS["dmm"]],
        field_sources={"title": "dmm"},
    )
    special = _film(_SP_TITLE, 164, "2024-08-06", edition=_ref())
    assert apply_special_edition_tag(result, {"dmm": special}) is False
    assert result.tags == ["企画", SPECIAL_EDITION_TAG, SPECIAL_EDITION_VARIANT_TAGS["dmm"]]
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
    assert product_key_of_snapshot(snapshot) == "1:sdde733:v"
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
    assert by_site["r18dev"]["product_key"] == "1:sdde733:v"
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
    ("seconds", "file_name", "raw_extra", "expected"),
    [
        # 文件名带特典标记
        (180 * 60, "D:/v/SDDE-733-V.mp4", {}, (180, EditionBasis.FILENAME_MARKER)),
        # 镜像里确有特典版商品
        (
            180 * 60,
            "D:/v/SDDE-733.mp4",
            {"edition_candidates": [_MIRROR_SPECIAL]},
            (180, EditionBasis.MIRROR_SIBLING),
        ),
        # 只是更长, 没有任何证据: 照旧待审
        (180 * 60, "D:/v/SDDE-733.mp4", {}, None),
        # 镜像里只有分割版: 不算特典版证据
        (180 * 60, "D:/v/SDDE-733.mp4", {"edition_candidates": [{"kind": "split"}]}, None),
        # 文件比标称短 (有标记也不改: 特典版只会更长)
        (100 * 60, "D:/v/SDDE-733-V.mp4", {}, None),
        # 文件与标称吻合: 不改
        (150 * 60, "D:/v/SDDE-733-V.mp4", {}, None),
        # 文件名里的 V 不是特典标记
        (180 * 60, "D:/v/SDDE-733-VR.mp4", {}, None),
    ],
)
def test_unfound_special_edition_cases(
    seconds: float,
    file_name: str,
    raw_extra: dict[str, Any],
    expected: tuple[int, EditionBasis] | None,
) -> None:
    result = _agg(149, {"dmm": {"edition": None, **raw_extra}})
    found = unfound_special_edition(
        result,
        FileDuration(seconds, tolerance_percent=10.0, tolerance_minutes=5.0),
        file_name=file_name,
    )
    assert (None if found is None else (found.minutes, found.basis)) == expected


def test_legacy_nfo_is_not_special_edition_evidence() -> None:
    """旧 NFO 的标题标记与商品编号后缀不再是特典版证据 (用户 12-19 定): 函数签名里没有 NFO 入参, 也没有对应依据."""
    assert "LEGACY_NFO_CID" not in EditionBasis.__members__
    assert "nfo_title" not in inspect.signature(unfound_special_edition).parameters
    assert "nfo" not in inspect.signature(apply_unfound_special_edition).parameters


def test_unfound_special_edition_needs_file_duration_and_runtime() -> None:
    fd = FileDuration(180 * 60, tolerance_percent=10.0, tolerance_minutes=5.0)
    assert unfound_special_edition(_agg(149), None, file_name="SDDE-733-V.mp4") is None
    assert unfound_special_edition(_agg(None), fd, file_name="SDDE-733-V.mp4") is None
    assert unfound_special_edition(_agg(0), fd, file_name="SDDE-733-V.mp4") is None


def test_unfound_special_edition_skips_when_a_special_site_already_gave_the_values() -> None:
    fd = FileDuration(180 * 60, tolerance_percent=10.0, tolerance_minutes=5.0)
    result = _agg(149, {"dmm": {"edition": {"kind": "special"}}})
    assert unfound_special_edition(result, fd, file_name="SDDE-733-V.mp4") is None


_FD = FileDuration(180 * 60, tolerance_percent=10.0, tolerance_minutes=5.0)


@pytest.mark.parametrize(
    ("raw", "kind"),
    [
        # 降级 / 存疑 / 排除的快照 (身份标记) 不当证据
        ({"dmm": {"edition": None, "_identity": {"state": "demoted"}, "edition_candidates": [_MIRROR_SPECIAL]}}, "id"),
        # 兜底来源的快照不当证据
        ({"dmm": {"edition": None, "_rescue": True, "edition_candidates": [_MIRROR_SPECIAL]}}, "rescue"),
        # 旧 NFO 导入的快照不当证据
        ({"local_nfo": {"edition": None, "edition_candidates": [_MIRROR_SPECIAL]}}, "nfo"),
        # 镜像里的特典版片长对不上这个文件 (178 分 vs 文件 180 分以外的 164 分以下): 不是这个文件的版次
        ({"dmm": {"edition": None, "edition_candidates": [{**_MIRROR_SPECIAL, "runtime": 100}]}}, "runtime"),
    ],
    ids=lambda x: x if isinstance(x, str) else "",
)
def test_unfound_special_edition_ignores_untrusted_snapshots(raw: dict[str, dict], kind: str) -> None:
    result = _agg(149, raw)
    assert kind
    assert unfound_special_edition(result, _FD, file_name="SDDE-733.mp4") is None


def test_unfound_special_edition_does_not_change_runtime_when_identity_is_held() -> None:
    """身份存疑 (有被搁置的站): 即使文件名带特典标记也不改片长."""
    result = _agg(149)
    result.held_sources = [object()]  # type: ignore[list-item]
    assert unfound_special_edition(result, _FD, file_name="SDDE-733-V.mp4") is None


def test_unfound_special_edition_does_not_change_runtime_when_the_witness_is_undecided() -> None:
    """文件证据没有定论 (``witness.decision == held``): 身份还没定, 不改片长; 有定论时照常."""
    result = _agg(149)
    result.witness = {"decision": WitnessDecision.HELD}
    assert unfound_special_edition(result, _FD, file_name="SDDE-733-V.mp4") is None
    result.witness = {"decision": WitnessDecision.FILE}
    found = unfound_special_edition(result, _FD, file_name="SDDE-733-V.mp4")
    assert found is not None and found.minutes == 180


def test_special_edition_tag_obeys_the_tags_field_blacklist() -> None:
    """给出特典版的站不在标签字段链上 (被 field_blacklist 剔除): 不加标签, 其余照旧; 没给链 (None) 时不限."""
    special = _film(_SP_TITLE, 164, "2024-08-06", edition=_ref())

    def fresh() -> AggregatedMetadata:
        return AggregatedMetadata(number="SDDE-733", field_sources={"title": "dmm", "runtime": "dmm"})

    banned = fresh()
    assert apply_special_edition_tag(banned, {"dmm": special}, excluded_sites=["dmm"]) is False
    assert banned.tags == []
    allowed = fresh()
    assert apply_special_edition_tag(allowed, {"dmm": special}, allowed_sites=["dmm", "javbus"]) is True
    assert allowed.tags == [SPECIAL_EDITION_TAG, SPECIAL_EDITION_VARIANT_TAGS["dmm"]]
    free = fresh()
    assert apply_special_edition_tag(free, {"dmm": special}) is True


def test_special_edition_by_engine_kinds_obeys_the_tags_field_blacklist() -> None:
    """引擎判出的版次 (``kinds``) 同样受标签字段链约束: 来源站不在链上时不加."""
    special = _film(_SP_TITLE, 164, "2024-08-06")
    kinds = {"dmm": EditionKind.SPECIAL}

    def fresh() -> AggregatedMetadata:
        return AggregatedMetadata(number="SDDE-733", field_sources={"title": "dmm", "runtime": "dmm"})

    banned = fresh()
    assert apply_special_edition_tag(banned, {"dmm": special}, excluded_sites=["dmm"], kinds=kinds) is False
    assert banned.tags == []
    allowed = fresh()
    assert apply_special_edition_tag(allowed, {"dmm": special}, allowed_sites=["dmm"], kinds=kinds) is True
    assert SPECIAL_EDITION_TAG in allowed.tags


@pytest.mark.parametrize("runtime_site", ["wayback_mgstage", "mgstage"])
def test_special_edition_tag_from_a_site_outside_the_compiled_tags_chain(runtime_site: str) -> None:
    """(fork, Q410 G04b-11) 标题取 dmm 普通版、片长取存档兜底站且判为特典版: 兜底站不在编译出的标签字段链上,
    照样加「特典版」与版本标签; 只有用户在 ``field_blacklist[tags]`` 里剔掉它才不加."""
    priority = compile_priority(["dmm", "mgstage"], {}, {MetadataField.TAGS: ["javbus"]})  # pyright: ignore[reportArgumentType]
    assert "wayback_mgstage" not in priority[MetadataField.TAGS] and priority.excluded[MetadataField.TAGS] == {"javbus"}
    special = _film(_SP_TITLE, 150, "2024-08-06")

    def run(excluded: list[str]) -> list[str]:
        result = AggregatedMetadata(number="ABW-265", field_sources={"title": "dmm", "runtime": runtime_site})
        apply_special_edition_tag(
            result,
            {runtime_site: special},
            allowed_sites=priority[MetadataField.TAGS],
            excluded_sites=excluded,
            kinds={runtime_site: EditionKind.SPECIAL},
        )
        return result.tags

    assert run([]) == [SPECIAL_EDITION_TAG, SPECIAL_EDITION_VARIANT_TAGS["mgs"]]
    assert run([runtime_site]) == []


@pytest.mark.asyncio
async def test_concurrent_column_add_is_tolerated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """另一个连接刚把列加上 (ALTER 报 duplicate column name): 视为已达到目的; 别的错误照常抛."""
    async with aiosqlite.connect(tmp_path / "l.db") as conn:
        await conn.execute("CREATE TABLE t (a TEXT)")
        monkeypatch.setattr(store_module, "_APPENDED_COLUMNS", {"t": {"b": "TEXT"}})
        real = conn.execute

        def racing(sql: str, *args: Any):
            if sql.startswith("ALTER"):
                raise store_module.sqlite3.OperationalError("duplicate column name: b")
            return real(sql, *args)

        monkeypatch.setattr(conn, "execute", racing)
        await store_module._ensure_appended_columns(conn)

        def broken(sql: str, *args: Any):
            if sql.startswith("ALTER"):
                raise store_module.sqlite3.OperationalError("disk I/O error")
            return real(sql, *args)

        monkeypatch.setattr(conn, "execute", broken)
        with pytest.raises(store_module.sqlite3.OperationalError):
            await store_module._ensure_appended_columns(conn)


@pytest.mark.asyncio
async def test_special_file_keeps_the_links_and_ids_of_the_standard_sites() -> None:
    """文件是特典版 (162 分, 对上 MGS 的 160 分): 普通版站 (135 分) 的商品级字段让位, 但它们的来源链接与外部 ID 照留
    (离线重算 5c81d31618c3: ABF-093 等 150 多部「普通版→特典版」, dmm / 官网链接与 r18dev 外部 ID 整条消失)."""

    def film(title: str, runtime: int, site_url: str, **extra: Any) -> MediaMetadata:
        return _film(
            title, runtime, "2024-04-12", source_url=site_url, external_id=site_url.rsplit("/", 1)[-1], **extra
        )

    standard = ("dmm", "prestige", "r18dev:jp")
    crawlers = {
        site: MockCrawler(film("サンプル作品", 135, f"https://{site}.example/p/{site.split(':')[0]}-1"))
        for site in standard
    }
    crawlers["mgstage"] = MockCrawler(film("【おまけ映像付き+25分】サンプル作品", 160, "https://mgstage.example/p/m-1"))
    crawlers["javbus"] = MockCrawler(film("サンプル作品【おまけ映像付き+25分】", 160, "https://javbus.example/p/j-1"))
    order = defaultdict(lambda: ["dmm", "prestige", "r18dev:jp", "mgstage", "javbus"])
    result = await aggregate(SearchQuery("SDDE-733", file_duration=_file(162.2)), crawlers, order)
    meta = result.metadata
    assert meta.runtime == 160 and SPECIAL_EDITION_TAG in meta.tags
    assert set(meta.source_urls) >= {"dmm", "prestige", "mgstage", "javbus"}
    assert set(meta.external_ids) >= {"dmm", "prestige", "r18dev:jp", "mgstage", "javbus"}


def test_demoted_fallback_source_does_not_tag_a_standard_file() -> None:
    """标题只有降级站 (版次与文件不同的特典版站) 给的: 那是别的站都没值时的兜底, 不说明文件是特典版, 不加标签 (SOE-810 / NSPS-010)."""
    special = _film(_SP_TITLE, 164, "2024-08-06", edition=_ref())
    result = AggregatedMetadata(number="SDDE-733", field_sources={"title": "dmm", "runtime": "dmm"})
    assert apply_special_edition_tag(result, {"dmm": special}, demoted={"dmm"}) is False and result.tags == []
    assert (
        apply_special_edition_tag(result, {"dmm": special}, kinds={"dmm": EditionKind.SPECIAL}, demoted={"dmm"})
        is False
    )
    assert apply_special_edition_tag(result, {"dmm": special}, kinds={"dmm": EditionKind.SPECIAL}) is True


def _special_result(site: str, title: str = "x", runtime: int | None = None) -> AggregatedMetadata:
    return AggregatedMetadata(
        number="ABF-164", title=title, runtime=runtime, field_sources={"title": site, "runtime": site}
    )


def _fetched(site: str) -> dict[str, MediaMetadata | None]:
    return {site: MediaMetadata(number="ABF-164", title="x", edition=_ref())}


@pytest.mark.parametrize(
    ("site", "variant"), [("mgstage", "mgs"), ("dmm", "dmm"), ("r18dev:jp", "dmm"), ("prestige", None)]
)
def test_special_edition_variant_follows_the_site_that_gave_the_title(site: str, variant: str | None) -> None:
    """MGS 独有的特典、DMM 的特典版分开记; 片商官网等别的站只有「特典版」."""
    result = _special_result(site)
    assert special_edition_variant(result) == variant
    assert apply_special_edition_tag(result, _fetched(site)) is True
    expected = [SPECIAL_EDITION_TAG] + ([SPECIAL_EDITION_VARIANT_TAGS[variant]] if variant else [])
    assert result.tags == expected


@pytest.mark.parametrize(
    ("title", "runtime", "expected"),
    [
        ("ベスト 総集編 4時間", 280, True),  # 关键词 + 4 小时以上
        ("美少女 傑作選", 120, False),  # 只有关键词
        ("普通の作品", 300, False),  # 只有片长
        ("リマスター 総集編", 300, False),  # 重制版不算合集
        (None, 300, False),
    ],
)
def test_compilation_needs_keyword_and_four_hours(title: str | None, runtime: int, expected: bool) -> None:
    assert is_compilation(title, runtime) is expected


def test_compilation_tag_is_added_without_special_edition() -> None:
    result = _special_result("dmm", title="ベスト総集編 8時間", runtime=480)
    assert apply_special_edition_tag(result, {"dmm": MediaMetadata(number="ABF-164", title="x")}) is True
    assert result.tags == [COMPILATION_TAG]
    plain = _special_result("dmm", title="ふつうの作品", runtime=480)
    assert apply_special_edition_tag(plain, {"dmm": MediaMetadata(number="ABF-164", title="x")}) is False


def _deluxe_result(title: str, source: str, runtime: int) -> AggregatedMetadata:
    return AggregatedMetadata(
        number="SDDE-733",
        title=title,
        tags=["企画"],
        runtime=runtime,
        field_sources={"title": source, "runtime": source},
    )


@pytest.mark.parametrize("title", ["サンプル作品 豪華版", "サンプル作品 完全版"])
def test_deluxe_title_alone_gets_no_special_edition_tag(title: str) -> None:
    """「豪華版」「完全版」只让挑版次时当另一版处理, 不是特典版 (NHDTB-720 误标「特典版·DMM」)."""
    fetched = {"r18dev": _film(title, 240, "2022-11-10"), "javbus": _film("サンプル作品", 240, "2022-11-10")}
    kinds = decide(fetched).kinds
    assert kinds["r18dev"] is EditionKind.SPECIAL  # 挑版次照旧分开
    result = _deluxe_result(title, "r18dev", 240)
    assert apply_special_edition_tag(result, fetched, kinds=kinds) is False
    assert result.tags == ["企画"]


@pytest.mark.parametrize(
    ("title", "extra"),
    [
        ("サンプル作品 豪華版", {"edition": _ref()}),
        ("【SP特典版】サンプル作品 豪華版", {}),
        ("サンプル作品 豪華版", {"thumb_urls": ["https://pics.dmm.co.jp/digital/video/1sdde00733v/1sdde00733vpl.jpg"]}),
    ],
)
def test_deluxe_title_with_special_edition_evidence_keeps_tag(title: str, extra: dict[str, Any]) -> None:
    fetched = {"dmm": _film(title, 164, "2024-09-12", **extra), "javbus": _film("サンプル作品", 149, "2024-08-06")}
    result = _deluxe_result(title, "dmm", 164)
    assert apply_special_edition_tag(result, fetched, kinds=decide(fetched).kinds) is True
    assert SPECIAL_EDITION_TAG in result.tags


def test_deluxe_title_judged_special_by_runtime_keeps_tag() -> None:
    """各站标题都写「完全版」, 其中一份比别的长出一截: 是按片长判的特典版, 与标题那几个字无关."""
    title = "サンプル作品 完全版"
    fetched = {k: _film(title, m, "2024-08-06") for k, m in {"dmm": 180, "javbus": 120, "avbase": 120}.items()}
    result = _deluxe_result(title, "dmm", 180)
    assert apply_special_edition_tag(result, fetched, kinds=decide(fetched).kinds) is True


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("新作スペシャル 総集編付き2枚組 豪華版", False),
        ("新作スペシャル 総集篇ディスク付き", False),
        ("新作スペシャル 総集編DISC同梱 2枚組", False),
        ("新作スペシャル 総集編つき", False),
        ("特典映像付き総集編", True),
        ("傑作選 総集編付き2枚組", True),
        ("8時間BEST 総集編付き2枚組", True),
        ("人気作総集編 2枚組", True),
        ("新作 総集編付 2枚組", False),
        ("新作 総集編DVD付き 2枚組", False),
        ("新作 総集編BD付き", False),
        ("新作 総集編Blu-ray付き", False),
        ("新作 総集編ブルーレイ同梱", False),
        ("新作 総集編付き 豪華2枚組", False),
        ("新作 総集編盤つき", False),
        ("人気作総集編付録DVD", True),
        ("人気作総集編付属", True),
        ("人気作総集編つきあって", True),
    ],
)
def test_bonus_disc_is_not_compilation(title: str, expected: bool):
    assert is_compilation(title, 300) is expected


@pytest.mark.asyncio
async def test_special_edition_tag_end_to_end_and_blacklisted_origin_covers_the_archive() -> None:
    """(fork, Q410) 经 ``aggregate()``: 标题与片长取自 mgstage 特典版时加标签; 用户在标签黑名单里剔掉
    mgstage 时不加, 网页存档里的 mgstage 旧页 (wayback_mgstage) 一起算剔掉."""
    special = _film("【おまけ映像付き+25分】サンプル作品", 160, "2024-04-12")
    query = SearchQuery("SDDE-733", file_duration=_file(160))

    async def tags(excluded: list[str]) -> list[str]:
        priority = compile_priority(["mgstage"], {}, {MetadataField.TAGS: excluded})  # pyright: ignore[reportArgumentType]
        return (await aggregate(query, _crawlers(mgstage=special), priority)).metadata.tags

    assert SPECIAL_EDITION_TAG in await tags([])
    assert SPECIAL_EDITION_TAG not in await tags(["mgstage"])

    for runtime_site in ("wayback_mgstage", "mgstage"):
        result = AggregatedMetadata(number="SDDE-733", field_sources={"runtime": runtime_site})
        added = apply_special_edition_tag(
            result, {}, excluded_sites=["mgstage"], kinds={runtime_site: EditionKind.SPECIAL}
        )
        assert added is False and result.tags == []
