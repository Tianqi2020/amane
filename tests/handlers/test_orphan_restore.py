"""(fork) 旧口径清掉的资料齐全的演员按修改记录放回 (``handlers/orphan_restore.py``)."""

from datetime import UTC, datetime
from typing import Any

import pytest

from amane.db.models import Actor, ActorAlias, FacetKind
from amane.db.repository import Repository
from amane.enums import ActorGender
from amane.handlers.orphan_restore import compare_identity, restore_complete_orphan_actors
from amane.undo.restore import RestoreResult


async def _add(repo: Repository, *rows: object) -> None:
    async with repo._write_session() as session:
        session.add_all(rows)
        await session.commit()


def _actor(name: str, image_urls: list[str] | None = None) -> Actor:
    return Actor(
        name=name,
        gender=ActorGender.FEMALE,
        image_urls=["https://img.example/a.jpg"] if image_urls is None else image_urls,
        birthday="1990-01-02",
        last_scraped_at=datetime(2026, 12, 20, tzinfo=UTC),
    )


@pytest.mark.asyncio(loop_scope="function")
async def test_restores_complete_actors_and_leaves_taken_names(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _add(repo, _actor("山瀬美紀"), _actor("白坂ゆり"), _actor("缺头像子", image_urls=[]))
    with monkeypatch.context() as old:  # 旧口径: 资料齐全也清
        old.setattr("amane.db.repos.orphans._has_complete_profile", lambda row: False)
        await repo.delete_orphan_facets([FacetKind.ACTOR])
    assert await repo.get_actors_by_names(["山瀬美紀", "白坂ゆり", "缺头像子"]) == []
    await _add(repo, Actor(name="白坂ゆり"))  # 这个名字现在归另一位

    outcome = await restore_complete_orphan_actors(repo)

    assert outcome.restored == ["山瀬美紀"]
    assert [name for name, _ in outcome.kept_out] == ["白坂ゆり"]
    assert [a.name for a in await repo.get_actors_by_names(["山瀬美紀"])] == ["山瀬美紀"]
    assert await repo.get_actors_by_names(["缺头像子"]) == []
    # 放回记了修改记录, 能撤回; 不重复放回
    records, _ = await repo.list_undo_records(query="恢复:")
    assert len(records) == 1 and records[0].id is not None
    assert (await restore_complete_orphan_actors(repo)).restored == []
    await repo.restore_undo(records[0].id)
    assert await repo.get_actors_by_names(["山瀬美紀"]) == []
    assert (await restore_complete_orphan_actors(repo)).restored == []


def _removed() -> Actor:
    actor = _actor("MIREI")
    actor.provider_ids = {"minnano": "https://m.example/1", "gfriends": "MIREI"}
    actor.height, actor.bust, actor.waist, actor.hip = 171, 83, 55, 82
    return actor


_OTHER_PERSON: dict[str, Any] = {
    "birthday": "1991-04-13",
    "provider_ids": {"minnano": "https://m.example/2", "gfriends": "MIREI"},
    "height": 158,
    "bust": 85,
    "waist": 58,
    "hip": 88,
}


@pytest.mark.parametrize(
    ("changes", "restored"),
    [
        pytest.param({}, True, id="生日和资料页都不同: 两个人, 放回"),
        pytest.param({"birthday": "1990-01-02"}, False, id="生日相同: 同一人"),
        pytest.param({"provider_ids": {"minnano": "http://m.example/1/"}}, False, id="同一资料页: 同一人"),
        pytest.param({"provider_ids": {"javdb": "x"}}, False, id="只有生日不同: 证据不足"),
        pytest.param({"birthday": None}, False, id="只有资料页不同: 证据不足"),
        pytest.param({"height": 171, "bust": 83, "waist": 55, "hip": 82}, False, id="身高三围全同: 依据矛盾"),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_name_used_as_alias_is_judged_by_evidence(
    repo: Repository, monkeypatch: pytest.MonkeyPatch, changes: dict[str, Any], restored: bool
) -> None:
    await _add(repo, _removed())
    with monkeypatch.context() as old:
        old.setattr("amane.db.repos.orphans._has_complete_profile", lambda row: False)
        await repo.delete_orphan_facets([FacetKind.ACTOR])
    await _add(repo, Actor(id=50, name="愛華みれい", **{**_OTHER_PERSON, **changes}))
    await _add(repo, ActorAlias(actor_id=50, name="Mirei"))

    outcome = await restore_complete_orphan_actors(repo)

    assert outcome.restored == (["MIREI"] if restored else [])
    assert [name for name, _ in outcome.kept_out] == ([] if restored else ["MIREI"])


def test_partial_birthdays_only_tell_apart_on_known_parts() -> None:
    pages = {"provider_ids": {"minnano": "1"}}
    other = {"provider_ids": {"minnano": "2"}}
    same_year = compare_identity({**pages, "birthday": "1990-00-00"}, {**other, "birthday": "1990-01-02"})
    other_year = compare_identity({**pages, "birthday": "1967-00-00"}, {**other, "birthday": "1990-01-02"})
    assert (same_year[0], other_year[0]) == (None, False)


@pytest.mark.asyncio(loop_scope="function")
async def test_partly_restored_record_reports_who_is_back(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    await _add(repo, _actor("山瀬美紀"))
    with monkeypatch.context() as old:
        old.setattr("amane.db.repos.orphans._has_complete_profile", lambda row: False)
        await repo.delete_orphan_facets([FacetKind.ACTOR])
    real = repo.restore_undo

    async def partly(record_id: int, **kwargs: Any) -> RestoreResult | None:
        result = await real(record_id, **kwargs)
        assert result is not None
        result.missing.append({"table": "actor_aliases", "id": 1, "reason": "别名被占用"})
        return result

    monkeypatch.setattr(repo, "restore_undo", partly)
    outcome = await restore_complete_orphan_actors(repo)
    assert outcome.restored == ["山瀬美紀"] and outcome.kept_out == []
