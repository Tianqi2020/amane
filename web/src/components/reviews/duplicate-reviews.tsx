import { Alert, Badge, Button, Card, Group, Stack, Text, TextInput } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { ParseKeys } from "i18next";
import { type ReactNode, useState } from "react";
import { useUrlEnum, useUrlPage } from "@/lib/url-state";
import { useTranslation } from "react-i18next";
import {
  listDuplicateReviewsOptions,
  listDuplicateReviewsQueryKey,
  resolveDuplicateReviewMutation,
} from "@/client/@tanstack/react-query.gen";
import type {
  ContentDifference,
  DuplicateAction,
  DuplicateFileInfo,
  DuplicateResolution,
  DuplicateReviewItem,
  DuplicateReviewStatus,
  DuplicateVersion,
  VersionSource,
} from "@/client/types.gen";
import { EnumToggle } from "@/components/common/enum-toggle";
import { RejudgeButton } from "@/components/reviews/rejudge-button";
import { RejudgeNote } from "@/components/reviews/rejudge-note";
import { ReviewTabLayout } from "@/components/reviews/review-tab-layout";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";
import { exhaustiveRecord } from "@/lib/exhaustive";
import { formatFileSize } from "@/lib/utils";
import { videoFactParts } from "@/lib/video-facts";
import { invalidateTaskGroupQueries } from "@/lib/connection";
import { toneColor } from "@/lib/ui-colors";
import { OriginLink } from "@/components/common/origin-link";

const PAGE_SIZE = 50;

/** 「分别录入」确认框里的年份输入: 状态由调用方在确认后读取. */
function YearField({ initial, onChange }: { initial: string; onChange: (value: string) => void }) {
  const { t } = useTranslation("nfoReviews");
  const [value, setValue] = useState(initial);
  return (
    <TextInput
      label={t("duplicates.yearLabel")}
      description={t("duplicates.yearHint")}
      inputMode="numeric"
      maxLength={4}
      w={160}
      value={value}
      onChange={(event) => {
        const next = event.currentTarget.value.replace(/\D/g, "");
        setValue(next);
        onChange(next);
      }}
    />
  );
}
const STATUSES = ["pending", "resolved"] as const satisfies readonly DuplicateReviewStatus[];

const STATUS_I18N_KEY = exhaustiveRecord<DuplicateReviewStatus>()({
  pending: "duplicates.status.pending",
  resolved: "duplicates.status.resolved",
} as const satisfies Record<DuplicateReviewStatus, ParseKeys<"nfoReviews">>);

const RESOLUTION_I18N_KEY = exhaustiveRecord<DuplicateResolution>()({
  replace: "duplicates.resolution.replace",
  keep_old: "duplicates.resolution.keep_old",
  keep_both: "duplicates.resolution.keep_both",
  source_changed: "duplicates.resolution.source_changed",
  different_films: "duplicates.resolution.different_films",
} as const satisfies Record<DuplicateResolution, ParseKeys<"nfoReviews">>);

const VERSION_I18N_KEY = exhaustiveRecord<DuplicateVersion>()({
  normal: "duplicates.version.normal",
  uncensored: "duplicates.version.uncensored",
  cracked: "duplicates.version.cracked",
  leaked: "duplicates.version.leaked",
} as const satisfies Record<DuplicateVersion, ParseKeys<"nfoReviews">>);

const VERSION_SOURCE_I18N_KEY = exhaustiveRecord<VersionSource>()({
  nfo: "duplicates.versionSource.nfo",
  folder: "duplicates.versionSource.folder",
  filename: "duplicates.versionSource.filename",
  content_type: "duplicates.versionSource.content_type",
  none: "duplicates.versionSource.none",
} as const satisfies Record<VersionSource, ParseKeys<"nfoReviews">>);

const DASH = "—";

/** 分辨率的可比像素数; 缺宽高时为 null. */
function pixelCount(info: DuplicateFileInfo): number | null {
  const { video_width: w, video_height: h } = info;
  return w != null && h != null ? w * h : null;
}

/** 严格更高 (两边都有值才比). */
function isHigher(a: number | null, b: number | null): boolean {
  return a != null && b != null && a > b;
}

function formatRuntime(seconds: number | null): string {
  if (seconds == null) return DASH;
  const total = Math.round(seconds);
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  const pad = (n: number) => String(n).padStart(2, "0");
  return h > 0 ? `${h}:${pad(m)}:${pad(s)}` : `${m}:${pad(s)}`;
}

function formatResolution(info: DuplicateFileInfo): string {
  const [size] = videoFactParts({ width: info.video_width, height: info.video_height });
  if (info.definition != null && size != null) return `${info.definition} (${size})`;
  return info.definition ?? size ?? DASH;
}

type FileSide = "file" | "other";

/** 待审标签上的待审数量. */
export function useDuplicatePendingCount(): number {
  const { data } = useQuery(
    listDuplicateReviewsOptions({ query: { status: "pending", offset: 0, limit: 1 } }),
  );
  return data?.total ?? 0;
}

/** 重复影片审核: 整理时库里已有同番号同版本 (或版本不同但内容明显不同) 的文件而被拦下的文件. */
export function DuplicateReviews() {
  const { t } = useTranslation(["nfoReviews", "common"]);
  const queryClient = useQueryClient();
  const [status, setStatus] = useUrlEnum("status", STATUSES, "pending");
  const [page, setPage] = useUrlPage();

  const { data, isPending, error, refetch } = useQuery(
    listDuplicateReviewsOptions({
      query: { status, offset: (page - 1) * PAGE_SIZE, limit: PAGE_SIZE },
    }),
  );
  const items = data?.items ?? [];
  const totalPages = Math.max(1, Math.ceil((data?.total ?? 0) / PAGE_SIZE));

  const resolve = useMutation({
    ...resolveDuplicateReviewMutation(),
    onSuccess: (res) => {
      notifications.show({ message: t("duplicates.resolved"), color: "teal" });
      if ((res.scrape_task_ids ?? []).length > 0) {
        notifications.show({
          message: t("duplicates.scrapeQueued", { num: res.scrape_task_ids?.length }),
          color: "blue",
        });
      }
      if (res.organize_task_ids.length > 0) {
        notifications.show({
          message: t("organizeQueued", { num: res.organize_task_ids.length }),
          color: "blue",
        });
      }
      if (res.organize_manual) {
        notifications.show({ message: t("organizeManual"), color: "yellow" });
      }
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
    // 409 时后台也可能刷新了待确认项, 成败都重取列表.
    onSettled: () => {
      invalidateTaskGroupQueries(queryClient);
      return queryClient.invalidateQueries({ queryKey: listDuplicateReviewsQueryKey() });
    },
  });

  function decide(item: DuplicateReviewItem, action: DuplicateAction, year?: number) {
    resolve.mutate({ path: { review_id: item.id }, body: { action, year } });
  }

  async function decideWithConfirm(
    item: DuplicateReviewItem,
    action: "replace" | "keep_old" | "different_films",
  ) {
    if (action === "different_films") {
      // 年份可留空: 预填的是后端按库里网上资料推断的值 (被拦文件的时长对上、已在库那份对不上的商品的发行年),
      // 推断不出 (两份都吻合、没有资料) 就留空, 后端返回 409 要求补上; 不用被拦文件旁 NFO 的年份.
      const typed = { value: item.web_year != null ? String(item.web_year) : "" };
      const ok = await confirm({
        message: (
          <Stack gap="sm">
            <Text size="sm">{t("duplicates.confirmDifferentFilms", { number: item.number })}</Text>
            <YearField initial={typed.value} onChange={(value) => (typed.value = value)} />
          </Stack>
        ),
        danger: false,
      });
      if (!ok) return;
      // 只接受留空或 4 位年份 (后端范围 1900-2100).
      if (typed.value !== "" && !/^(19|20)\d{2}$|^2100$/.test(typed.value)) {
        notifications.show({ message: t("duplicates.yearInvalid"), color: "red" });
        return;
      }
      decide(item, action, typed.value === "" ? undefined : Number.parseInt(typed.value, 10));
      return;
    }
    const ok = await confirm({
      message: t(action === "replace" ? "duplicates.confirmReplace" : "duplicates.confirmKeepOld", {
        path: action === "replace" ? item.other_path : item.path,
      }),
    });
    if (ok) decide(item, action);
  }

  return (
    <ReviewTabLayout
      toggle={
        <EnumToggle
          options={STATUSES}
          value={status}
          getLabel={(s) => t(STATUS_I18N_KEY[s])}
          onChange={(next) => {
            setStatus(next);
          }}
        />
      }
      count={data?.total}
      toolbar={status === "pending" ? <RejudgeButton kind="duplicate" /> : undefined}
      loading={isPending}
      error={error}
      onRetry={() => void refetch()}
      empty={items.length === 0}
      emptyMessage={t(status === "pending" ? "duplicates.empty" : "duplicates.emptyResolved")}
      page={page}
      totalPages={totalPages}
      onPageChange={setPage}
    >
      <Stack gap="md">
        {items.map((item) => (
          <Card key={item.id} withBorder padding="sm">
            <Stack gap="sm">
              <Group justify="space-between" align="flex-start" wrap="nowrap">
                <div style={{ minWidth: 0 }}>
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
                  {item.title != null && (
                    <Text size="xs" c="dimmed" lineClamp={2}>
                      {item.title}
                    </Text>
                  )}
                </div>
                {item.status === "pending" ? (
                  <Stack gap={6} align="flex-end">
                    <ActionGroup label={t("duplicates.actions.groupCopies")}>
                      <Button
                        size="compact-xs"
                        variant="light"
                        disabled={resolve.isPending}
                        onClick={() => void decideWithConfirm(item, "replace")}
                      >
                        {t("duplicates.actions.replace")}
                      </Button>
                      <Button
                        size="compact-xs"
                        variant="light"
                        disabled={resolve.isPending}
                        onClick={() => void decideWithConfirm(item, "keep_old")}
                      >
                        {t("duplicates.actions.keepOld")}
                      </Button>
                      <Button
                        size="compact-xs"
                        variant="light"
                        disabled={resolve.isPending}
                        onClick={() => decide(item, "keep_both")}
                      >
                        {t("duplicates.actions.keepBoth")}
                      </Button>
                    </ActionGroup>
                    <ActionGroup label={t("duplicates.actions.groupMistake")}>
                      <Button
                        size="compact-xs"
                        variant="light"
                        disabled={resolve.isPending}
                        onClick={() => void decideWithConfirm(item, "keep_old")}
                      >
                        {t("duplicates.actions.onlyExisting")}
                      </Button>
                      <Button
                        size="compact-xs"
                        variant="light"
                        disabled={resolve.isPending}
                        onClick={() => void decideWithConfirm(item, "replace")}
                      >
                        {t("duplicates.actions.onlyNew")}
                      </Button>
                    </ActionGroup>
                    <ActionGroup label={t("duplicates.actions.groupDifferent")}>
                      <Button
                        size="compact-xs"
                        variant="light"
                        disabled={resolve.isPending}
                        onClick={() => void decideWithConfirm(item, "different_films")}
                      >
                        {t("duplicates.actions.differentFilms")}
                      </Button>
                    </ActionGroup>
                  </Stack>
                ) : (
                  item.resolution != null && (
                    <Stack gap={2} align="flex-start">
                      <Badge size="sm" variant="light">
                        {t(RESOLUTION_I18N_KEY[item.resolution])}
                      </Badge>
                      {item.resolution === "source_changed" && (
                        <RejudgeNote kind="duplicate" rowId={item.id} />
                      )}
                    </Stack>
                  )
                )}
              </Group>
              {item.looks_same && (
                <Alert color={toneColor("warning")} variant="light" py={6}>
                  {t("duplicates.looksSame")}
                </Alert>
              )}
              {item.keep_both_names != null && (
                <Text size="xs" c="dimmed" style={{ wordBreak: "break-all" }}>
                  {t("duplicates.keepBothNames", {
                    original: item.keep_both_names.original,
                    second: item.keep_both_names.second,
                  })}
                </Text>
              )}
              {item.looks_different && (
                <Alert color={toneColor("warning")} variant="light" py={6}>
                  {t("duplicates.looksDifferent")}
                  {item.web_runtimes.length > 0 && (
                    <Text size="xs" mt={4}>
                      {t("duplicates.basisWebRuntimes", { value: item.web_runtimes.join(" / ") })}
                    </Text>
                  )}
                  {item.product_differences.length > 0 && (
                    <Text size="xs" mt={4}>
                      {t("duplicates.basisProducts", {
                        value: item.product_differences.join(", "),
                      })}
                    </Text>
                  )}
                </Alert>
              )}
              <Group grow align="stretch" gap="sm" wrap="wrap">
                <FileCard item={item} side="file" />
                <FileCard item={item} side="other" />
              </Group>
            </Stack>
          </Card>
        ))}
      </Stack>
    </ReviewTabLayout>
  );
}

function ActionGroup({ label, children }: { label: string; children: ReactNode }) {
  return (
    <Group gap={4} wrap="wrap" justify="flex-end">
      <Text size="xs" c="dimmed">
        {label}
      </Text>
      {children}
    </Group>
  );
}

/** 一侧文件的详情卡; 文件行已不在库里时只显示路径快照. */
function FileCard({ item, side }: { item: DuplicateReviewItem; side: FileSide }) {
  const { t } = useTranslation("nfoReviews");
  const info = side === "file" ? item.file : item.other;
  const peer = side === "file" ? item.other : item.file;
  const path = side === "file" ? item.path : item.other_path;
  const title = side === "file" ? t("duplicates.file.new") : t("duplicates.file.existing");

  const higherResolution =
    info != null && peer != null && isHigher(pixelCount(info), pixelCount(peer));
  const differs = (name: ContentDifference) => (item.differences ?? []).includes(name);
  const larger = info != null && peer != null && isHigher(info.size, peer.size);

  return (
    <Card withBorder padding="xs" miw={260} style={{ flex: "1 1 260px" }}>
      <Stack gap={4}>
        <Group gap={6}>
          <Text size="sm" fw={600}>
            {title}
          </Text>
          {higherResolution && (
            <Badge size="xs" color="teal" variant="light">
              {t("duplicates.badge.higherResolution")}
            </Badge>
          )}
          {larger && (
            <Badge size="xs" color="blue" variant="light">
              {t("duplicates.badge.larger")}
            </Badge>
          )}
        </Group>
        <Text size="xs" style={{ wordBreak: "break-all" }}>
          {info?.path ?? path}
        </Text>
        {info == null ? (
          <Text size="xs" c="dimmed">
            {t("duplicates.gone")}
          </Text>
        ) : (
          <Stack gap={2}>
            <Field label={t("duplicates.field.library")} value={info.library_name ?? DASH} />
            <Field label={t("duplicates.field.size")} value={formatFileSize(info.size)} />
            <Field label={t("duplicates.field.resolution")} value={formatResolution(info)} />
            <Field
              label={t("duplicates.field.duration")}
              value={formatRuntime(info.duration)}
              mismatch={differs("duration") || differs("web_runtime")}
            />
            <Field
              label={t("duplicates.field.subtitle")}
              value={info.has_subtitle ? t("duplicates.yes") : t("duplicates.no")}
            />
            <Field
              label={t("duplicates.field.version")}
              value={`${t(VERSION_I18N_KEY[info.version])} (${t(VERSION_SOURCE_I18N_KEY[info.version_source])})`}
            />
            <Field
              label={t("duplicates.field.cd")}
              value={info.cd != null ? `CD${info.cd}` : DASH}
            />
            <Field label={t("duplicates.field.nfoTitle")} value={info.nfo?.title ?? DASH} />
            <Field
              label={t("duplicates.field.year")}
              value={info.nfo?.year != null ? String(info.nfo.year) : DASH}
            />
            <Field
              label={t("duplicates.field.actors")}
              value={info.nfo?.actors?.join(", ") || DASH}
            />
            <Field
              label={t("duplicates.field.studio")}
              value={[info.nfo?.studio, info.nfo?.publisher].filter(Boolean).join(" / ") || DASH}
            />
          </Stack>
        )}
      </Stack>
    </Card>
  );
}

function Field({
  label,
  value,
  mismatch = false,
}: {
  label: string;
  value: string;
  mismatch?: boolean;
}) {
  return (
    <Group gap={6} wrap="nowrap" align="baseline">
      <Text size="xs" c="dimmed" w={56} style={{ flexShrink: 0 }}>
        {label}
      </Text>
      <Text size="xs" c={mismatch ? "red" : undefined} fw={mismatch ? 600 : undefined}>
        {value}
      </Text>
    </Group>
  );
}
