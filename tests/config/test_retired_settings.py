"""(fork) 已停用的设置不能还摆在设置页上让人以为改了有用: 说明写着「已停用」的字段一律不显示."""

from pydantic import BaseModel

from amane.config.manager import HotSettings
from amane.config.secrets import iter_field_extras


def _retired_but_shown(model: type[BaseModel]) -> list[str]:
    out = []
    for path, extra, owner, name in iter_field_extras(model):
        description = owner.model_fields[name].description or ""
        if description.startswith("(已停用") and not extra.get("x-hidden"):
            out.append(path)
    return sorted(out)


def test_retired_settings_are_hidden() -> None:
    assert _retired_but_shown(HotSettings) == []


def test_retired_settings_are_still_accepted() -> None:
    """旧配置文件与旧脚本带着它们仍能读写."""
    hot = HotSettings.model_validate(
        {
            "facet_dedup": {"llm_auto_merge_kinds": ["tag"]},
            "actor_scraping": {"identity_min_foreign_films": 7},
        }
    )
    assert hot.facet_dedup.llm_auto_merge_kinds == ["tag"]
    assert hot.actor_scraping.identity_min_foreign_films == 7
