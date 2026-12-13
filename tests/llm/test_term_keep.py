"""译文残留假名的判定 (``llm/term_keep``): 合法保留的专有名词 vs. 漏译; 已确认保留的词落盘."""

from __future__ import annotations

from pathlib import Path

import pytest

from amane.llm.cache import TranslationCache
from amane.llm.term_keep import judge_residue, kana_residue


@pytest.mark.parametrize(
    ("translated", "source", "kept", "failed"),
    [
        # 括号里的节目名 / 片假名造词: 保留
        (
            "喉性交人偶（イラマリオネット）。她娇小的身体被彻底支配，在这场没有退路的调教里一步步失去了抵抗的力气。",
            "喉イラマ人形（イラマリオネット）。小柄な身体",
            ["イラマリオネット"],
            [],
        ),
        (
            "他在深夜的综艺节目「ウルトラスーパーショー」中出场，和嘉宾一起挑战了各种离奇的企划。",
            "番組「ウルトラスーパーショー」に出演。",
            ["ウルトラスーパーショー"],
            [],
        ),
        # 短的平假名名号 (原作者笔名、工作室名): 保留
        ("原作:雨あられ初AV实写化" + "。" * 0, "原作:雨あられ初AV実写化", ["あられ"], []),
        ("STUDIOふあんが赠送的人气系列" + "。" * 0, "STUDIOふあんが贈る人気シリーズ", ["ふあんが"], []),
        # 片假名造词两端夹着的单个助词不算词的一部分
        (
            "【世界史上、最高のカラダ降临】一亿日元的企划，由新人女优在这个舞台上亲自出演，大家一起来看吧。",
            "【世界史上、最高のカラダ降臨】1億円の企画",
            ["カラダ"],
            [],
        ),
        # 整句漏译 (带谓语 / 成句): 失败
        ("【成人式マジックはあります】「今天我来", "【成人式マジックはあります】「今日は", [], ["マジックはあります"]),
        (
            "她说ありがとうございました然后离开了房间好吗",
            "彼女はありがとうございましたと言って出た",
            [],
            ["ありがとうございました"],
        ),
        # 残留段不是原文里完整的假名段 (模型编造 / 只译了一半): 失败
        ("她唱了マジカルナイト，大家都很高兴来到这里庆祝", "彼女はミラクルナイトを歌った", [], ["マジカルナイト"]),
        # 主体没译 (残留假名占三成以上): 全部失败, 哪怕单看是片假名造词
        ("ウルトラスーパーショー登场", "ウルトラスーパーショー登場", [], ["ウルトラスーパーショー"]),
        # 已译好的、没有残留的、分隔线、注音: 没有任何判定
        ("她在公司里工作。", "彼女は会社で働く。", [], []),
        ("结束了！！\nーーーーーーーーーー\n从小一起", "終わり！！\nーーーーーーーーーー\n", [], []),
        ("堀田真央（ほったまお）在MOODYZ出道", "堀田真央（ほったまお）がデビュー", [], []),
        ("", "", [], []),
    ],
)
def test_judge_residue(translated: str, source: str, kept: list[str], failed: list[str]) -> None:
    judgement = judge_residue(translated, source, ())
    assert (list(judgement.kept), list(judgement.failed)) == (kept, failed)


def test_judge_residue_ignores_actor_names() -> None:
    judgement = judge_residue(
        "木下ひまり主演的作品，在「ウルトラショー」登场。", "木下ひまり主演、「ウルトラショー」に登場。", ["木下ひまり"]
    )
    assert list(judgement.kept) == ["ウルトラショー"] and judgement.failed == ()
    assert kana_residue("木下ひまり主演", ["木下ひまり"]) == []


@pytest.mark.asyncio
async def test_kept_terms_persist_and_survive_clear(tmp_path: Path) -> None:
    cache = TranslationCache(tmp_path / "t.db")
    try:
        assert await cache.kept_terms() == []
        await cache.remember_kept_terms(["イラマリオネット", "あられ", "イラマリオネット"])
        await cache.remember_kept_terms(["あられ"])
        await cache.remember_kept_terms([])
        assert await cache.kept_terms() == ["イラマリオネット", "あられ"]  # 长名在前
        await cache.clear()  # 清空译文不动已确认保留的词
        assert await cache.kept_terms() == ["イラマリオネット", "あられ"]
    finally:
        await cache.close()
