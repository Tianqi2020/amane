"""NFO 的依据合同: ``NFO_BASIS_FIELDS`` 之外的 Metadata 字段变了, 渲染出的 NFO 不变; 其中任一字段变了, 渲染必变; 设置同理.

新增 / 改动 ``write_nfo`` 读到的字段而没更新 ``NFO_BASIS_FIELDS`` (或改了渲染口径没升 ``NFO_RENDER_VERSION``) 时这里会红.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from amane.config import NfoConfig
from amane.db.models import Metadata
from amane.enums import NfoTagCategory
from amane.media.nfo import (
    NFO_BASIS_FIELDS,
    NFO_RENDER_SETTINGS,
    NFO_SCORE_INPUTS,
    basis_field_hashes,
    render_settings_fingerprint,
    write_nfo,
)

_BASE = {
    "number": "ABC-123",
    "title": "标题",
    "plot": "简介",
    "release": "2021-12-10",
    "runtime": 120,
    "actors": ["甲"],
    "series": "系列",
    "studio": "片商",
    "publisher": "厂牌",
    "tags": ["标签"],
    "directors": ["导演"],
    "poster_urls": ["https://example.com/p.jpg"],
    "thumb_urls": ["https://example.com/t.jpg"],
    "trailer_urls": ["https://example.com/v.mp4"],
    "external_ids": {"dmm": "https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=abc00123/"},
    "rating": 7.5,
}
_MUTATE_BASIS: dict[str, dict[str, Any]] = {
    "number": {"number": "ABC-124"},
    "title": {"title": "别的标题"},
    "plot": {"plot": "别的简介"},
    "release": {"release": "2022-01-02"},
    "runtime": {"runtime": 99},
    "actors": {"actors": ["甲", "乙"]},
    "score": {"rating": 8.25},
    "series": {"series": "别的系列"},
    "studio": {"studio": "别的片商"},
    "publisher": {"publisher": "别的厂牌"},
    "tags": {"tags": ["标签", "另一个"]},
    "directors": {"directors": ["别的导演"]},
    "poster_urls": {"poster_urls": ["https://example.com/p2.jpg"]},
    "thumb_urls": {"thumb_urls": ["https://example.com/t2.jpg"]},
    "trailer_urls": {"trailer_urls": ["https://example.com/v2.mp4"]},
    "external_ids": {"external_ids": {"dmm": "https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=zzz00999/"}},
    "discarded": {"discarded_at": datetime(2024, 1, 1, tzinfo=UTC)},
}


def _meta(**kw: Any) -> Metadata:
    return Metadata(**{**_BASE, **kw})


async def _render(tmp_path: Path, metadata: Metadata, options: NfoConfig | None = None) -> str:
    out = tmp_path / "x" / "movie.nfo"
    assert await write_nfo(metadata, out, options)
    return out.read_text(encoding="utf-8")


def _sample(name: str, current: Any) -> Any:
    """给一个字段造一个与当前值不同的值 (按字段类型)."""
    if isinstance(current, bool):
        return not current
    if isinstance(current, int | float):
        return current + 1
    if isinstance(current, str):
        return current + "x"
    if isinstance(current, list):
        return [*current, "zz"]
    if isinstance(current, dict):
        return {**current, "zz": 1}
    if isinstance(current, datetime):
        return datetime(2020, 1, 1, tzinfo=UTC)
    annotation = str(Metadata.model_fields[name].annotation)
    for marker, value in (
        ("datetime", datetime(2020, 1, 1, tzinfo=UTC)),
        ("bool", True),
        ("float", 1.5),
        ("int", 7),
        ("str", "zz"),
        ("dict", {"zz": 1}),
        ("list", ["zz"]),
    ):
        if marker in annotation:
            return value
    raise AssertionError(f"不会给字段 {name} ({annotation}) 造变异值: 补进本测试的 _sample")


def test_basis_fields_have_a_mutation_each() -> None:
    assert set(_MUTATE_BASIS) == set(NFO_BASIS_FIELDS)
    assert set(basis_field_hashes(_meta())) == set(NFO_BASIS_FIELDS)


@pytest.mark.asyncio
async def test_mutating_a_basis_field_changes_the_render_and_its_hash(tmp_path: Path) -> None:
    base = await _render(tmp_path, _meta())
    base_hashes = basis_field_hashes(_meta())
    for name, change in _MUTATE_BASIS.items():
        changed = _meta(**change)
        assert await _render(tmp_path, changed) != base, f"改 {name} 渲染却没变: 它不该在 NFO_BASIS_FIELDS 里"
        diff = {n for n, h in basis_field_hashes(changed).items() if h != base_hashes[n]}
        assert name in diff, f"改 {name} 它自己的哈希没变"


@pytest.mark.asyncio
async def test_mutating_any_other_recorded_field_leaves_the_render_unchanged(tmp_path: Path) -> None:
    base = await _render(tmp_path, _meta())
    base_hashes = basis_field_hashes(_meta())
    covered = set(_BASE) | set(NFO_SCORE_INPUTS) | {"discarded_at"}
    skipped = {"id", "created_at", "updated_at"}
    sample = _meta()
    leaked: list[str] = []
    for name in Metadata.model_fields:
        if name in skipped:
            continue
        if name in covered:
            continue
        current = getattr(sample, name)
        changed = _meta(**{name: _sample(name, current)})
        if await _render(tmp_path, changed) != base:
            leaked.append(name)
        assert basis_field_hashes(changed) == base_hashes, f"{name} 不在依据里, 却改了依据的哈希"
    assert not leaked, f"这些字段不在 NFO_BASIS_FIELDS 里, 但改了它们 NFO 就变: {leaked}"


@pytest.mark.asyncio
async def test_score_inputs_flow_through_score_only(tmp_path: Path) -> None:
    base = basis_field_hashes(_meta())
    for column in NFO_SCORE_INPUTS:
        value = {"rating": 9.0, "user_rating": 3.0, "scores": {"dmm": 1.0}}[column]
        hashes = basis_field_hashes(_meta(**{column: value}))
        assert {n for n, h in hashes.items() if h != base[n]} <= {"score"}, column


@pytest.mark.asyncio
async def test_render_settings_fingerprint_matches_what_changes_the_render(tmp_path: Path) -> None:
    base_opts = NfoConfig()
    base_text = await _render(tmp_path, _meta(), base_opts)
    base_print = render_settings_fingerprint(base_opts)
    changes: dict[str, Any] = {
        "write_set": not base_opts.write_set,
        "male_actors": not base_opts.male_actors,
        "lockdata": not base_opts.lockdata,
        "mpaa": "R18",
    }
    for name, value in changes.items():
        opts = base_opts.model_copy(update={name: value})
        assert render_settings_fingerprint(opts) != base_print, name
        assert await _render(tmp_path, _meta(), opts) != base_text or name == "male_actors", name
    tags = {**base_opts.tags}
    rule = tags[NfoTagCategory.GENRES]
    tags[NfoTagCategory.GENRES] = rule.model_copy(update={"template": "X-{value}"})
    opts = base_opts.model_copy(update={"tags": tags})
    assert render_settings_fingerprint(opts) != base_print
    assert await _render(tmp_path, _meta(), opts) != base_text
    assert set(changes) | {"tags"} == set(NFO_RENDER_SETTINGS)
    # 不影响渲染的设置不进指纹
    for name, value in {"backup_existing": False, "duplicate_check": False, "series_folder_check": True}.items():
        opts = base_opts.model_copy(update={name: value})
        assert render_settings_fingerprint(opts) == base_print, name
        assert await _render(tmp_path, _meta(), opts) == base_text, name


EXPECTED_NOT_RENDER = {
    "backup_existing",
    "duplicate_check",
    "gate_disabled_kinds",
    "outputs_busy_timeout_seconds",  # (fork, Q576) 写出时等文件锁多久, 不改写出内容
    "series_folder_check",
    "version_folders",
}
"""只管整理 / 备份 / 查重流程、不改变写出内容的 NfoConfig 字段."""


def test_every_nfo_config_field_is_classified_as_render_or_not() -> None:
    """NfoConfig 的每个字段要么在 NFO_RENDER_SETTINGS (进设置指纹), 要么明确列为不影响渲染. 新增字段不归类这里就红 (G4)."""
    not_render = set(NfoConfig.model_fields) - set(NFO_RENDER_SETTINGS)
    assert set(NFO_RENDER_SETTINGS) <= set(NfoConfig.model_fields)
    assert not_render == EXPECTED_NOT_RENDER, (
        f"NfoConfig 有新字段没归类: {sorted(not_render - EXPECTED_NOT_RENDER)}; 已归类的字段不见了: {sorted(EXPECTED_NOT_RENDER - not_render)}. "
        "影响 NFO 内容的放进 media/nfo.py::NFO_RENDER_SETTINGS (并升 NFO_RENDER_VERSION), 不影响的加进 EXPECTED_NOT_RENDER."
    )
