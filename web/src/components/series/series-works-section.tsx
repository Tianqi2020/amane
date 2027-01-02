import {
  Box,
  Button,
  Card,
  Group,
  HoverCard,
  Loader,
  Menu,
  SimpleGrid,
  Stack,
  Switch,
  Text,
  Title,
  Tooltip,
  UnstyledButton,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import {
  IconBell,
  IconBellCheck,
  IconCheck,
  IconCopy,
  IconDownload,
  IconRefresh,
  IconTag,
} from "@tabler/icons-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useMemo, type ReactNode, useState } from "react";
import type { ParseKeys, TFunction } from "i18next";
import { useTranslation } from "react-i18next";
import {
  batchSubmitTasksMutation,
  getSeriesActorHintsOptions,
  getSeriesCatalogBySeriesOptions,
  getSeriesCatalogOptions,
  markSeriesWorksSeenMutation,
  setSeriesCatalogFormatsMutation,
  setSeriesCatalogSourcesMutation,
  setSeriesCatalogsSubscriptionMutation,
  setSeriesSubscriptionMutation,
  setSeriesWorkKindMutation,
  submitTaskMutation,
} from "@/client/@tanstack/react-query.gen";
import type {
  SeriesCatalogCounts,
  SeriesWorkActorHints,
  SeriesWorkItem,
  SeriesWorkKind,
  SeriesWorkStatus,
  WorkFormat,
  WorkSource,
} from "@/client/types.gen";
import { QueryError } from "@/components/common/query-error";
import { EnumToggle } from "@/components/common/enum-toggle";
import { type DownloadBadgeProps, useDownloadMark } from "@/components/downloads/download-badge";
import { DownloadButton } from "@/components/downloads/download-button";
import { workDownloadUi } from "@/components/downloads/download-state";
import { useDownloadActions } from "@/components/downloads/use-download-actions";
import { SortMenu } from "@/components/common/sort-menu";
import { FanartLightbox } from "@/components/media/fanart-lightbox";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";
import { extractErrorMessage } from "@/lib/api-error";
import { exhaustiveRecord } from "@/lib/exhaustive";
import { seriesWorkRelease } from "@/lib/format-release";
import { useUIStore } from "@/stores/ui";
import { SeriesCounts } from "./series-counts";
import { invalidateSeriesQueries } from "./series-queries";
import { coverSrc, SeriesWorkCover, viewableImages } from "./series-work-cover";
import { toneColor } from "@/lib/ui-colors";

const STATUS_I18N_KEY = exhaustiveRecord<SeriesWorkStatus>()({
  owned: "status.owned",
  metadata_only: "status.metadata_only",
  missing: "status.missing",
} as const satisfies Record<SeriesWorkStatus, ParseKeys<"seriesGaps">>);

const KINDS = [
  "original",
  "split",
  "compilation",
  "reissue",
  "edition",
] as const satisfies readonly SeriesWorkKind[];

/**
 * (fork) 非正片按类别分别开关: 分割版 / 合集 / 重发按种类, 「版本」再按发行形态 (限定版、蓝光版、DOD 版…) 细分.
 * 类别名同时是 ui store `seriesHiddenLimited` 里存的值 (总开关打开后被逐类关掉的类别).
 */
const EDITION_FORMS = [
  "limited",
  "ec",
  "bonus",
  "bluray",
  "dod",
  "rental",
  "vertical",
  "other",
] as const;
const LIMITED_CATEGORIES = [
  "split",
  "compilation",
  "reissue",
  ...EDITION_FORMS,
  "edition",
] as const;
type LimitedCategory = (typeof LIMITED_CATEGORIES)[number];

function isEditionForm(form: string | null | undefined): form is (typeof EDITION_FORMS)[number] {
  return EDITION_FORMS.some((item) => item === form);
}

function limitedCategory(work: SeriesWorkItem): LimitedCategory {
  if (work.kind === "split" || work.kind === "compilation" || work.kind === "reissue")
    return work.kind;
  return isEditionForm(work.edition_form) ? work.edition_form : "edition";
}

const LIMITED_LABEL_KEYS = {
  split: "kind.split",
  compilation: "kind.compilation",
  reissue: "kind.reissue",
  edition: "kind.edition",
  limited: "edition.limited",
  ec: "edition.ec",
  bonus: "edition.bonus",
  bluray: "edition.bluray",
  dod: "edition.dod",
  rental: "edition.rental",
  vertical: "edition.vertical",
  other: "edition.other",
} as const satisfies Record<LimitedCategory, ParseKeys<"seriesGaps">>;

/**
 * (fork) 画面形态: 2D 与 VR 同级, 都是正片, 不归「非正片」开关. 清单里两种都有时才出按钮;
 * 显示哪些记在清单上 (`PUT /series-catalogs/{id}/formats`), 没选过时后端按正片部数多的一种给出.
 */
const WORK_FORMATS = ["2d", "vr"] as const satisfies readonly WorkFormat[];

const FORMAT_LABEL_KEYS = exhaustiveRecord<WorkFormat>()({
  "2d": "format.2d",
  vr: "format.vr",
} as const satisfies Record<WorkFormat, ParseKeys<"seriesGaps">>);

/**
 * (fork) 来源网站: 作品出现在哪个网站的系列一览. 同一作品可两站都列出, 显示的网站里有一个列出就显示;
 * 记忆与默认同画面形态 (`PUT /series-catalogs/{id}/sources`).
 */
const WORK_SOURCES = ["dmm", "mgstage"] as const satisfies readonly WorkSource[];

const SOURCE_LABEL_KEYS = exhaustiveRecord<WorkSource>()({
  dmm: "source.dmm",
  mgstage: "source.mgstage",
} as const satisfies Record<WorkSource, ParseKeys<"seriesGaps">>);

/**
 * (fork) 清单上的一个多选维度 (画面形态 / 来源网站): 清单里只有一种时不出按钮; 至少留一种,
 * 点掉最后一个不生效; 记住过选择时给「恢复默认」, 交 ``null`` 回到每次现算.
 */
function FacetToggle<E extends string>({
  testId,
  label,
  options,
  counts,
  getLabel,
  shown,
  chosen,
  pending,
  resetLabel,
  resetHint,
  onChange,
}: {
  testId: string;
  label: string;
  options: readonly E[];
  counts: Partial<Record<E, number>>;
  getLabel: (option: E) => string;
  shown: readonly E[];
  chosen: boolean;
  pending: boolean;
  resetLabel: string;
  resetHint: string;
  onChange: (value: E[] | null) => void;
}) {
  if (options.length < 2) return null;
  return (
    <Group gap={4} align="center" data-testid={testId}>
      <EnumToggle
        multiple
        ariaLabel={label}
        options={options}
        getLabel={(option) => `${getLabel(option)} ${counts[option] ?? 0}`}
        value={shown}
        onChange={(value) => {
          if (value.length > 0) onChange(value);
        }}
      />
      {chosen && !pending && (
        <Tooltip label={resetHint}>
          <Button
            size="compact-xs"
            variant="subtle"
            color={toneColor("neutral")}
            onClick={() => onChange(null)}
          >
            {resetLabel}
          </Button>
        </Tooltip>
      )}
    </Group>
  );
}

/** (fork) 作品排序: 发售日 (没有日期的排最后) 或番号 (数字按数值比), 同值再按番号. */
const WORKS_SORT_KEYS = ["release", "number"] as const;
type WorksSortKey = (typeof WORKS_SORT_KEYS)[number];

const WORKS_SORT_LABEL_KEYS = {
  release: "section.sort.release",
  number: "section.sort.number",
} as const satisfies Record<WorksSortKey, ParseKeys<"seriesGaps">>;

function isWorksSortKey(value: string): value is WorksSortKey {
  return WORKS_SORT_KEYS.some((key) => key === value);
}

function compareNumbers(a: SeriesWorkItem, b: SeriesWorkItem): number {
  return a.number.localeCompare(b.number, undefined, {
    numeric: true,
    sensitivity: "base",
  });
}

function sortWorks(
  works: SeriesWorkItem[],
  sortBy: WorksSortKey,
  order: "asc" | "desc",
): SeriesWorkItem[] {
  const sign = order === "asc" ? 1 : -1;
  return works.toSorted((a, b) => {
    if (sortBy === "release") {
      // (fork) 清单日期与官方发售日差得远的作品, 后端给的排序日期是官方的
      const first = a.sort_date ?? a.release;
      const second = b.sort_date ?? b.release;
      if (!first || !second) return Number(!first) - Number(!second);
      const byRelease = first.localeCompare(second);
      if (byRelease !== 0) return sign * byRelease;
    }
    return sign * compareNumbers(a, b);
  });
}

/** 缺片且来源仍给出的作品才允许刮削; 来源已无的与限定版不计入「缺的全部」. */
function isScrapable(work: SeriesWorkItem): boolean {
  return work.status === "missing" && work.in_source && !work.limited;
}

/** 非正片的角标文字: 「分割版 · 原片 DVDMS-098」「合集」「重发 · 原片 …」「版本」. */
/** 清单只有非正片、全部显示时, 标题栏的计数按实际显示的作品算 (来源已无的「没有」与后端一样不计). */
function shownCounts(base: SeriesCatalogCounts, works: SeriesWorkItem[]): SeriesCatalogCounts {
  const count = (status: SeriesWorkItem["status"]) =>
    works.filter((work) => work.status === status && (status !== "missing" || work.in_source))
      .length;
  return {
    ...base,
    owned: count("owned"),
    metadata_only: count("metadata_only"),
    missing: count("missing"),
  };
}

function kindBadgeText(work: SeriesWorkItem, t: TFunction<"seriesGaps">): string {
  const name = t(`kind.${work.kind}`);
  return work.kind_of ? t("kindOf", { kind: name, number: work.kind_of }) : name;
}

/** 版本与种类的标记; 正片没有. */
function editionMark(work: SeriesWorkItem, readOnly: boolean, t: TFunction<"seriesGaps">) {
  if (work.kind !== "original") {
    return {
      label: kindBadgeText(work, t),
      title: readOnly ? undefined : (work.kind_reason ?? undefined),
    };
  }
  if (!work.limited) return null;
  return {
    label: work.edition_form
      ? t(`edition.${work.edition_form}`, { defaultValue: t("limited") })
      : t("limited"),
  };
}

/** 按番号在清单里找作品 (悬浮窗里的版本作品卡用); 先精确匹配, 再忽略大小写. */
function findWork(works: Map<string, SeriesWorkItem>, number: string): SeriesWorkItem | undefined {
  return works.get(number) ?? works.get(number.toUpperCase());
}

/** 悬浮窗里最多显示的版本数 (清单里最多的作品也只有 5 个). */
const EDITIONS_HOVER_MAX = 5;
const EDITION_CARD_WIDTH = 200;

/** 「含 N 个其它版本」独立一行; 鼠标移上去 (触屏点一下) 浮出各版本的作品卡. 悬浮卡只读, 不再嵌套悬浮. */
function OtherEditionsLine({
  work,
  worksByNumber,
  actorHints,
}: {
  work: SeriesWorkItem;
  worksByNumber: Map<string, SeriesWorkItem>;
  actorHints: ActorHints;
}) {
  const { t } = useTranslation("seriesGaps");
  const editions = work.other_editions.slice(0, EDITIONS_HOVER_MAX);
  const cols = editions.length > 1 ? 2 : 1;
  return (
    <HoverCard
      position="top"
      withinPortal
      shadow="md"
      openDelay={150}
      closeDelay={100}
      width={cols * EDITION_CARD_WIDTH + (cols - 1) * 8 + 24}
      events={{ hover: true, focus: true, touch: true }}
    >
      <HoverCard.Target>
        <UnstyledButton
          type="button"
          data-testid="other-editions-line"
          style={{ alignSelf: "flex-start" }}
        >
          <Group gap={4} wrap="nowrap">
            <IconCopy size={12} color="var(--mantine-color-dimmed)" />
            <Text
              size="xs"
              c="dimmed"
              style={{
                textDecoration: "underline dotted",
                textUnderlineOffset: 3,
              }}
            >
              {t("otherEditions", { count: work.other_editions.length })}
            </Text>
          </Group>
        </UnstyledButton>
      </HoverCard.Target>
      <HoverCard.Dropdown
        p="xs"
        style={{ maxHeight: "calc(var(--amane-vh) * 0.8)", overflowY: "auto" }}
      >
        <SimpleGrid cols={cols} spacing={8}>
          {editions.map((edition) => {
            const full = findWork(worksByNumber, edition.number);
            return full ? (
              <WorkCardView key={edition.number} work={full} readOnly actorHints={actorHints} />
            ) : (
              <Stack key={edition.number} gap={2} p="xs">
                <Text size="sm" fw={600} ff="monospace">
                  {edition.number}
                </Text>
                {edition.title && (
                  <Text size="xs" lineClamp={2}>
                    {edition.title}
                  </Text>
                )}
                <Text size="xs" c="dimmed">
                  {isEditionForm(edition.form)
                    ? t(LIMITED_LABEL_KEYS[edition.form])
                    : t("edition.other")}
                </Text>
              </Stack>
            );
          })}
        </SimpleGrid>
        {work.other_editions.length > editions.length && (
          <Text size="xs" c="dimmed" mt={6} data-testid="other-editions-more">
            {t("otherEditionsMore", {
              count: work.other_editions.length - editions.length,
            })}
          </Text>
        )}
      </HoverCard.Dropdown>
    </HoverCard>
  );
}

/** (fork) 番号 -> 按演员库推测的演员 (`GET /series-catalogs/by-catalog/{id}/actor-hints`). */
type ActorHints = ReadonlyMap<string, SeriesWorkActorHints>;
const NO_HINTS: ActorHints = new Map();

/** 推测的演员: 斜体并写明出处, 与一览给的演员区分开; 提示框列出每位演员是哪些站列的. */
function ActorHintLine({ hint, readOnly }: { hint: SeriesWorkActorHints; readOnly: boolean }) {
  const { t } = useTranslation("seriesGaps");
  const names = hint.actors.map((actor) => actor.name).join(" / ");
  const sites = [...new Set(hint.actors.flatMap((actor) => actor.sites))].join(" / ");
  return (
    <Tooltip
      multiline
      maw={320}
      disabled={readOnly}
      label={
        <>
          <Text size="xs">
            {t(hint.agreed ? "actorHints.agreedHint" : "actorHints.singleHint")}
          </Text>
          {hint.actors.map((actor) => (
            <Text key={actor.name} size="xs">
              {t("actorHints.listedBy", { name: actor.name, sites: actor.sites.join(" / ") })}
            </Text>
          ))}
        </>
      }
    >
      <Text size="xs" c="dimmed" fs="italic" lineClamp={1} data-testid="work-actor-hints">
        {hint.agreed ? t("actorHints.agreed", { names }) : t("actorHints.single", { names, sites })}
      </Text>
    </Tooltip>
  );
}

/**
 * 作品卡的纯展示部分. ``readOnly`` (悬浮窗里的版本作品卡): 没有改种类菜单、刮削按钮, 封面不能点,
 * 也没有「含其它版本」那一行.
 */
function WorkCardView({
  work,
  readOnly = false,
  worksByNumber,
  actorHints,
  kindMenu,
  footer,
  download,
  onOpenImages,
  onImageRatio,
}: {
  work: SeriesWorkItem;
  readOnly?: boolean;
  worksByNumber?: Map<string, SeriesWorkItem>;
  actorHints: ActorHints;
  kindMenu?: ReactNode;
  footer?: ReactNode;
  /** 下载状态 (待下载 / 有链接 / 没找到 / 重下), 标在封面上. */
  download?: DownloadBadgeProps | null;
  /** (fork) 见 ``SeriesWorkCover`` 的 ``onOpen`` / ``onImageRatio``. */
  onOpenImages?: () => void;
  onImageRatio?: (src: string, ratio: number) => void;
}) {
  const { t } = useTranslation("seriesGaps");
  const downloadMark = useDownloadMark(download);
  const release = seriesWorkRelease(work);
  const hint = actorHints.get(work.number);
  return (
    <Card padding={0} radius="md" withBorder h="100%" style={{ overflow: "hidden" }}>
      <SeriesWorkCover
        work={work}
        readOnly={readOnly}
        onOpen={onOpenImages}
        onImageRatio={onImageRatio}
        marks={{
          ...downloadMark,
          discarded: work.discarded && { label: t("discarded") },
          [work.status]: !work.discarded && { label: t(STATUS_I18N_KEY[work.status]) },
          edition: editionMark(work, readOnly, t),
          new: work.is_new && { label: t("new") },
          mgstage: !work.unlisted &&
            !work.sources.includes("dmm") && { label: t(SOURCE_LABEL_KEYS.mgstage) },
        }}
      />
      <Stack gap={4} p="xs" flex={1}>
        <Group gap="xs" justify="space-between" wrap="nowrap" data-testid="work-number-row">
          <Text size="sm" fw={600} ff="monospace">
            {work.number}
          </Text>
          <Group gap="xs" wrap="nowrap">
            {release && (
              <Text size="xs" c="dimmed">
                {release.delivery ? t("deliveryStart", { date: release.date }) : release.date}
              </Text>
            )}
            {kindMenu}
          </Group>
        </Group>
        {!readOnly && work.other_editions.length > 0 && worksByNumber && (
          <OtherEditionsLine work={work} worksByNumber={worksByNumber} actorHints={actorHints} />
        )}
        {work.title && (
          <Text size="xs" lineClamp={2}>
            {work.title}
          </Text>
        )}
        {work.actors.length > 0 && (
          <Text size="xs" c="dimmed" lineClamp={1}>
            {work.actors.join(" / ")}
          </Text>
        )}
        {work.actors.length === 0 && hint && <ActorHintLine hint={hint} readOnly={readOnly} />}
        {/* (fork) 一览漏列、按影片自己的系列列出的, 与「来源已无」分开标 */}
        {!work.in_source && (
          <Text size="xs" c={work.unlisted ? "dimmed" : toneColor("warning")}>
            {t(work.unlisted ? "unlisted" : "notInSource")}
          </Text>
        )}
        {footer && (
          // 标题、演员等行可有可无: 按钮行贴卡片底部, 同一行的卡片按钮对齐
          <Box mt="auto" data-testid="work-card-footer">
            {footer}
          </Box>
        )}
      </Stack>
    </Card>
  );
}

export function WorkCard({
  work,
  worksByNumber,
  actorHints = NO_HINTS,
  onScrape,
  scraping,
  onSetKind,
  kindPending,
  onOpenImages,
  onImageRatio,
}: {
  work: SeriesWorkItem;
  worksByNumber: Map<string, SeriesWorkItem>;
  actorHints?: ActorHints;
  onScrape: (number: string) => void;
  scraping: boolean;
  onSetKind: (work: SeriesWorkItem, kind: SeriesWorkKind | null) => void;
  kindPending: boolean;
  onOpenImages?: () => void;
  onImageRatio?: (src: string, ratio: number) => void;
}) {
  const { t } = useTranslation("seriesGaps");
  const downloads = useDownloadActions("series");
  const ui = workDownloadUi(work, worksByNumber);
  return (
    <WorkCardView
      work={work}
      worksByNumber={worksByNumber}
      actorHints={actorHints}
      onOpenImages={onOpenImages}
      onImageRatio={onImageRatio}
      download={
        ui.badge && {
          kind: ui.badge,
          number: ui.target,
          hasLinks: (work.download?.link_count ?? 0) > 0,
        }
      }
      kindMenu={
        // 一览里没有的影片不在清单里, 没有种类可改
        work.unlisted ? undefined : (
          <Menu position="bottom-end" withinPortal>
            <Menu.Target>
              <HintedActionIcon
                variant="subtle"
                size="sm"
                color={toneColor("neutral")}
                loading={kindPending}
                label={t("kindMenu.title")}
              >
                <IconTag size={14} />
              </HintedActionIcon>
            </Menu.Target>
            <Menu.Dropdown>
              <Menu.Label>{t("kindMenu.title")}</Menu.Label>
              {KINDS.map((kind) => (
                <Menu.Item
                  key={kind}
                  fw={work.kind === kind ? 700 : undefined}
                  onClick={() => onSetKind(work, kind)}
                >
                  {t(`kind.${kind}`)}
                </Menu.Item>
              ))}
              {work.kind_source === "manual" && (
                <Menu.Item onClick={() => onSetKind(work, null)}>{t("kindMenu.reset")}</Menu.Item>
              )}
            </Menu.Dropdown>
          </Menu>
        )
      }
      footer={
        (isScrapable(work) || ui.action !== "none") && (
          <Group gap={6}>
            {isScrapable(work) && (
              <Button
                size="compact-xs"
                variant="light"
                leftSection={<IconDownload size={12} />}
                loading={scraping}
                onClick={() => onScrape(work.number)}
              >
                {t("section.scrape")}
              </Button>
            )}
            {ui.action !== "none" && (
              <DownloadButton
                action={ui.action}
                loading={downloads.adding || downloads.canceling}
                onClick={() =>
                  ui.action === "cancel"
                    ? downloads.cancel([ui.target])
                    : downloads.add([ui.target])
                }
              />
            )}
          </Group>
        )
      }
    />
  );
}

/**
 * 「全部作品」区: 来源清单对照本地片库, 缺片可直接刮削成资料.
 * 按本地系列 (`seriesId`) 或直接按清单 (`catalogId`, 没有本地系列关联的清单也能进) 取清单.
 */
export function SeriesWorksSection(props: { seriesId: number } | { catalogId: number }) {
  const { t } = useTranslation(["seriesGaps", "common"]);
  const queryClient = useQueryClient();
  const seriesId = "seriesId" in props ? props.seriesId : null;
  const catalogIdProp = "catalogId" in props ? props.catalogId : null;
  const bySeries = useQuery({
    ...getSeriesCatalogBySeriesOptions({ path: { series_id: seriesId ?? 0 } }),
    enabled: seriesId !== null,
  });
  const byCatalog = useQuery({
    ...getSeriesCatalogOptions({ path: { catalog_id: catalogIdProp ?? 0 } }),
    enabled: catalogIdProp !== null,
  });
  const catalogQuery = seriesId !== null ? bySeries : byCatalog;
  const { data, isLoading } = catalogQuery;
  const catalog = data?.catalog ?? null;
  const showLimited = useUIStore((state) => state.seriesShowLimited);
  const setShowLimited = useUIStore((state) => state.setSeriesShowLimited);
  const hiddenLimited = useUIStore((state) => state.seriesHiddenLimited);
  const setHiddenLimited = useUIStore((state) => state.setSeriesHiddenLimited);
  const worksSort = useUIStore((state) => state.seriesWorksSort);
  const setWorksSort = useUIStore((state) => state.setSeriesWorksSort);
  const sortBy: WorksSortKey = isWorksSortKey(worksSort.sort_by) ? worksSort.sort_by : "release";

  const onError = (err: unknown) =>
    notifications.show({
      message: extractErrorMessage(err, t("common:toast.operationFailed")),
      color: toneColor("danger"),
    });

  const refresh = useMutation({
    ...submitTaskMutation(),
    onSuccess: () =>
      notifications.show({ message: t("refreshQueued"), color: toneColor("progress") }),
    onError,
  });
  const markSeen = useMutation({
    ...markSeriesWorksSeenMutation(),
    onSuccess: () => {
      invalidateSeriesQueries(queryClient);
      notifications.show({ message: t("markSeenDone"), color: toneColor("success") });
    },
    onError,
  });
  const subscribeByCatalog = useMutation({
    ...setSeriesCatalogsSubscriptionMutation(),
    onSuccess: (_res, vars) => {
      invalidateSeriesQueries(queryClient);
      notifications.show({
        message: vars.body.subscribed
          ? t("subscriptions.subscribedDone")
          : t("subscriptions.unsubscribedDone"),
        color: toneColor("success"),
      });
    },
    onError,
  });
  const subscription = useMutation({
    ...setSeriesSubscriptionMutation(),
    onSuccess: (res, vars) => {
      invalidateSeriesQueries(queryClient);
      notifications.show({
        message:
          res.task_id != null
            ? t("section.subscribeSearching")
            : vars.body.subscribed
              ? t("subscriptions.subscribedDone")
              : t("subscriptions.unsubscribedDone"),
        color: toneColor("success"),
      });
    },
    onError,
  });
  const setKind = useMutation({
    ...setSeriesWorkKindMutation(),
    onSuccess: () => {
      invalidateSeriesQueries(queryClient);
      notifications.show({ message: t("kindMenu.done"), color: toneColor("success") });
    },
    onError,
  });
  const setFormats = useMutation({
    ...setSeriesCatalogFormatsMutation(),
    onSuccess: () => invalidateSeriesQueries(queryClient),
    onError,
  });
  const setSources = useMutation({
    ...setSeriesCatalogSourcesMutation(),
    onSuccess: () => invalidateSeriesQueries(queryClient),
    onError,
  });
  const scrape = useMutation({
    ...batchSubmitTasksMutation(),
    onSuccess: (res) =>
      notifications.show({
        message: t("section.scrapeQueued", { count: res.submitted }),
        color: toneColor("progress"),
      }),
    onError,
  });

  function scrapeNumbers(numbers: string[]) {
    scrape.mutate({
      body: {
        submissions: numbers.map((number) => ({
          type: "scrape" as const,
          number,
        })),
      },
    });
  }

  const catalogWorks = catalog?.works;
  // 没显示的画面形态 / 来源网站整个不出现 (计数与「刮削缺的全部」后端已按显示的算); 提交中先按提交的值显示.
  const formatOptions = WORK_FORMATS.filter((format) => (catalog?.formats.counts[format] ?? 0) > 0);
  const pendingFormats = setFormats.isPending ? setFormats.variables.body.formats : null;
  const shownFormats: readonly WorkFormat[] =
    pendingFormats ?? catalog?.formats.shown ?? WORK_FORMATS;
  const sourceOptions = WORK_SOURCES.filter((source) => (catalog?.sources.counts[source] ?? 0) > 0);
  const pendingSources = setSources.isPending ? setSources.variables.body.sources : null;
  const shownSources: readonly WorkSource[] =
    pendingSources ?? catalog?.sources.shown ?? WORK_SOURCES;
  // (fork) 已弃置的作品可单独筛出来 (和没下载的分开)
  const [onlyDiscarded, setOnlyDiscarded] = useState(false);
  const discardedCount = (catalogWorks ?? []).filter((work) => work.discarded).length;
  const allWorks = (catalogWorks ?? []).filter(
    (work) =>
      (!onlyDiscarded || discardedCount === 0 || work.discarded) &&
      shownFormats.includes(work.format) &&
      (work.unlisted || work.sources.some((source) => shownSources.includes(source))),
  );
  const worksByNumber = useMemo(
    () => new Map((catalogWorks ?? []).map((work) => [work.number, work])),
    [catalogWorks],
  );
  // (fork) 推测演员要扫一遍演员库, 单独取, 不拖慢清单; 查不到或出错时卡片只是不出这一行.
  const { data: hintData } = useQuery({
    ...getSeriesActorHintsOptions({ path: { catalog_id: catalog?.id ?? 0 } }),
    enabled: (catalogWorks ?? []).some((work) => work.actors.length === 0),
  });
  const actorHints = useMemo<ActorHints>(
    () => new Map((hintData?.items ?? []).map((item) => [item.number, item])),
    [hintData],
  );
  // 清单里没有正片时 (例如全是 AI 重制) 直接显示全部, 不出现空页.
  const onlyLimited = catalog != null && catalog.counts.total === 0 && catalog.counts.limited > 0;
  const works = sortWorks(
    onlyLimited
      ? allWorks
      : allWorks.filter(
          (work) =>
            !work.limited || (showLimited && !hiddenLimited.includes(limitedCategory(work))),
        ),
    sortBy,
    worksSort.order,
  );
  const limitedCounts = LIMITED_CATEGORIES.map((category) => ({
    category,
    count: allWorks.filter((work) => work.limited && limitedCategory(work) === category).length,
  })).filter((entry) => entry.count > 0);
  const scrapable = allWorks.filter(isScrapable);
  // (fork) 查看器里换作品的顺序与页面一致 (当前筛选与排序下的 ``works``), 没有图的跳过.
  const [viewing, setViewing] = useState<string | null>(null);
  const [imageRatios, setImageRatios] = useState<ReadonlyMap<string, number>>(() => new Map());
  const recordRatio = (src: string, ratio: number) =>
    setImageRatios((prev) => (prev.get(src) === ratio ? prev : new Map(prev).set(src, ratio)));
  const viewerItems =
    viewing === null
      ? []
      : works.flatMap((work) => {
          const images = viewableImages(work, imageRatios);
          return images.length > 0 ? [{ number: work.number, images }] : [];
        });

  // (fork) 查看器里相邻的作品可能还没滚到、卡片没加载过: 先量一下它封面的宽高, 换过去时首图与卡片一致.
  const viewingAt = viewerItems.findIndex((item) => item.number === viewing);
  const nearby = [-1, 0, 1].flatMap((step) => {
    const item = viewerItems[(viewingAt + step + viewerItems.length) % viewerItems.length];
    const work = works.find((w) => w.number === item?.number);
    const cover = work ? coverSrc(work) : null;
    return viewing !== null && cover?.startsWith("/") && !imageRatios.has(cover) ? [cover] : [];
  });
  const unmeasured = [...new Set(nearby)].join("\n");
  useEffect(() => {
    for (const src of unmeasured ? unmeasured.split("\n") : []) {
      const probe = new window.Image();
      probe.addEventListener("load", () => {
        const { naturalWidth, naturalHeight } = probe;
        const ratio = naturalHeight > 0 ? naturalWidth / naturalHeight : 0;
        setImageRatios((prev) => (prev.has(src) ? prev : new Map(prev).set(src, ratio)));
      });
      probe.src = src;
    }
  }, [unmeasured]);

  return (
    <Stack gap="xs">
      <Group gap="xs" align="center" justify="space-between" wrap="wrap">
        <Group gap="xs" align="center">
          <Title order={3}>{t("section.title")}</Title>
          {discardedCount > 0 && (
            <Switch
              size="xs"
              checked={onlyDiscarded}
              onChange={(event) => setOnlyDiscarded(event.currentTarget.checked)}
              label={t("section.onlyDiscarded", { count: discardedCount })}
            />
          )}
          {catalog && (
            <SeriesCounts
              counts={onlyLimited ? shownCounts(catalog.counts, allWorks) : catalog.counts}
            />
          )}
        </Group>
        <Group gap="xs">
          {catalog && catalog.counts.new > 0 && (
            <Button
              size="xs"
              variant="light"
              color={toneColor("warning")}
              leftSection={<IconCheck size={14} />}
              loading={markSeen.isPending}
              onClick={() => markSeen.mutate({ body: { catalog_ids: [catalog.id] } })}
            >
              {t("markSeen")}
            </Button>
          )}
          {scrapable.length > 0 && (
            <Button
              size="xs"
              variant="light"
              leftSection={<IconDownload size={14} />}
              loading={scrape.isPending}
              onClick={() => scrapeNumbers(scrapable.map((work) => work.number))}
            >
              {t("section.scrapeAll", { count: scrapable.length })}
            </Button>
          )}
          <Button
            size="xs"
            variant={catalog?.subscribed ? "filled" : "light"}
            color={catalog?.subscribed ? toneColor("warning") : undefined}
            autoContrast
            leftSection={catalog?.subscribed ? <IconBellCheck size={14} /> : <IconBell size={14} />}
            loading={subscription.isPending || subscribeByCatalog.isPending}
            onClick={() =>
              seriesId !== null
                ? subscription.mutate({
                    path: { series_id: seriesId },
                    body: { subscribed: !catalog?.subscribed },
                  })
                : catalog &&
                  subscribeByCatalog.mutate({
                    body: {
                      catalog_ids: [catalog.id],
                      subscribed: !catalog.subscribed,
                    },
                  })
            }
          >
            {catalog?.subscribed ? t("section.subscribed") : t("section.subscribe")}
          </Button>
          <Button
            size="xs"
            variant="light"
            leftSection={<IconRefresh size={14} />}
            loading={refresh.isPending}
            onClick={() =>
              refresh.mutate({
                body:
                  seriesId !== null
                    ? { type: "series_refresh", series_id: seriesId }
                    : { type: "series_refresh", catalog_id: catalogIdProp },
              })
            }
          >
            {t("section.refresh")}
          </Button>
        </Group>
      </Group>

      {catalog && (
        <Text size="xs" c={catalog.error ? toneColor("danger") : "dimmed"}>
          {catalog.error
            ? t("section.refreshError", { reason: catalog.error })
            : catalog.refreshed_at
              ? t("refreshedAt", {
                  time: new Date(catalog.refreshed_at).toLocaleString(),
                })
              : t("neverRefreshed")}
        </Text>
      )}

      {onlyLimited && (
        <Text size="xs" c="dimmed">
          {t("section.onlyLimited", { count: catalog.counts.limited })}
        </Text>
      )}
      {catalog && (catalogWorks?.length ?? 0) > 0 && (
        <Group gap="xs" align="center" justify="space-between" wrap="wrap">
          <Group gap="xs" align="center">
            <FacetToggle
              testId="series-format-toggle"
              label={t("format.label")}
              options={formatOptions}
              counts={catalog.formats.counts}
              getLabel={(format) => t(FORMAT_LABEL_KEYS[format])}
              shown={shownFormats}
              chosen={catalog.formats.chosen}
              pending={setFormats.isPending}
              resetLabel={t("format.reset")}
              resetHint={t("format.resetHint")}
              onChange={(formats) =>
                setFormats.mutate({
                  path: { catalog_id: catalog.id },
                  body: { formats },
                })
              }
            />
            <FacetToggle
              testId="series-source-toggle"
              label={t("source.label")}
              options={sourceOptions}
              counts={catalog.sources.counts}
              getLabel={(source) => t(SOURCE_LABEL_KEYS[source])}
              shown={shownSources}
              chosen={catalog.sources.chosen}
              pending={setSources.isPending}
              resetLabel={t("format.reset")}
              resetHint={t("source.resetHint")}
              onChange={(sources) =>
                setSources.mutate({
                  path: { catalog_id: catalog.id },
                  body: { sources },
                })
              }
            />
            {limitedCounts.length > 0 && !onlyLimited && (
              <Group gap="xs" align="center">
                {/* 总开关关着 (默认) 时非正片一律不显示, 分类开关也收起; 打开后各类默认都显示, 可逐类关掉. */}
                <Switch
                  size="xs"
                  checked={showLimited}
                  onChange={(event) => setShowLimited(event.currentTarget.checked)}
                  label={t("section.showLimited", {
                    count: limitedCounts.reduce((sum, entry) => sum + entry.count, 0),
                  })}
                />
                {showLimited && (
                  <EnumToggle
                    multiple
                    options={limitedCounts.map((entry) => entry.category)}
                    getLabel={(category) =>
                      `${t(LIMITED_LABEL_KEYS[category])} ${limitedCounts.find((e) => e.category === category)?.count ?? 0}`
                    }
                    value={limitedCounts
                      .map((entry) => entry.category)
                      .filter((category) => !hiddenLimited.includes(category))}
                    onChange={(value) =>
                      // 清单里没有的类别保留原设置, 不因这个清单缺它就被清掉.
                      setHiddenLimited([
                        ...hiddenLimited.filter(
                          (item) => !limitedCounts.some((e) => e.category === item),
                        ),
                        ...limitedCounts
                          .map((entry) => entry.category)
                          .filter((category) => !value.includes(category)),
                      ])
                    }
                  />
                )}
              </Group>
            )}
          </Group>
          <SortMenu
            options={WORKS_SORT_KEYS.map((key) => ({
              value: key,
              label: t(WORKS_SORT_LABEL_KEYS[key]),
            }))}
            sortBy={sortBy}
            order={worksSort.order}
            defaultSortBy="release"
            defaultOrder="desc"
            onChange={(next, order) => setWorksSort({ sort_by: next, order })}
          />
        </Group>
      )}

      {isLoading && <Loader size="sm" />}
      {catalogQuery.isError && (
        <QueryError error={catalogQuery.error} onRetry={() => void catalogQuery.refetch()} />
      )}
      {!isLoading && !catalogQuery.isError && catalog == null && (
        <Text size="sm" c="dimmed">
          {data?.unresolved_reason
            ? t("section.unresolved", { reason: data.unresolved_reason })
            : t("section.noCatalog")}
        </Text>
      )}
      {catalog && allWorks.length === 0 && (
        <Text size="sm" c="dimmed">
          {t("section.empty")}
        </Text>
      )}
      {works.length > 0 && (
        <SimpleGrid cols={{ base: 2, xs: 3, sm: 4, md: 5, lg: 6 }} spacing="sm">
          {works.map((work) => (
            <WorkCard
              key={work.number}
              work={work}
              worksByNumber={worksByNumber}
              actorHints={actorHints}
              scraping={scrape.isPending}
              onScrape={(number) => scrapeNumbers([number])}
              onSetKind={(target, kind) =>
                setKind.mutate({
                  path: { work_id: target.id },
                  body: {
                    kind,
                    original: kind === null ? null : target.kind_of,
                  },
                })
              }
              kindPending={setKind.isPending && setKind.variables?.path.work_id === work.id}
              onOpenImages={() => setViewing(work.number)}
              onImageRatio={recordRatio}
            />
          ))}
        </SimpleGrid>
      )}
      {viewing !== null && viewerItems.length > 0 && (
        <FanartLightbox
          works={{ items: viewerItems, initialNumber: viewing }}
          onClose={() => setViewing(null)}
        />
      )}
    </Stack>
  );
}
