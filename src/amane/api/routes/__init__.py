from fastapi import APIRouter

from .actor_trust import router as actor_trust_router  # (fork)
from .actors import router as actors_router
from .agent import router as agent_router
from .agent_agui import router as agent_agui_router
from .backups import router as backups_router  # (fork) 数据库备份明细
from .bootstrap import router as bootstrap_router
from .cleanup import router as cleanup_router
from .cloud115 import router as cloud115_router  # (fork) 115 网盘整理
from .cloud115_jobs import router as cloud115_jobs_router  # (fork) 与 115 传输
from .cloud115_repack import router as cloud115_repack_router  # (fork) 115 后台重新打包
from .comments import router as comments_router
from .community_cast import router as community_cast_router  # (fork) FC2 社区记载出演者
from .compilations import router as compilations_router  # (fork)
from .config import router as config_router
from .connections import router as connections_router
from .costars import router as costars_router
from .data_usage import router as data_usage_router
from .dependencies import router as dependencies_router  # (fork) 依赖项
from .discard_keys import router as discard_keys_router  # (fork)
from .downloads import router as downloads_router  # (fork)
from .duplicate_reviews import router as duplicate_reviews_router
from .facet_dedup_reviews import router as facet_dedup_reviews_router
from .facets import router as facets_router
from .feeds import router as feeds_router
from .files import router as files_router
from .forum import router as forum_router  # (fork)
from .genres import router as genres_router
from .health import router as health_router
from .identity_reviews import router as identity_reviews_router
from .javlibrary_sync import router as javlibrary_sync_router  # (fork)
from .legacy_cleanup import router as legacy_cleanup_router
from .libraries import router as libraries_router
from .lineage import router as lineage_router
from .llm_service import router as llm_service_router
from .localized_names import router as localized_names_router  # (fork)
from .maintenance import router as maintenance_router
from .media import router as media_router
from .metadata import router as metadata_router
from .network import router as network_router
from .nfo_reviews import router as nfo_reviews_router
from .online_backfill import router as online_backfill_router
from .operation_log import router as operation_log_router  # (fork)
from .outputs import router as outputs_router
from .performer_flag import router as performer_flag_router  # (fork)
from .pinned_urls import router as pinned_urls_router  # (fork)
from .placeholders import router as placeholders_router
from .playback import router as playback_router
from .plugins import router as plugins_router
from .poster_audit import router as poster_audit_router  # (fork) 海报体检
from .provenance import router as provenance_router
from .proxy_exits import router as proxy_exits_router  # (fork)
from .recompute import router as recompute_router
from .release_versions import router as release_versions_router  # (fork)
from .resources import router as resources_router
from .review_rejudge import router as review_rejudge_router  # (fork)
from .review_suggestions import router as review_suggestions_router  # (fork)
from .saved_queries import router as saved_queries_router
from .schedules import router as schedules_router
from .semantic import router as semantic_router
from .series_catalogs import router as series_catalogs_router
from .series_folder_reviews import router as series_folder_reviews_router
from .series_shelf import router as series_shelf_router  # (fork)
from .site_cookies import router as site_cookies_router
from .site_pauses import router as site_pauses_router
from .source_gaps import router as source_gaps_router
from .sources import router as sources_router
from .sr import router as sr_router
from .startup import router as startup_router  # (fork)
from .surfshark import router as surfshark_router  # (fork)
from .system import router as system_router
from .tag_translations import router as tag_translations_router
from .task_groups import router as task_groups_router
from .tasks import router as tasks_router
from .test_mode import router as test_mode_router
from .tools import router as tools_router
from .transcode import router as transcode_router  # (fork) 视频转码
from .ui_session import router as ui_session_router  # (fork)
from .unattended import router as unattended_router  # (fork)
from .undo import router as undo_router  # (fork)
from .unmask_records import router as unmask_records_router
from .unresolved_reviews import router as unresolved_reviews_router
from .webhooks import router as webhooks_router
from .ws import router as ws_router

API_PREFIX = "/api"

router = APIRouter(prefix=API_PREFIX)
router.include_router(health_router)
router.include_router(bootstrap_router)
router.include_router(config_router)
router.include_router(site_cookies_router)
router.include_router(site_pauses_router)
router.include_router(online_backfill_router)  # (fork)
router.include_router(source_gaps_router)  # (fork)
router.include_router(connections_router)
router.include_router(cleanup_router)
router.include_router(legacy_cleanup_router)
router.include_router(data_usage_router)
router.include_router(backups_router)  # (fork)
router.include_router(discard_keys_router)
router.include_router(files_router)
router.include_router(maintenance_router)
router.include_router(pinned_urls_router)  # (fork)
router.include_router(placeholders_router)
router.include_router(poster_audit_router)  # (fork)
router.include_router(media_router)
router.include_router(metadata_router)
router.include_router(nfo_reviews_router)
router.include_router(provenance_router)
router.include_router(series_folder_reviews_router)
router.include_router(duplicate_reviews_router)
router.include_router(facet_dedup_reviews_router)
router.include_router(costars_router)
router.include_router(review_suggestions_router)
router.include_router(identity_reviews_router)
router.include_router(lineage_router)
router.include_router(sources_router)
router.include_router(outputs_router)
router.include_router(recompute_router)
router.include_router(performer_flag_router)  # (fork)
router.include_router(compilations_router)  # (fork)
router.include_router(community_cast_router)  # (fork)
router.include_router(javlibrary_sync_router)  # (fork)
router.include_router(forum_router)  # (fork)
router.include_router(cloud115_router)  # (fork) 115 网盘整理
router.include_router(cloud115_jobs_router)  # (fork) 与 115 传输
router.include_router(transcode_router)  # (fork) 视频转码
router.include_router(dependencies_router)  # (fork) 依赖项
router.include_router(cloud115_repack_router)  # (fork) 115 后台重新打包
router.include_router(downloads_router)  # (fork)
router.include_router(unmask_records_router)
router.include_router(unresolved_reviews_router)
router.include_router(review_rejudge_router)  # (fork)
router.include_router(network_router)
router.include_router(proxy_exits_router)  # (fork)
router.include_router(surfshark_router)  # (fork) Surfshark 节点列表
router.include_router(release_versions_router)  # (fork)
router.include_router(localized_names_router)  # (fork)
router.include_router(playback_router)
router.include_router(plugins_router)
router.include_router(actor_trust_router)  # (fork) 先于 actors_router: /actors/withdraw-batches 不被 /{actor_id} 吞掉
router.include_router(actors_router)
router.include_router(facets_router)
router.include_router(feeds_router)
router.include_router(genres_router)
router.include_router(comments_router)
router.include_router(undo_router)  # (fork) 撤销记录
router.include_router(operation_log_router)  # (fork) 写请求总记录
router.include_router(ui_session_router)  # (fork) 界面配对
router.include_router(unattended_router)  # (fork) 无人模式
router.include_router(resources_router)
router.include_router(schedules_router)
router.include_router(llm_service_router)
router.include_router(sr_router)
router.include_router(system_router)
router.include_router(startup_router)  # (fork)
router.include_router(tag_translations_router)
router.include_router(task_groups_router)
router.include_router(tasks_router)
router.include_router(test_mode_router)
router.include_router(tools_router)
router.include_router(libraries_router)
router.include_router(webhooks_router)
router.include_router(agent_router)
router.include_router(agent_agui_router)
router.include_router(saved_queries_router)
router.include_router(semantic_router)
router.include_router(series_catalogs_router)
router.include_router(series_shelf_router)  # (fork)
router.include_router(ws_router)
