import { Badge, Group, Stack, Text } from "@mantine/core";
import type { TFunction } from "i18next";
import { useTranslation } from "react-i18next";
import type {
  EmbeddingKind,
  RescrapeTarget,
  RoutineType,
  ScheduleResponse,
} from "@/client/types.gen";
import { assertNever } from "@/lib/exhaustive";
import { EMBEDDING_KINDS } from "@/lib/exhaustive-maps";
import classes from "./payload-view.module.css";

type Translate = TFunction<["schedules", "tasks"]>;
type SchedulePayload = ScheduleResponse["payload"];

function typeLabel(t: Translate, type: RoutineType): string {
  return t(`tasks:filters.${type}`);
}

function targetLabel(t: Translate, target: RescrapeTarget): string {
  switch (target) {
    case "metadata":
      return t("tasks:submit.rescrape.targets.$.options.metadata");
    case "actor":
      return t("tasks:submit.rescrape.targets.$.options.actor");
    default:
      return assertNever(target, "RescrapeTarget");
  }
}

function kindLabels(kinds: readonly EmbeddingKind[], t: Translate): string {
  return kinds.map((kind) => t(`tasks:submit.semantic_index.kinds.$.options.${kind}`)).join(" / ");
}

function yesNo(t: Translate, value: boolean): string {
  return value ? t("schedules:payload.yes") : t("schedules:payload.no");
}

function formatNumber(value: number): string {
  return value.toLocaleString();
}

function seriesRefreshScope(
  payload: Extract<SchedulePayload, { type: "series_refresh" }>,
  t: Translate,
): string {
  if (payload.series_id != null) {
    return t("schedules:payload.series_refresh.series", { id: payload.series_id });
  }
  if (payload.catalog_id != null) {
    return t("schedules:payload.series_refresh.catalog", { id: payload.catalog_id });
  }
  if (payload.subscribed_only) {
    return t("schedules:payload.series_refresh.subscribed");
  }
  return t("schedules:payload.series_refresh.all");
}

function summaryParts(payload: SchedulePayload, t: Translate): string[] {
  switch (payload.type) {
    case "cleanup": {
      const parts: string[] = [];
      if (payload.remove_missing_files ?? true) {
        parts.push(t("tasks:submit.cleanup.remove_missing_files.label"));
      }
      if (payload.remove_unreferenced_resources ?? true) {
        parts.push(t("tasks:submit.cleanup.remove_unreferenced_resources.label"));
      }
      return parts.length > 0 ? parts : [t("schedules:payload.cleanup.none")];
    }
    case "upscale": {
      const parts: string[] = [];
      if (payload.max_dim_threshold != null) {
        parts.push(
          t("schedules:payload.upscale.maxDim", {
            value: formatNumber(payload.max_dim_threshold),
          }),
        );
      }
      if (payload.max_bytes_threshold != null) {
        parts.push(
          t("schedules:payload.upscale.maxBytes", {
            value: formatNumber(payload.max_bytes_threshold),
          }),
        );
      }
      parts.push(
        t("schedules:payload.upscale.limit", { limit: formatNumber(payload.limit ?? 200) }),
      );
      return parts;
    }
    case "r18_import":
      return [
        payload.force
          ? t("tasks:submit.r18_import.force.label")
          : t("schedules:payload.r18_import.skipUnchanged"),
        ...(payload.import_now ? [t("schedules:payload.r18_import.importNow")] : []),
        ...(payload.allow_lost_hits ? [t("schedules:payload.r18_import.allowLostHits")] : []),
      ];
    case "semantic_index": {
      const parts = [
        payload.force
          ? t("schedules:payload.semantic_index.force")
          : t("schedules:payload.semantic_index.skipUnchanged"),
      ];
      if (payload.limit != null) {
        parts.push(
          t("schedules:payload.semantic_index.limit", { limit: formatNumber(payload.limit) }),
        );
      }
      // 缺省两种都建, 只在收窄到一种时提示.
      const kinds = payload.kinds ?? [];
      if (kinds.length === 1) {
        parts.push(t("schedules:payload.semantic_index.kinds", { kinds: kindLabels(kinds, t) }));
      }
      return parts;
    }
    case "rescrape": {
      const targets = payload.targets ?? ["metadata"];
      const parts: string[] = [];
      if (targets.length > 0) {
        parts.push(
          targets.map((target) => targetLabel(t, target)).join(t("schedules:payload.listJoiner")),
        );
      }
      parts.push(
        t("schedules:payload.rescrape.limit", { limit: formatNumber(payload.limit ?? 100) }),
      );
      if (payload.min_age_days != null) {
        parts.push(
          t("schedules:payload.rescrape.minAge", { days: formatNumber(payload.min_age_days) }),
        );
      }
      return parts;
    }
    case "series_refresh":
      return [seriesRefreshScope(payload, t)];
    case "poster_upscale": {
      const parts = [
        payload.library_id == null
          ? t("schedules:payload.poster_upscale.allLibraries")
          : t("schedules:payload.poster_upscale.library", { id: payload.library_id }),
      ];
      if (payload.limit != null) {
        parts.push(
          t("schedules:payload.poster_upscale.limit", { limit: formatNumber(payload.limit) }),
        );
      }
      if (payload.window_end != null) {
        parts.push(
          payload.window_start != null
            ? t("schedules:payload.poster_upscale.window", {
                start: payload.window_start,
                end: payload.window_end,
              })
            : t("schedules:payload.poster_upscale.windowEnd", { time: payload.window_end }),
        );
      }
      if (payload.force) {
        parts.push(t("schedules:payload.poster_upscale.force"));
      }
      return parts;
    }
    case "actor_refresh":
      return [
        payload.only_with_works === false
          ? t("schedules:payload.actor_refresh.all")
          : t("schedules:payload.actor_refresh.onlyWithWorks"),
        t("schedules:payload.actor_refresh.note"),
      ];
    default:
      return assertNever(payload, "SchedulePayload");
  }
}

function factRows(payload: SchedulePayload, t: Translate): { label: string; value: string }[] {
  switch (payload.type) {
    case "cleanup":
      return [
        {
          label: t("tasks:submit.cleanup.remove_missing_files.label"),
          value: yesNo(t, payload.remove_missing_files ?? true),
        },
        {
          label: t("tasks:submit.cleanup.remove_unreferenced_resources.label"),
          value: yesNo(t, payload.remove_unreferenced_resources ?? true),
        },
      ];
    case "upscale":
      return [
        {
          label: t("tasks:submit.upscale.max_dim_threshold.label"),
          value:
            payload.max_dim_threshold == null
              ? t("schedules:payload.unset")
              : formatNumber(payload.max_dim_threshold),
        },
        {
          label: t("tasks:submit.upscale.max_bytes_threshold.label"),
          value:
            payload.max_bytes_threshold == null
              ? t("schedules:payload.unset")
              : formatNumber(payload.max_bytes_threshold),
        },
        {
          label: t("tasks:submit.upscale.limit.label"),
          value: formatNumber(payload.limit ?? 200),
        },
      ];
    case "r18_import":
      return [
        {
          label: t("tasks:submit.r18_import.force.label"),
          value: yesNo(t, payload.force ?? false),
        },
        {
          label: t("tasks:submit.r18_import.import_now.label"),
          value: yesNo(t, payload.import_now ?? false),
        },
        {
          label: t("tasks:submit.r18_import.allow_lost_hits.label"),
          value: yesNo(t, payload.allow_lost_hits ?? false),
        },
      ];
    case "semantic_index":
      return [
        {
          label: t("tasks:submit.semantic_index.limit.label"),
          value: payload.limit == null ? t("schedules:payload.unset") : formatNumber(payload.limit),
        },
        {
          label: t("tasks:submit.semantic_index.force.label"),
          value: yesNo(t, payload.force ?? false),
        },
        {
          label: t("tasks:submit.semantic_index.kinds.label"),
          value: kindLabels(payload.kinds ?? EMBEDDING_KINDS, t),
        },
      ];
    case "rescrape": {
      const targets = payload.targets ?? ["metadata"];
      return [
        {
          label: t("tasks:submit.rescrape.targets.label"),
          value:
            targets.length > 0
              ? targets
                  .map((target) => targetLabel(t, target))
                  .join(t("schedules:payload.listJoiner"))
              : t("schedules:payload.unset"),
        },
        {
          label: t("tasks:submit.rescrape.limit.label"),
          value: formatNumber(payload.limit ?? 100),
        },
        {
          label: t("tasks:submit.rescrape.min_age_days.label"),
          value:
            payload.min_age_days == null
              ? t("schedules:payload.unset")
              : formatNumber(payload.min_age_days),
        },
      ];
    }
    case "series_refresh":
      return [
        {
          label: t("tasks:submit.series_refresh.series_id.label"),
          value:
            payload.series_id == null ? t("schedules:payload.unset") : String(payload.series_id),
        },
        {
          label: t("tasks:submit.series_refresh.catalog_id.label"),
          value:
            payload.catalog_id == null ? t("schedules:payload.unset") : String(payload.catalog_id),
        },
        {
          label: t("tasks:submit.series_refresh.subscribed_only.label"),
          value: yesNo(t, payload.subscribed_only ?? false),
        },
      ];
    case "poster_upscale":
      return [
        {
          label: t("tasks:submit.poster_upscale.library_id.label"),
          value:
            payload.library_id == null ? t("schedules:payload.unset") : String(payload.library_id),
        },
        {
          label: t("tasks:submit.poster_upscale.limit.label"),
          value: payload.limit == null ? t("schedules:payload.unset") : formatNumber(payload.limit),
        },
        {
          label: t("tasks:submit.poster_upscale.window_start.label"),
          value: payload.window_start ?? t("schedules:payload.unset"),
        },
        {
          label: t("tasks:submit.poster_upscale.window_end.label"),
          value: payload.window_end ?? t("schedules:payload.unset"),
        },
        {
          label: t("tasks:submit.poster_upscale.force.label"),
          value: yesNo(t, payload.force ?? false),
        },
      ];
    case "actor_refresh":
      return [
        {
          label: t("tasks:submit.actor_refresh.only_with_works.label"),
          value: yesNo(t, payload.only_with_works ?? true),
        },
      ];
    default:
      return assertNever(payload, "SchedulePayload");
  }
}

export function SchedulePayloadSummary({ payload }: { payload: SchedulePayload }) {
  const { t } = useTranslation(["schedules", "tasks"]);
  const text = summaryParts(payload, t).join(t("schedules:payload.joiner"));
  return (
    <Text size="xs" c="dimmed">
      {text}
    </Text>
  );
}

export function SchedulePayloadFacts({ payload }: { payload: SchedulePayload }) {
  const { t } = useTranslation(["schedules", "tasks"]);
  return (
    <Stack gap="sm">
      <Text size="sm" fw={500}>
        {t("schedules:payload.title")}
      </Text>
      <Badge size="sm" variant="light" w="fit-content">
        {typeLabel(t, payload.type)}
      </Badge>
      <Stack gap={6}>
        {factRows(payload, t).map((row) => (
          <Group
            key={row.label}
            className={classes.factRow}
            justify="space-between"
            wrap="nowrap"
            gap="md"
            align="flex-start"
          >
            <Text size="sm">{row.label}</Text>
            <Text size="sm" c="dimmed" ta="right">
              {row.value}
            </Text>
          </Group>
        ))}
      </Stack>
    </Stack>
  );
}
