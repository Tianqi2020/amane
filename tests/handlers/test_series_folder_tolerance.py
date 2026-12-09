"""系列文件夹校验容错: 比对键相等, 或文件夹名经别名规则解析后等于当前值, 都算一致."""

from pathlib import Path

import pytest

from amane.db.facet_rules import RuleEntry, RulesByKind
from amane.db.models import FacetKind, FacetRuleAction, Metadata
from amane.db.repository import Repository
from amane.handlers.series_folder import current_mismatched_folder, mismatched_folder

ROOT = Path("/lib")


def _video(folder: str) -> Path:
    return ROOT / folder / "ABC-123" / "ABC-123.mp4"


def _alias(kind: FacetKind, source: str, target: str) -> RulesByKind:
    return {kind: {source: RuleEntry(action=FacetRuleAction.ALIAS, target_name=target)}}


@pytest.mark.parametrize(
    ("folder", "series", "studio", "rules", "expected"),
    [
        pytest.param("SWITCH(SWITCH)", "SWITCH（SWITCH）", None, None, None, id="全半角括号"),
        pytest.param("S1 NO.1 STYLE", "S1 NO1 STYLE", None, None, None, id="点号与空白"),
        pytest.param("AVS collector’s", "AVSCollector's", None, None, None, id="撇号与空白"),
        pytest.param("Foo-Bar", "foo bar", None, None, None, id="连字符与大小写"),
        pytest.param("ワンズファクトリ", "ワンズファクトリー", None, None, "ワンズファクトリ", id="长音不同仍不一致"),
        pytest.param("Other", "Series", "Studio", None, "Other", id="本来就不一致"),
        pytest.param(
            "旧系列", "新系列", None, _alias(FacetKind.SERIES, "旧系列", "新系列"), None, id="别名规则指向当前系列"
        ),
        pytest.param(
            "旧片商", "系列", "新片商", _alias(FacetKind.STUDIO, "旧片商", "新片商"), None, id="别名规则指向当前片商"
        ),
        pytest.param(
            "旧系列", "别的系列", None, _alias(FacetKind.SERIES, "旧系列", "新系列"), "旧系列", id="别名目标不是当前值"
        ),
        pytest.param("旧系列", "新系列", None, {}, "旧系列", id="无规则"),
        pytest.param(
            "旧系列",
            "新系列",
            None,
            {FacetKind.SERIES: {"旧系列": RuleEntry(action=FacetRuleAction.BLOCK)}},
            "旧系列",
            id="block 规则不算一致",
        ),
    ],
)
def test_mismatched_folder_tolerance(
    folder: str, series: str, studio: str | None, rules: RulesByKind | None, expected: str | None
) -> None:
    metadata = Metadata(number="ABC-123", series=series, studio=studio)
    assert mismatched_folder(_video(folder), metadata, ROOT, rules) == expected


@pytest.mark.asyncio(loop_scope="function")
async def test_current_mismatched_folder_reads_rules(repo: Repository, tmp_path: Path) -> None:
    """规则从库里按文件夹名读出: 合并掉的旧系列名仍算一致."""
    first = await repo.upsert_metadata("ABC-123", series="旧系列")
    assert first.id is not None
    items, _ = await repo.list_facets(FacetKind.SERIES, search="旧系列")
    target = await repo.upsert_metadata("ABC-124", series="新系列")
    target_items, _ = await repo.list_facets(FacetKind.SERIES, search="新系列")
    await repo.merge_facets(FacetKind.SERIES, target_items[0].id, [items[0].id])
    metadata = await repo.get_metadata(first.id)
    assert metadata is not None and metadata.series == "新系列" and target.series == "新系列"
    video = tmp_path / "旧系列" / "ABC-123" / "ABC-123.mp4"
    assert await current_mismatched_folder(repo, video, metadata, tmp_path) is None
    other = tmp_path / "完全不同" / "ABC-123" / "ABC-123.mp4"
    assert await current_mismatched_folder(repo, other, metadata, tmp_path) == "完全不同"
