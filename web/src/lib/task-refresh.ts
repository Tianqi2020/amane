/**
 * (fork) 任务完成后的列表重取: 等任务组里会改这个列表的任务都做完 (含自动再试) 才重取一次, 不随单个任务逐次重取.
 *
 * 起因: 一批任务陆续完成时每个完成事件都重取现算的系列总览 (单次数秒), 且取到的还是半途的结果.
 */
import type { QueryClient, QueryKey } from "@tanstack/react-query";

import { listMediaQueryKey, listSeriesCatalogsQueryKey } from "@/client/@tanstack/react-query.gen";
import type { TaskType } from "@/client/types.gen";
import { isRecord } from "@/lib/utils";
import { SERIES_COUNT_QUERY_KEYS } from "@/components/series/series-queries";

/**
 * 完成后不会改变系列总览 / 系列详情的任务类型.
 *
 * 依据: 两个接口读的是系列清单表 (清单、作品、关联)、本地系列、影片 (番号、所属系列、原题、发售日、
 * 封面地址、弃置标记)、媒体文件有无 (有视频 / 只有资料 / 缺); 详情另带下载请求与论坛状态.
 * 下列任务只写演员、标签、图片文件、NFO、来源库 / 第二层、各自的账本, 或者只读.
 *
 * 用排除名单: 没列在这里的 (含以后新增的类型) 一律照常重取.
 */
const SERIES_UNRELATED_TASK_TYPES: ReadonlySet<string> = new Set<TaskType>([
  // 只动演员
  "actor_scrape",
  "actor_push",
  "actor_overview_translate",
  "actor_dup_merge",
  "performer_flag_sync",
  "performer_flag_recompute",
  // 只动标签 / 名称中文版 (genre_canonicalize 另排的刮削任务做完时自会重取)
  "tag_translation_repair",
  "nfo_tag_repair",
  "genre_canonicalize",
  "tag_translate_leftover",
  "name_localize",
  // 只动图片文件、NFO、数据包、文件标记、视频信息
  "upscale",
  "poster_upscale",
  "nfo_field_sync",
  "discard_movie_nfo",
  "discard_data_pack",
  "file_marks",
  "video_info_backfill",
  // 只写来源库、第二层、索引、账本; 或只读
  "r18_import",
  "r18_rollback",
  "sources_backfill",
  "sources_pages_check",
  "lineage_backfill",
  "source_gap_scan",
  "semantic_index",
  "semantic_benchmark",
  "scan_invalid",
  "outputs_check",
  "outputs_stale_check",
  "review_rejudge",
  "javlibrary_sync",
  // 只扇出子任务, 子任务做完时各自重取
  "rescrape",
  // 只动 115 网盘与它自己的索引, 片库记录要等扫描任务
  "cloud115_scan",
  "cloud115_apply",
]);

/**
 * 完成后不会改变影片列表 (媒体库页) 的任务类型.
 *
 * 依据: `GET /api/media` 只读媒体文件行 (路径、番号、状态、马赛克、字幕、画质与视频信息、立体排布、
 * 绑定条目), 外加所绑条目的内容类型与是否 VR. 下列任务不写这些. 同样用排除名单.
 */
const MEDIA_UNRELATED_TASK_TYPES: ReadonlySet<string> = new Set<TaskType>([
  "actor_scrape",
  "actor_push",
  "actor_overview_translate",
  "actor_dup_merge",
  "performer_flag_sync",
  "performer_flag_recompute",
  "tag_translation_repair",
  "nfo_tag_repair",
  "genre_canonicalize",
  "tag_translate_leftover",
  "name_localize",
  "facet_dedup",
  "facet_names_sync",
  "series_refresh",
  "compilation_sync",
  "upscale",
  "nfo_field_sync",
  "discard_movie_nfo",
  "discard_data_pack",
  "r18_import",
  "r18_rollback",
  "sources_backfill",
  "sources_pages_check",
  "lineage_backfill",
  "source_gap_scan",
  "recompute",
  "semantic_index",
  "semantic_benchmark",
  "scan_invalid",
  "outputs_check",
  "outputs_stale_check",
  "review_rejudge",
  "javlibrary_sync",
  "javlibrary_want",
  "forum_search",
  "rescrape",
  "cloud115_scan",
  "cloud115_apply",
]);

/** 类型缺失或不认识时按会影响处理. */
const affects = (unrelated: ReadonlySet<string>, type: unknown) =>
  !(typeof type === "string" && unrelated.has(type));

/**
 * 重取一次, 不取消在途请求. 在途请求可能读的是旧数据, 它返回时 react-query 会清掉失效标记,
 * 所以等它返回后再失效.
 */
function refetcher(queryClient: QueryClient, queryKey: QueryKey) {
  let unsubscribe: (() => void) | null = null;
  const dispose = () => {
    unsubscribe?.();
    unsubscribe = null;
  };
  const tryRun = () => {
    if (queryClient.isFetching({ queryKey }) > 0) return false;
    dispose();
    void queryClient.invalidateQueries({ queryKey }, { cancelRefetch: false });
    return true;
  };
  return {
    request() {
      if (unsubscribe || tryRun()) return;
      unsubscribe = queryClient.getQueryCache().subscribe(() => {
        if (unsubscribe) tryRun();
      });
    },
    dispose,
  };
}

export function createTaskRefresh(queryClient: QueryClient) {
  const lists = [
    { unrelated: MEDIA_UNRELATED_TASK_TYPES, keys: [listMediaQueryKey()] },
    {
      unrelated: SERIES_UNRELATED_TASK_TYPES,
      keys: [
        listSeriesCatalogsQueryKey(),
        [{ _id: "getSeriesCatalogBySeries" }],
        ...SERIES_COUNT_QUERY_KEYS,
      ],
    },
  ].map(({ unrelated, keys }) => {
    const items = keys.map((key: QueryKey) => refetcher(queryClient, key));
    return {
      unrelated,
      /** 做完过相关任务、还没重取的组. */
      dirty: new Set<number>(),
      run: () => items.forEach((item) => item.request()),
      dispose: () => items.forEach((item) => item.dispose()),
    };
  });

  return {
    /** `task.completed` 的数据. 不带组号的当场重取. */
    completed({ type, group_id: groupId }: Record<string, unknown>) {
      for (const list of lists) {
        if (!affects(list.unrelated, type)) continue;
        if (typeof groupId === "number") list.dirty.add(groupId);
        else list.run();
      }
    },
    /**
     * `task_group.updated` 的数据: 组里剩下的 (运行中 / 排队) 任务类型都与某个列表无关时, 重取那个列表.
     * 后端在每个任务收尾后都会再推一次所在组, 所以即使某次推送早于最后一个完成事件到达, 后面还会再来一次.
     * 推送不带类型 (后端查询出错) 时这些组按可以重取处理, 免得标脏的组一直不重取.
     */
    groupsUpdated({ pending_task_types: pending, group_ids: ids }: Record<string, unknown>) {
      if (!isRecord(pending)) {
        if (!Array.isArray(ids)) return;
        for (const list of lists) {
          let ready = false;
          for (const id of ids) if (list.dirty.delete(Number(id))) ready = true;
          if (ready) list.run();
        }
        return;
      }
      for (const list of lists) {
        let ready = false;
        for (const [id, types] of Object.entries(pending)) {
          if (!Array.isArray(types) || types.some((type) => affects(list.unrelated, type)))
            continue;
          if (list.dirty.delete(Number(id))) ready = true;
        }
        if (ready) list.run();
      }
    },
    dispose() {
      for (const list of lists) list.dispose();
    },
  };
}
