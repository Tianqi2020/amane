import type { QueryClient } from "@tanstack/react-query";
import {
  countSeriesAlertsQueryKey,
  listSeriesAlertsQueryKey,
  listSeriesCatalogsQueryKey,
} from "@/client/@tanstack/react-query.gen";

/** 订阅 / 已读 / 改种类与显示形态后, 清单 (按本地系列与按清单 id 两种详情)、新片提醒与顶栏徽章都要重读. */
export function invalidateSeriesQueries(queryClient: QueryClient): void {
  void queryClient.invalidateQueries({ queryKey: listSeriesCatalogsQueryKey() });
  void queryClient.invalidateQueries({ queryKey: listSeriesAlertsQueryKey() });
  void queryClient.invalidateQueries({ queryKey: countSeriesAlertsQueryKey() });
  void queryClient.invalidateQueries({ queryKey: [{ _id: "getSeriesCatalogBySeries" }] });
  void queryClient.invalidateQueries({ queryKey: [{ _id: "getSeriesCatalog" }] });
}
