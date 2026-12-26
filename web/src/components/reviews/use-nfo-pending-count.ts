import { useQuery } from "@tanstack/react-query";
import { listNfoReviewsOptions } from "@/client/@tanstack/react-query.gen";

/** 「NFO 冲突」标签上的待审数量. */
export function useNfoPendingCount(): number {
  const { data } = useQuery(
    listNfoReviewsOptions({ query: { status: "pending", offset: 0, limit: 1 } }),
  );
  return data?.total ?? 0;
}
