// (fork) 转码的一张带勾选与分页的清单: 查什么由所在的页签定.
import { Center, Loader } from "@mantine/core";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { type ReactNode, useState } from "react";
import { transcodeJobsOptions } from "@/client/@tanstack/react-query.gen";
import type {
  TranscodeItem,
  TranscodeJobsData,
  TranscodeSortField,
  TranscodeStatusResponse,
} from "@/client/types.gen";
import { QueryError } from "@/components/common/query-error";
import { EmptyState } from "@/components/common/empty-state";
import { ListToolbar } from "@/components/common/list-toolbar";
import { SelectionBar } from "@/components/common/selection-bar";
import { useUrlPage, useUrlSort } from "@/lib/url-state";
import { JobTable } from "./job-table";
import { transcodePoll } from "./use-transcode";

const PAGE_SIZE = 50;
const NOTHING: ReadonlySet<number> = new Set();
const SORT_FIELDS = [
  "number",
  "status",
  "source_size",
  "output_size",
  "verdict",
] as const satisfies readonly TranscodeSortField[];

export function JobList({
  status,
  query,
  filtered = false,
  onClearFilters,
  empty,
  renderActions,
}: {
  status: TranscodeStatusResponse;
  query: Omit<NonNullable<TranscodeJobsData["query"]>, "limit" | "offset" | "sort" | "order">;
  filtered?: boolean;
  onClearFilters?: () => void;
  empty: string;
  /** 成批操作的按钮. */
  renderActions: (picked: TranscodeItem[]) => ReactNode;
}) {
  const [page, setPage] = useUrlPage();
  const sort = useUrlSort(SORT_FIELDS);
  // 勾选只对当时看着的那一页有效
  const shown = JSON.stringify([page, query, sort.sortBy, sort.order]);
  const [selection, setSelection] = useState({ shown, ids: NOTHING });
  const chosen = selection.shown === shown ? selection.ids : NOTHING;
  const jobs = useQuery({
    ...transcodeJobsOptions({
      query: {
        ...query,
        sort: sort.sortBy,
        order: sort.order,
        limit: PAGE_SIZE,
        offset: (page - 1) * PAGE_SIZE,
      },
    }),
    placeholderData: keepPreviousData,
    refetchInterval: transcodePoll(status),
  });
  if (jobs.error) return <QueryError error={jobs.error} onRetry={() => void jobs.refetch()} />;
  if (!jobs.data)
    return (
      <Center>
        <Loader size="sm" />
      </Center>
    );
  const { items, total } = jobs.data;
  if (total === 0)
    return (
      <EmptyState
        variant={filtered ? "filtered" : "empty"}
        message={filtered ? undefined : empty}
        onClearFilters={onClearFilters}
      />
    );
  const picked = items.filter((job) => chosen.has(job.id));
  return (
    <ListToolbar
      totalPages={Math.max(1, Math.ceil(total / PAGE_SIZE))}
      page={page}
      onChange={setPage}
      header={<SelectionBar count={picked.length}>{renderActions(picked)}</SelectionBar>}
    >
      <JobTable
        items={items}
        status={status}
        sort={sort}
        chosen={chosen}
        onChoose={(ids) => setSelection({ shown, ids })}
      />
    </ListToolbar>
  );
}
