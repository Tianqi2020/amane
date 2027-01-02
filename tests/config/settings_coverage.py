"""设置字段登记表: 每个用户可改的设置字段必须登记在三类之一, 由 ``test_settings_coverage.py`` 校验.

- ``BEHAVIOR``: 字段 -> 测试节点. 节点内把该字段设为不同取值, 并断言可观察的行为随之不同 (设为 v1 得到 A, 设为 v2 得到 B).
  允许在消费该字段的最近一层函数处改值 (形参与字段一一对应); 只构造默认值再断言、只测校验或序列化的用例不得登记.
- ``EXEMPT``: 字段 -> 不需要行为测试的理由. 理由须说明该字段为何没有可断言的行为分支.
- ``PENDING``: 字段 -> 现状. 已知尚无行为测试的存量; ``PENDING_LIMIT`` 是条数上限, 只许调低.

新增设置字段: 在 ``HotSettings`` 子模型或 ``Library`` 模型加字段后, 同时补一条行为测试并登记到 ``BEHAVIOR``.
把 ``PENDING`` 字段补上行为测试后, 移到 ``BEHAVIOR`` 并同步调低 ``PENDING_LIMIT``.
"""

from __future__ import annotations

import typing

from pydantic import BaseModel

from amane.api.models.schedules import ScheduleUpdateFields
from amane.config.manager import HotSettings
from amane.db.models import Library, RoutineType

# 媒体库模型里不属于用户设置的列: 主键与库根路径 (库的身份, 不是行为开关).
LIBRARY_NON_SETTINGS = frozenset({"id", "path"})


def _walk(model: type[BaseModel], prefix: str, out: list[str]) -> None:
    for name, info in model.model_fields.items():
        path = f"{prefix}.{name}" if prefix else name
        annotation = info.annotation
        args = typing.get_args(annotation)
        if isinstance(annotation, type) and issubclass(annotation, BaseModel):
            _walk(annotation, path, out)
        elif (
            typing.get_origin(annotation) is dict
            and len(args) == 2
            and isinstance(args[1], type)
            and issubclass(args[1], BaseModel)
        ):
            _walk(args[1], f"{path}.*", out)
        else:
            out.append(path)


def all_leaf_fields() -> list[str]:
    """全部设置叶子字段的路径.

    ``HotSettings`` 递归到叶子; ``dict[str, 模型]`` 用 ``*`` 通配键 (``scraping.site_config.*.cookie``);
    媒体库取 ``Library`` 的设置列; 定时任务取可改字段与每种任务类型的参数.
    """
    out: list[str] = []
    _walk(HotSettings, "", out)
    out += [f"library.{name}" for name in Library.model_fields if name not in LIBRARY_NON_SETTINGS]
    out += [f"schedule.{name}" for name in ScheduleUpdateFields.model_fields]
    out += [f"schedule.payload.{routine.value}" for routine in RoutineType]
    return out


_PIPELINE = "tests/media/test_pipeline.py"
_ACCOUNTS = "tests/net/test_site_accounts.py"
_ACCOUNT_ROUTES = "tests/api/test_site_account_routes.py"
_PROXY_POOL = "tests/net/test_proxy_pool.py"
_SURFSHARK = "tests/net/test_surfshark_exits.py"
_SURFSHARK_LINE = "tests/net/test_surfshark_line.py"
_SCRAPER = "tests/handlers/test_scraper.py"
_FILE_OPS = "tests/handlers/test_file_ops.py"
_NFO_WRITE = "tests/media/test_nfo_write.py"
_ENGINE = "tests/aggregate/test_engine.py"
_BEHAVIOR_NEW = "tests/config/test_settings_behavior.py"
_SETTINGS_SOURCE = "tests/handlers/test_organize_settings_source.py"
_LEGACY_NFO = "tests/handlers/test_legacy_nfo_import.py"
_SOURCE_ORDER = "tests/handlers/test_source_order.py"
_FACET_DEDUP = "tests/handlers/test_facet_dedup.py"
_ACTOR_SCRAPE = "tests/handlers/test_actor_scrape.py"
_WORKER = "tests/scheduler/test_worker.py"
_WORKER_SWAP = "tests/api/test_worker_swap.py"
_TRANSLATOR = "tests/llm/test_translator.py"
_UNMASK = "tests/aggregate/test_unmask.py"
_DISCARD = "tests/handlers/test_discard.py"
_UNDO = "tests/undo/test_others.py::test_retention_setting"
_SCAN = "tests/library/test_scan.py"
_CRON = "tests/scheduler/test_cron.py"
_CRON_LOCAL = "tests/scheduler/test_cron_local.py"
_SITE_PROXIES = "tests/api/test_site_proxies.py"
_NUMBER_ROUTING = "tests/crawlers/test_number_routing.py"
_RECORDER = "tests/observability/test_recorder.py"
_ORGANIZE = "tests/handlers/test_organize.py"
_ORGANIZE_MISFIT = "tests/handlers/test_organize_misfit.py"
_VIDEO_DURATION = "tests/handlers/test_video_duration.py"


BEHAVIOR: dict[str, tuple[str, ...]] = {
    "scraping.archive_still_max": (
        "tests/config/test_tunable_numbers.py::test_archive_still_limit_follows_the_settings",
    ),  # (fork, Q576)
    "scraping.jacket_ratio_max": (
        "tests/config/test_tunable_numbers.py::test_jacket_ratio_limit_follows_the_settings",
    ),  # (fork, Q576)
    "scraping.cover_mismatch_distance": (
        "tests/config/test_tunable_numbers.py::test_cover_mismatch_distance_follows_the_settings",
    ),  # (fork, Q576)
    "nfo.outputs_busy_timeout_seconds": (
        "tests/config/test_tunable_numbers.py::test_outputs_busy_timeout_follows_the_settings",
    ),  # (fork, Q576)
    "llm.retry_hold_streak": (
        "tests/config/test_tunable_numbers.py::test_translation_hold_follows_the_settings",
    ),  # (fork, Q576)
    "llm.retry_hold_base_seconds": (
        "tests/config/test_tunable_numbers.py::test_translation_hold_follows_the_settings",
    ),  # (fork, Q576)
    "llm.retry_hold_max_seconds": (
        "tests/config/test_tunable_numbers.py::test_translation_hold_follows_the_settings",
    ),  # (fork, Q576)
    "scraping.rescue_timeout_seconds": (
        "tests/aggregate/test_on_demand_gate.py::test_rescue_limits_follow_the_settings",
    ),  # (fork, Q576)
    "scraping.rescue_queue_max_seconds": (
        "tests/aggregate/test_on_demand_gate.py::test_rescue_limits_follow_the_settings",
    ),  # (fork, Q576)
    "network.minnano_interval_seconds": (
        "tests/config/test_tunable_numbers.py::test_host_limits_follow_the_settings",
    ),  # (fork, Q576)
    "network.minnano_total_multiple": (
        "tests/config/test_tunable_numbers.py::test_host_limits_follow_the_settings",
    ),  # (fork, Q576)
    "network.seesaawiki_interval_seconds": (
        "tests/config/test_tunable_numbers.py::test_host_limits_follow_the_settings",
    ),  # (fork, Q576)
    "network.archive_min_interval_seconds": (
        "tests/config/test_tunable_numbers.py::test_archive_gate_interval_and_queue_limits_follow_the_settings",
    ),  # (fork, Q576)
    "network.archive_queue_limit_seconds": (
        "tests/config/test_tunable_numbers.py::test_archive_gate_interval_and_queue_limits_follow_the_settings",
    ),  # (fork, Q576)
    "network.archive_queue_total_seconds": (
        "tests/config/test_tunable_numbers.py::test_archive_gate_interval_and_queue_limits_follow_the_settings",
    ),  # (fork, Q576)
    "network.archive_429_wait_seconds": (
        "tests/config/test_tunable_numbers.py::test_archive_429_wait_follows_the_settings",
    ),  # (fork, Q576)
    "network.archive_429_wait_max_seconds": (
        "tests/config/test_tunable_numbers.py::test_archive_429_wait_follows_the_settings",
    ),  # (fork, Q576)
    "network.archive_cooldown_seconds": (
        "tests/config/test_tunable_numbers.py::test_archive_cooldown_follows_the_settings",
    ),  # (fork, Q576)
    "network.archive_cooldown_max_seconds": (
        "tests/config/test_tunable_numbers.py::test_archive_cooldown_follows_the_settings",
    ),  # (fork, Q576)
    "network.archive_exit_cooldown_seconds": (
        "tests/config/test_tunable_numbers.py::test_archive_exit_cooldown_follows_the_settings",
    ),  # (fork, Q576)
    "network.archive_exit_cooldown_max_seconds": (
        "tests/config/test_tunable_numbers.py::test_archive_exit_cooldown_follows_the_settings",
    ),  # (fork, Q576)
    "network.archive_max_exit_tries": (
        "tests/config/test_tunable_numbers.py::test_archive_max_exit_tries_follows_the_settings",
    ),  # (fork, Q576)
    "network.archive_all_cooling_wait_seconds": (
        "tests/config/test_tunable_numbers.py::test_archive_wait_for_resting_exits_follows_the_settings",
    ),  # (fork, Q576)
    "cloud115.read_retry_waits": (
        "tests/cloud115/test_rules.py::test_web_api_retry_waits_follow_the_settings",
    ),  # (fork, Q576)
    "cloud115.repack_parallel": (
        "tests/config/test_tunable_numbers.py::test_repack_parallel_follows_the_settings",
    ),  # (fork, Q576)
    "forum.window_check_seconds": (
        "tests/config/test_tunable_numbers.py::test_offscreen_slow_interval_follows_the_settings",
    ),  # (fork, Q576)
    "actor_scraping.xslist_concurrent_actors": (
        "tests/config/test_tunable_numbers.py::test_xslist_actor_limit_follows_the_settings",
    ),  # (fork, Q576)
    "series_shelf.min_films": (
        "tests/db/test_series_activation.py::test_series_threshold_follows_the_settings",
    ),  # (fork, Q576)
    "network.browser.challenge_reprobe_minutes": (
        "tests/net/test_challenge_reprobe.py::test_probe_clears_memory_when_direct_works",
        "tests/net/test_challenge_reprobe.py::test_reprobe_zero_disables",
    ),
    "network.browser.failure_pause_threshold": (
        "tests/net/test_browser.py::test_pool_pauses_scope_after_consecutive_failures_and_probes_after_expiry",
        "tests/net/test_browser.py::test_pool_pause_doubles_when_probe_fails_and_zero_disables",
    ),
    "network.browser.failure_pause_minutes": (
        "tests/net/test_browser.py::test_pool_pauses_scope_after_consecutive_failures_and_probes_after_expiry",
        "tests/net/test_browser.py::test_pool_pause_doubles_when_probe_fails_and_zero_disables",
    ),
    "network.browser.failure_pause_max_minutes": ("tests/net/test_browser.py::test_pool_pause_cap_is_a_setting",),
    # (fork) 角落小窗过盾 (net/corner_window.py)
    "network.browser.corner_window.enabled": (
        "tests/net/test_corner_window.py::test_enabled_setting_switches_corner_on_and_off",
    ),
    "network.browser.corner_window.sites": ("tests/net/test_corner_window.py::test_sites_setting_selects_sources",),
    "network.browser.corner_window.anchor": (
        "tests/net/test_corner_window.py::test_anchor_and_size_decide_the_window_position",
        "tests/net/test_corner_window.py::test_guard_keeps_window_at_configured_corner_and_never_offscreen",
    ),
    "network.browser.corner_window.width": (
        "tests/net/test_corner_window.py::test_anchor_and_size_decide_the_window_position",
        "tests/net/test_corner_window.py::test_startup_window_uses_corner_spec",
    ),
    "network.browser.corner_window.height": (
        "tests/net/test_corner_window.py::test_anchor_and_size_decide_the_window_position",
        "tests/net/test_corner_window.py::test_startup_window_uses_corner_spec",
    ),
    "network.browser.corner_window.timeout_seconds": (
        "tests/net/test_corner_window.py::test_timeout_setting_bounds_the_window_wait",
    ),
    "network.browser.corner_window.idle_minutes": (
        "tests/net/test_corner_window.py::test_blocker_receives_idle_minutes_setting",
    ),
    "network.browser.corner_window.confirm": (
        "tests/net/test_corner_window.py::test_confirm_defers_background_window_and_raises_banner_once",
        "tests/net/test_corner_window.py::test_confirm_off_opens_window_without_asking",
    ),
    # --- 抓取 ---
    "scraping.download_resources": (
        f"{_PIPELINE}::test_download_resources_gates_acquire",
        f"{_PIPELINE}::test_download_resources_extrafanart_only_skips_thumb",
        "tests/media/test_nfo_obtained.py::test_nfo_view_url_choice",
    ),
    "scraping.title_noise_patterns": (
        "tests/aggregate/test_observations.py::test_title_noise_uses_configured_patterns",
    ),
    "scraping.crop_poster": (
        f"{_FILE_OPS}::test_placer_cropped_poster_results",
        f"{_BEHAVIOR_NEW}::test_crop_poster_decides_whether_scrape_crops_poster",
    ),
    "scraping.verify_cover": (f"{_PIPELINE}::test_cover_verified_before_crop",),
    "scraping.anon_wall_threshold": ("tests/net/test_anon_wall.py::test_threshold_and_cooldown_are_configurable",),
    "scraping.anon_wall_cooldown_minutes": (
        "tests/net/test_anon_wall.py::test_threshold_and_cooldown_are_configurable",
    ),
    "scraping.budget_retry_max_attempts": (
        "tests/handlers/test_budget_retry.py::test_attempt_limit_is_persisted_and_configurable",
    ),
    "scraping.trailer_keep_days": ("tests/media/test_trailer_retention.py::TestSettings::test_keep_days",),
    "scraping.trailer_offload_video_threshold": (
        "tests/media/test_trailer_retention.py::TestSettings::test_video_threshold",
    ),
    "scraping.resource_recheck_hours": (
        "tests/media/test_resource_recheck.py::TestRecheckHours::test_throttle_by_hours",
        "tests/media/test_resource_recheck.py::TestRecheckHours::test_zero_checks_every_time",
        f"{_PIPELINE}::test_resource_recheck_hours_reaches_store",
    ),
    **{
        f"scraping.placeholder_min_bytes.{kind}": (
            "tests/media/test_placeholders_pipeline.py::test_min_bytes_setting_decides_adoption",
        )
        for kind in ("cover", "poster", "fanart", "actor", "other")
    },
    "scraping.placeholder_min_ratio": (
        "tests/media/test_placeholders_pipeline.py::test_min_ratio_setting_decides_adoption",
    ),
    "scraping.image_fallback_retry_days": (
        "tests/media/test_image_fallback.py::test_a_record_past_its_lifetime_is_queued_again",
    ),
    "scraping.extrafanart_archive_fallback": (
        "tests/media/test_archive_still.py::test_switch_off_never_touches_archive",
    ),
    "scraping.minnano_film_page_reuse_days": (
        "tests/crawlers/test_minnano_reuse.py::test_zero_days_disables_reuse_in_network_stack",
        "tests/api/test_worker_swap.py::test_minnano_reuse_setting_reaches_factory_at_startup_and_on_rebuild",
        "tests/crawlers/test_minnano_reuse.py::test_stored_page_validity_follows_the_setting",
        "tests/crawlers/test_minnano_reuse.py::test_zero_days_keeps_the_original_search_flow",
        "tests/crawlers/test_minnano_reuse.py::test_stored_page_older_than_days_is_not_used",
    ),
    "scraping.poster_ratio": (f"{_BEHAVIOR_NEW}::test_poster_ratio_sets_cropped_width",),
    "scraping.cover_ratio_tolerance": ("tests/media/test_cover_ratio.py::test_cover_tolerance_decides",),
    "scraping.poster_ratio_tolerance": ("tests/media/test_cover_ratio.py::test_poster_tolerance_decides",),
    "scraping.stills_same_picture_distance": ("tests/media/test_stills_edition.py::test_distance_setting_decides",),
    "scraping.stills_compare_count": ("tests/media/test_stills_edition.py::test_compare_count_setting_decides",),
    "scraping.poster_crop_skip_ratio": (
        f"{_BEHAVIOR_NEW}::test_poster_crop_skip_ratio_decides_whether_candidate_is_used",
    ),
    "scraping.content_routes": (
        f"{_SCRAPER}::TestContentRoutesFiltering::test_only_routed_sites_requested",
        f"{_SCRAPER}::TestContentRoutesFiltering::test_empty_route_returns_error",
    ),
    "scraping.preferred_sites": (f"{_SOURCE_ORDER}::test_text_anchor_prefers_configured_site",),
    "scraping.preferred_fields": (f"{_SOURCE_ORDER}::test_preferred_fields_limit_where_anchor_applies",),
    "scraping.rescue_routes": (
        "tests/handlers/test_scrape_rescue.py::test_rescue_still_runs_after_the_user_saved_content_routes",
        "tests/handlers/test_scrape_rescue.py::test_rescue_list_is_rescue_routes_then_route_members_without_duplicates",
    ),
    "scraping.costar_gap_narrow": (
        "tests/aggregate/test_costar_gate.py::TestEngine::test_settled_official_list_does_not_trigger_the_third_phase",
        "tests/aggregate/test_costar_gate.py::TestEngine::test_only_full_cast_sites_are_asked_for_the_costar_gap",
    ),
    "scraping.rescue_auto_retry": (
        "tests/handlers/test_rescue_failures.py::test_record_report_queues_retries_on_recovery_and_respects_the_switch",
    ),
    "scraping.online_backfill": (
        "tests/handlers/test_online_check.py::test_switching_backfill_off_skips_queued_tasks",
    ),
    "scraping.avwiki_alt_slug": (
        "tests/handlers/test_avwiki_alt_slug_setting.py::test_avwiki_alt_slug_setting_reaches_scrape",
        "tests/crawlers/test_rescue_wiki_sources.py::TestAvWiki::test_switch_off_tries_only_the_first_spelling",
    ),
    "scraping.rescue_resolve_filled": (
        "tests/handlers/test_rescue_filled.py::test_costar_only_rows_are_skipped_and_the_switch_turns_it_off",
    ),
    "scraping.rescue_fault_threshold": (
        "tests/handlers/test_rescue_failures.py::test_site_fault_and_recovery_are_counted_per_request",
    ),
    "scraping.rescue_retry_max": (
        "tests/handlers/test_rescue_failures.py::test_recovery_queues_only_site_scrapes_for_titles_still_missing_fields",
    ),
    "scraping.rescue_retry_batch": ("tests/handlers/test_rescue_failures.py::test_batch_limit_caps_one_recovery",),
    "scraping.costar_supplement": (
        "tests/aggregate/test_costar_supplement.py::TestEngine::test_setting_off_leaves_the_list_alone",
        "tests/aggregate/test_costar_supplement.py::TestEngine::test_two_groups_add_the_missing_costar",
    ),
    "scraping.field_priority": (f"{_ENGINE}::TestComplexScenarios::test_per_field_priority_overrides",),
    "scraping.field_blacklist": (f"{_ENGINE}::TestComplexScenarios::test_per_field_blacklist_skips_site",),
    "scraping.site_config.*.cookie": (
        "tests/crawlers/test_site_cookie.py::test_film_site_requests_carry_configured_cookie",
    ),
    "scraping.site_config.*.login_username": (
        "tests/api/test_site_cookies.py::test_login_window_uses_configured_credentials",
    ),
    "scraping.site_config.*.login_password": (
        "tests/api/test_site_cookies.py::test_login_window_uses_configured_credentials",
    ),
    "scraping.site_config.*.api_token": (
        "tests/crawlers/test_stashbox.py::test_request_headers_carry_credentials",
        "tests/crawlers/test_stashbox.py::test_missing_credentials_send_nothing",
    ),
    "scraping.site_config.*.api_user": (
        "tests/crawlers/test_stashbox.py::test_request_headers_carry_credentials",
        "tests/crawlers/test_stashbox.py::test_missing_credentials_send_nothing",
    ),
    "scraping.site_config.*.cookie_expires": (
        "tests/crawlers/test_cookie_expiry.py::test_expired_cookie_is_not_sent_direct",
    ),
    "agent.history_ttl_s": ("tests/agent/test_session_eviction.py::test_ttl_evicts_idle_sessions_only_after_expiry",),
    "agent.history_max_sessions": (
        "tests/agent/test_session_eviction.py::test_lru_evicts_least_recently_used_beyond_limit",
    ),
    "scraping.site_config.*.base_url": ("tests/crawlers/test_base.py::TestResolveConfig::test_custom_base_url",),
    "scraping.site_config.*.use_proxy": (f"{_SITE_PROXIES}::test_use_proxy_false_goes_direct",),
    "scraping.site_config.*.proxy": (f"{_SITE_PROXIES}::test_site_proxy_applies_to_every_site_host",),
    "scraping.site_config.*.use_browser": (
        "tests/crawlers/test_http.py::test_always_source_routes_get_html_through_browser",
        "tests/crawlers/test_http.py::test_off_source_never_switches",
    ),
    "scraping.site_config.*.route_by_number": (
        f"{_NUMBER_ROUTING}::TestCrawlerAccepts::test_route_off_means_unrestricted",
    ),
    "scraping.site_config.*.fallback_route": ("tests/aggregate/test_prefix_fallback.py::test_fallback_switch_off",),
    "scraping.site_config.*.extra_number_prefixes": (
        f"{_NUMBER_ROUTING}::TestCrawlerAccepts::test_extra_prefix_extends_table",
    ),
    "scraping.site_config.*.rate_limit": (f"{_BEHAVIOR_NEW}::test_site_rate_limit_sets_limiter_period",),
    "scraping.site_config.*.max_concurrency": (
        "tests/net/test_site_session.py::test_per_site_max_concurrency_limits_in_flight",
    ),
    "scraping.site_config.*.jitter_seconds": (
        "tests/net/test_site_suspension.py::TestJitterLimiter::test_random_gaps_stay_in_range_and_vary",
    ),
    "scraping.site_config.*.hourly_limit": (
        "tests/net/test_site_suspension.py::TestBudget::test_hourly_limit_skips_and_window_rolls",
    ),
    "scraping.site_config.*.daily_limit": ("tests/net/test_site_suspension.py::TestBudget::test_daily_limit",),
    "scraping.site_config.*.on_demand": (
        "tests/aggregate/test_on_demand.py::test_complete_film_does_not_request_and_freezes_the_old_snapshot",
    ),
    "scraping.site_config.*.on_demand_late": (
        "tests/aggregate/test_on_demand_late.py::test_actors_filled_by_javlibrary_skip_javdb_in_second_round",
    ),
    "scraping.site_config.*.merge_variant_stills": (  # (fork) 上游 PR #921
        "tests/crawlers/test_dmm_variant_stills.py::test_fetch_appends_each_volume_cover_and_stills_after_the_main_stills",
    ),
    "scraping.site_config.*.search_miss_cid_probes": (  # (fork)
        "tests/crawlers/test_dmm.py::test_search_miss_probes_are_limited_by_the_site_setting",
    ),
    # --- 代理池 (fork) ---
    "network.proxy_exits.*.url": (
        f"{_PROXY_POOL}::TestWebClientIntegration::test_pool_replaces_site_proxy_and_use_proxy_false_bypasses_it",
    ),
    "network.proxy_exits.*.region": (f"{_PROXY_POOL}::TestPlanExpansion::test_expansion",),
    "network.proxy_exits.*.enabled": (
        f"{_PROXY_POOL}::TestPlanExpansion::test_disabled_exit_leaves_pool_and_explicit_reference",
    ),
    "network.proxy_exits.*.max_concurrency": (
        f"{_PROXY_POOL}::TestWebClientIntegration::test_exit_concurrency_limits_in_flight_across_hosts",
    ),
    "network.proxy_exits.*.egress_group": (
        f"{_PROXY_POOL}::TestPlanExpansion::test_same_egress_group_shares_group_key",
    ),
    "scraping.site_config.*.proxy_exits": (f"{_PROXY_POOL}::TestPlanExpansion::test_expansion",),
    "network.default_exits": (
        "tests/net/test_rate_buckets.py::test_default_exits_apply_only_to_sites_without_account_or_own_route",
        "tests/net/test_rate_buckets.py::test_empty_default_exits_changes_nothing",
    ),
    "network.surfshark.enabled": (f"{_SURFSHARK}::test_original_route_is_untouched",),
    "network.surfshark.sites": (
        f"{_SURFSHARK}::test_original_route_is_untouched",
        f"{_SURFSHARK}::test_archive_429_pauses_both_archive_hosts_without_switching",
    ),
    "network.surfshark.node_count": (
        f"{_SURFSHARK}::test_settings_reach_the_line",
        f"{_SURFSHARK_LINE}::test_same_settings_keep_the_connection_and_changes_reconnect",
    ),
    "network.surfshark.total_multiple": (
        f"{_SURFSHARK}::test_total_rate_of_a_site",
        "tests/handlers/test_actor_retry.py::test_round_size_follows_the_total_rate_of_surfshark_nodes",
    ),
    "network.surfshark.max_barred": (
        f"{_SURFSHARK}::test_settings_reach_the_line",
        f"{_SURFSHARK_LINE}::test_blocked_nodes_are_replaced",
    ),
    "network.surfshark.nodes": (
        f"{_SURFSHARK}::test_settings_reach_the_line",
        f"{_SURFSHARK_LINE}::test_same_settings_keep_the_connection_and_changes_reconnect",
    ),
    "network.surfshark.skip_nodes": (
        f"{_SURFSHARK}::test_settings_reach_the_line",
        f"{_SURFSHARK_LINE}::test_same_settings_keep_the_connection_and_changes_reconnect",
    ),
    "network.surfshark.in_use_urls": (
        f"{_SURFSHARK}::test_settings_reach_the_line",
        f"{_SURFSHARK_LINE}::test_nodes_used_by_other_programs_are_left_to_them",
    ),
    "network.surfshark.idle_minutes": (
        f"{_SURFSHARK}::test_settings_reach_the_line",
        f"{_SURFSHARK_LINE}::test_connects_on_first_use_and_disconnects_when_idle",
    ),
    "scraping.site_config.*.accounts.*.enabled": (
        f"{_ACCOUNTS}::test_without_other_accounts_nothing_is_bound",
        f"{_ACCOUNT_ROUTES}::test_connections_page_has_one_row_per_account",
    ),
    "scraping.site_config.*.accounts.*.exits": (
        f"{_ACCOUNTS}::test_scrapes_alternate_and_never_mix_accounts",
        f"{_ACCOUNT_ROUTES}::test_login_window_exit_matches_the_scraping_exit",
    ),
    "scraping.site_config.*.accounts.*.cookie": (f"{_ACCOUNTS}::test_scrapes_alternate_and_never_mix_accounts",),
    "scraping.site_config.*.accounts.*.cookie_expires": (f"{_ACCOUNT_ROUTES}::test_import_goes_to_the_chosen_account",),
    "scraping.site_config.*.accounts.*.login_username": (
        f"{_ACCOUNT_ROUTES}::test_login_window_uses_the_account_login_exit_and_profile",
    ),
    "scraping.site_config.*.accounts.*.login_password": (
        f"{_ACCOUNT_ROUTES}::test_login_window_uses_the_account_login_exit_and_profile",
    ),
    "scraping.site_config.*.accounts.*.hourly_limit": (f"{_ACCOUNTS}::test_budgets_are_counted_per_account",),
    "scraping.site_config.*.accounts.*.daily_limit": (f"{_ACCOUNTS}::test_budgets_are_counted_per_account",),
    "scraping.site_config.*.exit_region": (f"{_PROXY_POOL}::TestPlanExpansion::test_expansion",),
    "scraping.site_config.*.rate_limit_scope": (
        f"{_PROXY_POOL}::TestWebClientIntegration::test_scope_site_shares_one_limiter_and_scope_exit_splits_per_group",
    ),
    "scraping.site_config.*.sticky_exit": (
        f"{_PROXY_POOL}::TestBegin::test_non_sticky_prefers_least_inflight_then_oldest_use",
        f"{_PROXY_POOL}::TestBegin::test_sticky_keeps_exit_until_it_goes_down",
    ),
    "scraping.site_config.*.languages": (
        "tests/crawlers/test_wikipedia_actor.py::test_entry_language_config_overrides_default",
        "tests/crawlers/test_wikipedia_actor.py::test_entry_language_narrowed_list_without_sitelink",
    ),
    # --- 评分 ---
    "rating.mode": ("tests/aggregate/test_rating.py::test_compute_rating",),
    "rating.prior_mean": (f"{_BEHAVIOR_NEW}::test_rating_prior_mean_shrinks_toward_prior",),
    "rating.min_votes": ("tests/aggregate/test_rating.py::test_compute_rating",),
    "rating.assumed_votes": ("tests/aggregate/test_rating.py::test_compute_rating",),
    "rating.max_votes_per_site": ("tests/aggregate/test_rating.py::test_compute_rating",),
    # --- 媒体服务器 ---
    "media_server.url": (
        f"{_ACTOR_SCRAPE}::test_actor_scrape_enqueues_media_server_push",
        f"{_ACTOR_SCRAPE}::test_actor_scrape_skips_push_when_unconfigured",
    ),
    "media_server.api_key": (
        f"{_ACTOR_SCRAPE}::test_actor_scrape_enqueues_media_server_push",
        f"{_ACTOR_SCRAPE}::test_actor_scrape_skips_push_when_unconfigured",
    ),
    "media_server.carry_bif": (f"{_FILE_OPS}::test_bif_follows_video",),
    "media_server.playback_page_size": ("tests/media_server/test_client.py::test_playback_page_size_setting",),
    "media_server.refresh_after_nfo": ("tests/test_media_server_refresh.py::test_written_nfo_refreshes_the_emby_item",),
    # --- NFO ---
    "nfo.tags.*.element": (f"{_NFO_WRITE}::test_write_nfo_tag_category_by_element",),
    "nfo.write_set": (
        f"{_NFO_WRITE}::test_write_nfo_defaults_keep_kodi_layout",
        f"{_NFO_WRITE}::test_write_nfo_emby_options",
    ),
    "nfo.male_actors": (
        f"{_NFO_WRITE}::test_write_nfo_skips_male_actors_by_default",
        f"{_NFO_WRITE}::test_write_nfo_male_actors_setting_true_writes_all",
    ),
    "nfo.series_folder_check": (
        "tests/handlers/test_series_folder_organize.py::test_switch_off_organizes_as_usual",
        "tests/handlers/test_series_folder_organize.py::test_mismatch_holds_file",
    ),
    "nfo.duplicate_check": (
        "tests/handlers/test_duplicate_organize.py::test_switch_off_organizes_as_usual",
        "tests/handlers/test_duplicate_organize.py::test_duplicate_holds_file",
    ),
    "nfo.gate_disabled_kinds": (
        "tests/handlers/test_unresolved_organize.py::test_gate_kind_removed_lets_file_through",
        "tests/handlers/test_unresolved_organize.py::test_unresolved_holds_file",
    ),
    "nfo.version_folders": ("tests/organize/test_duplicates.py::test_version_folders_setting",),
    "nfo.lockdata": (
        f"{_NFO_WRITE}::test_write_nfo_defaults_keep_kodi_layout",
        f"{_NFO_WRITE}::test_write_nfo_emby_options",
    ),
    "nfo.mpaa": (
        f"{_NFO_WRITE}::test_write_nfo_defaults_keep_kodi_layout",
        f"{_NFO_WRITE}::test_write_nfo_emby_options",
    ),
    "nfo.backup_existing": (f"{_FILE_OPS}::test_nfo_backup_before_overwrite",),
    # --- 旧 NFO 导入 ---
    "nfo_import.auto_on_scrape": (f"{_LEGACY_NFO}::test_auto_on_scrape_reads_the_nfo_only_to_fill_what_is_missing",),
    "nfo_import.min_confidence": (
        "tests/aggregate/test_unmask_llm.py::test_apply_rulings_respects_threshold_and_records_method",
    ),
    "nfo_import.llm_enabled": ("tests/llm/test_claude_cli.py::test_build_adjudicator_provider_switch",),
    "nfo_import.provider": ("tests/llm/test_claude_cli.py::test_build_adjudicator_provider_switch",),
    "nfo_import.fallback_model": ("tests/llm/test_router.py::test_unmask_incomplete_asks_backup_for_the_whole_batch",),
    "nfo_import.task_models.*.provider": (
        "tests/llm/test_router.py::test_task_override_falls_back_to_the_shared_settings",
    ),
    "nfo_import.task_models.*.model": (
        "tests/llm/test_router.py::test_task_override_falls_back_to_the_shared_settings",
    ),
    "nfo_import.task_models.*.fallback_model": (
        "tests/llm/test_router.py::test_task_override_falls_back_to_the_shared_settings",
    ),
    "nfo_import.fallback_skip_minutes": (
        "tests/llm/test_router.py::test_missing_model_is_skipped_for_the_configured_minutes",
    ),
    # --- 分类查重 ---
    "facet_dedup.min_confidence": (f"{_FACET_DEDUP}::test_llm_group_follows_confidence_and_switch",),
    "facet_dedup.auto_merge": (f"{_FACET_DEDUP}::test_llm_group_follows_confidence_and_switch",),
    "facet_dedup.batch_confirm_threshold": (
        "tests/api/test_facet_dedup_reviews.py::test_batch_suggestions_list_only_high_confidence_llm_groups_and_confirm_merges_them",
    ),
    "facet_dedup.sync_nfo": (
        f"{_FACET_DEDUP}::test_same_key_groups_merge_without_llm",
        f"{_FACET_DEDUP}::test_sync_nfo_off_queues_nothing",
    ),
    "facet_dedup.actor_name_check": (
        "tests/handlers/test_actor_stage_name.py::test_name_check_follows_actor_name_check_setting",
    ),
    "facet_dedup.auto_after_batch": (
        "tests/scheduler/test_post_batch_dedup.py::test_switch_off_does_not_trigger",
        "tests/scheduler/test_post_batch_dedup.py::test_finished_batch_queues_director_actor_dedup_and_site_id_merge",
    ),
    "facet_dedup.actor_single_source_min": (
        "tests/handlers/test_actor_stage_name.py::test_single_source_with_one_film_merges_and_records_basis",
        "tests/aggregate/test_actor_dup.py::test_single_source_with_cross_credit_is_strong",
    ),
    "facet_dedup.serial_tag_exclude": (
        f"{_FACET_DEDUP}::test_serial_tag_exclusion_list_and_min_variants_are_configurable",
    ),
    "facet_dedup.serial_tag_min_variants": (
        f"{_FACET_DEDUP}::test_serial_tag_exclusion_list_and_min_variants_are_configurable",
    ),
    "facet_dedup.variant_auto_merge_kinds": (
        f"{_FACET_DEDUP}::test_director_variants_merge_only_for_configured_kinds",
    ),
    "facet_dedup.variant_auto_min_confidence": (
        f"{_FACET_DEDUP}::test_director_variants_merge_only_for_configured_kinds",
    ),
    "facet_names.enabled": ("tests/handlers/test_facet_names_sync.py::test_enabled_setting_gates_the_task",),
    "facet_names.studio_order": ("tests/handlers/test_facet_names_sync.py::test_studio_order_changes_display_name",),
    "facet_names.publisher_order": (
        "tests/handlers/test_facet_names_sync.py::test_publisher_order_changes_display_name",
    ),
    "facet_names.exclude.studio": (
        "tests/handlers/test_facet_names_sync.py::test_exclude_setting_keeps_names_and_drops_the_existing_auto_rule",
    ),
    "facet_names.exclude.publisher": (
        "tests/handlers/test_facet_names_sync.py::test_exclude_setting_keeps_names_and_drops_the_existing_auto_rule",
    ),
    "facet_names.sync_after_r18_import": (
        "tests/handlers/test_facet_names_sync.py::test_r18_import_followup_follows_setting",
    ),
    # --- 更新模式: 自动更新文件标记 (fork) ---
    "file_marks.auto_update": (
        "tests/api/test_auto_file_marks.py::test_ineligible_or_disabled_does_not_queue",
        "tests/api/test_auto_file_marks.py::test_subtitle_added_queues_one_task",
    ),
    "file_marks.settle_seconds": (
        "tests/api/test_auto_file_marks.py::test_settling_subtitle_is_deferred_then_triggers",
    ),
    # --- 变性/伪娘类演员标记 (fork) ---
    "javlibrary_sync.enabled": (
        "tests/javlibrary_sync/test_auto_handler.py::test_handler_disabled_does_nothing",
        "tests/javlibrary_sync/test_auto_handler.py::test_tick_disabled_never_queues_and_cron_change_recomputes",
        "tests/api/test_javlibrary_sync.py::test_run_refused_while_disabled",
    ),
    "javlibrary_sync.interval_min_s": (
        "tests/javlibrary_sync/test_executor.py::test_intervals_between_films_and_between_list_pages",
    ),
    "javlibrary_sync.interval_max_s": (
        "tests/javlibrary_sync/test_executor.py::test_intervals_between_films_and_between_list_pages",
    ),
    "javlibrary_sync.list_interval_min_s": (
        "tests/javlibrary_sync/test_executor.py::test_intervals_between_films_and_between_list_pages",
    ),
    "javlibrary_sync.list_interval_max_s": (
        "tests/javlibrary_sync/test_executor.py::test_intervals_between_films_and_between_list_pages",
    ),
    "javlibrary_sync.cron": (
        "tests/javlibrary_sync/test_auto_handler.py::test_tick_disabled_never_queues_and_cron_change_recomputes",
    ),
    # --- 论坛下载 (fork) ---
    "forum.cron_local": ("tests/forum/test_handler_auto.py::test_local_cron_fires_at_local_time",),
    "forum.enabled": (
        "tests/forum/test_handler_auto.py::test_disabled_never_touches_the_site",
        "tests/forum/test_handler_auto.py::test_auto_disabled_never_queues_and_skips_active",
        "tests/api/test_forum.py::test_run_refused_while_disabled_and_no_duplicate",
    ),
    "forum.base_url": ("tests/forum/test_browser.py::test_base_url_decides_the_visited_address",),
    "forum.login_username": ("tests/api/test_forum.py::test_login_requires_credentials_and_runs_with_visible_window",),
    "forum.login_password": ("tests/api/test_forum.py::test_login_requires_credentials_and_runs_with_visible_window",),
    "forum.cron": ("tests/forum/test_handler_auto.py::test_auto_follows_the_cron_setting_in_utc",),
    "forum.daily_limit_per_board": ("tests/forum/test_executor.py::test_daily_limit_setting_caps_below_site_limit",),
    "forum.stop_min_quality": (
        "tests/forum/test_executor.py::test_stop_min_quality_decides_whether_a_found_post_stops_tracking",
    ),
    "forum.stop_require_subtitle": (
        "tests/forum/test_executor.py::test_stop_require_subtitle_decides_whether_a_found_post_stops_tracking",
    ),
    "forum.request_gap_min_s": ("tests/forum/test_executor.py::test_gaps_between_requests_use_configured_range",),
    "forum.request_gap_max_s": ("tests/forum/test_executor.py::test_gaps_between_requests_use_configured_range",),
    "forum.search_min_interval_s": ("tests/forum/test_browser.py::test_min_interval_between_searches",),
    "forum.search_cooldown_default_s": ("tests/forum/test_browser.py::test_cooldown_without_seconds_uses_default",),
    "forum.search_cooldown_max_s": ("tests/forum/test_browser.py::test_cooldown_wait_is_capped",),
    "forum.source_priority": ("tests/api/test_forum.py::test_first_only_follows_the_priority_setting",),
    "forum.window_mode": ("tests/forum/test_browser.py::test_launch_options_follow_proxy_and_window_mode",),
    "forum.idle_minutes": ("tests/forum/test_browser.py::test_user_active_defers_without_launching_browser",),
    "performer_flag.recompute_max_wait_hours": (
        "tests/performer_flag/test_sync_and_handler.py::test_recompute_stops_waiting_for_scrapes_after_the_limit",
    ),
    "forum.keepalive_hours": ("tests/forum/test_handler_auto.py::test_auto_keeps_the_session_alive",),
    "forum.keepalive_idle_minutes": ("tests/forum/test_handler_auto.py::test_keepalive_waits_until_the_user_has_left",),
    "forum.keepalive_retry_minutes": (
        "tests/forum/test_handler_auto.py::test_keepalive_waits_until_the_user_has_left",
    ),
    "forum.post_order": ("tests/api/test_forum.py::test_quality_example_quality_first",),
    "forum.quality_priority": ("tests/api/test_forum.py::test_quality_priority_setting_reorders_and_is_validated",),
    "forum.proxy": ("tests/forum/test_browser.py::test_launch_options_follow_proxy_and_window_mode",),
    "dependencies.check_updates": ("tests/dependencies/test_service.py::test_periodic_checks_can_be_turned_off",),
    "dependencies.check_every_days": ("tests/dependencies/test_service.py::test_checks_every_given_number_of_days",),
    "dependencies.auto_update": ("tests/dependencies/test_service.py::test_only_chosen_programs_update_themselves",),
    "cloud115.login_username": ("tests/cloud115/test_password_login.py::test_password_login_uses_settings",),
    "cloud115.login_password": ("tests/cloud115/test_password_login.py::test_password_login_uses_settings",),
    "cloud115.login_app": ("tests/api/test_cloud115.py::test_qr_login_status_and_logout",),
    "cloud115.list_api": ("tests/cloud115/test_rules.py::test_build_web_api_follows_settings",),
    "cloud115.exclude_paths": ("tests/cloud115/test_flow.py::test_scan_and_plan_follow_settings",),
    "cloud115.include_paths": ("tests/cloud115/test_flow.py::test_scan_and_plan_follow_settings",),
    "cloud115.archive_groups": ("tests/cloud115/test_layout.py::test_folders_follow_the_groups_in_settings",),
    "cloud115.sources": ("tests/cloud115/test_versions.py::test_version_follows_the_settings",),
    "cloud115.crack_models": ("tests/cloud115/test_versions.py::test_version_follows_the_settings",),
    "cloud115.folder_rules": ("tests/cloud115/test_versions.py::test_version_follows_the_settings",),
    "cloud115.trusted_paths": ("tests/cloud115/test_flow.py::test_unverified_films_are_kept_apart",),
    "cloud115.unverified_folder": ("tests/cloud115/test_flow.py::test_scan_and_plan_follow_settings",),
    "cloud115.unsorted_folder": ("tests/cloud115/test_layout.py::test_folders_follow_the_groups_in_settings",),
    "cloud115.archive_mode": ("tests/cloud115/test_copy_mode.py::test_organize_by_mode",),
    "cloud115.archive_root": ("tests/cloud115/test_flow.py::test_scan_and_plan_follow_settings",),
    "cloud115.page_size": ("tests/cloud115/test_flow.py::test_scan_and_plan_follow_settings",),
    "cloud115.request_gap_min_s": ("tests/cloud115/test_rules.py::test_build_web_api_follows_settings",),
    "cloud115.request_gap_max_s": ("tests/cloud115/test_rules.py::test_build_web_api_follows_settings",),
    "cloud115.ops_per_run": ("tests/cloud115/test_flow.py::test_step_limit_stops_and_next_run_continues",),
    "cloud115.video_extensions": ("tests/cloud115/test_rules.py::test_extension_and_keyword_settings",),
    "cloud115.subtitle_extensions": ("tests/cloud115/test_rules.py::test_extension_and_keyword_settings",),
    "cloud115.junk_extensions": ("tests/cloud115/test_rules.py::test_extension_and_keyword_settings",),
    "cloud115.junk_keywords": ("tests/cloud115/test_rules.py::test_extension_and_keyword_settings",),
    "cloud115.junk_keyword_max_mb": ("tests/cloud115/test_rules.py::test_extension_and_keyword_settings",),
    "cloud115.proxy": ("tests/cloud115/test_rules.py::test_build_web_api_follows_settings",),
    "cloud115.repack_downloads": ("tests/cloud115/repack/test_service.py::test_lines_follow_settings_while_running",),
    "cloud115.repack_uploads": ("tests/cloud115/repack/test_service.py::test_lines_follow_settings_while_running",),
    "cloud115.repack_daily_gb": ("tests/cloud115/repack/test_service.py::test_daily_limit_waits_until_raised",),
    "cloud115.repack_folder": (
        "tests/cloud115/repack/test_service.py::test_moved_work_folder_leaves_nothing_behind",
        "tests/cloud115/repack/test_service.py::test_not_ready",
    ),
    "cloud115.repack_max_gb": ("tests/cloud115/repack/test_service.py::test_too_big_for_the_work_folder",),
    "cloud115.repack_proxy": ("tests/cloud115/repack/test_service.py::test_each_connection_uses_the_set_proxy",),
    "cloud115.repack_download_direct": (
        "tests/cloud115/repack/test_service.py::test_each_connection_uses_the_set_proxy",
    ),
    "cloud115.upload_discards": (
        "tests/cloud115/jobs/test_service.py::test_discards_are_queued_once_when_the_setting_is_on",
    ),
    "cloud115.fetch_folder": ("tests/cloud115/jobs/test_relocate.py::test_fetched_films_follow_the_folder",),
    "cloud115.replace_blocking_tasks": (
        "tests/cloud115/jobs/test_cloud.py::test_a_blocking_old_task_is_replaced_only_when_allowed",
    ),
    "cloud115.cloud_folder": ("tests/cloud115/jobs/test_cloud.py::test_downloaded_films_follow_the_cloud_folder",),
    "cloud115.repack_line_city": (
        "tests/cloud115/repack/test_service.py::test_transfers_go_through_the_dedicated_line",
        "tests/net/test_surfshark_city.py::test_city_that_cannot_be_used",
    ),
    # --- 合集识别 (fork) ---
    "compilation.enabled": (
        "tests/compilation/test_library.py::test_handler_when_disabled_or_without_data_dir",
        "tests/compilation/test_library.py::test_auto_queues_once_and_only_when_enabled",
    ),
    "compilation.lookup": ("tests/compilation/test_library.py::test_lookup_settings",),
    "compilation.lookup_requests": ("tests/compilation/test_library.py::test_lookup_settings",),
    "compilation.folder": ("tests/compilation/test_placement.py::test_compilations_leave_for_their_own_folders",),
    "compilation.series_folder": (
        "tests/compilation/test_placement.py::test_compilations_leave_for_their_own_folders",
    ),
    "compilation.folder_kinds": ("tests/compilation/test_placement.py::test_nothing_is_split_off",),
    "compilation.sound_take": ("tests/compilation/test_sound_service.py::test_transcoded_files_are_taken_at_any_hour",),
    "compilation.sound_find": ("tests/compilation/test_sound_service.py::test_comparing_can_be_off_while_taking",),
    "compilation.sound_fill": ("tests/compilation/test_sound_service.py::test_settings_decide_what_is_taken",),
    "compilation.sound_hours_start": (
        "tests/compilation/test_sound_service.py::test_library_waits_for_its_hours_but_the_user_does_not",
    ),
    "compilation.sound_hours_end": (
        "tests/compilation/test_sound_service.py::test_library_waits_for_its_hours_but_the_user_does_not",
    ),
    "compilation.list_in_plot": ("tests/compilation/test_contents.py::test_plot_lists_what_is_known",),
    "performer_flag.enabled": (
        "tests/performer_flag/test_sync_and_handler.py::test_handler_disabled_does_nothing",
        "tests/performer_flag/test_sync_and_handler.py::test_scrape_and_alias_changes_only_mark_pending_recompute_is_queued_by_auto_loop",
    ),
    "performer_flag.av_somurie": ("tests/performer_flag/test_sync_and_handler.py::test_handler_source_switches",),
    "performer_flag.nhpedia": ("tests/performer_flag/test_sync_and_handler.py::test_handler_source_switches",),
    "transcode.output_folder": ("tests/transcode/test_service.py::test_nothing_happens_without_a_folder",),
    "transcode.profile": ("tests/transcode/test_runner.py::test_the_chosen_profile_and_the_library_copy_decide",),
    "transcode.profiles.*.max_loss": (
        "tests/transcode/test_quality.py::test_each_part_of_the_goal_changes_the_choice",
    ),
    "transcode.profiles.*.max_loss_worst": (
        "tests/transcode/test_quality.py::test_each_part_of_the_goal_changes_the_choice",
    ),
    "transcode.profiles.*.good_enough": (
        "tests/transcode/test_quality.py::test_each_part_of_the_goal_changes_the_choice",
    ),
    "transcode.profiles.*.beat_library": (
        "tests/transcode/test_runner.py::test_the_chosen_profile_and_the_library_copy_decide",
    ),
    "transcode.remind_size_percent": ("tests/api/test_transcode.py::test_near_source_follows_the_setting",),
    "transcode.hours_start": ("tests/transcode/test_service.py::test_hours",),
    "transcode.hours_end": ("tests/transcode/test_service.py::test_hours",),
    "transcode.hardware_decode": ("tests/transcode/test_encoder.py::test_hardware_decoding_is_optional",),
    "transcode.score_threads": ("tests/transcode/test_encoder.py::test_scoring_uses_the_set_number_of_threads",),
    "transcode.min_free_memory_gb": ("tests/transcode/test_service.py::test_waits_for_hours_and_memory",),
    "transcode.auto_fetched": ("tests/transcode/test_service.py::test_fetched_originals_queue_themselves_once",),
    "transcode.take_repacked": ("tests/cloud115/repack/test_intake.py::test_switched_off",),
    "transcode.take_max_gb": ("tests/cloud115/repack/test_intake.py::test_waits_when_full",),
    "transcode.source_folder": ("tests/transcode/test_turn.py::test_originals_go_under_their_source",),
    "transcode.replaced_folder": ("tests/transcode/test_replace.py::test_needs_a_folder_outside_the_library",),
    "transcode.upload_replaced": (
        "tests/cloud115/jobs/test_transcoded_upload.py::test_queues_itself_once_for_each_replacement",
    ),
    "performer_flag.av_somurie_min_kept_ratio": (
        "tests/performer_flag/test_sync_and_handler.py::test_min_kept_ratio_setting_moves_both_guards",
    ),
    "performer_flag.auto_sync": (
        "tests/performer_flag/test_sync_and_handler.py::test_auto_tick_respects_switches_and_does_not_double_queue",
    ),
    "performer_flag.sync_interval_days": ("tests/performer_flag/test_sync_and_handler.py::test_auto_sync_due_rules",),
    "performer_flag.nhpedia_pages_per_run": (
        "tests/performer_flag/test_sync_and_handler.py::test_nhpedia_sync_fetches_in_batches_and_marks_pages",
    ),
    "performer_flag.recompute_min_interval_minutes": (
        "tests/performer_flag/test_sync_and_handler.py::test_recompute_min_interval_merges_pending_marks",
    ),
    "performer_flag.nhpedia_refresh_days": ("tests/performer_flag/test_sync_and_handler.py::test_auto_sync_due_rules",),
    "performer_flag.min_common_works": (
        "tests/performer_flag/test_judge.py::test_min_common_works_and_small_entry_and_short_name_are_configurable",
    ),
    "performer_flag.min_common_ratio": ("tests/performer_flag/test_judge.py::test_ratio_threshold_is_configurable",),
    "performer_flag.small_entry_max_works": (
        "tests/performer_flag/test_judge.py::test_min_common_works_and_small_entry_and_short_name_are_configurable",
    ),
    "performer_flag.short_name_max_len": (
        "tests/performer_flag/test_judge.py::test_min_common_works_and_small_entry_and_short_name_are_configurable",
    ),
    "actor_scraping.height_review_gap_cm": (
        "tests/aggregate/test_birthday_precision.py::test_height_within_gap_uses_tier_then_order_and_not_review",
    ),
    "actor_scraping.birthday_placeholder_detect": (
        "tests/aggregate/test_birthday_precision.py::test_load_table_respects_detect_switch_manual_and_refresh",
    ),
    "actor_scraping.birthday_placeholder_manual": (
        "tests/aggregate/test_birthday_precision.py::test_load_table_respects_detect_switch_manual_and_refresh",
    ),
    "actor_scraping.birthday_placeholder_refresh_days": (
        "tests/aggregate/test_birthday_precision.py::test_load_table_respects_detect_switch_manual_and_refresh",
    ),
    "actor_scraping.birthday_placeholder_md_factor": (
        "tests/aggregate/test_birthday_precision.py::test_detection_parameters_change_the_result",
    ),
    "actor_scraping.birthday_placeholder_day_factor": (
        "tests/aggregate/test_birthday_precision.py::test_detection_parameters_change_the_result",
    ),
    "actor_scraping.birthday_placeholder_min_sample": (
        "tests/aggregate/test_birthday_precision.py::test_detection_parameters_change_the_result",
    ),
    "actor_scraping.birthday_placeholder_min_count": (
        "tests/aggregate/test_birthday_precision.py::test_detection_parameters_change_the_result",
    ),
    "actor_scraping.identity_foreign_conflict_ratio": (
        "tests/aggregate/test_actor_identity_rules.py::test_official_conflict_ratio_decides_foreign_and_is_configurable",
    ),
    "actor_scraping.identity_short_name_min_films": (
        "tests/aggregate/test_actor_identity_name_backed.py::test_short_name_body_needs_films_and_an_unexplained_value",
    ),
    "actor_scraping.identity_birth_year_conflict": (
        "tests/aggregate/test_actor_identity_name_backed.py::test_conflict_thresholds_are_configurable",
    ),
    "actor_scraping.identity_height_conflict_cm": (
        "tests/aggregate/test_actor_identity_name_backed.py::test_conflict_thresholds_are_configurable",
    ),
    "actor_scraping.identity_female_only_sites": (
        "tests/aggregate/test_actor_identity_rules.py::test_female_only_sites_setting_controls_female_evidence",
    ),
    "actor_scraping.identity_ts_genres": (
        "tests/aggregate/test_actor_identity_rules.py::test_film_gender_hits_reads_official_javlibrary_and_ts_tags",
    ),
    "actor_scraping.identity_virtual_genres": (
        "tests/aggregate/test_actor_identity_rules.py::test_virtual_work_by_genre_maker_and_title_keyword_are_configurable",
    ),
    "actor_scraping.identity_virtual_makers": (
        "tests/aggregate/test_actor_identity_rules.py::test_virtual_work_by_genre_maker_and_title_keyword_are_configurable",
    ),
    "actor_scraping.identity_virtual_title_keywords": (
        "tests/aggregate/test_actor_identity_rules.py::test_virtual_work_by_genre_maker_and_title_keyword_are_configurable",
    ),
    "actor_scraping.identity_virtual_keyword_min_films": (
        "tests/aggregate/test_actor_identity_rules.py::test_title_keyword_alone_needs_enough_films_to_mark_virtual",
    ),
    "actor_scraping.identity_anonymous_patterns": (
        "tests/aggregate/test_actor_identity_rules.py::test_anonymous_patterns_setting",
    ),
    "actor_scraping.identity_official_extra_min_groups": (
        "tests/aggregate/test_actor_identity_rules.py::test_extra_name_kept_only_with_enough_independent_non_official_sources",
    ),
    "actor_scraping.birthday_placeholder_cross_check": (
        "tests/handlers/test_birthday_placeholder_cross_check.py::test_cross_check_switch_controls_which_candidates_are_stored",
    ),
    "actor_scraping.birthday_placeholder_cross_min_pairs": (
        "tests/aggregate/test_actor_identity_rules.py::test_cross_check_parameters_and_unverified_are_kept",
    ),
    "actor_scraping.birthday_placeholder_cross_min_conflict_ratio": (
        "tests/aggregate/test_actor_identity_rules.py::test_cross_check_parameters_and_unverified_are_kept",
    ),
    # --- 演员刮削 ---
    "actor_scraping.auto_scrape": (
        "tests/handlers/test_scrape_chain.py::test_scrape_enqueues_actor_tasks_for_unscraped_actors",
        "tests/handlers/test_scrape_chain.py::test_scrape_no_chain_when_disabled",
    ),
    "actor_scraping.download_images": (f"{_ACTOR_SCRAPE}::test_download_images_switch_decides_avatar_download",),
    "actor_scraping.auto_push": (f"{_ACTOR_SCRAPE}::test_auto_push_switch_decides_push_followup",),
    "actor_scraping.defer_slow_sites": (
        "tests/handlers/test_actor_defer.py::test_defer_switch_off_waits_for_javdb_like_before",
        "tests/handlers/test_actor_defer.py::test_javdb_queue_over_cap_finishes_others_then_followup_fills_javdb_fields",
    ),
    "actor_scraping.defer_max_wait_seconds": (
        "tests/handlers/test_actor_defer.py::test_javdb_queue_over_cap_finishes_others_then_followup_fills_javdb_fields",
    ),
    "actor_scraping.javdb_mode": (
        "tests/handlers/test_actor_javdb_gate.py::test_on_demand_skips_javdb_unless_needed_or_asked",
        "tests/handlers/test_actor_defer.py::test_javdb_queue_over_cap_finishes_others_then_followup_fills_javdb_fields",
    ),
    "actor_scraping.fill_only_mode": (
        "tests/handlers/test_actor_fill_gate.py::test_wiki_is_skipped_when_two_sources_agree_and_asked_by_hand",
        "tests/handlers/test_actor_fill_gate.py::test_wiki_is_asked_when_a_field_is_still_empty_or_mode_is_always",
    ),
    "actor_scraping.identity_name_link_min": ("tests/aggregate/test_actor_name_links.py::test_name_link_min_setting",),
    "actor_scraping.off_era_before_days": ("tests/aggregate/test_tunable_settings.py::test_off_era_days",),
    "actor_scraping.off_era_after_days": ("tests/aggregate/test_tunable_settings.py::test_off_era_days",),
    "actor_scraping.overview_min_sentences": (
        "tests/aggregate/test_tunable_settings.py::test_overview_min_sentences_and_paragraph_chars",
    ),
    "actor_scraping.overview_paragraph_chars": (
        "tests/aggregate/test_tunable_settings.py::test_overview_min_sentences_and_paragraph_chars",
    ),
    "actor_scraping.recut_prefix_ratio": ("tests/aggregate/test_tunable_settings.py::test_recut_prefix_settings",),
    "actor_scraping.recut_prefix_min_samples": (
        "tests/aggregate/test_tunable_settings.py::test_recut_prefix_settings",
    ),
    "actor_scraping.reissue_prefix_ratio": ("tests/aggregate/test_tunable_settings.py::test_reissue_prefix_settings",),
    "actor_scraping.reissue_prefix_min_works": (
        "tests/aggregate/test_tunable_settings.py::test_reissue_prefix_settings",
    ),
    "scraping.series_near_min_chars": ("tests/aggregate/test_tunable_settings.py::test_series_near_settings",),
    "scraping.series_near_share": ("tests/aggregate/test_tunable_settings.py::test_series_near_settings",),
    "actor_scraping.repost_gap_days": (
        "tests/aggregate/test_stage_name_usage.py::test_repost_gap_days_decides_whether_an_earlier_date_counts",
    ),
    "actor_scraping.name_period_gap_days": (
        "tests/aggregate/test_stage_name_usage.py::test_name_period_gap_days_decides_whether_a_name_stayed_in_use",
    ),
    "actor_scraping.retry_exhausted_days": (
        "tests/handlers/test_actor_retry.py::test_exhausted_retry_interval_is_a_setting",
    ),
    "actor_scraping.misfiled_merge_min_films": (
        "tests/db/test_actor_unmerge.py::test_misfiled_merge_film_threshold_is_a_setting",
    ),
    "actor_scraping.costar_oldest_margin_days": (
        "tests/db/test_costar_records.py::test_identity_check_ignores_a_number_listed_only_after_the_film",
    ),
    "actor_scraping.cache_max_age_days": (
        "tests/handlers/test_actor_identity_recheck.py::test_fresh_cached_snapshot_is_reused",
        "tests/handlers/test_actor_identity_recheck.py::test_snapshot_older_than_the_limit_is_refetched",
        "tests/handlers/test_actor_identity_recheck.py::test_zero_days_disables_the_age_check",
    ),
    "actor_scraping.withdraw_untrusted": (
        "tests/handlers/test_actor_withdraw.py::test_scrape_withdraws_held_site_data_and_can_revert",
    ),
    # --- 网络 ---
    "network.surfshark.private_key": ("tests/net/test_surfshark_city.py::test_city_joins_the_account_and_the_list",),
    "network.surfshark.address": ("tests/net/test_surfshark_city.py::test_city_joins_the_account_and_the_list",),
    "network.proxy": (f"{_BEHAVIOR_NEW}::test_network_proxy_reaches_requests",),
    "network.timeout": (f"{_BEHAVIOR_NEW}::test_network_timeout_reaches_requests",),
    "network.max_retries": (f"{_BEHAVIOR_NEW}::test_network_max_retries_sets_attempt_count",),
    "network.challenge_rotations": ("tests/net/test_fingerprint_rotation.py::test_setting_challenge_rotations",),
    "network.rate_header_adapt": ("tests/net/test_rate_headers.py::test_setting_adapt_switches_waiting",),
    "network.rate_header_slow_fraction": (
        "tests/net/test_rate_headers.py::test_setting_slow_fraction_moves_threshold",
    ),
    "network.rate_header_max_wait_seconds": ("tests/net/test_rate_headers.py::test_setting_max_wait_caps_waiting",),
    "network.host_gate_actor_first": (f"{_BEHAVIOR_NEW}::test_network_host_gate_actor_first_orders_gate_queue",),
    "network.tls_insecure_hosts": (
        "tests/net/test_http.py::TestTlsVerify::test_network_stack_wires_setting",
        "tests/net/test_http.py::TestTlsVerify::test_request_passes_verify_per_host",
    ),
    "access.allowed_hosts": (
        "tests/api/test_access_settings.py::test_allowed_hosts",
        "tests/api/test_client_access.py::TestMiddleware::test_api_refuses_unknown_host_name",
    ),  # (fork)
    "access.ui_session_days": ("tests/api/test_access_settings.py::test_session_lifetime",),  # (fork)
    "access.ui_session_max": ("tests/api/test_access_settings.py::test_session_count",),  # (fork)
    "access.ui_launch_nonce_seconds": ("tests/api/test_access_settings.py::test_launch_nonce_lifetime",),  # (fork)
    "access.ui_launch_interval_seconds": ("tests/api/test_access_settings.py::test_launch_interval",),  # (fork)
    "access.ui_pair_request_minutes": ("tests/api/test_access_settings.py::test_pair_request_lifetime",),  # (fork)
    "access.ui_pending_limit": ("tests/api/test_access_settings.py::test_pending_limit",),  # (fork)
    "access.ui_approve_max_failures": ("tests/api/test_access_settings.py::test_approve_failure_limit",),  # (fork)
    "access.ui_approve_lock_minutes": ("tests/api/test_access_settings.py::test_approve_lock_time",),  # (fork)
    "access.unattended_default_hours": ("tests/api/test_access_settings.py::test_unattended_default_hours",),  # (fork)
    "access.allowed_networks": (  # (fork)
        "tests/api/test_client_access.py::TestCreateApp::test_allowed_networks_setting_decides_access",
        "tests/api/test_client_access.py::TestMiddleware::test_setting_applies_without_restart",
    ),
    "network.rate_limits": ("tests/net/test_http.py::TestRateLimiters::test_from_config_network_rate_overrides",),
    "network.default_rate_limit": (
        "tests/api/test_rate_limiters.py::test_build_network_stack_propagates_default_rate",
    ),
    # --- 其它功能分区 ---
    "semantic.auto_maintain": (
        "tests/semantic/test_service.py::test_auto_maintain_off_only_invalidates",
        "tests/semantic/test_service.py::test_auto_maintain_on_reindexes_changed_entry",
    ),
    "feature_tags.favorite": (
        "tests/api/test_metadata_batch.py::TestMetadataBatchHttp::test_favorite_follows_configured_name",
    ),
    "name_zh.enabled": (
        "tests/localized_names/test_generate.py::test_disabled_and_no_translator",
        "tests/api/test_localized_names.py::test_localized_names_api",
    ),
    "name_zh.target": ("tests/localized_names/test_generate.py::test_manual_wins_and_survives_target_switch",),
    "name_zh.translate_title": (
        "tests/localized_names/test_generate.py::test_rules_then_machine",
        "tests/api/test_localized_names.py::test_localized_names_api",
    ),
    "name_zh.machine_kinds": ("tests/localized_names/test_generate.py::test_rules_then_machine",),
    "name_zh.min_sources": ("tests/localized_names/test_rules.py::test_agree",),
    "name_zh.mdcx_actor_url": ("tests/localized_names/test_generate.py::test_load_mdcx_refresh",),
    "name_zh.cron": ("tests/localized_names/test_generate.py::test_auto_machine_follows_cron",),
    "name_zh.machine_minutes": ("tests/localized_names/test_generate.py::test_machine_minutes_limit",),
    "name_zh.nfo_title": ("tests/localized_names/test_generate.py::test_nfo_view",),
    "name_zh.nfo_actors": ("tests/localized_names/test_generate.py::test_nfo_view",),
    "name_zh.nfo_series": ("tests/localized_names/test_generate.py::test_nfo_view",),
    "name_zh.nfo_studio": ("tests/localized_names/test_generate.py::test_nfo_view",),
    "name_zh.nfo_publisher": ("tests/localized_names/test_generate.py::test_nfo_view",),
    "release_versions.categories": (
        "tests/release_version/test_detect.py::test_registry_order_decides",
        "tests/release_version/test_detect.py::test_manual_only_category_never_matches",
        "tests/api/test_release_versions.py::test_invalid_requests",
    ),
    "completeness.required": (
        "tests/api/test_completeness.py::TestHttp::test_required_setting_drives_filter_and_marks",
    ),
    "watermark.enabled": (f"{_FILE_OPS}::test_watermark_respects_enabled",),
    "watermark.targets": (
        f"{_FILE_OPS}::test_placer_stamps_only_selected_targets",
        "tests/api/test_file_marks.py::test_targets_remove_thumb_watermark",
    ),
    # --- 大模型翻译 ---
    "llm.check_min_lost_number": (
        "tests/handlers/test_translation_names_numbers.py::test_check_thresholds_follow_settings",
    ),
    "llm.check_min_invented_number": (
        "tests/handlers/test_translation_names_numbers.py::test_check_thresholds_follow_settings",
    ),
    "llm.check_min_hiragana_alias": (
        "tests/handlers/test_translation_names_numbers.py::test_check_thresholds_follow_settings",
    ),
    "llm.enabled": (f"{_TRANSLATOR}::test_build_translator_gating",),
    "llm.api_key": (f"{_TRANSLATOR}::test_build_translator_gating",),
    "llm.translate_fields": (f"{_BEHAVIOR_NEW}::test_translate_fields_selects_translated_fields",),
    "llm.system_prompt": ("tests/llm/test_prompts.py::test_build_system_prompt",),
    "llm.field_prompts": ("tests/llm/test_prompts.py::test_build_system_prompt",),
    "llm.max_concurrency": (
        f"{_TRANSLATOR}::test_max_concurrency_caps_in_flight_requests",
        f"{_TRANSLATOR}::test_build_translator_uses_configured_timeout_and_concurrency",
    ),
    "llm.refusal_english_max_chars": (
        f"{_BEHAVIOR_NEW}::test_refusal_english_max_chars_decides_what_counts_as_refusal",
    ),
    "llm.timeout": (f"{_TRANSLATOR}::test_build_translator_uses_configured_timeout_and_concurrency",),
    "llm.english_model": (f"{_TRANSLATOR}::test_build_translator_english_model_routes_romanized_text",),
    "llm.fallback_model": (
        "tests/llm/test_translator_fallback.py::test_hot_translator_gets_the_backup_and_logs_calls",
    ),
    "llm.local_service.enabled": ("tests/llm/test_local_service.py::test_disabled_and_remote_are_rejected",),
    "llm.local_service.command": (
        "tests/llm/test_local_service.py::test_start_missing_command_is_config_error",
        "tests/llm/test_local_service.py::test_stop_refuses_when_listener_is_not_the_configured_executable",
    ),
    "llm.local_service.args": ("tests/llm/test_local_service.py::test_start_reports_immediate_exit_with_log",),
    "llm.local_service.env": ("tests/llm/test_local_service.py::test_env_and_log_file_reach_the_service",),
    "llm.local_service.log_file": ("tests/llm/test_local_service.py::test_env_and_log_file_reach_the_service",),
    "llm.local_service.start_timeout": (
        "tests/llm/test_local_service.py::test_start_timeout_reports_log_and_leaves_process",
    ),
    # --- r18 ---
    "r18.auto_import": (
        "tests/handlers/test_r18_import.py::TestR18ImportHandler::test_new_dump_is_only_reported_when_auto_import_is_off",
        "tests/handlers/test_r18_import.py::TestR18ImportHandler::test_successful_import_persists_state",
    ),
    "r18.bucket_list_url": (
        "tests/crawlers/test_r18dev_weekly.py::test_challenged_entry_falls_back_to_the_newest_dump_in_the_bucket",
        "tests/crawlers/test_r18dev_weekly.py::test_empty_bucket_setting_disables_the_fallback",
    ),
    "r18.keep_previous": (
        "tests/crawlers/test_r18dev_weekly.py::test_the_previous_version_is_kept_and_older_ones_dropped",
        "tests/crawlers/test_r18dev_weekly.py::test_without_keep_previous_only_the_live_database_remains",
    ),
    "r18.connect_timeout": ("tests/crawlers/test_r18_unavailable.py::test_connect_timeout_reaches_the_engine",),
    "r18.swap_retries": ("tests/crawlers/test_r18_unavailable.py::test_connect_retries_with_growing_wait",),
    "r18.breaker_failures": (
        "tests/crawlers/test_r18_unavailable.py::test_pause_after_consecutive_failures_and_resume",
    ),
    "r18.breaker_pause_minutes": (
        "tests/crawlers/test_r18_unavailable.py::test_pause_after_consecutive_failures_and_resume",
    ),
    "r18.max_row_drop_pct": ("tests/crawlers/test_r18dev_weekly.py::test_row_drop_threshold",),
    "r18.max_lost_hits": ("tests/crawlers/test_r18dev_weekly.py::test_lost_films_threshold",),
    "r18.late_retry_hours": (
        "tests/handlers/test_r18_import.py::TestR18ImportHandler::test_overdue_dump_is_reported_and_rechecks_are_counted",
        "tests/scheduler/test_cron.py::test_late_retry_is_queued_once_when_due",
    ),
    "r18.late_retry_max": (
        "tests/handlers/test_r18_import.py::TestR18ImportHandler::test_overdue_dump_is_reported_and_rechecks_are_counted",
    ),
    "r18.external_check_hours": (
        "tests/scheduler/test_cron.py::test_external_import_check_waits_for_the_interval",
        "tests/scheduler/test_cron.py::test_external_import_check_does_nothing_unless_it_applies",
    ),
    "r18.stale_days": ("tests/connections/test_rules.py::test_r18_weekly_notices_in_priority_order",),
    "r18.late_after_hours": (
        "tests/handlers/test_r18_import.py::TestR18ImportHandler::test_late_threshold_follows_the_setting",
    ),
    "r18.compare_concurrency": (
        "tests/handlers/test_r18_import.py::TestR18VersionRecords::test_comparison_concurrency_follows_the_setting",
    ),
    "r18.other_instance_days": (
        "tests/connections/test_rules.py::test_r18_notices_are_assembled_from_state_and_database",
    ),
    "r18.stale_temp_hours": ("tests/crawlers/test_r18dev_weekly.py::test_leftovers_of_killed_runs_are_removed",),
    "r18.affected_keep": ("tests/crawlers/test_r18dev_weekly.py::test_only_the_newest_film_lists_are_kept",),
    "r18.dsn": ("tests/handlers/test_r18_import.py::TestR18ImportHandler::test_disabled_when_no_dsn",),
    "r18.download_url": (
        "tests/handlers/test_r18_import.py::TestR18ImportHandler::test_empty_download_url_is_skipped_not_updated",
        "tests/handlers/test_r18_import.py::TestR18ImportHandler::test_successful_import_persists_state",
    ),
    # --- 监视与任务引擎 ---
    "watcher.use_polling": ("tests/scheduler/test_watcher.py::TestFileWatcher::test_watch_polling_mode",),
    "watcher.poll_interval_seconds": (
        "tests/config/test_watcher_poll_interval.py::test_poll_interval_reaches_observer_only_in_polling_mode",
    ),
    "watcher.media_extensions": ("tests/library/test_rules.py::test_is_video_media_uses_scan_extensions",),
    "worker.concurrency": (
        f"{_WORKER_SWAP}::test_worker_concurrency_caps_running_tasks",
        f"{_WORKER}::test_worker_respects_concurrency",
    ),
    "worker.start_interval": (
        f"{_WORKER}::test_worker_start_interval_spaces_claims",
        f"{_WORKER_SWAP}::test_worker_start_interval_triggers_rebuild",
    ),
    "worker.start_interval_exempt_types": (
        "tests/scheduler/test_start_interval_exempt.py::test_exempt_type_claimed_without_waiting_scrape_keeps_interval",
    ),
    "worker.fair_share": (
        "tests/scheduler/test_fair_share.py::test_lower_priority_type_gets_a_slot_while_a_big_batch_is_queued",
        "tests/scheduler/test_fair_share.py::test_switch_off_is_strict_global_priority",
    ),
    "worker.fair_share_slots": (
        "tests/scheduler/test_fair_share.py::test_lower_priority_type_gets_a_slot_while_a_big_batch_is_queued",
    ),
    "worker.type_concurrency": (
        "tests/scheduler/test_start_interval_exempt.py::test_type_concurrency_caps_one_type_but_not_others",
        "tests/scheduler/test_start_interval_exempt.py::test_type_concurrency_hot_change_applies_on_next_claim",
    ),
    "worker.library_io_timeout_seconds": (
        "tests/api/test_stall_wiring.py::test_startup_takes_the_library_io_timeout_from_settings",
    ),
    "worker.offline_scrape_concurrency": (
        "tests/scheduler/test_offline_lane.py::test_offline_cap_skips_offline_and_claims_others",
        "tests/scheduler/test_offline_lane.py::test_offline_cap_hot_change_applies",
    ),
    "worker.interactive_priority": (
        "tests/scheduler/test_interactive_priority.py::test_interactive_priority",
        "tests/scheduler/test_interactive_priority.py::test_align_queued_priorities_resets_legacy_when_disabled",
    ),
    "reviews.rejudge_frozen_scope": (
        "tests/api/test_review_rejudge_frozen.py::test_row_added_after_preview_does_not_void_frozen_run",
        "tests/api/test_review_rejudge_frozen.py::test_switch_off_keeps_whole_batch_check",
    ),
    "scraping.poster_min_height": (
        "tests/media/test_poster_pick.py::test_front_path_skips_small_poster_for_taller",
        "tests/media/test_poster_pick.py::test_settings_off_restores_old_behaviour",
    ),
    "scraping.poster_prefer_hires": ("tests/media/test_poster_pick.py::test_prefer_hires_switch",),
    "scraping.placeholder_auto": ("tests/api/test_placeholders.py::test_scan_auto_rule_shared_url_follows_setting",),
    "worker.max_parked": (
        "tests/scheduler/test_slot_park.py::test_max_parked_zero_behaves_like_upstream",
        "tests/scheduler/test_slot_park.py::test_parked_task_frees_a_slot_and_resume_blocks_further_claims",
        f"{_WORKER_SWAP}::test_worker_max_parked_defaults_to_200_and_rebuilds",
    ),
    "worker.held_types": (
        "tests/scheduler/test_held_types.py::test_held_type_not_claimed_then_released_and_hot_applied",
    ),
    "test_mode.enabled": ("tests/api/test_test_mode.py::test_config_switch_toggles_journal_and_status",),
    "trash.retention_days": ("tests/library/test_trash_janitor.py::test_janitor_retention_days_setting",),
    "trash.max_gb": ("tests/library/test_trash_janitor.py::test_janitor_max_gb_setting",),
    "trash.clear_list_timeout_seconds": ("tests/api/test_data_usage.py::test_trash_clear_list_timeout_setting",),
    "trash.clear_entry_timeout_seconds": ("tests/api/test_data_usage.py::test_trash_clear_entry_timeout_setting",),
    "undo.retention_days": (f"{_UNDO}_drives_cleanup",),
    "undo.max_gb": ("tests/undo/test_core.py::test_cleanup_drops_old_records_and_their_files",),
    "backup.auto_cleanup": ("tests/db/test_backup_off.py::test_forty_days_with_cleanup_off_keep_every_backup",),
    "backup.enabled": ("tests/db/test_backup_retention.py::test_settings_change_what_is_deleted",),
    "backup.keep_last": ("tests/db/test_backup_retention.py::test_settings_change_what_is_deleted",),
    "backup.keep_days": ("tests/db/test_backup_retention.py::test_settings_change_what_is_deleted",),
    "backup.keep_weeks": ("tests/db/test_backup_retention.py::test_settings_change_what_is_deleted",),
    "backup.max_total_gb": ("tests/db/test_backup_retention.py::test_settings_change_what_is_deleted",),
    "backup.over_keep_days": ("tests/db/test_backup_retention.py::test_settings_change_what_is_deleted",),
    "backup.over_keep_weeks": ("tests/db/test_backup_retention.py::test_settings_change_what_is_deleted",),
    "backup.daily_other_max_gb": ("tests/db/test_store_upgrade_backup.py::test_daily_other_settings",),
    "backup.daily_other_keep": ("tests/db/test_store_upgrade_backup.py::test_daily_other_settings",),
    "sources.retention_days": ("tests/sources/test_purge.py::test_retention_days_setting_moves_the_cutoff",),
    "sources.purge_scope": (
        "tests/sources/test_purge.py::test_all_scope_can_purge_current_rows_but_layer_two_still_protects",
        "tests/sources/test_purge.py::test_current_rows_survive_even_when_ancient",
        "tests/sources/test_purge.py::test_scope_all_is_selectable_and_runs_in_automatic_purges",
    ),
    "sources.miss_page_retention_days": (
        "tests/sources/test_purge.py::test_miss_pages_have_their_own_retention_and_auto_purge",
        "tests/sources/test_purge.py::test_miss_page_auto_purge_is_off_at_zero",
        "tests/sources/test_purge.py::test_janitor_cleans_miss_pages_even_with_auto_purge_off",
    ),
    "sources.auto_purge": (
        "tests/sources/test_purge.py::test_auto_purge_runs_at_most_once_a_day_and_only_when_enabled",
        "tests/sources/test_purge.py::test_janitor_expires_packages_and_runs_auto_purge_from_settings",
        "tests/sources/test_purge.py::test_janitor_does_not_auto_purge_when_switched_off",
    ),
    # --- 日志 ---
    "logging.level": ("tests/api/test_config_routes.py::test_logging_level_change_applies_to_logger_immediately",),
    "logging.debug_modules": (
        "tests/config/test_settings_audit.py::test_debug_modules_switch_loggers_and_restore",
        "tests/config/test_settings_audit.py::test_debug_modules_names_are_validated",
    ),
    "logging.debug_capture": (
        f"{_RECORDER}::test_recorder_success_discards_http_unless_debug",
        f"{_RECORDER}::test_recorder_success_keeps_http_with_debug",
    ),
    "logging.debug_capture_images": (f"{_RECORDER}::test_capture_binary_switches",),
    "logging.debug_capture_videos": (f"{_RECORDER}::test_capture_binary_switches",),
    "logging.capture_body_max_mb": (f"{_RECORDER}::test_record_http_body_cap_drops_oldest",),
    "logging.retention_days": ("tests/observability/test_log_retention.py::test_apply_follows_settings",),
    "logging.app_log_keep_days": (
        "tests/observability/test_rotation.py::test_keeping_days_holds_more_files_than_the_count",
        "tests/observability/test_log_retention.py::test_rotated_logs_within_the_keep_days_are_not_expired",
    ),
    "logging.keep_below_value": ("tests/observability/test_log_retention.py::test_apply_follows_settings",),
    "logging.keep_below_unit": ("tests/observability/test_log_retention.py::test_size_bytes",),
    "logging.max_total_value": ("tests/observability/test_log_retention.py::test_apply_follows_settings",),
    "logging.max_total_unit": ("tests/observability/test_log_retention.py::test_size_bytes",),
    # --- 弃置 ---
    "legacy_cleanup.enabled": (
        "tests/handlers/test_legacy_cleanup.py::test_disabled_setting_blocks_the_task_and_touches_nothing",
        "tests/api/test_legacy_cleanup.py::test_enabled_preview_of_empty_library_and_paging",
    ),
    "legacy_cleanup.after_organize": (
        "tests/handlers/test_legacy_cleanup.py::test_auto_cleanup_only_runs_when_both_switches_are_on",
    ),
    "legacy_cleanup.remove_empty_dirs": (
        "tests/organize/test_legacy_cleanup.py::test_execute_moves_into_trash_keeps_nfo_copy_and_removes_empty_dirs",
        "tests/organize/test_legacy_cleanup.py::test_execute_without_dir_removal_keeps_empty_directories",
    ),
    "discard.rar_path": (f"{_DISCARD}::test_discard_refuses_missing_rar_program",),
    "discard.archive_root": (f"{_DISCARD}::test_discard_refuses_bad_archive_root",),
    "discard.password": (f"{_DISCARD}::test_restore_after_password_change_uses_old_password",),
    "discard.previous_passwords": (f"{_DISCARD}::test_restore_after_password_change_uses_old_password",),
    "discard.video_password": (
        "tests/config/test_discard_keyring.py::test_password_for_each_kind_falls_back_to_default",
    ),
    "discard.data_password": (
        "tests/config/test_discard_keyring.py::test_password_for_each_kind_falls_back_to_default",
    ),
    "discard.internal_password": (
        "tests/config/test_discard_keyring.py::test_password_for_each_kind_falls_back_to_default",
    ),
    "discard.keys": ("tests/config/test_discard_keyring.py::test_every_password_gets_a_key_and_old_ones_stay",),
    "discard.recovery_percent": ("tests/library/test_rar.py::test_command_line_shape",),
    "discard.preset_reasons": ("tests/api/test_discard.py::test_discard_queues_once_and_merges_new_reasons",),
    # --- 插件 ---
    "plugins.*.enabled": ("tests/plugins/test_plugin_system.py::test_disabled_plugin_is_not_available",),
    # --- 媒体库 ---
    "library.automation": (
        "tests/scheduler/test_watcher.py::TestWatcherService::test_on_file_found_watch_only_does_not_scrape",
    ),
    "library.auto_organize": (
        "tests/handlers/test_auto_organize.py::test_auto_organize_chains_single_file_scope",
        "tests/handlers/test_auto_organize.py::test_auto_organize_disabled_chains_nothing",
    ),
    "library.ingest": (
        "tests/scheduler/test_clouddrive.py::TestCloudDriveIngest::test_start_clouddrive_skips_observer",
    ),
    "library.cloud_path": ("tests/scheduler/test_clouddrive.py::TestCloudDriveIngest::test_file_create_registers",),
    "library.extra_paths": (
        "tests/handlers/test_library_extra_paths.py::test_refresh_of_main_folder_schedules_extra_folders",
        "tests/handlers/test_library_extra_paths.py::test_organize_moves_extra_folder_file_into_main_folder",
    ),
    "library.recursive": (
        f"{_SCRAPER}::TestRefreshHandler::test_recursive_scan",
        f"{_SCRAPER}::TestRefreshHandler::test_non_recursive_scan",
    ),
    "library.move_mode": (
        f"{_ORGANIZE}::test_organize_placed_outside_library",
        f"{_ORGANIZE}::test_organize_other_modes_leave_source_dir",
    ),
    "library.video_template": (f"{_BEHAVIOR_NEW}::test_library_video_template_decides_target_path",),
    "library.link_template": (f"{_ORGANIZE}::test_organize_writes_strm_and_nfo_next_to_link",),
    "library.strm_content_template": (f"{_ORGANIZE}::test_organize_strm_content_template_uses_actual_dest",),
    "library.subtitle_extensions": (f"{_SETTINGS_SOURCE}::test_subtitle_extensions_follow_source_library",),
    "library.write_nfo": (
        f"{_SETTINGS_SOURCE}::test_write_nfo_follows_destination_library",
        f"{_BEHAVIOR_NEW}::test_library_write_nfo_decides_nfo_output",
    ),
    "library.copy_resources": (f"{_SETTINGS_SOURCE}::test_copy_resources_follow_destination_library",),
    "library.blacklist_patterns": (f"{_SCAN}::TestClassify::test_blacklist_is_trash",),
    "library.min_file_size": (f"{_SCAN}::TestClassify::test_undersized_video_is_trash",),
    "library.organize_target_id": (f"{_ORGANIZE_MISFIT}::test_single_library_sorts_into_staging_libraries",),
    "library.misfit_target_id": (f"{_ORGANIZE_MISFIT}::test_single_library_sorts_into_staging_libraries",),
    # --- 定时任务 ---
    "schedule.cron": (
        f"{_CRON_LOCAL}::test_local_cron_keeps_local_wall_clock_across_dst",
        f"{_CRON_LOCAL}::test_utc_cron_ignores_local_timezone",
    ),
    "schedule.enabled": (
        f"{_CRON_LOCAL}::test_reenabled_schedule_recomputes_next_run_and_does_not_fire",
        "tests/api/test_schedules_edit.py::test_reenable_recomputes_stale_next_run",
    ),
    "video_info.probe_concurrency": (
        f"{_VIDEO_DURATION}::test_backfill_skips_existing_and_limits_concurrency",
        f"{_VIDEO_DURATION}::test_backfill_concurrency_setting_and_library_scope",
    ),
    "video_info.duration_tolerance_percent": (
        f"{_VIDEO_DURATION}::test_judge_reason_and_settings",
        f"{_VIDEO_DURATION}::test_settings_change_recheck_withdraws_and_adds",
    ),
    "video_info.duration_tolerance_minutes": (
        f"{_VIDEO_DURATION}::test_judge_reason_and_settings",
        f"{_VIDEO_DURATION}::test_settings_change_recheck_withdraws_and_adds",
    ),
    "video_info.edition_tolerance_percent": (
        "tests/aggregate/test_edition_decision.py::test_edition_tolerance_percent_decides",
    ),
    "video_info.edition_tolerance_minutes": (
        "tests/aggregate/test_edition_decision.py::test_edition_tolerance_minutes_decides",
    ),
    "schedule.payload.poster_upscale": (f"{_BEHAVIOR_NEW}::test_schedule_payload_reaches_enqueued_task",),
    "sr.min_short_side": ("tests/handlers/test_poster_upscale.py::test_selection_missed_failed_done_and_force",),
    "sr.outscale": ("tests/handlers/test_poster_upscale.py::test_selection_missed_failed_done_and_force",),
    "sr.jpeg_quality": ("tests/sr/test_post.py::test_jpeg_quality_controls_size",),
    "sr.actor_avatar": ("tests/handlers/test_upscale.py::test_actor_avatar_follows_toggle",),
    "schedule.payload.cleanup": (f"{_BEHAVIOR_NEW}::test_schedule_payload_reaches_enqueued_task",),
    "schedule.payload.upscale": (f"{_BEHAVIOR_NEW}::test_schedule_payload_reaches_enqueued_task",),
    "schedule.payload.r18_import": (f"{_BEHAVIOR_NEW}::test_schedule_payload_reaches_enqueued_task",),
    "schedule.payload.rescrape": (f"{_BEHAVIOR_NEW}::test_schedule_payload_reaches_enqueued_task",),
    "schedule.payload.semantic_index": (f"{_CRON}::test_due_semantic_schedule_enqueues_index_task",),
    "schedule.payload.series_refresh": (f"{_CRON}::test_due_series_refresh_schedule_enqueues_task",),
    "schedule.payload.actor_refresh": (
        f"{_CRON}::test_due_actor_refresh_schedule_enqueues_check_tasks",
        "tests/handlers/test_actor_refresh.py::test_queue_actor_refresh_picks_actors_with_works_and_skips_queued",
    ),
    "unmask.min_confidence": ("tests/aggregate/test_unmask_llm.py::test_pick",),
    "unmask.min_fill_confidence": ("tests/aggregate/test_unmask_llm.py::test_pick_has_a_floor",),
    "unmask.enabled": (f"{_SCRAPER}::TestScrapeUnmask::test_restores_and_records",),
    "unmask.fallback_model": (
        "tests/llm/test_router.py::test_unmask_refusal_asks_the_unmask_backup_once_and_records_it",
    ),
    "unmask.lexicon_auto": (f"{_UNMASK}::test_options",),
    "unmask.maker_masks": (f"{_UNMASK}::test_options",),
    "unmask.minor_words": (f"{_UNMASK}::test_minor_words",),
    "actor_scraping.birthday_source_tiers": (
        "tests/aggregate/test_birthday_tiers.py::test_same_tier_uses_majority_and_tiers_are_configurable",
    ),
    "unmask.tags": (f"{_SCRAPER}::TestScrapeUnmask::test_restores_censored_tags",),
    "unmask.tag_exclude_sources": (f"{_SCRAPER}::TestScrapeUnmask::test_tag_exclude_sources_and_skip_decision",),
    # (fork) 系列补全下图节奏
    "series_catalog.image_download.*.parallel": (
        "tests/handlers/test_series_refresh.py::test_refresh_downloads_images_with_site_pace",
        "tests/handlers/test_series_mgstage.py::test_mgstage_only_works_use_mgstage_pace",
    ),
    "series_catalog.image_download.*.workers": (
        "tests/handlers/test_series_refresh.py::test_refresh_downloads_images_with_site_pace",
    ),
    "series_catalog.image_download.*.interval": (
        "tests/handlers/test_series_refresh.py::test_image_pause_waits_fixed_or_random",
    ),
    "series_catalog.image_download.*.interval_s": (
        "tests/handlers/test_series_refresh.py::test_image_pause_waits_fixed_or_random",
        "tests/media/test_series_catalog_cache.py::test_pause_runs_before_each_request",
    ),
    "series_catalog.image_download.*.interval_max_s": (
        "tests/handlers/test_series_refresh.py::test_image_pause_waits_fixed_or_random",
    ),
}

EXEMPT: dict[str, str] = {
    "javlibrary_sync.include_deleted": "已停用 (界面隐藏), 只为读旧配置; 没有读取点.",
    "actor_scraping.dmm_affiliate_api_id": "(预留) DMM アフィリエイト API 的 api_id: 目前官方出演名单走免登录的 GraphQL, 没有读取它的代码分支; 以后接 ItemList / ActressSearch 时再补行为测试.",
    "actor_scraping.dmm_affiliate_id": "(预留) DMM アフィリエイト API 的 affiliate_id: 同上, 目前没有读取它的代码分支.",
    "scraping.content_routes_seen": "内部记录 (界面隐藏): 用户见过的默认影片来源, 只决定新增默认站是否并入已落盘的 content_routes; 行为见 tests/config/test_new_default_merge.py.",
    "actor_scraping.profile_sites_seen": "内部记录 (界面隐藏): 用户见过的默认演员资料来源, 只决定新增默认站是否并入已落盘的 profile_sites; 行为见 tests/config/test_new_default_merge.py.",
    "facet_dedup.llm_auto_merge_kinds": "已停用 (界面隐藏, 只为兼容旧设置): 大模型分出的组一律进审核页, 改它没有行为差别 (tests/handlers/test_facet_dedup.py 有断言).",
    "actor_scraping.identity_min_foreign_films": "已停用 (界面隐藏, 只为兼容旧设置): 现按官方出演者名单的冲突比例判, 这个部数没有读取点.",
    "facet_dedup.llm_auto_merge_kinds_seen": "内部记录 (界面隐藏): 用户见过的默认自动合并分类, 只决定新增默认分类是否并入已落盘的 llm_auto_merge_kinds; 行为见 tests/config/test_new_default_merge.py.",
    "network.browser.corner_window.sites_seen": "内部记录 (界面隐藏): 用户见过的默认来源, 只决定新增默认来源是否并入已落盘的 sites; 行为见 tests/crawlers/test_javten.py.",
    "scraping.javten_solver_only_kept": "内部记录 (界面隐藏): 用户自己选过 javten 只用 solver, 只决定升级迁移是否跳过; 行为见 tests/crawlers/test_javten.py.",
    "scraping.rescue_routes_seen": "内部记录 (界面隐藏): 用户见过的默认兜底站, 只决定新增默认站是否并入已落盘的 rescue_routes; 行为见 tests/config/test_rescue_routes_seen.py.",
    "network.max_clients": "连接池容量, 只影响并发连接数上限, 不改变任何请求的结果; 界面隐藏, 仅供 config.toml 调优.",
    "sr.tile": "超分工具的分块大小, 只影响显存占用与速度; 实测不改变输出画质 (无接缝).",
    "worker.poll_interval": "领取任务的轮询间隔, 只影响延迟, 不改变处理结果; 界面隐藏, 测试夹具把它压到下限以缩短等待.",
    "community_cast.open_fc2_page": "(fork) 只由前端读取, 决定演员页 FC2 作品编号点击时是否打开 FC2 商品页; 后端没有按它分支的行为.",
    "name_zh.display_names": "(fork) 只由前端读取, 决定片库与演员页名字显示中文 / 原名 / 两者; 后端没有按它分支的行为.",
    "name_zh.display_title": "(fork) 只由前端读取, 决定片名显示中文 / 原名 / 两者; 后端没有按它分支的行为.",
    "ui.hidden_features": "(fork) 只由前端读取, 决定导航项与页面内入口是否显示; 后端没有按它分支的行为, 接口与页面不受影响.",
    "ui.trailer_muted": "(fork) 只由前端读取, 决定详情页的预告片点开时是否静音; 后端没有按它分支的行为.",
    "ui.cover_marks": "(fork) 只由前端读取, 决定影片、演员、作品与分类封面上每个标记的位置与样子; 校验见 tests/config/test_cover_marks_config.py, 显示见 web/src/lib/__tests__/cover-marks.test.tsx.",
    "series_shelf.mosaic_cover": "(fork) 只由前端读取, 决定分类页与系列补全的系列海报是否用最新 4 部拼 2x2; 后端总是给出这 4 张, 没有按它分支的行为.",
    "series_shelf.edge_hover_flip": "(fork) 只由前端读取, 决定片库「系列」页签停在一行两端那部影片上是否自动翻; 后端没有按它分支的行为.",
    "series_shelf.edge_hover_seconds": "(fork) 只由前端读取, 是上一项开启后停多久才开始自动翻; 后端没有按它分支的行为.",
    "library.name": "库名称只用于显示与自动建去向库时取名, 不参与任何处理分支.",
    "schedule.name": "计划名称只用于显示, 不参与触发与任务载荷.",
    "library_defaults.video_template": "只预填新建库表单, 后端不读; 库创建时一次性复制进库, 行为由 library.video_template 承担.",
    "library_defaults.thumb_template": "只预填新建库表单, 后端不读; 行为由 library.thumb_template 承担.",
    "library_defaults.poster_template": "只预填新建库表单, 后端不读; 行为由 library.poster_template 承担.",
    "library_defaults.fanart_template": "只预填新建库表单, 后端不读; 行为由 library.fanart_template 承担.",
    "library_defaults.extrafanart_template": "只预填新建库表单, 后端不读; 行为由 library.extrafanart_template 承担.",
    "library_defaults.extrafanart_name_template": "只预填新建库表单, 后端不读; 行为由 library.extrafanart_name_template 承担.",
    "library_defaults.nfo_template": "只预填新建库表单, 后端不读; 行为由 library.nfo_template 承担.",
    "library_defaults.trailer_template": "只预填新建库表单, 后端不读; 行为由 library.trailer_template 承担.",
    "library_defaults.subtitle_template": "只预填新建库表单, 后端不读; 行为由 library.subtitle_template 承担.",
}

PENDING: dict[str, str] = {
    # --- 抓取 (A.md) ---
    "scraping.keep_existing_images": "A.md 行 23: 整理读该字段 (handlers/file.py), 现有用例只测 LibraryImagePlacer(keep=) 形参, 未经配置.",
    "scraping.jpeg_quality": "A.md 行 27: 界面隐藏; 现有用例传形参, 配置到裁切的接线无 A/B.",
    "scraping.field_language": "A.md 行 31: 只在多语言站与翻译路径生效 (Q57), 无改值对比用例.",
    "scraping.site_config.*.browser_backend": "A.md 行 36: 被 network.browser.backend 覆盖, 池不重建时沿用上次后端; 无用例.",
    "scraping.site_config.*.official_routes": "A.md 行 39: official 站点读取, tests/crawlers/test_official.py 以夹具构造, 无改值对比.",
    # --- 媒体服务器 ---
    "media_server.verify_tls": "C.md: 生效但无任何用例引用.",
    # --- NFO ---
    "nfo.tags.*.template": "B.md: 标签模板只在写 NFO 与标记补丁路径读取, 现有用例只测元素归类, 未改模板.",
    # --- 旧 NFO 导入的 LLM 连接参数 (B.md) ---
    "nfo_import.api_key": "B.md: 仅 provider=api; 有 build_adjudicator 门控用例, 无连接参数逐项用例.",
    "nfo_import.api_type": "B.md: 同 nfo_import.api_key.",
    "nfo_import.base_url": "B.md: 同 nfo_import.api_key.",
    "nfo_import.model": "B.md: 同 nfo_import.api_key.",
    "nfo_import.rate_limit": "B.md: 新 worker 新建限流器; 无用例.",
    "nfo_import.cli_path": "B.md: 仅 provider=claude_cli; 无改值对比.",
    "nfo_import.cli_max_concurrency": "B.md: 仅 provider=claude_cli; 无改值对比.",
    "nfo_import.cli_timeout": "B.md: 仅 provider=claude_cli; 无改值对比.",
    "nfo_import.cli_workdir": "B.md: 仅 provider=claude_cli; 无改值对比.",
    # --- 演员刮削 ---
    "actor_scraping.profile_sites": "C.md: merge 函数按形参有用例 (tests/aggregate/test_actor_merge.py), 处理器取配置的接线无 A/B.",
    "actor_scraping.image_sites": "C.md: 同 actor_scraping.profile_sites.",
    "actor_scraping.gfriends_repo": "C.md: 构造 gFriends 爬虫时读取, 无用例.",
    # --- 助理 (C.md) ---
    "agent.api_type": "C.md: 生效; 助手装配无逐项用例.",
    "agent.api_key": "C.md: 为空则助手不可用; 无用例.",
    "agent.base_url": "C.md: 生效; 无用例.",
    "agent.model": "C.md: 生效, 同时用于会话命名模型; 无用例.",
    "agent.thinking": "C.md: 会话继承该值; tests/agent/test_reasoning.py 只测推理参数换算.",
    "agent.max_tokens": "C.md: 生效; 无改值对比.",
    "agent.retry_initial_s": "C.md: 建传输层时读取; 无用例.",
    "agent.retry_max_s": "C.md: 建传输层时读取; 无用例.",
    "agent.sql_timeout_ms": "C.md: 每次现读; 现有用例固定该值.",
    "agent.result_cache_ttl_s": "C.md: 生效; 无用例.",
    "agent.result_cache_max_entries": "C.md: 生效; 无用例.",
    # --- 网络 (A.md) ---
    "network.browser.backend": "A.md 行 48: 覆盖各站点后端顺序; tests/net 对后端选择有用例, 配置到 BrowserPool 的接线无 A/B.",
    "network.browser.bsk_path": "A.md 行 49: 仅 bsk 后端使用; 无改值对比.",
    "network.browser.timeout": "A.md 行 50: 无改值对比.",
    "network.browser.solver_url": "A.md 行 51: 无改值对比.",
    "network.browser.solver_concurrency": "A.md 行 52: 无用例.",
    "network.browser.solver_reuse_clearance": "A.md 行 53: 无改值对比.",
    "network.browser.solver_reuse_proxy": "A.md 行 54: 无用例; solver 请求体不含代理 (Q57).",
    # --- 超分 (归台账 Q35) ---
    "sr.enabled": "归 Q35 (超分线程), 不在本线程补测.",
    "sr.max_dim_threshold": "归 Q35 (超分线程), 不在本线程补测.",
    "sr.max_bytes_threshold": "归 Q35 (超分线程), 不在本线程补测.",
    "sr.preset": "归 Q35 (超分线程), 不在本线程补测.",
    "sr.output_format": "归 Q35 (超分线程), 不在本线程补测; A.md 行 69 实测该字段无效.",
    "sr.tta": "归 Q35 (超分线程), 不在本线程补测.",
    "sr.concurrency": "归 Q35 (超分线程), 不在本线程补测.",
    # --- 水印、大模型、r18 ---
    "watermark.scale": "A.md 行 73: 现有用例固定 0.2, 无改值对比.",
    "watermark.corners": "A.md 行 74: 配置校验有用例, 水印位置无 A/B.",
    "llm.api_type": "B.md: 生效; 无连接参数逐项用例.",
    "llm.base_url": "B.md: 生效; 无连接参数逐项用例.",
    "llm.model": "B.md: 生效; 无连接参数逐项用例.",
    "llm.rate_limit": "B.md: 新 worker 新建限流器; 无用例.",
    "r18.db_name": "C.md: 导入与读取都使用; 无改值对比.",
    "r18.read_user": "C.md: 只在导入时建角色; 无用例.",
    "r18.read_password": "C.md: 已存在角色时不会改密码; 无用例.",
    "r18.read_timeout": "C.md (Q57): 只在导入时写入角色, 运行时引擎不用; 无用例.",
    "r18.psql_path": "C.md: 生效; 无用例.",
    # --- 监视、任务引擎、日志 ---
    "watcher.debounce_seconds": "A.md 行 81: 启动时一次性注入, 需重启; 现有用例传形参.",
    "worker.resume_on_start": "A.md 行 60: 只在启动路径读取; tests/api/test_task_resume.py 无改值对比.",
    "worker.shutdown_timeout": "A.md 行 64: 界面隐藏; 现有用例只取 0.",
    # --- 插件 ---
    "plugins.*.config": "C.md: 构造 provider 时校验并传入; 无改值对比.",
    # --- 媒体库 (C.md) ---
    "library.patterns": "C.md: 监控与扫描快照; 仅 tests/library/test_orphan.py 的孤儿判定用到, 无扫描改值对比.",
    "library.link_mode": "C.md: 现有用例只用 strm.",
    "library.thumb_template": "C.md: 路径模板引擎有用例 (tests/organize/test_path_templates.py), 库字段到落盘路径无逐项 A/B.",
    "library.poster_template": "C.md: 同 library.thumb_template.",
    "library.fanart_template": "C.md: 同 library.thumb_template.",
    "library.extrafanart_template": "C.md: 同 library.thumb_template.",
    "library.extrafanart_name_template": "C.md: 同 library.thumb_template.",
    "library.nfo_template": "C.md: 同 library.thumb_template.",
    "library.trailer_template": "C.md: 同 library.thumb_template.",
    "library.subtitle_template": "C.md: 同 library.thumb_template.",
    "library.trailer_pattern": "C.md: 现有用例固定默认值, 无改值对比.",
    "library.series_kind": "C.md: 只在设置了纠错去向的整理里起作用; 现有用例只覆盖单集库.",
}

# 只许调低: 把字段从 PENDING 移到 BEHAVIOR 时同步调低.
PENDING_LIMIT = 71
