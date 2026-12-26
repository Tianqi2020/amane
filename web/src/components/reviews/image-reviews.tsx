import { Badge, Box, Button, Group, Image, Paper, Stack, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { ParseKeys } from "i18next";
import { useState } from "react";
import { useUrlEnum, useUrlPage } from "@/lib/url-state";
import { useTranslation } from "react-i18next";
import {
  listImageReviewGroupsOptions,
  listImageReviewGroupsQueryKey,
  listImageReviewsQueryKey,
  listRejudgeLogQueryKey,
  listUnresolvedQueryKey,
  resolveImageReviewGroupMutation,
  undoImageRejudgeFilmMutation,
} from "@/client/@tanstack/react-query.gen";
import type { ImageGroupCandidate, ImageReviewGroup, ImageReviewKind } from "@/client/types.gen";
import { RejudgeButton } from "@/components/reviews/rejudge-button";
import { ReviewTabLayout } from "@/components/reviews/review-tab-layout";
import { EnumToggle } from "@/components/common/enum-toggle";
import { extractErrorMessage } from "@/lib/api-error";
import { exhaustiveRecord } from "@/lib/exhaustive";
import { proxyImageUrl } from "@/lib/utils";
import { videoFactParts } from "@/lib/video-facts";
import { toneColor } from "@/lib/ui-colors";
import { OriginLink } from "@/components/common/origin-link";

const PAGE_SIZE = 20;
const VIEWS = ["pending", "resolved"] as const;

const KIND_I18N_KEY = exhaustiveRecord<ImageReviewKind>()({
  cover_mismatch: "images.kind.cover_mismatch",
  low_resolution: "images.kind.low_resolution",
  local_differs: "images.kind.local_differs",
} as const satisfies Record<ImageReviewKind, ParseKeys<"nfoReviews">>);

/** 待审片数 (标签页徽标用): 同一部片的封面问题合成一张卡, 按片数. */
export function useImageReviewPendingCount(): number {
  const { data } = useQuery(
    listImageReviewGroupsOptions({ query: { pending: true, offset: 0, limit: 1 } }),
  );
  return data?.total ?? 0;
}

function Candidate({
  candidate,
  busy,
  chooseLabel,
  onChoose,
}: {
  candidate: ImageGroupCandidate;
  busy: boolean;
  chooseLabel: string;
  onChoose: () => void;
}) {
  const { t } = useTranslation("nfoReviews");
  const isLocal = candidate.role === "local";
  const [localFailed, setLocalFailed] = useState(false);
  return (
    <Stack gap={4} w={220}>
      {isLocal && !localFailed ? (
        <Image
          /* 「本地已有」的图经 `/api/reviews/images/{id}/local` 由后端只读返回 (浏览器打不开服务器上的本地 / UNC 路径) */
          src={`/api/reviews/images/${candidate.review_id}/local`}
          h={150}
          fit="contain"
          alt={t("images.role.local")}
          onError={() => setLocalFailed(true)}
        />
      ) : isLocal ? (
        <Box
          h={150}
          style={{
            border: "1px dashed var(--mantine-color-gray-5)",
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
          }}
        >
          <Text size="xs" c="dimmed" px="xs" style={{ wordBreak: "break-all" }}>
            {candidate.url}
          </Text>
        </Box>
      ) : (
        <Image src={proxyImageUrl(candidate.url)} h={150} fit="contain" alt={candidate.site} />
      )}
      <Group gap={4}>
        <Badge size="sm" variant="light">
          {t(`images.role.${candidate.role}`, { defaultValue: candidate.role })}
        </Badge>
        {candidate.site !== "" && (
          <Badge size="sm" variant="light">
            {candidate.site}
          </Badge>
        )}
      </Group>
      <Text size="xs" c="dimmed">
        {videoFactParts({ width: candidate.width, height: candidate.height })[0] ?? "—"}
        {candidate.distance != null && candidate.role !== "primary"
          ? ` · ${t("images.distance", { value: candidate.distance })}`
          : ""}
      </Text>
      {!isLocal && (
        <Button size="compact-xs" variant="light" disabled={busy} onClick={onChoose}>
          {chooseLabel}
        </Button>
      )}
    </Stack>
  );
}

function IssueLines({ group }: { group: ImageReviewGroup }) {
  const { t } = useTranslation("nfoReviews");
  return (
    <Stack gap={2}>
      {group.issues.map((issue) => (
        <Group key={issue.id} gap="xs" wrap="nowrap" align="flex-start">
          <Badge size="sm" color={toneColor("warning")} variant="light" style={{ flexShrink: 0 }}>
            {t(KIND_I18N_KEY[issue.kind])}
          </Badge>
          <Text size="xs" c="dimmed" style={{ minWidth: 0, wordBreak: "break-word" }}>
            {issue.reason}
            {issue.note !== "" ? ` · ${issue.note}` : ""}
          </Text>
        </Group>
      ))}
    </Stack>
  );
}

function ReviewCard({
  group,
  busy,
  undoing,
  onResolve,
  onUndo,
}: {
  group: ImageReviewGroup;
  busy: boolean;
  undoing: boolean;
  onResolve: (metadataId: number, action: "choose" | "keep" | "keep_local", url?: string) => void;
  onUndo: (metadataId: number) => void;
}) {
  const { t } = useTranslation("nfoReviews");
  const pending = group.status === "pending";
  const hasLocalIssue = group.issues.some((issue) => issue.kind === "local_differs");
  return (
    <Paper withBorder p="sm" radius="md" id={`review-images-film-${group.metadata_id}`}>
      <Group justify="space-between" wrap="nowrap" mb="xs" align="flex-start">
        <Box style={{ minWidth: 0 }}>
          <OriginLink
            kind="meta"
            id={group.metadata_id}
            style={{
              color: "var(--mantine-color-anchor)",
              fontWeight: 600,
              fontSize: "var(--mantine-font-size-sm)",
            }}
          >
            {group.number}
          </OriginLink>
          <IssueLines group={group} />
        </Box>
        {pending ? (
          hasLocalIssue ? (
            <Button
              size="compact-xs"
              variant="default"
              style={{ flexShrink: 0 }}
              disabled={busy}
              onClick={() => onResolve(group.metadata_id, "keep_local")}
            >
              {t("images.keepLocal")}
            </Button>
          ) : (
            <Button
              size="compact-xs"
              variant="default"
              style={{ flexShrink: 0 }}
              disabled={busy}
              onClick={() => onResolve(group.metadata_id, "keep")}
            >
              {t("images.keep")}
            </Button>
          )
        ) : (
          <Group gap="xs" wrap="nowrap" style={{ flexShrink: 0 }}>
            <Badge size="sm" color={toneColor("success")} variant="light">
              {t("resolved")}
            </Badge>
            {group.rejudge_undoable && (
              <Button
                size="compact-xs"
                variant="default"
                loading={undoing}
                onClick={() => onUndo(group.metadata_id)}
              >
                {t("rejudge.restore")}
              </Button>
            )}
          </Group>
        )}
      </Group>
      <Group gap="md" align="flex-start" wrap="wrap">
        {group.candidates.map((candidate) => (
          <Candidate
            key={`${candidate.role}-${candidate.url}`}
            candidate={candidate}
            busy={busy || !pending}
            chooseLabel={hasLocalIssue ? t("images.useNew") : t("images.choose")}
            onChoose={() => onResolve(group.metadata_id, "choose", candidate.url)}
          />
        ))}
      </Group>
    </Paper>
  );
}

/** 图片待审: 同一部片的封面问题合成一张卡 (全部问题、全部候选); 点一张就定 (封面锁定为它, 这部片所有待审问题一起结案), 也可保持现状. ``film`` 只看这部片 (从落盘前确认跳来). */
export function ImageReviews({ film }: { film?: number }) {
  const { t } = useTranslation(["nfoReviews", "common"]);
  const queryClient = useQueryClient();
  const [view, setView] = useUrlEnum("view", VIEWS, "pending");
  const [page, setPage] = useUrlPage();
  const { data, isPending, error, refetch } = useQuery(
    listImageReviewGroupsOptions({
      query: {
        pending: view === "pending",
        offset: (page - 1) * PAGE_SIZE,
        limit: PAGE_SIZE,
        ...(film != null ? { metadata_id: film } : {}),
      },
    }),
  );
  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: listImageReviewGroupsQueryKey() });
    void queryClient.invalidateQueries({ queryKey: listImageReviewsQueryKey() });
    void queryClient.invalidateQueries({ queryKey: listUnresolvedQueryKey() });
    void queryClient.invalidateQueries({ queryKey: listRejudgeLogQueryKey() });
  };
  const onError = (err: unknown) =>
    notifications.show({
      message: extractErrorMessage(err, t("common:toast.operationFailed")),
      color: "red",
    });
  const resolve = useMutation({
    ...resolveImageReviewGroupMutation(),
    onSuccess: () => notifications.show({ message: t("images.done"), color: "teal" }),
    onError,
    onSettled: refresh,
  });
  const undo = useMutation({
    ...undoImageRejudgeFilmMutation(),
    onSuccess: (res) => {
      const failed = (res.failed ?? []).length > 0;
      notifications.show({
        message: failed ? t("rejudge.undoConflict") : t("rejudge.restored"),
        color: failed ? "yellow" : "teal",
      });
    },
    onError,
    onSettled: refresh,
  });
  const items = data?.items ?? [];
  const totalPages = Math.max(1, Math.ceil((data?.total ?? 0) / PAGE_SIZE));
  return (
    <ReviewTabLayout
      description={t("images.hint")}
      toggle={
        <EnumToggle
          options={VIEWS}
          value={view}
          getLabel={(v) => t(`images.view.${v}`)}
          onChange={(next) => {
            setView(next);
          }}
        />
      }
      toolbar={
        view === "pending" ? (
          <RejudgeButton
            kind="image"
            metadataIds={film != null ? [film] : undefined}
            scope={film != null ? "film" : "all"}
          />
        ) : undefined
      }
      loading={isPending}
      error={error}
      onRetry={() => void refetch()}
      empty={items.length === 0}
      emptyMessage={t(view === "pending" ? "images.empty" : "images.emptyResolved")}
      page={page}
      totalPages={totalPages}
      onPageChange={setPage}
    >
      <Stack gap="sm">
        {items.map((group) => (
          <ReviewCard
            key={group.metadata_id}
            group={group}
            busy={resolve.isPending}
            undoing={undo.isPending && undo.variables?.query.metadata_id === group.metadata_id}
            onResolve={(metadataId, action, url) =>
              resolve.mutate({
                path: { metadata_id: metadataId },
                body: { action, url: url ?? null },
              })
            }
            onUndo={(metadataId) => undo.mutate({ query: { metadata_id: metadataId } })}
          />
        ))}
      </Stack>
    </ReviewTabLayout>
  );
}
