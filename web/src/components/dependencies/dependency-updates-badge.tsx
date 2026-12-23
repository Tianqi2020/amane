import { useQuery } from "@tanstack/react-query";
import { listDependencyUpdatesOptions } from "@/client/@tanstack/react-query.gen";
import { CountBadge } from "@/components/common/count-badge";

const REFRESH_MS = 60_000;

/** (fork) 有新版的依赖项数量; 没有时不显示. */
export function DependencyUpdatesBadge() {
  const { data } = useQuery({ ...listDependencyUpdatesOptions(), refetchInterval: REFRESH_MS });
  return data?.length ? <CountBadge count={data.length} variant="white" /> : null;
}
