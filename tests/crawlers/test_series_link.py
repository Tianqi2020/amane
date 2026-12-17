"""本地系列与 DMM 系列清单关联的名字口径: 联动作品错挂的判定."""

import pytest

from amane.crawlers.series_link import is_foreign_link, names_related


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        pytest.param("一般男女モニタリングAV", "一般男女モニタリングAV", True, id="same"),
        pytest.param("ＢＤＳＭ", "bdsm", True, id="nfkc-and-case"),
        pytest.param("BDSM", "BDSM 緊縛×拘束具×人体固定", True, id="contained"),
        pytest.param("デカ尻CAの固定ディルド当てゲーム", "デカ尻○○の固定ディルド当てゲーム", True, id="masked-variant"),
        pytest.param("町内キャンプNTR", "○○キャンプNTR", True, id="similar-variant"),
        pytest.param("マジックミラー便／MM便", "一般男女モニタリングAV", False, id="collab-work"),
        pytest.param("超高級（秘）", "AIリマスター（SODクリエイト）", False, id="unrelated"),
        pytest.param("", "A", False, id="empty"),
        pytest.param("！！", "？？", False, id="only-symbols"),
        pytest.param("AB", "ABXYZ", False, id="too-short-to-contain"),
    ],
)
def test_names_related(a: str, b: str, expected: bool) -> None:
    assert names_related(a, b) is expected


@pytest.mark.parametrize(
    ("name", "catalog", "siblings", "expected"),
    [
        pytest.param("マジックミラー便／MM便", "一般男女モニタリングAV", ["一般男女モニタリングAV"], True, id="collab"),
        pytest.param("マジックミラー便／MM便", "一般男女モニタリングAV", [], False, id="no-sibling-yet"),
        pytest.param("一般男女モニタリングAV", "一般男女モニタリングAV", ["マジックミラー便／MM便"], False, id="owner"),
        pytest.param("町内キャンプNTR", "○○キャンプNTR", ["○○キャンプNTR"], False, id="variant"),
        pytest.param("甲", "乙乙乙", ["丙丙丙", "丁丁丁"], False, id="no-owner-among-siblings"),
    ],
)
def test_is_foreign_link(name: str, catalog: str, siblings: list[str], expected: bool) -> None:
    assert is_foreign_link(name, catalog, siblings) is expected
