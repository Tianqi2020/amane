import { useConfig } from "@/hooks/use-config";

/** (fork) 设置「系列封面用最新 4 部拼成 2x2」是否打开; 设置还没读到时按关处理 (先显示最新一部). */
export function useSeriesMosaic(): boolean {
  return useConfig().data?.series_shelf?.mosaic_cover === true;
}
