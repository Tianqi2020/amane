/**
 * (fork) `task.completed` 之后的列表刷新: 按任务类型筛选, 并把短时间内的多次失效合并成一次.
 *
 * 起因: 任务成批完成时 (多数是演员刮削), 每个完成事件都重取系列总览 (后端现算, 单次数秒),
 * 且 react-query 默认取消在途请求再发新的, 后端那次计算照样跑完, 越积越慢.
 */
import type { QueryClient, QueryKey } from "@tanstack/react-query";

import { listMediaQueryKey, listSeriesCatalogsQueryKey } from "@/client/@tanstack/react-query.gen";
import type { TaskType } from "@/client/types.gen";

/**
 * 合并窗口: 第一次完成事件起等这么久再失效一次. 单个任务完成后最多晚 5 秒看到结果, 可以接受;
 * 成批完成时每个列表最多 5 秒一次, 上一次请求还没回来就再等一个窗口.
 */
export const TASK_REFRESH_WINDOW_MS = 5000;

/**
 * 完成后不会改变系列总览 / 系列详情的任务类型.
 *
 * 依据: 两个接口读的是系列清单表 (清单、作品、关联)、本地系列、影片 (番号、所属系列、原题、发售日、
 * 封面地址、弃置标记)、媒体文件有无 (有视频 / 只有资料 / 缺); 详情另带下载请求与论坛状态.
 * 下列任务只写演员、标签、图片文件、NFO、来源库 / 第二层、各自的账本, 或者只读.
 *
 * 用排除名单: 没列在这里的 (含以后新增的类型) 一律照常刷新.
 */
const SERIES_UNRELATED_TASK_TYPES: ReadonlySet<string> = new Set<TaskType>([
  // 只动演员
  "actor_scrape",
  "actor_push",
  "actor_overview_translate",
  "actor_dup_merge",
  "performer_flag_sync",
  "performer_flag_recompute",
  // 只动标签 / 名称中文版 (genre_canonicalize 另排的刮削任务完成时自会刷新)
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
  // 只扇出子任务, 子任务完成时各自刷新
  "rescrape",
  // 只动 115 网盘与它自己的索引, 片库记录要等扫描任务
  "cloud115_scan",
  "cloud115_apply",
]);

/**
 * 尾随节流的失效: 窗口内多次请求只失效一次, 不取消在途请求.
 * 在途请求可能读的是旧数据, 它返回时 react-query 会清掉失效标记, 所以要等它结束再失效, 否则最后一次变化会丢.
 */
function coalescedInvalidate(queryClient: QueryClient, queryKey: QueryKey) {
  let timer: ReturnType<typeof setTimeout> | null = null;
  const fire = () => {
    if (queryClient.isFetching({ queryKey }) > 0) {
      timer = setTimeout(fire, TASK_REFRESH_WINDOW_MS);
      return;
    }
    timer = null;
    void queryClient.invalidateQueries({ queryKey }, { cancelRefetch: false });
  };
  return {
    request() {
      timer ??= setTimeout(fire, TASK_REFRESH_WINDOW_MS);
    },
    dispose() {
      if (timer) clearTimeout(timer);
      timer = null;
    },
  };
}

export function createTaskRefresh(queryClient: QueryClient) {
  const media = coalescedInvalidate(queryClient, listMediaQueryKey());
  const series = [
    coalescedInvalidate(queryClient, listSeriesCatalogsQueryKey()),
    coalescedInvalidate(queryClient, [{ _id: "getSeriesCatalogBySeries" }]),
  ];
  return {
    /** `taskType` 取事件里的 `type`; 缺失或不认识时按会影响处理. */
    completed(taskType: unknown) {
      media.request();
      if (typeof taskType === "string" && SERIES_UNRELATED_TASK_TYPES.has(taskType)) return;
      for (const item of series) item.request();
    },
    dispose() {
      media.dispose();
      for (const item of series) item.dispose();
    },
  };
}
