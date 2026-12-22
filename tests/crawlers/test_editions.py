"""商品版次 (``crawlers/editions.py``) 与镜像行整理 (``crawlers/r18dev/edition_rows.py``): 分类、按文件片长选版、标记识别.

商品数据取自 r18.dev 镜像里的真实商品 (片长、柜台与后缀); 通用规则不针对具体番号.
"""

from datetime import date
from typing import Any

import pytest

from amane.crawlers.editions import (
    EditionBasis,
    EditionKind,
    EditionProduct,
    EditionRef,
    cid_suffix,
    classify,
    dvd_id_suffix,
    edition_ref,
    has_special_suffix,
    marker_kind,
    pick_by_duration,
    special_marker,
    special_title,
    strip_edition_markers,
    strip_markers,
    tight_runtime,
    url_names_number,
)
from amane.crawlers.models import FileDuration, MediaMetadata
from amane.crawlers.r18dev.edition_rows import (
    candidate_keys,
    dvd_id_bounds,
    other_number_specials,
    sorted_rows,
    strip_zeros,
    title_core,
    to_product,
)


def _file(minutes: float) -> FileDuration:
    return FileDuration(minutes * 60, tolerance_percent=10.0, tolerance_minutes=5.0)


def _p(cid: str, runtime: int | None, suffix: str = "", service: str = "digital", **extra: object) -> EditionProduct:
    return EditionProduct(product_id=cid, suffix=suffix, service=service, runtime=runtime, **extra)  # type: ignore[arg-type]


# SDDE-733: 配信 / 实体各有普通版与特典版 (真实数据).
_SDDE_STANDARDS = [_p("1sdde00733", 149), _p("1sdde733", 145, service="mono")]
_SDDE_SPECIALS = [
    _p("1sdde00733v", 164, "v", title="【SP特典版】サンプル作品"),
    _p("1sdde733v", 160, "v", service="mono", title="【SP特典版】サンプル作品"),
]


class TestClassify:
    @pytest.mark.parametrize(
        ("product", "standards", "expected"),
        [
            pytest.param(_p("1sdde00733", 149), [], EditionKind.STANDARD, id="standard"),
            pytest.param(_SDDE_SPECIALS[0], _SDDE_STANDARDS, EditionKind.SPECIAL, id="sdde733-digital-v"),
            pytest.param(_SDDE_SPECIALS[1], _SDDE_STANDARDS, EditionKind.SPECIAL, id="sdde733-mono-v"),
            # 标题的特典标记优先于片长: 与普通版一样长也是特典版.
            pytest.param(
                _p("x00001ex", 120, "ex", title="作品（特典映像付き）"),
                [_p("x00001", 120)],
                EditionKind.SPECIAL,
                id="marker-wins",
            ),
            # ex 类: 普通版 60 分, 带特典映像的 70 分 (+10 分).
            pytest.param(_p("x00002ex", 70, "ex"), [_p("x00002", 60)], EditionKind.SPECIAL, id="ex-plus-10"),
            # 新后缀也按片长认: zz 比普通版长 20 分.
            pytest.param(_p("x00002zz", 80, "zz"), [_p("x00002", 60)], EditionKind.SPECIAL, id="unknown-suffix-longer"),
            # 蓝光 / 数量限定: 与普通版一样长, 包装.
            pytest.param(
                _p("sone852bod", 130, "bod", service="mono"),
                [_p("sone852", 130, service="mono")],
                EditionKind.PACKAGING,
                id="bod",
            ),
            pytest.param(
                _p("sgki010tk", 115, "tk", service="mono"),
                [_p("sgki010", 115, service="mono")],
                EditionKind.PACKAGING,
                id="tk",
            ),
            # 差在 3 分内仍算包装; 超出 max(3 分, 3%) 才算特典.
            pytest.param(_p("x00003ab", 122, "ab"), [_p("x00003", 120)], EditionKind.PACKAGING, id="within-3-min"),
            pytest.param(_p("x00003v", 125, "v"), [_p("x00003", 120)], EditionKind.SPECIAL, id="beyond-tolerance"),
            # 没有标题标记、后缀也不是 v / ex / sp 的商品, 门槛提到 max(3 分, 10%): 长 5 分 (4%) 仍是包装, 长 15 分才是特典版.
            pytest.param(
                _p("x00003ab", 125, "ab"), [_p("x00003", 120)], EditionKind.PACKAGING, id="weak-suffix-4-percent"
            ),
            pytest.param(
                _p("x00003ab", 135, "ab"), [_p("x00003", 120)], EditionKind.SPECIAL, id="weak-suffix-12-percent"
            ),
            pytest.param(
                _p("x00003ab", 125, "ab", title="【特典版】作品"),
                [_p("x00003", 120)],
                EditionKind.SPECIAL,
                id="weak-suffix-marker",
            ),
            # 分割版: 比普通版短 (SGKI-010 的 a / b / c 为 29 / 39 / 49 分, 普通版 117 分).
            pytest.param(_p("1sgki00010a", 29, "a"), [_p("1sgki00010", 117)], EditionKind.SPLIT, id="split-a"),
            pytest.param(_p("1sgki00010c", 49, "c"), [_p("1sgki00010", 117)], EditionKind.SPLIT, id="split-c"),
            # 重制版: 标题带リマスター, 内容相同.
            pytest.param(
                _p("x00004ai", 120, "ai", title="【AIリマスター版】作品"),
                [_p("x00004", 120)],
                EditionKind.REMASTER,
                id="remaster",
            ),
            # 没有普通版片长可比: v / ex / sp 按特典候选, 其余按包装 (不换版).
            pytest.param(_p("x00005v", 100, "v"), [], EditionKind.SPECIAL, id="no-ref-v"),
            pytest.param(_p("x00005sp", None, "sp"), [_p("x00005", None)], EditionKind.SPECIAL, id="no-runtime-sp"),
            pytest.param(_p("x00005bod", 100, "bod"), [], EditionKind.PACKAGING, id="no-ref-other"),
            # 另起番号的特典版 (B 类): 靠标题标记.
            pytest.param(
                EditionProduct(product_id="cawb00078", same_number=False, runtime=176, title="【特典版】新人デビュー"),
                [_p("cawb00077", 146)],
                EditionKind.SPECIAL,
                id="other-number-marker",
            ),
        ],
    )
    def test_kind(self, product: EditionProduct, standards: list[EditionProduct], expected: EditionKind) -> None:
        assert classify(product, standards) is expected

    def test_reference_prefers_same_service(self) -> None:
        """配信与实体的普通版片长不同 (149 / 145): 实体特典版 (160) 与实体普通版比, 配信特典版 (164) 与配信普通版比."""
        standards = [_p("d", 140), _p("m", 158, service="mono")]
        # 与配信普通版 (140) 比是 +20 -> 特典; 若误与实体普通版 (158) 比只差 2 分 -> 包装.
        assert classify(_p("dv", 160, "v"), standards) is EditionKind.SPECIAL


class TestPickByDuration:
    @pytest.mark.parametrize(
        ("standards", "editions", "minutes", "expected"),
        [
            # SDDE-733: 文件 164 分 = 配信特典版; 160 分 = 实体特典版 (两个都比普通版 149 / 145 长出一大截, 且贴合特典版而不是普通版).
            pytest.param(_SDDE_STANDARDS, _SDDE_SPECIALS, 164, ("1sdde00733v", EditionKind.SPECIAL), id="sdde733-164"),
            pytest.param(
                _SDDE_STANDARDS, _SDDE_SPECIALS, 163.6, ("1sdde00733v", EditionKind.SPECIAL), id="sdde733-163.6"
            ),
            pytest.param(_SDDE_STANDARDS, _SDDE_SPECIALS, 160, ("1sdde733v", EditionKind.SPECIAL), id="sdde733-160"),
            # 文件与普通版吻合: 选普通版 (配信优先), 不换特典.
            pytest.param(_SDDE_STANDARDS, _SDDE_SPECIALS, 149, ("1sdde00733", EditionKind.STANDARD), id="sdde733-149"),
            pytest.param(
                _SDDE_STANDARDS,
                _SDDE_SPECIALS,
                145,
                ("1sdde733", EditionKind.STANDARD),  # (fork) 最接近优先: 实体 145 差 0, 配信 149 差 4
                id="sdde733-145-both-standards",
            ),
            # FSDSS-887: 有 180 分的 SP 版, 文件 133 分 = 普通版, 不换.
            pytest.param(
                [_p("1fsdss00887", 133), _p("1fsdss887", 130, service="mono")],
                [_p("1fsdss887sp", 180, "sp", service="mono"), _p("1fsdss887sptk", 180, "sptk", service="mono")],
                133,
                ("1fsdss00887", EditionKind.STANDARD),
                id="fsdss887-standard",
            ),
            # 文件 180 分: sp 与带赠品的 sptk 并列, 取较短的后缀 (同一版次).
            pytest.param(
                [_p("1fsdss00887", 133), _p("1fsdss887", 130, service="mono")],
                [_p("1fsdss887sp", 180, "sp", service="mono"), _p("1fsdss887sptk", 180, "sptk", service="mono")],
                180,
                ("1fsdss887sp", EditionKind.SPECIAL),
                id="fsdss887-sp",
            ),
            # SGKI-010: a / b / c 分割版, 文件 117 分 = 普通版, 不换; 文件 49 分 = c 段.
            pytest.param(
                [_p("1sgki00010", 117)],
                [_p("1sgki00010a", 29, "a"), _p("1sgki00010b", 39, "b"), _p("1sgki00010c", 49, "c")],
                117,
                ("1sgki00010", EditionKind.STANDARD),
                id="sgki010-standard",
            ),
            pytest.param(
                [_p("1sgki00010", 117)],
                [_p("1sgki00010a", 29, "a"), _p("1sgki00010b", 39, "b"), _p("1sgki00010c", 49, "c")],
                49,
                ("1sgki00010c", EditionKind.SPLIT),
                id="sgki010-c",
            ),
            # SONE-852: 蓝光 bod 与普通版一样长, 文件吻合普通版, 不换; 文件对不上任何一个也不去选 bod.
            pytest.param(
                [_p("sone00852", 135), _p("sone852", 130, service="mono")],
                [_p("sone852bod", 130, "bod", service="mono")],
                135,
                ("sone00852", EditionKind.STANDARD),
                id="sone852-standard",
            ),
            pytest.param(
                [_p("sone00852", 135), _p("sone852", 130, service="mono")],
                [_p("sone852bod", 130, "bod", service="mono")],
                300,
                None,
                id="sone852-no-match",
            ),
            # ex 类 (+10 分): 文件 70 分对普通版 60 分 (容差 6 分) 不吻合, 选 ex.
            pytest.param(
                [_p("x00002", 60)], [_p("x00002ex", 70, "ex")], 70, ("x00002ex", EditionKind.SPECIAL), id="ex-plus-10"
            ),
            # 多个不同版次同时贴合 (v 与 ex 差 2 分): 分不出是哪一个, 不换.
            pytest.param(
                [_p("x00009", 60)],
                [_p("x00009v", 100, "v"), _p("x00009ex", 102, "ex")],
                101,
                None,
                id="two-editions-tight",
            ),
            # 分割版 a / b / c 片长相近 (30 / 31 / 32 分, 文件 31): 都贴合但不是同一版次, 不乱选.
            pytest.param(
                [_p("1sgki00011", 117)],
                [_p("1sgki00011a", 30, "a"), _p("1sgki00011b", 31, "b"), _p("1sgki00011c", 32, "c")],
                31,
                None,
                id="split-parts-close",
            ),
            # 普通版在用户容差内但不贴合 (文件 160 对普通版 149, 差 11 分): 没有贴合的特典版时回落到普通版.
            pytest.param(
                [_p("x00010", 149)], [], 160, ("x00010", EditionKind.STANDARD), id="fallback-standard-in-tolerance"
            ),
            # 回落: 没有贴合的, 容差内只有一个特典版次 (文件 168 对特典版 160, 差 8 分 > 3 分且 > 3%) -> 选它.
            pytest.param(
                [_p("x00011", 120)],
                [_p("x00011v", 160, "v")],
                168,
                ("x00011v", EditionKind.SPECIAL),
                id="fallback-single-edition",
            ),
            # 回落时容差内有多个不同版次: 不换.
            pytest.param(
                [_p("x00012", 100)],
                [_p("x00012v", 160, "v"), _p("x00012ex", 172, "ex")],
                166,
                None,
                id="fallback-two-editions",
            ),
            # 并列的候选后缀互不相干 (v 与 ex 同片长): 分不出, 不选.
            pytest.param(
                [_p("x00006", 60)], [_p("x00006v", 100, "v"), _p("x00006ex", 100, "ex")], 100, None, id="ambiguous"
            ),
            # 只有 ex 贴合 (v 差 4 分 > 3 分的窗口, ex 差 0): 选 ex. 是「唯一贴合」, 不是「最接近」.
            pytest.param(
                [_p("x00007", 60)],
                [_p("x00007v", 100, "v"), _p("x00007ex", 104, "ex")],
                104,
                ("x00007ex", EditionKind.SPECIAL),
                id="closest",
            ),
            # 另起番号的特典版 (B 类).
            pytest.param(
                [_p("cawb00077", 146), _p("cawb077", 150, service="mono")],
                [
                    EditionProduct(
                        product_id="cawb00078", same_number=False, service="digital", runtime=176, title="【特典版】A"
                    ),
                    EditionProduct(
                        product_id="cawb078", same_number=False, service="mono", runtime=180, title="【特典版】A"
                    ),
                ],
                176,
                ("cawb00078", EditionKind.SPECIAL),
                id="other-number",
            ),
            # 普通 120 / 特典 125 的文件 123.7: 两版只差 5 分 (<= 2 x 窗口 3.75), 分不开; 特典版更近 2.4 分 (>= 1 分), 选特典版 (fork: 最接近优先).
            pytest.param(
                [_p("x00020", 120)],
                [_p("x00020v", 125, "v")],
                123.7,
                ("x00020v", EditionKind.SPECIAL),
                id="indistinguishable-but-clearly-closer",
            ),
            # 两版刚好能分开 (差 > 2 x 窗口): 特典版贴合就选特典版. 130 与 120 差 10 分 > 2 x max(3, 3.9) = 7.8.
            pytest.param(
                [_p("x00021", 120)],
                [_p("x00021v", 130, "v")],
                129,
                ("x00021v", EditionKind.SPECIAL),
                id="distinguishable-picks-the-special",
            ),
            # (fork) M7: 容差内最接近的最优先. 同一档口径里普通版与特典版都吻合时, 谁的片长更接近文件选谁.
            # 普通 100 / 特典 120, 文件 118: 特典版 (差 2) 比普通版 (差 18, 不在紧窗口) 近, 选特典版.
            pytest.param(
                [_p("x00030", 100)],
                [_p("x00030v", 120, "v")],
                118,
                ("x00030v", EditionKind.SPECIAL),
                id="closest-special",
            ),
            # 容差档 (都不贴合): 普通 100 / 特典 112, 文件 108 (用户容差 10.8): 特典差 4, 普通差 8 -> 特典更近.
            pytest.param(
                [_p("x00031", 100)],
                [_p("x00031v", 112, "v")],
                108,
                ("x00031v", EditionKind.SPECIAL),
                id="tolerance-closer-special",
            ),
            # 容差档反过来: 文件 103, 普通差 3 (贴合), 特典差 9 -> 普通版.
            pytest.param(
                [_p("x00032", 100)],
                [_p("x00032v", 112, "v")],
                103,
                ("x00032", EditionKind.STANDARD),
                id="closer-standard",
            ),
            # 配信不再压过更接近: 配信普通 149 / 实体普通 145, 文件 145 -> 实体普通版.
            pytest.param(
                [_p("d00033", 149), _p("m00033", 145, service="mono")],
                [],
                145,
                ("m00033", EditionKind.STANDARD),
                id="closer-mono-beats-digital",
            ),
            # 差距相同: 实体版先于配信版 (同一版次).
            pytest.param(
                [_p("d00034", 148), _p("m00034", 152, service="mono")],
                [],
                150,
                ("m00034", EditionKind.STANDARD),
                id="tie-prefers-mono",
            ),
            # 差距相同且是不同版次 (普通 100 / 特典 120, 文件 110, 可分开): 分不出, 不换.
            pytest.param([_p("x00035", 100)], [_p("x00035v", 120, "v")], 110, None, id="tie-different-editions"),
            # 分不开的一对 (普通 120 / 特典 125) 都贴合, 文件 122.8 (普通差 2.8, 特典差 2.2, 相差 36 秒 < 1 分): 不换, 保持普通版.
            pytest.param(
                [_p("x00036", 120)],
                [_p("x00036v", 125, "v")],
                122.8,
                ("x00036", EditionKind.STANDARD),
                id="indistinguishable-within-1min",
            ),
            # 同一对, 文件 124.4 (普通差 4.4 不贴合, 特典差 0.6): 相差 3.8 分 >= 1 分, 特典版更近.
            pytest.param(
                [_p("x00037", 120)],
                [_p("x00037v", 125, "v")],
                124.4,
                ("x00037v", EditionKind.SPECIAL),
                id="indistinguishable-far-margin",
            ),
            # 普通版没有片长 / 没有任何吻合.
            pytest.param([_p("x00008", None)], [], 100, None, id="no-runtime"),
            pytest.param([], [], 100, None, id="empty"),
        ],
    )
    def test_pick(
        self,
        standards: list[EditionProduct],
        editions: list[EditionProduct],
        minutes: float,
        expected: tuple[str, EditionKind] | None,
    ) -> None:
        pick = pick_by_duration(standards, editions, _file(minutes))
        assert (None if pick is None else (pick.product.product_id, pick.kind)) == expected

    @pytest.mark.parametrize(
        ("runtime", "file_seconds", "expected"),
        [
            (100, 100 * 60 + 180, True),  # 差 3:00 恰好在 max(3 分, 3%) = 3 分 内
            (100, 100 * 60 + 181, False),  # 差 3:01 超出
            (100, 100 * 60 - 180, True),
            (100, 100 * 60 - 181, False),
            (200, 200 * 60 + 360, True),  # 3% x 200 = 6 分: 差 6:00 在窗口内
            (200, 200 * 60 + 361, False),
            (None, 6000, False),  # 没有标称片长 / 非正数: 不贴合
            (0, 0, False),
            (-5, 60, False),
        ],
    )
    def test_tight_runtime_boundaries(self, runtime: float | None, file_seconds: float, expected: bool) -> None:
        fd = FileDuration(file_seconds, tolerance_percent=10.0, tolerance_minutes=5.0)
        assert tight_runtime(runtime, fd) is expected

    def test_edition_ref_prefers_given_dvd_id(self) -> None:
        pick = pick_by_duration(_SDDE_STANDARDS, _SDDE_SPECIALS, _file(164))
        assert pick is not None
        ref = edition_ref(pick, dvd_id="SDDE-733-V")
        assert ref == EditionRef(
            kind=EditionKind.SPECIAL,
            product_id="1sdde00733v",
            dvd_id="SDDE-733-V",
            runtime=164,
            basis=EditionBasis.FILE_DURATION,
        )


class TestMarkers:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("SDDE-733-V.mp4", "SDDE-733-V"),
            ("sdde-733-v.mp4", "sdde-733-v"),
            ("[SOD] STARS-859V 字幕.mkv", "STARS-859V"),
            ("FSDSS-887-SP.mp4", "FSDSS-887-SP"),
            ("【SP特典版】サンプル", "SP特典"),
            ("ＳＰ特典付き", "SP特典"),
            ("作品名 特典映像収録", "特典映像"),
            ("未公開映像あり", "未公開映像"),
            # 不是特典标记.
            ("ABP-576 ○○○3＋未公開映像DVD付き", None),  # 随盘附赠的另一张盘是包装 (B10 C3)
            ("作品名 特典DVD付き", None),
            ("作品名 特典ディスク", None),
            ("作品名 特典映像DVD付き", None),
            ("SDDE-733.mp4", None),
            ("SDDE-733-C.mp4", None),
            ("SDDE-733VR.mp4", None),
            ("SDDE-733-VR.mp4", None),
            ("FANZA限定 特典付き", None),
            ("EBWH-066 完全ノーカットスペシャル", None),
            ("", None),
            (None, None),
        ],
    )
    def test_special_marker(self, text: str | None, expected: str | None) -> None:
        assert special_marker(text) == expected

    def test_special_title(self) -> None:
        assert special_title("【特典版】新人") is True
        assert special_title("新人デビュー") is False

    @pytest.mark.parametrize(
        ("number", "cid", "expected"),
        [
            ("SDDE-733", "1sdde00733", ""),
            ("SDDE-733", "1sdde00733v", "v"),
            ("SDDE-733", "1sdde733sptk", "sptk"),
            ("SDDE-733", "sdde733", ""),
            ("MLDE-013", "mlde00013", ""),
            ("ABC-1005", "abc01005", ""),
            ("SDDE-733", "h_068sdde00733", ""),
            # 别的号 / 别的前缀.
            ("SDDE-733", "sdde7330", None),
            ("SDDE-73", "sdde733", None),
            ("SDDE-733", "xsdde00733", None),
            ("SDDE-733", "sdde00734", None),
            ("123", "sdde733", None),
        ],
    )
    def test_cid_suffix(self, number: str, cid: str, expected: str | None) -> None:
        assert cid_suffix(number, cid) == expected

    @pytest.mark.parametrize(
        ("number", "dvd_id", "expected"),
        [
            ("SDDE-733", "SDDE-733", ""),
            ("SDDE-733", "SDDE-733-V", "v"),
            ("SDDE-733", "STARS-859", None),
            ("SDDE-733", None, None),
            ("SDDE-733", "SDDE-7330", None),
        ],
    )
    def test_dvd_id_suffix(self, number: str, dvd_id: str | None, expected: str | None) -> None:
        assert dvd_id_suffix(number, dvd_id) == expected

    @pytest.mark.parametrize(
        ("cid", "expected"),
        [
            ("1sdde00733v", True),
            ("ssis00497ex", True),
            ("fsdss887sp", True),
            ("1sdde00733", False),
            ("sone852bod", False),
            ("x", False),
        ],
    )
    def test_has_special_suffix(self, cid: str, expected: bool) -> None:
        assert has_special_suffix(cid) is expected


class TestEditionRows:
    def test_bounds_and_keys(self) -> None:
        assert dvd_id_bounds("SDDE-733") == [("SDDE-733", "SDDE-734")]
        # 补零写法给两组 (三位补零与原样).
        assert dvd_id_bounds("MLDE-013") == [("MLDE-013", "MLDE-014")]
        assert dvd_id_bounds("ZSND-01") == [("ZSND-001", "ZSND-002"), ("ZSND-01", "ZSND-02")]
        assert dvd_id_bounds("123") == []

    def test_candidate_keys_follow_the_index_expression(self) -> None:
        keys = candidate_keys("SDDE-733", [{"content_id": "1sdde733"}, {"content_id": "1sdde733v"}])
        assert strip_zeros("1sdde00733v") in keys
        assert strip_zeros("sdde00733") in keys
        assert strip_zeros("1sdde00733ex") in keys
        assert strip_zeros("1sdde00733sp") in keys
        assert candidate_keys("123", []) == []
        # 厂商代码取自已找到的商品.
        assert strip_zeros("h_068abc00001") in candidate_keys("ABC-001", [{"content_id": "h_068abc001"}])

    @pytest.mark.parametrize(
        ("title", "core"),
        [
            ("【特典版】kawaii*20周年 特級新人 今井なつめ20歳 AVデビュー", "kawaii*20周"),
            ("作品名（特典映像付き）", "作品名"),
            (None, ""),
        ],
    )
    def test_title_core(self, title: str | None, core: str) -> None:
        assert title_core(title) == core

    def test_other_number_specials(self) -> None:
        reference = {"content_id": "cawb00077", "title_ja": "kawaii*20周年 特級新人 今井なつめ20歳 AVデビュー"}
        rows: list[dict[str, Any]] = [
            {"content_id": "cawb00078", "title_ja": "【特典版】kawaii*20周年 特級新人 今井なつめ20歳 AVデビュー"},
            {"content_id": "cawb00079", "title_ja": "kawaii*20周年 特級新人 今井なつめ20歳 AVデビュー"},  # 无特典标记
            {"content_id": "cawb00080", "title_ja": "【特典版】別の作品のタイトルがここに入る"},  # 标题核心不同
            {
                "content_id": "cawb00077v",
                "title_ja": "【特典版】kawaii*20周年 特級新人 今井なつめ20歳 AVデビュー",
            },  # 同号, 不归这里
        ]
        confirmed, evidence = other_number_specials(reference, rows, "CAWB-077")
        # 没有演员 / 片长数据时只作证据.
        assert confirmed == [] and [r["content_id"] for r in evidence] == ["cawb00078"]
        reference = {**reference, "runtime_mins": 146}
        rows[0] = {**rows[0], "runtime_mins": 176}
        cast = {"cawb00077": frozenset({1, 2}), "cawb00078": frozenset({2, 3})}
        confirmed, evidence = other_number_specials(reference, rows, "CAWB-077", cast=cast)
        assert [r["content_id"] for r in confirmed] == ["cawb00078"] and evidence == []
        assert other_number_specials(reference, rows, "CAWB-077", known=["cawb00078"], cast=cast) == ([], [])
        # 参照标题太短: 不认.
        assert other_number_specials({"title_ja": "短い"}, rows, "CAWB-077") == ([], [])

    def test_to_product(self) -> None:
        digital = to_product(
            "SDDE-733",
            {
                "content_id": "1sdde00733v",
                "service_code": "digital",
                "dvd_id": None,
                "runtime_mins": 164,
                "release_date": date(2024, 8, 6),
                "title_ja": "【SP特典版】",
            },
        )
        assert (digital.suffix, digital.same_number, digital.is_standard, digital.service, digital.runtime) == (
            "v",
            True,
            False,
            "digital",
            164,
        )
        # cid 不规整但品番对得上的老片按品番取后缀.
        odd = to_product("ABC-001", {"content_id": "n_617db0242", "service_code": "mono", "dvd_id": "ABC-001"})
        assert (odd.same_number, odd.suffix) == (True, "")
        # 都对不上: 另起番号的商品.
        other = to_product("CAWB-077", {"content_id": "cawb00078", "dvd_id": None})
        assert (other.same_number, other.is_standard) == (False, False)

    def test_sorted_rows_is_deterministic(self) -> None:
        rows = [
            {"content_id": "b", "service_code": "mono", "release_date": date(2024, 9, 12)},
            {"content_id": "a", "service_code": "digital", "release_date": date(2024, 8, 6)},
            {"content_id": "c", "service_code": "mono", "release_date": None},
        ]
        assert [r["content_id"] for r in sorted_rows(rows)] == ["a", "b", "c"]


def test_edition_is_kept_in_the_source_snapshot() -> None:
    """版次随来源快照进 ``raw`` (``model_dump``), 重读 (``model_validate``) 原样还原; 旧快照没有该键时为 None."""
    ref = EditionRef(kind=EditionKind.SPECIAL, product_id="1sdde00733v", dvd_id="SDDE-733-V", runtime=164)
    meta = MediaMetadata(number="SDDE-733", title="【SP特典版】", runtime=164, edition=ref)
    dumped = meta.model_dump()
    assert dumped["edition"]["kind"] == "special"
    assert MediaMetadata.model_validate(dumped).edition == ref
    legacy = {key: value for key, value in dumped.items() if key != "edition"}
    assert MediaMetadata.model_validate(legacy).edition is None


@pytest.mark.parametrize(
    ("url", "number"),
    [
        ("https://pics.dmm.co.jp/mono/movie/adult/1stars813/1stars813pl.jpg", "STARS-813"),
        ("https://pics.dmm.co.jp/digital/video/1dt-vdd174/1DT-VDD174.jpg", "VDD-174"),
        ("https://pics.dmm.co.jp/digital/video/h_491fsbk00006/h_491fsbk00006pl.jpg", "FSBK-006"),
        ("https://x.example/cover/SSIS_123.jpg", "ssis123"),
        ("https://pics.dmm.co.jp/digital/video/1sdde00733/1sdde00733pl.jpg", "SDDE-733"),  # 普通版大图
        ("https://pics.dmm.co.jp/digital/video/1sdde00733/1sdde00733ps.jpg", "SDDE-733"),
        ("https://x.example/cover/abp-123.jpg", "ABP-123"),
    ],
)
def test_url_names_number_hits(url: str, number: str) -> None:
    assert url_names_number(url, number)


@pytest.mark.parametrize(
    ("url", "number"),
    [
        ("https://pics.dmm.co.jp/mono/movie/adult/1stars8130/1stars8130pl.jpg", "STARS-813"),  # 813 vs 8130
        ("https://pics.dmm.co.jp/mono/movie/adult/1stars814/1stars814pl.jpg", "STARS-813"),  # 同前缀不同号
        ("https://pics.dmm.co.jp/mono/movie/adult/1ssis123/1ssis123pl.jpg", "SIS-123"),  # 前缀被字母包住
        ("https://stars813.example.com/cover/abc.jpg", "STARS-813"),  # 域名不算
        ("https://x.example/cover/a.jpg?id=stars813", "STARS-813"),  # 查询串不算
        ("https://x.example/cover/a.jpg", "no-digits"),
        ("https://x.example/cover/a.jpg", "12345"),
        ("https://pics.dmm.co.jp/digital/video/1sdde00733v/1sdde00733vpl.jpg", "SDDE-733"),  # 特典版 (v) 的图
        ("https://pics.dmm.co.jp/digital/video/1sdde00733ex/1sdde00733expl.jpg", "SDDE-733"),  # ex 版
        ("https://x.example/cover/sdde733sp.jpg", "SDDE-733"),  # sp 版
        ("https://x.example/cover/abp-123-4.jpg", "ABP-123"),  # 剧照序号
        ("https://x.example/cover/abp123_2.jpg", "ABP-123"),
        ("https://x.example/cover/ssis00123jp-1.jpg?v=2", "SSIS-123"),  # 样张序号
    ],
)
def test_url_names_number_misses(url: str, number: str) -> None:
    assert not url_names_number(url, number)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("AIリマスター（SODクリエイト）", True),
        ("ＡＩリマスター（ながえスタイル）", True),
        ("リマスター版", True),
        ("再編集", True),
        ("4Kリマスター(ナチュラルハイ)", True),
        ("人間○○", False),
        ("リマスター姫", False),
        ("超高級（秘）ケツ社交クラブ", False),
        ("", False),
        (None, False),
    ],
)
def test_is_edition_label_series(name: str | None, expected: bool) -> None:
    from amane.crawlers.editions import is_edition_label_series

    assert is_edition_label_series(name) is expected


def test_bonus_disc_title_is_not_a_special_edition() -> None:
    """ABP-576: 「…3＋未公開映像DVD付き」是随盘附赠的另一张盘, 本编不变; 标记去掉后标题与普通版一致."""
    assert not special_title("タイトル3＋未公開映像DVD付き")
    assert strip_markers("タイトル3＋未公開映像DVD付き") == strip_markers("タイトル3")
    assert strip_edition_markers("タイトル3＋未公開映像DVD付き") == "タイトル3"
    assert special_title("タイトル 未公開映像収録")
    product = EditionProduct("abp576", suffix="x", same_number=False, title="タイトル3＋未公開映像DVD付き")
    assert classify(product, []) is EditionKind.PACKAGING


@pytest.mark.parametrize(
    ("title", "kind"),
    [
        # MGS 加长版的「おまけ映像」是另剪进去的内容: 特典版
        ("タイトル【MGSだけのおまけ映像付き+15分】", EditionKind.SPECIAL),
        # 【FANZA限定】【数量限定】是附实物赠品的包装版, 本编不变
        ("【FANZA限定】タイトル 特典DVD付き", EditionKind.PACKAGING),
        ("【数量限定】タイトル", EditionKind.PACKAGING),
        ("【DMM限定】タイトル", EditionKind.PACKAGING),
        ("タイトル", None),
        (None, None),
    ],
)
def test_marker_kind_for_store_markers(title: str | None, kind: EditionKind | None) -> None:
    assert marker_kind(title) is kind
