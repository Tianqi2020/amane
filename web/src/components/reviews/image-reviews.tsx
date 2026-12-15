import { Badge, Box, Button, Group, Image, Paper, Stack, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { ParseKeys } from "i18next";
import { useState } from "react";
import { useUrlEnum, useUrlPage } from "@/lib/url-state";
import { useTranslation } from "react-i18next";
import {
  listImageReviewsOptions,
  listImageReviewsQueryKey,
  listUnresolvedQueryKey,
  resolveImageReviewMutation,
} from "@/client/@tanstack/react-query.gen";
import type { ImageCandidate, ImageReviewItem, ImageReviewKind } from "@/client/types.gen";
import { RejudgeButton } from "@/components/reviews/rejudge-button";
import { RejudgeNote } from "@/components/reviews/rejudge-note";
import { ReviewTabLayout } from "@/components/reviews/review-tab-layout";
import { EnumToggle } from "@/components/common/enum-toggle";
import { extractErrorMessage } from "@/lib/api-error";
import { exhaustiveRecord } from "@/lib/exhaustive";
import { proxyImageUrl } from "@/lib/utils";
import { toneColor } from "@/lib/ui-colors";
import { OriginLink } from "@/components/common/origin-link";

const PAGE_SIZE = 20;
const VIEWS = ["pending", "resolved"] as const;

const KIND_I18N_KEY = exhaustiveRecord<ImageReviewKind>()({
  cover_mismatch: "images.kind.cover_mismatch",
  low_resolution: "images.kind.low_resolution",
  local_differs: "images.kind.local_differs",
} as const satisfies Record<ImageReviewKind, ParseKeys<"nfoReviews">>);

/** 待审条数 (标签页徽标用). */
export function useImageReviewPendingCount(): number {
  const { data } = useQuery(
    listImageReviewsOptions({ query: { status: "pending", offset: 0, limit: 1 } }),
  );
  return data?.total ?? 0;
}

function Candidate({
  reviewId,
  candidate,
  busy,
  chooseLabel,
  onChoose,
}: {
  /** 审核行编号: 「本地已有」的图经 `/api/reviews/images/{id}/local` 由后端只读返回 (浏览器打不开服务器上的本地 / UNC 路径). */
  reviewId: number;
  candidate: ImageCandidate;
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
          src={`/api/reviews/images/${reviewId}/local`}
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
          <Badge size="sm" variant="outline">
            {candidate.site}
          </Badge>
        )}
      </Group>
      <Text size="xs" c="dimmed">
        {candidate.width != null && candidate.height != null
          ? `${candidate.width}x${candidate.height}`
          : "—"}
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

function ReviewCard({
  item,
  busy,
  onResolve,
}: {
  item: ImageReviewItem;
  busy: boolean;
  onResolve: (id: number, action: "choose" | "keep" | "keep_local", url?: string) => void;
}) {
  const { t } = useTranslation("nfoReviews");
  return (
    <Paper withBorder p="sm" radius="md" id={`review-images-${item.id}`}>
      <Group justify="space-between" wrap="nowrap" mb="xs">
        <Box style={{ minWidth: 0 }}>
          <Group gap="xs">
            <OriginLink
              kind="meta"
              id={item.metadata_id}
              style={{
                color: "var(--mantine-color-anchor)",
                fontWeight: 600,
                fontSize: "var(--mantine-font-size-sm)",
              }}
            >
              {item.number}
            </OriginLink>
            <Badge size="sm" color={toneColor("warning")} variant="light">
              {t(KIND_I18N_KEY[item.kind])}
            </Badge>
          </Group>
          <Text size="xs" c="dimmed">
            {item.reason}
          </Text>
          {item.note !== "" && (
            <Text size="xs" c="dimmed">
              {item.note}
            </Text>
          )}
          {item.status === "resolved" && item.resolution === "cleared" && (
            <RejudgeNote kind="image" rowId={item.id} />
          )}
        </Box>
        {item.status === "pending" ? (
          item.kind === "local_differs" ? (
            <Button
              size="compact-xs"
              variant="default"
              style={{ flexShrink: 0 }}
              disabled={busy}
              onClick={() => onResolve(item.id, "keep_local")}
            >
              {t("images.keepLocal")}
            </Button>
          ) : (
            <Button
              size="compact-xs"
              variant="default"
              style={{ flexShrink: 0 }}
              disabled={busy}
              onClick={() => onResolve(item.id, "keep")}
            >
              {t("images.keep")}
            </Button>
          )
        ) : (
          <Badge color={toneColor("success")} variant="light" style={{ flexShrink: 0 }}>
            {item.resolution != null ? t(`images.resolution.${item.resolution}`) : t("resolved")}
          </Badge>
        )}
      </Group>
      <Group gap="md" align="flex-start" wrap="wrap">
        {item.candidates.map((candidate) => (
          <Candidate
            key={`${candidate.role}-${candidate.url}`}
            reviewId={item.id}
            candidate={candidate}
            busy={busy || item.status !== "pending"}
            chooseLabel={item.kind === "local_differs" ? t("images.useNew") : t("images.choose")}
            onChoose={() => onResolve(item.id, "choose", candidate.url)}
          />
        ))}
      </Group>
    </Paper>
  );
}

/** 图片待审: 缩略图并排对比, 点一张就定 (封面锁定为它); 也可保持现状. ``film`` 只看这部片 (从落盘前确认跳来). */
export function ImageReviews({ film }: { film?: number }) {
  const { t } = useTranslation(["nfoReviews", "common"]);
  const queryClient = useQueryClient();
  const [view, setView] = useUrlEnum("view", VIEWS, "pending");
  const [page, setPage] = useUrlPage();
  const { data, isLoading } = useQuery(
    listImageReviewsOptions({
      query: {
        status: view,
        offset: (page - 1) * PAGE_SIZE,
        limit: PAGE_SIZE,
        ...(film != null ? { metadata_id: film } : {}),
      },
    }),
  );
  const options = {
    onSuccess: () => notifications.show({ message: t("images.done"), color: "teal" }),
    onError: (err: unknown) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: listImageReviewsQueryKey() });
      void queryClient.invalidateQueries({ queryKey: listUnresolvedQueryKey() });
    },
  };
  const resolve = useMutation({ ...resolveImageReviewMutation(), ...options });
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
      empty={items.length === 0 && !isLoading}
      emptyMessage={t("images.empty")}
      page={page}
      totalPages={totalPages}
      onPageChange={setPage}
    >
      <Stack gap="sm">
        {items.map((item) => (
          <ReviewCard
            key={item.id}
            item={item}
            busy={resolve.isPending}
            onResolve={(id, action, url) =>
              resolve.mutate({ path: { review_id: id }, body: { action, url: url ?? null } })
            }
          />
        ))}
      </Stack>
    </ReviewTabLayout>
  );
}
