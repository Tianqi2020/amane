"""站点配置的分类标签 (``x-key-tags``): 界面按标签筛选站点用."""

from amane.config.manager import (
    _DEFAULT_CONTENT_ROUTES,
    _DEFAULT_RESCUE_ROUTES,
    _SITE_TAG_SUPPLEMENT,
    SITE_TAG_GROUPS,
    SITE_TAG_ORDER,
    ScrapingConfig,
    site_tags,
)
from amane.enums import SiteName


def test_every_site_has_a_known_tag() -> None:
    tags = site_tags()
    assert set(tags) == {str(s) for s in SiteName}
    for site, site_tag_list in tags.items():
        assert site_tag_list, f"{site} 没有任何分类标签"
        assert all(t in SITE_TAG_ORDER for t in site_tag_list), site
        assert site_tag_list == [t for t in SITE_TAG_ORDER if t in site_tag_list], f"{site} 标签没按显示顺序"


def test_tags_follow_existing_declarations() -> None:
    tags = site_tags()
    assert tags["gfriends"] == ["actor_image"]
    assert "rescue" in tags["wayback_dmm"] and "film" not in tags["wayback_dmm"]
    assert {"maker", "censored"} <= set(tags["prestige"])
    assert "actor_profile" in tags["minnano"]
    assert set(tags["javdb"]) >= {"film", "actor_profile", "censored", "uncensored", "fc2", "amateur", "western"}
    assert tags["local_nfo"] == ["local"]


def test_supplement_only_covers_sites_missing_from_default_routes() -> None:
    """补充表只给默认路由里没有的站补类型; 站进了默认路由就该从补充表删掉, 免得两处不一致."""
    routed = {
        s for routes in (_DEFAULT_CONTENT_ROUTES, _DEFAULT_RESCUE_ROUTES) for sites in routes.values() for s in sites
    }
    assert not routed & set(_SITE_TAG_SUPPLEMENT)


def test_schema_carries_tags_for_site_config() -> None:
    prop = ScrapingConfig.model_json_schema()["properties"]["site_config"]
    assert prop["x-key-tags"] == site_tags()
    assert prop["x-key-tag-groups"] == [{"group": g, "tags": list(ts)} for g, ts in SITE_TAG_GROUPS.items()]
    assert [g["group"] for g in prop["x-key-tag-groups"]] == ["usage", "type"]
    assert len(SITE_TAG_ORDER) == len(set(SITE_TAG_ORDER)), "同一标签不能出现在两组"
