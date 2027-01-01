"""(fork) r18dev「現名（旧名）」: 拆名, 以及读音与署名作品按名字查时的回落. 假会话, 不连真实库."""

from contextlib import asynccontextmanager
from typing import Any

import pytest

from amane.crawlers.r18dev.readings import R18ReadingSource
from amane.crawlers.r18dev.stage_names import StageName, split_stage_names
from amane.net.errors import SourceError
from amane.performer_flag import r18 as r18_module
from amane.performer_flag.r18 import lookup_by_names
from amane.utils.name_variants import Reading

_MAO = ("三咲まお（川村みなみ）", "みさきまお（かわむらみなみ）", "Mao Misaki (Minami Kawamura)")
_YUKI = (
    "藤谷ゆうき（伊東麻未、伊東麻帆）",
    "ふじたにゆうき（いとうまみ、いとうまほ）",
    "Yuki Fujitani (Mami Ito\tMaho Ito)",
)


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        (
            _MAO,
            [("三咲まお", "みさきまお", "Mao Misaki"), ("川村みなみ", "かわむらみなみ", "Minami Kawamura")],
        ),
        (
            _YUKI,
            [
                ("藤谷ゆうき", "ふじたにゆうき", "Yuki Fujitani"),
                ("伊東麻未", "いとうまみ", "Mami Ito"),
                ("伊東麻帆", "いとうまほ", "Maho Ito"),
            ],
        ),
        # kana 没括号: 分不清是谁的读音, 谁都不给
        (("藤原ななこ（七虹）", "ふじわらななこ", None), [("藤原ななこ", None, None), ("七虹", None, None)]),
        # 读音为空; 半角括号
        (("星宮旭(自称)", "", None), [("星宮旭", None, None), ("自称", None, None)]),
        # 个数对不齐: 谁都不给
        (("甲（乙、丙）", "こう（おつ）", None), [("甲", None, None), ("乙", None, None), ("丙", None, None)]),
        # 「・」不拆
        (("甲（乙・丙）", None, None), [("甲", None, None), ("乙・丙", None, None)]),
        (("三咲まお", "みさきまお", None), []),
        (("甲（乙", None, None), []),
        (("甲（）", None, None), []),
        # 下面是数据包里的实际写法. 两段读音连写、没括号
        (("善場まみ（茉城まみ）", "ぜんばまみましろまみ", ""), [("善場まみ", None, None), ("茉城まみ", None, None)]),
        # romaji 只有旧名的 (没括号): 现名不能拿
        (
            ("前田のの（菊池ひなの）", "まえだのの（きくちひなの）", "Hinano Kikuchi"),
            [("前田のの", "まえだのの", None), ("菊池ひなの", "きくちひなの", None)],
        ),
        (
            ("碧しの（篠めぐみ）", "あおいしの（しのめぐみ）", "Megumi Shino"),
            [("碧しの", "あおいしの", None), ("篠めぐみ", "しのめぐみ", None)],
        ),
        # 源数据把现名罗马字的断点写错: 整串拼起来一样, 核对查不出
        (
            ("牧本千幸（つかもと友希）", "まきもとちゆき（つかもとゆうき）", "Yuki Makimotochi (Yuki Tsukamoto)"),
            [
                ("牧本千幸", "まきもとちゆき", "Yuki Makimotochi"),
                ("つかもと友希", "つかもとゆうき", "Yuki Tsukamoto"),
            ],
        ),
        # kana、romaji 都没括号
        (
            ("浅岡沙希（浅岡沙季）", "あさおかさき", "Kasaki Asaoka"),
            [("浅岡沙希", None, None), ("浅岡沙季", None, None)],
        ),
        # 任一段 romaji 和 kana 对不上: 这一行的读音全部不给
        (("甲（乙）", "こうの（おつの）", "Hinano Kikuchi (Otsuno)"), [("甲", None, None), ("乙", None, None)]),
        # 没法核对 (kana 对不齐所以没有): romaji 照给
        (("甲（乙）", "こうの", "Kono (Otsuno)"), [("甲", None, "Kono"), ("乙", None, "Otsuno")]),
        # 没法核对 (kana 转不出罗马字键): 两样照给
        (("甲（乙）", "甲野（乙野）", "Kono (Otsuno)"), [("甲", "甲野", "Kono"), ("乙", "乙野", "Otsuno")]),
        ((" （乙）", None, None), []),
        (("\u3000（乙）", None, None), []),
    ],
)
def test_split_stage_names(
    row: tuple[str, str | None, str | None], expected: list[tuple[str, str | None, str | None]]
) -> None:
    assert split_stage_names(*row) == [StageName(*item) for item in expected]


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return self._rows


class _Db:
    """女优表行是 ``(id, kanji, kana, romaji)``; 署名是 ``(actress id, content id)``."""

    def __init__(
        self,
        actresses: list[tuple[int, str, str | None, str | None]],
        directors: list[tuple[int, str, str | None, str | None]] | None = None,
        films: list[tuple[int, str]] | None = None,
    ) -> None:
        self.tables = {"derived_actress": actresses, "derived_director": directors or []}
        self.films = films or []
        self.log: list[str] = []

    @asynccontextmanager
    async def session(self):  # type: ignore[no-untyped-def]
        yield self

    async def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> _Result:
        sql = str(stmt)
        self.log.append(sql)
        table = self.tables["derived_director" if "derived_director" in sql else "derived_actress"]
        bracketed = [row for row in table if "（" in row[1] or "(" in row[1]]
        if "derived_video_actress" in sql:
            assert params is not None
            key, column = ("ids", 0) if "a.id = ANY(:ids)" in sql else ("names", 1)
            return _Result(
                [
                    (row[1], row[0], cid, [])
                    for row in table
                    if row[column] in params[key]
                    for aid, cid in self.films
                    if aid == row[0]
                ]
            )
        if "name_kanji ~" in sql:
            rows = bracketed
        else:
            assert params is not None
            rows = [row for row in table if row[1] in params["names"]]
        return _Result([row[:2] for row in rows] if sql.startswith("SELECT id,") else [row[1:] for row in rows])


@pytest.mark.asyncio
async def test_readings_fall_back_to_the_split_names_in_both_tables() -> None:
    db = _Db(
        [(1, *_MAO), (2, *_YUKI), (3, "星宮旭(自称)", None, None)],
        [(1, "監督甲（旧監督）", "かんとく（きゅう）", None)],
    )

    found = await R18ReadingSource(db).readings(["三咲まお", "川村みなみ", "伊東麻帆", "星宮旭", "旧監督"])  # type: ignore[arg-type]

    assert found["三咲まお"] == [Reading("三咲まお", "r18dev", "みさきまお", "Mao Misaki")]
    assert found["川村みなみ"] == [Reading("川村みなみ", "r18dev", "かわむらみなみ", "Minami Kawamura")]
    assert found["伊東麻帆"] == [Reading("伊東麻帆", "r18dev", "いとうまほ", "Maho Ito")]
    assert found["旧監督"] == [Reading("旧監督", "r18dev", "きゅう", None)]
    assert "星宮旭" not in found  # 没有读音的不返回


@pytest.mark.asyncio
async def test_an_exact_reading_is_not_mixed_with_split_ones() -> None:
    db = _Db([(1, *_MAO), (2, "川村みなみ", "かわむらみなみ", None)])

    found = await R18ReadingSource(db).readings(["川村みなみ"])  # type: ignore[arg-type]

    assert found == {"川村みなみ": [Reading("川村みなみ", "r18dev", "かわむらみなみ", None)]}
    assert not any("name_kanji ~" in sql for sql in db.log)


@pytest.mark.asyncio
async def test_an_exact_row_without_a_reading_in_the_other_table_blocks_the_split() -> None:
    db = _Db([(1, *_MAO)], [(1, "川村みなみ", None, None)])

    assert await R18ReadingSource(db).readings(["川村みなみ"]) == {}  # type: ignore[arg-type]
    assert not any("name_kanji ~" in sql for sql in db.log)


@pytest.mark.asyncio
async def test_the_split_lookup_asks_the_director_table_first_for_directors() -> None:
    db = _Db([(1, "女優（旧名）", "じょゆう（きゅう）", None)], [(1, "監督（旧名）", "かんとく（まえ）", None)])

    found = await R18ReadingSource(db).readings(["旧名"], kind="director")  # type: ignore[arg-type]

    assert [reading.kana for reading in found["旧名"]] == ["まえ", "きゅう"]
    split = [sql for sql in db.log if "name_kanji ~" in sql]
    assert "derived_director" in split[0] and "derived_actress" in split[1]


class _BreaksOnBrackets(_Db):
    async def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> _Result:
        if "name_kanji ~" in str(stmt):
            raise ConnectionRefusedError
        return await super().execute(stmt, params)


@pytest.mark.asyncio
async def test_a_failed_split_lookup_is_not_an_empty_answer() -> None:
    db = _BreaksOnBrackets([(1, *_MAO)])

    with pytest.raises(SourceError):
        await R18ReadingSource(db).readings(["川村みなみ"])  # type: ignore[arg-type]
    with pytest.raises(ConnectionRefusedError):  # 判定那边整次不重算 (``service._r18_for``)
        await lookup_by_names(db, ["川村みなみ"])  # type: ignore[arg-type]


def test_the_works_queries_keep_a_stable_order() -> None:
    """判定并列时取第一个: 行顺序和类目顺序都要固定."""
    for query in (r18_module._ROWS, r18_module._ROWS_BY_ID):
        assert "ORDER BY a.id, va.content_id" in str(query)
        assert "array_agg(DISTINCT c.name_ja ORDER BY c.name_ja)" in str(query)
    assert str(r18_module._BRACKETED).endswith("ORDER BY id")


@pytest.mark.asyncio
async def test_works_are_found_by_current_and_former_names() -> None:
    db = _Db(
        [(1, *_MAO), (2, "別人（川村みなみ）", None, None), (3, "藤原ななこ（七虹）", None, None)],
        films=[(1, "abc00001"), (2, "abc00002"), (3, "abc00003")],
    )

    found = await lookup_by_names(db, ["三咲まお", "川村みなみ", "七虹", "いない"])  # type: ignore[arg-type]

    assert sorted(found) == sorted(["三咲まお", "川村みなみ", "七虹"])
    assert [w.actress_id for w in found["三咲まお"]] == [1]
    assert sorted(w.actress_id for w in found["川村みなみ"]) == [1, 2]  # 同名的各算一份
    assert [w.actress_id for w in found["七虹"]] == [3]


@pytest.mark.asyncio
async def test_exact_works_are_not_mixed_with_split_ones() -> None:
    db = _Db([(1, *_MAO), (2, "川村みなみ", None, None)], films=[(1, "abc00001"), (2, "abc00002")])

    found = await lookup_by_names(db, ["川村みなみ"])  # type: ignore[arg-type]

    assert [w.actress_id for w in found["川村みなみ"]] == [2]
    assert len(db.log) == 1
