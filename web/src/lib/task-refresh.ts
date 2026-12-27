/**
 * (fork) 任务完成后的列表重取: 等整个任务组做完 (含自动再试) 才重取一次, 不随单个任务逐次重取.
 *
 * 起因: 一批任务陆续完成时每个完成事件都重取现算的系列总览 (单次数秒), 且取到的还是半途的结果.
 */
import type { QueryClient, QueryKey } from "@tanstack/react-query";

import { listMediaQueryKey, listSeriesCatalogsQueryKey } from "@/client/@tanstack/react-query.gen";
import type { TaskType } from "@/client/types.gen";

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
  "sources_backfill",
  "sources_pages_check",
  "lineage_backfill",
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
  const media = refetcher(queryClient, listMediaQueryKey());
  const series = [
    refetcher(queryClient, listSeriesCatalogsQueryKey()),
    refetcher(queryClient, [{ _id: "getSeriesCatalogBySeries" }]),
  ];
  /** 有任务做完、还没重取的组 → 其中是否有会改系列清单的任务. */
  const dirty = new Map<number, boolean>();

  const run = (touchesSeries: boolean) => {
    media.request();
    if (!touchesSeries) return;
    for (const item of series) item.request();
  };

  return {
    /** `task.completed` 的数据. 类型缺失或不认识按会影响处理; 不带组号的当场重取. */
    completed({ type, group_id: groupId }: Record<string, unknown>) {
      const touches = !(typeof type === "string" && SERIES_UNRELATED_TASK_TYPES.has(type));
      if (typeof groupId !== "number") run(touches);
      else dirty.set(groupId, touches || (dirty.get(groupId) ?? false));
    },
    /**
     * `task_group.updated` 的数据. 后端在每个任务收尾后都会再推一次所在组, 所以即使某次「已做完」
     * 早于最后一个完成事件到达, 后面还会再来一次.
     */
    groupsUpdated({ settled_group_ids: settled }: Record<string, unknown>) {
      if (!Array.isArray(settled)) return;
      let any = false;
      let touchesSeries = false;
      for (const id of settled) {
        if (typeof id !== "number" || !dirty.has(id)) continue;
        any = true;
        touchesSeries ||= dirty.get(id) ?? false;
        dirty.delete(id);
      }
      if (any) run(touchesSeries);
    },
    dispose() {
      media.dispose();
      for (const item of series) item.dispose();
      dirty.clear();
    },
  };
}
