import { useQuery } from "@tanstack/react-query";
import {
  provenanceSummaryOptions,
  provenanceSummaryQueryKey,
  redoProvenanceStageMutation,
  staleProvenanceOptions,
} from "@/client/@tanstack/react-query.gen";
import type {
  ProvenanceStage,
  RedoProvenanceStageResponse,
  StaleProvenanceSortField,
} from "@/client/types.gen";
import { useAppMutation } from "@/hooks/use-app-mutation";

export const PROVENANCE_PAGE_SIZE = 20;

export function useProvenanceSummary() {
  return useQuery(provenanceSummaryOptions());
}

export function useStaleProvenance(
  stage: ProvenanceStage | null,
  page: number,
  sort?: StaleProvenanceSortField,
  order?: "asc" | "desc",
) {
  return useQuery({
    ...staleProvenanceOptions({
      query: {
        stage: stage ?? "aggregate",
        limit: PROVENANCE_PAGE_SIZE,
        offset: (page - 1) * PROVENANCE_PAGE_SIZE,
        sort,
        order,
      },
    }),
    enabled: stage !== null,
  });
}

export function useRedoProvenanceStage(onDone: (result: RedoProvenanceStageResponse) => void) {
  return useAppMutation({
    mutationOptions: redoProvenanceStageMutation(),
    invalidates: [provenanceSummaryQueryKey(), [{ _id: "staleProvenance" }]],
    onSuccess: (data) => onDone(data),
  });
}
