"""分类重名待审重审: 通配写法 (○○) 对上多个完整写法的旧整组待审撤回, 仍整组成立的保持."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings
from amane.db.models import FacetDedupSource, FacetKind
from amane.db.repo_types import FacetGroupDraft
from amane.reviews.rejudge.protocol import RejudgeKind, RejudgeOutcome

from .helpers import outcome_of, preview

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio


async def _row(repo: Repository, names: list[str], canonical: str) -> int:
    from amane.db.models import Series

    async with repo._write_session() as session:
        session.add_all([Series(name=n) for n in names])
        await session.commit()
    row = await repo.add_pending_facet_dedup(
        FacetGroupDraft(
            kind=FacetKind.SERIES,
            names=names,
            suggested_canonical=canonical,
            reason="打码写法与已有的完整写法对得上 (没打码的字都相同), 需要人工确认",
            source=FacetDedupSource.UNMASK,
        )
    )
    assert row is not None and row.id is not None
    return row.id


async def test_wildcard_group_with_two_full_names_is_withdrawn(repo: Repository) -> None:
    row = await _row(
        repo,
        ["デカ尻人妻の固定ディルド当てゲーム", "デカ尻CAの固定ディルド当てゲーム", "デカ尻○○の固定ディルド当てゲーム"],
        "デカ尻人妻の固定ディルド当てゲーム",
    )
    p = await preview(repo, RejudgeKind.FACET_DEDUP, HotSettings())
    assert outcome_of(p, row) is RejudgeOutcome.WITHDRAW
    assert "多种意思" in p.samples["withdraw"][0].reason


async def test_wildcard_pair_with_one_full_name_is_kept(repo: Repository) -> None:
    row = await _row(repo, ["町内キャンプNTR", "○○キャンプNTR"], "町内キャンプNTR")
    p = await preview(repo, RejudgeKind.FACET_DEDUP, HotSettings())
    assert outcome_of(p, row) is RejudgeOutcome.KEEP


async def test_harmonized_pair_is_auto_merged_per_current_rules(repo: Repository) -> None:
    """和谐打码 (●) 只对上一个完整写法、没打码的字逐字相同: 现行规则自动合并 (系列重审给 AUTO)."""
    row = await _row(
        repo,
        ["彼女のお姉さんは巨乳と中出しOKで僕を誘惑", "彼女の●●さんは巨乳と中出しOKで僕を誘惑"],
        "彼女のお姉さんは巨乳と中出しOKで僕を誘惑",
    )
    p = await preview(repo, RejudgeKind.FACET_DEDUP, HotSettings())
    assert outcome_of(p, row) is RejudgeOutcome.AUTO


async def test_harmonized_pair_kept_when_auto_merge_is_off(repo: Repository) -> None:
    """现行规则本可自动合并, 但「自动合并」设置关着: 与查重同口径, 不判 AUTO."""
    from amane.config import FacetDedupConfig

    row = await _row(
        repo,
        ["彼女のお姉さんは巨乳と中出しOKで僕を誘惑", "彼女の●●さんは巨乳と中出しOKで僕を誘惑"],
        "彼女のお姉さんは巨乳と中出しOKで僕を誘惑",
    )
    hot = HotSettings()
    hot.facet_dedup = FacetDedupConfig(auto_merge=False)
    p = await preview(repo, RejudgeKind.FACET_DEDUP, hot)
    assert outcome_of(p, row) is RejudgeOutcome.KEEP


async def test_placeholder_pair_with_other_film_title_is_kept(repo: Repository) -> None:
    """占位符 (○○) 打码写法下的片名对不上完整写法那一段: 不自动合并 (循环证据不放行)."""
    from amane.db.models import Metadata

    row = await _row(repo, ["町内キャンプNTR", "○○キャンプNTR"], "町内キャンプNTR")
    async with repo._write_session() as session:
        session.add(
            Metadata(
                number="JUL-143",
                title="同窓会キャンプNTR",
                series="○○キャンプNTR",
                raw={"dmm": {"series": "○○キャンプNTR", "series_id": "9"}},
            )
        )
        session.add(
            Metadata(
                number="B-1",
                title="t",
                series="町内キャンプNTR",
                raw={"dmm": {"series": "町内キャンプNTR", "series_id": "9"}},
            )
        )
        await session.commit()
    p = await preview(repo, RejudgeKind.FACET_DEDUP, HotSettings())
    assert outcome_of(p, row) is RejudgeOutcome.KEEP
