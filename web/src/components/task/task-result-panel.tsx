import {
  Alert,
  Badge,
  Button,
  Collapse,
  Group,
  ScrollArea,
  Stack,
  Text,
  ThemeIcon,
  Tooltip,
} from "@mantine/core";
import {
  IconAlertCircle,
  IconAlertTriangle,
  IconCheck,
  IconDatabase,
  IconExternalLink,
  IconLanguageOff,
  IconPlugConnectedX,
  IconUser,
} from "@tabler/icons-react";
import { useQuery } from "@tanstack/react-query";
import { useState, type ReactNode } from "react";
import type { TFunction } from "i18next";
import { useTranslation } from "react-i18next";
import type {
  ExcludedSource,
  OrganizeResult,
  RescueNote,
  RescueSiteReport,
  SiteOutcomeKind,
  SiteOutcomeRecord,
  TaskRescueFailure,
  TranslationFailure,
} from "@/client/types.gen";
import { formatFileSize } from "@/lib/utils";
import { getLibraryOptions } from "@/client/@tanstack/react-query.gen";
import { Cloud115ApplyCounts, Cloud115ScanCounts } from "@/components/cloud115/task-result"; // (fork)
import { TranscodeReplaceCounts } from "@/components/transcode/task-result"; // (fork)
import { ImageTrashPanel } from "@/components/library/image-trash-panel";
import {
  DiscardMovieNfoNote,
  DiscardMovieNfoResultView,
} from "@/components/task/discard-movie-nfo-result";
import { DiscardDataPackResultView } from "@/components/task/discard-data-pack-result";
import { R18ImportCounts, R18RollbackNote } from "@/components/task/r18-result"; // (fork)
import { PagesCheckRescrape } from "@/components/task/pages-check-rescrape"; // (fork)
import { FailedRejudgeUndo } from "@/components/reviews/failed-rejudge-undo"; // (fork)
import { useUndoRejudgeTask } from "@/components/reviews/use-rejudge";
import { assertNever } from "@/lib/exhaustive";
import { toneColor } from "@/lib/ui-colors";
import { forumFailureLabel, javlibraryFailureLabel } from "@/lib/javlibrary-failure";
import { SITE_OUTCOME_KINDS } from "@/lib/exhaustive-maps";
import type { TaskResult } from "@/lib/task/display";
import { OriginLink } from "@/components/common/origin-link";
import { NameLocalizeCounts } from "@/components/localized-names/name-localize-result"; // (fork)
import { translationFailureLine } from "@/lib/translation-failure-line"; // (fork)

interface TaskResultPanelProps {
  result: TaskResult | null;
  headline: string | null | undefined;
  failed: boolean;
  /** 这条任务自己的编号 (重审结果的「撤销本次重审」按它撤销). */
  taskId?: number;
  /** 这条任务记下的未解决兜底来源失败行 (固定失败 / 暂时失败与下次自动重试时间). */
  rescueFailures?: TaskRescueFailure[];
}

export function TaskResultPanel({
  result,
  headline,
  failed,
  taskId,
  rescueFailures,
}: TaskResultPanelProps) {
  return (
    <Stack gap="md">
      <ResultHeadline headline={headline} failed={failed} />
      {result == null ? null : resultBranch(result, failed, taskId, rescueFailures ?? [])}
    </Stack>
  );
}

/** 演员排队期间被合并或删除时的「已跳过」说明 (Q202); 文案走 i18n, 不直接显示后端的中文原因. */
function ActorScrapeSkipped({ actorId }: { actorId: number }) {
  const { t } = useTranslation("tasks");
  return (
    <Text size="sm" c="dimmed">
      {t("result.actorScrapeSkipped", { id: actorId })}
    </Text>
  );
}

/** 结果成员 → 面板分支: 新增成员时 `assertNever` 处编译报错. */
function resultBranch(
  result: TaskResult,
  failed: boolean,
  taskId: number | undefined,
  rescueFailures: TaskRescueFailure[],
): ReactNode {
  switch (result.type) {
    case "scrape": {
      const outcomes = result.outcomes ?? [];
      // 结果里的 id 可能是手写或坏行留下的 0 / 负数, 只给正数渲染链接.
      const metadataId =
        result.metadata_id != null && result.metadata_id > 0 ? result.metadata_id : null;
      return (
        <>
          <MetadataLink metadataId={metadataId} />
          <TranslationFailedAlert
            fields={result.translation_failed ?? []}
            failures={result.translation_failures ?? []}
          />
          <RescueFailedAlert report={result.rescue_report ?? []} failures={rescueFailures} />
          <OutcomeGroups outcomes={outcomes} staleFallback={result.stale_fallback_sites ?? []} />
          <StaleSites sites={result.stale_sites ?? []} />
          <ExcludedSources items={result.excluded_sources ?? []} />
          <ExcludedSources items={result.disputed_sources ?? []} disputed />
          <ScrapeNotes
            warnings={result.warnings ?? []}
            actorSources={result.actor_sources ?? {}}
            rescueRequested={result.rescue_sources ?? []}
            rescueAccepted={result.rescue_accepted ?? []}
            rescueReport={result.rescue_report ?? []}
            rescueNotes={result.rescue_notes ?? []}
          />
          <EmptyHint visible={!failed && metadataId == null && outcomes.length === 0} />
        </>
      );
    }
    case "actor_scrape": {
      const outcomes = result.outcomes ?? [];
      return (
        <>
          {result.skipped ? (
            <ActorScrapeSkipped actorId={result.actor_id} />
          ) : (
            <>
              <ActorLink actorId={result.actor_id} />
              {result.unchanged === true && <UnchangedBadge />}
            </>
          )}
          <OutcomeGroups outcomes={outcomes} staleFallback={result.stale_fallback_sites ?? []} />
          <StaleSites sites={result.stale_sites ?? []} />
          <EmptyHint visible={!failed && !result.skipped && outcomes.length === 0} />
        </>
      );
    }
    case "organize": {
      const empty =
        result.organized === 0 &&
        (result.misfit ?? 0) === 0 &&
        result.skipped === 0 &&
        result.conflicted === 0 &&
        result.failed === 0;
      return (
        <>
          <OrganizeCounts result={result} />
          <OrganizeConflicts result={result} />
          <EmptyHint visible={!failed && empty} />
        </>
      );
    }
    case "semantic_index":
      return (
        <>
          <SemanticCounts result={result} />
          <EmptyHint visible={!failed} />
        </>
      );
    case "legacy_cleanup":
      return <LegacyCleanupCounts result={result} />;
    case "semantic_benchmark":
      return <BenchmarkFigures result={result} />;
    case "actor_push":
      return <ActorPushSummary result={result} />;
    case "refresh":
      return (
        <>
          <RefreshDeferred count={result.file_marks_deferred ?? 0} />
          <MissingKept count={result.kept_missing ?? 0} />
          <EmptyHint
            visible={
              !failed && (result.file_marks_deferred ?? 0) === 0 && (result.kept_missing ?? 0) === 0
            }
          />
        </>
      );
    case "cleanup":
      return (
        <>
          <MissingKept count={result.files_kept ?? 0} />
          <EmptyHint visible={!failed && (result.files_kept ?? 0) === 0} />
        </>
      );
    case "r18_import":
      return <R18ImportCounts result={result} failed={failed} />;
    case "r18_rollback":
      return <R18RollbackNote result={result} />;
    case "upscale":
    case "rescrape":
    case "scan_invalid":
    case "delete":
      return <EmptyHint visible={!failed} />;
    case "discard":
    case "discard_restore":
      return (
        <>
          <DiscardMovieNfoNote movieNfo={result.movie_nfo} notes={result.notes} />
          <EmptyHint visible={!failed && !result.movie_nfo && (result.notes ?? []).length === 0} />
        </>
      );
    case "discard_data_pack":
      return <DiscardDataPackResultView result={result} />;
    case "discard_movie_nfo":
      return <DiscardMovieNfoResultView result={result} />;
    case "facet_dedup":
      return <FacetDedupCounts result={result} />;
    case "facet_names_sync":
      return <FacetNamesSyncCounts result={result} />;
    case "nfo_field_sync":
      return <NfoFieldSyncCounts result={result} />;
    case "file_marks":
      return <FileMarksSummary result={result} />;
    case "nfo_tag_repair":
      return <NfoTagRepairCounts result={result} />;
    case "genre_canonicalize":
      return <GenreCanonicalizeCounts result={result} />;
    case "video_info_backfill":
      return <VideoInfoCounts result={result} />;
    case "sources_backfill":
      return <SourcesBackfillCounts result={result} />;
    case "sources_pages_check":
      return <SourcesPagesCheckCounts result={result} />;
    case "source_gap_scan":
      return <SourceGapScanCounts result={result} />;
    case "lineage_backfill":
      return <LineageBackfillCounts result={result} />;
    case "outputs_check":
      return <OutputsCheckCounts result={result} />;
    case "outputs_stale_check":
      return <OutputsStaleCheckCounts result={result} />;
    case "recompute":
      return <RecomputeCounts result={result} />;
    case "actor_dup_merge":
      return <ActorDupMergeCounts result={result} />;
    case "performer_flag_sync":
      return <PerformerFlagSyncCounts result={result} />;
    case "compilation_sync":
      return <CompilationSyncCounts result={result} />;
    case "performer_flag_recompute":
      return <PerformerFlagRecomputeCounts result={result} />;
    case "javlibrary_sync":
      return <JavlibrarySyncCounts result={result} />;
    case "javlibrary_want":
      return <JavlibraryWantCounts result={result} />;
    case "forum_search":
      return <ForumSearchCounts result={result} />;
    case "tag_translation_repair":
      return <TagTranslationRepairCounts result={result} />;
    case "tag_translate_leftover":
      return <TagTranslateLeftoverCounts result={result} />;
    case "actor_overview_translate":
      return <ActorOverviewTranslateCounts result={result} />;
    case "test_mode_undo":
      return <TestModeUndoSummary result={result} />;
    case "series_refresh":
      return <SeriesRefreshCounts result={result} />;
    case "poster_upscale":
      return <PosterUpscaleCounts result={result} />;
    case "review_rejudge":
      return <ReviewRejudgeCounts result={result} taskId={taskId} />;
    case "name_localize": // (fork)
      return <NameLocalizeCounts result={result} />;
    case "cloud115_scan": // (fork)
      return <Cloud115ScanCounts result={result} />;
    case "cloud115_apply": // (fork)
      return <Cloud115ApplyCounts result={result} />;
    case "transcode_replace": // (fork)
      return <TranscodeReplaceCounts result={result} />;
    default:
      return assertNever(result, "TaskResult");
  }
}

function TestModeUndoSummary({
  result,
}: {
  result: Extract<TaskResult, { type: "test_mode_undo" }>;
}) {
  const { t } = useTranslation("tasks");
  const items = result.items ?? [];
  return (
    <Stack gap="xs">
      <Group gap="xs">
        <Badge variant="light" color="teal">
          {t("result.testModeUndo.undone", { value: result.undone ?? 0 })}
        </Badge>
        {(result.noop ?? 0) > 0 && (
          <Badge variant="light" color="gray">
            {t("result.testModeUndo.noop", { value: result.noop })}
          </Badge>
        )}
        {(result.skipped ?? 0) > 0 && (
          <Badge variant="light" color={toneColor("test")}>
            {t("result.testModeUndo.skipped", { value: result.skipped })}
          </Badge>
        )}
        {(result.failed ?? 0) > 0 && (
          <Badge variant="light" color="red">
            {t("result.testModeUndo.failed", { value: result.failed })}
          </Badge>
        )}
      </Group>
      {items.map((item, index) => (
        <div key={`${item.path}|${index}`} style={{ minWidth: 0 }}>
          <Text size="xs" style={{ wordBreak: "break-all" }}>
            {item.path}
          </Text>
          <Text size="xs" c={item.status === "failed" ? "red" : "orange"}>
            {t(`result.testModeUndo.status.${item.status}`)} · {item.reason}
          </Text>
        </div>
      ))}
      {result.truncated ? (
        <Text size="xs" c="dimmed">
          {t("result.testModeUndo.truncated")}
        </Text>
      ) : null}
    </Stack>
  );
}

function SemanticCounts({ result }: { result: Extract<TaskResult, { type: "semantic_index" }> }) {
  const { t } = useTranslation("tasks");
  return (
    <Group gap="xs">
      <Badge variant="light" color="teal">
        {t("result.semanticIndexed", { value: result.indexed })}
      </Badge>
      <Badge variant="light" color="gray">
        {t("result.semanticSkipped", { value: result.skipped })}
      </Badge>
      {result.missing > 0 && (
        <Badge variant="light" color="yellow">
          {t("result.semanticMissing", { value: result.missing })}
        </Badge>
      )}
      {result.failed > 0 && (
        <Badge variant="light" color="red">
          {t("result.semanticFailed", { value: result.failed })}
        </Badge>
      )}
    </Group>
  );
}

export function FacetNamesSyncCounts({
  result,
}: {
  result: Extract<TaskResult, { type: "facet_names_sync" }>;
}) {
  const { t } = useTranslation("tasks");
  if (result.skipped) {
    return (
      <Text size="sm" c="dimmed">
        {t(`result.facetNamesSync.skipped.${result.skipped}`)}
      </Text>
    );
  }
  if (result.revert) {
    return <FacetNamesRevertCounts result={result.revert} dryRun={result.dry_run ?? false} />;
  }
  return (
    <Stack gap="xs">
      {result.dry_run && (
        <Group gap="xs">
          <Badge variant="filled" color="yellow">
            {t("result.facetNamesSync.preview")}
          </Badge>
        </Group>
      )}
      {(result.refused ?? []).map((reason) => (
        <Text key={reason} size="sm" c="red">
          {t("result.facetNamesSync.refused", { value: reason })}
        </Text>
      ))}
      {(["studio", "publisher"] as const).map((kind) => {
        const part = result[kind];
        if (!part) return null;
        const changes = part.changes ?? [];
        const manualBrands = part.manual_display ?? [];
        const rejected = part.rejected_items ?? [];
        const multiple = part.still_multiple ?? [];
        const removedTargets = part.removed_targets_in_use ?? [];
        const byFilmRules = part.by_film_rule_items ?? [];
        const filmChanges = part.film_change_items ?? [];
        const byFilmConflicts = part.by_film_conflicts ?? [];
        const extraRules = part.extra_rule_items ?? [];
        const twinBrands = part.twin_brands ?? [];
        const displayFallbacks = part.display_fallbacks ?? [];
        const displayChanges = part.display_changes ?? [];
        const rawGuarded = part.raw_guarded ?? [];
        const revertedSkip = part.reverted_skip ?? [];
        return (
          <Stack key={kind} gap={4}>
            <Group gap="xs">
              <Text size="sm" fw={500}>
                {t(`result.facetNamesSync.${kind}`)}
              </Text>
              <Badge variant="light" color="gray">
                {t("result.facetNamesSync.brands", { value: part.brands ?? 0 })}
              </Badge>
              <Badge variant="light" color="blue">
                {t("result.facetNamesSync.rules", {
                  added: part.rules_added ?? 0,
                  changed: part.rules_changed ?? 0,
                  removed: part.rules_removed ?? 0,
                })}
              </Badge>
              <Badge variant="light" color="teal">
                {t("result.facetNamesSync.renamed", {
                  value: part.entities_renamed ?? 0,
                })}
              </Badge>
              <Badge variant="light" color="teal">
                {t("result.facetNamesSync.merged", {
                  value: part.entities_merged ?? 0,
                })}
              </Badge>
              <Badge variant="light" color="teal">
                {t("result.facetNamesSync.films", {
                  value: part.films_changed ?? 0,
                })}
              </Badge>
              <Badge variant="light" color="yellow">
                {t("result.facetNamesSync.unmapped", {
                  value: part.unmapped ?? 0,
                  multiple: part.unmapped_multiple ?? 0,
                  conflict: part.unmapped_manual_conflict ?? 0,
                  notInR18: part.unmapped_not_in_r18 ?? 0,
                  noBrand: part.unmapped_no_brand_in_r18 ?? 0,
                  split: part.unmapped_split ?? 0,
                  contested: part.unmapped_contested_in_library ?? 0,
                  byFilmConflict: part.unmapped_by_film_conflict ?? 0,
                  ownerMismatch: part.unmapped_owner_mismatch ?? 0,
                })}
              </Badge>
              {(part.kept_japanese ?? 0) > 0 && (
                <Badge variant="light" color="yellow">
                  {t("result.facetNamesSync.keptJapanese", {
                    value: part.kept_japanese,
                  })}
                </Badge>
              )}
              {(part.by_film_rules ?? 0) > 0 && (
                <Badge variant="light" color="teal">
                  {t("result.facetNamesSync.byFilmRules", {
                    value: part.by_film_rules,
                  })}
                </Badge>
              )}
              {(part.film_changes ?? 0) > 0 && (
                <Badge variant="light" color="teal">
                  {t("result.facetNamesSync.filmChanges", {
                    value: part.film_changes,
                  })}
                </Badge>
              )}
              {(part.rules_stamped ?? 0) > 0 && (
                <Badge variant="light" color="gray">
                  {t("result.facetNamesSync.rulesStamped", {
                    value: part.rules_stamped,
                  })}
                </Badge>
              )}
              {(part.reverted_skip_total ?? 0) > 0 && (
                <Badge variant="light" color="yellow">
                  {t("result.facetNamesSync.revertedSkipCount", {
                    value: part.reverted_skip_total,
                  })}
                </Badge>
              )}
              {(part.skipped_brands ?? 0) > 0 && (
                <Badge variant="light" color="gray">
                  {t("result.facetNamesSync.skippedBrands", {
                    value: part.skipped_brands,
                  })}
                </Badge>
              )}
              {(part.rejected ?? 0) > 0 && (
                <Badge variant="filled" color="red">
                  {t("result.facetNamesSync.rejected", {
                    value: part.rejected,
                  })}
                </Badge>
              )}
            </Group>
            {changes.length > 0 && (
              <Stack gap={2}>
                {changes.map((change) => (
                  <Text key={`${change.old}->${change.new}`} size="xs" c="dimmed">
                    {change.old} → {change.new} ({t(`result.facetNamesSync.${change.action}`)},{" "}
                    {change.films})
                  </Text>
                ))}
                {part.truncated && (
                  <Text size="xs" c="dimmed">
                    {t("result.facetNamesSync.more", { value: changes.length })}
                  </Text>
                )}
              </Stack>
            )}
            {byFilmRules.length > 0 && (
              <Stack gap={2}>
                <Text size="xs" c="dimmed">
                  {t("result.facetNamesSync.byFilmRuleList")}
                </Text>
                {byFilmRules.map((rule) => (
                  <Text key={rule.name} size="xs" c="dimmed">
                    {t("result.facetNamesSync.byFilmRuleItem", {
                      name: rule.name,
                      target: rule.target,
                      films: rule.films,
                      resolved: rule.resolved,
                      notInR18: rule.not_in_r18,
                      noBrand: rule.no_brand,
                    })}
                    {(rule.contested_with ?? []).length > 0 &&
                      ` · ${t("result.facetNamesSync.noteContested", { ids: (rule.contested_with ?? []).join(", ") })}`}
                    {(rule.twins ?? []).length > 0 &&
                      ` · ${t("result.facetNamesSync.noteTwins", { ids: (rule.twins ?? []).join(", ") })}`}
                    {rule.display_fallback &&
                      ` · ${t("result.facetNamesSync.noteFallback", {
                        wanted: rule.display_fallback.wanted,
                        used: rule.display_fallback.used,
                        ids: (rule.display_fallback.contested_with ?? []).join(", "),
                      })}`}
                  </Text>
                ))}
                {(part.by_film_rules ?? 0) > byFilmRules.length && (
                  <Text size="xs" c="dimmed">
                    {t("result.facetNamesSync.more", {
                      value: byFilmRules.length,
                    })}
                  </Text>
                )}
              </Stack>
            )}
            {extraRules.length > 0 && (
              <Stack gap={2}>
                <Text size="xs" c="dimmed">
                  {t("result.facetNamesSync.extraRuleList")}
                </Text>
                {extraRules.map((rule) => (
                  <Text key={rule.name} size="xs" c="dimmed">
                    {rule.name} → {rule.target} (
                    {t("result.facetNamesSync.noteContested", {
                      ids: (rule.contested_with ?? []).join(", "),
                    })}
                    )
                  </Text>
                ))}
                {(part.extra_rules ?? 0) > extraRules.length && (
                  <Text size="xs" c="dimmed">
                    {t("result.facetNamesSync.more", {
                      value: extraRules.length,
                    })}
                  </Text>
                )}
              </Stack>
            )}
            {twinBrands.length > 0 && (
              <Stack gap={2}>
                <Text size="xs" c="dimmed">
                  {t("result.facetNamesSync.twinList", {
                    value: part.twin_brands_total ?? twinBrands.length,
                  })}
                </Text>
                {twinBrands.map((twin) => (
                  <Text key={twin.ids.join(",")} size="xs" c="dimmed">
                    {twin.names.join(" / ")} [{twin.ids.join(", ")}] → {twin.display ?? "-"}
                  </Text>
                ))}
              </Stack>
            )}
            {displayFallbacks.length > 0 && (
              <Stack gap={2}>
                <Text size="xs" c="dimmed">
                  {t("result.facetNamesSync.fallbackList", {
                    value: part.display_fallbacks_total ?? displayFallbacks.length,
                  })}
                </Text>
                {displayFallbacks.map((item) => (
                  <Text key={item.names.join("|")} size="xs" c="dimmed">
                    {item.names.join(" / ")} → {item.display} ({item.wanted_name ?? item.wanted} →{" "}
                    {item.used};{" "}
                    {t("result.facetNamesSync.noteContested", {
                      ids: (item.contested_with ?? []).join(", "),
                    })}
                    )
                  </Text>
                ))}
              </Stack>
            )}
            {displayChanges.length > 0 && (
              <Stack gap={2}>
                <Text size="xs" c="dimmed">
                  {t("result.facetNamesSync.displayChangeList", {
                    value: part.display_changes_total ?? displayChanges.length,
                  })}
                </Text>
                {displayChanges.map((change) => (
                  <Text
                    key={change.names.join("|")}
                    size="xs"
                    c={change.held ? "orange" : "dimmed"}
                  >
                    {change.names.join(" / ")}: {change.old} → {change.new}
                    {change.held
                      ? ` (${t("result.facetNamesSync.displayHeld", { leader: change.leader })})`
                      : ` (${change.basis})`}
                    {Object.keys(change.votes ?? {}).length > 0 &&
                      ` · ${Object.entries(change.votes ?? {})
                        .map(([name, votes]) => `${name} ${votes}`)
                        .join(", ")}`}
                  </Text>
                ))}
              </Stack>
            )}
            {rawGuarded.length > 0 && (
              <Stack gap={2}>
                <Text size="xs" c="orange">
                  {t("result.facetNamesSync.rawGuardedList", {
                    value: part.raw_guarded_total ?? rawGuarded.length,
                  })}
                </Text>
                {rawGuarded.map((item) => (
                  <Text key={`${item.name}:${item.target}`} size="xs" c="orange">
                    {t("result.facetNamesSync.rawGuardedItem", {
                      name: item.name,
                      target: item.target,
                      films: item.films,
                      others: item.others.join(" / "),
                      moved: item.moved ?? 0,
                    })}
                    {(item.samples ?? []).length > 0 &&
                      ` (${t("result.facetNamesSync.samples", { value: (item.samples ?? []).join(", ") })})`}
                  </Text>
                ))}
              </Stack>
            )}
            {(part.side_evidence ?? []).length > 0 && (
              <SideEvidenceList
                items={part.side_evidence ?? []}
                total={part.side_evidence_total ?? (part.side_evidence ?? []).length}
              />
            )}
            {(part.film_rules ?? 0) > 0 && (
              <Text size="xs" c="dimmed">
                {t("result.facetNamesSync.filmRules", {
                  value: part.film_rules,
                })}
              </Text>
            )}
            {(part.snapshot_mismatches ?? []).length > 0 && (
              <Stack gap={2}>
                <Text size="xs" c="orange">
                  {t("result.facetNamesSync.snapshotMismatchList", {
                    value:
                      part.snapshot_mismatches_total ?? (part.snapshot_mismatches ?? []).length,
                  })}
                </Text>
                {(part.snapshot_mismatches ?? []).map((item) => (
                  <Text key={item.metadata_id} size="xs" c="orange">
                    {t(
                      item.r18_sourced
                        ? "result.facetNamesSync.snapshotMismatchItemR18"
                        : "result.facetNamesSync.snapshotMismatchItem",
                      {
                        number: item.number,
                        snapshot: item.snapshot_brand ?? `#${item.snapshot_id}`,
                        live: item.live_brand ?? `#${item.live_id}`,
                      },
                    )}
                  </Text>
                ))}
              </Stack>
            )}
            {revertedSkip.length > 0 && (
              <Stack gap={2}>
                <Text size="xs" c="orange">
                  {t("result.facetNamesSync.revertedSkipList", {
                    value: part.reverted_skip_total ?? revertedSkip.length,
                  })}
                </Text>
                {revertedSkip.map((brand) => (
                  <Text key={brand.names.join("|")} size="xs" c="orange">
                    {brand.names.join(" / ")}
                  </Text>
                ))}
              </Stack>
            )}
            {filmChanges.length > 0 && (
              <Stack gap={2}>
                <Text size="xs" c="dimmed">
                  {t("result.facetNamesSync.filmChangeList")}
                </Text>
                {filmChanges.map((change) => (
                  <Text key={`${change.number}:${change.old}`} size="xs" c="dimmed">
                    {change.number}: {change.old} → {change.new}
                  </Text>
                ))}
                {(part.film_changes ?? 0) > filmChanges.length && (
                  <Text size="xs" c="dimmed">
                    {t("result.facetNamesSync.more", {
                      value: filmChanges.length,
                    })}
                  </Text>
                )}
              </Stack>
            )}
            {byFilmConflicts.length > 0 && (
              <Stack gap={2}>
                <Text size="xs" c="orange">
                  {t("result.facetNamesSync.byFilmConflicts", {
                    value: part.by_film_conflicts_total ?? byFilmConflicts.length,
                  })}
                </Text>
                {byFilmConflicts.map((conflict) => (
                  <Text
                    key={`${conflict.name}:${conflict.target}:${conflict.contested}`}
                    size="xs"
                    c="orange"
                  >
                    {conflict.suspect &&
                      `${t("result.facetNamesSync.byFilmConflictSuspect", {
                        others: conflict.films,
                        own: conflict.own_films ?? 0,
                      })} `}
                    {t(
                      conflict.rule_removed
                        ? "result.facetNamesSync.byFilmConflictRemoved"
                        : "result.facetNamesSync.byFilmConflictItem",
                      {
                        name: conflict.name,
                        target: conflict.target,
                        films: conflict.films,
                        others: conflict.others.join(" / "),
                        movedCount: conflict.moved ?? 0,
                        contested: conflict.contested
                          ? t("result.facetNamesSync.byFilmConflictContested")
                          : "",
                        moved:
                          (conflict.moved ?? 0) > 0
                            ? t("result.facetNamesSync.byFilmConflictMoved", {
                                moved: conflict.moved,
                              })
                            : "",
                      },
                    )}
                    {(conflict.samples ?? []).length > 0 &&
                      ` (${t("result.facetNamesSync.samples", { value: (conflict.samples ?? []).join(", ") })})`}
                  </Text>
                ))}
              </Stack>
            )}
            {rejected.length > 0 && (
              <Stack gap={2}>
                <Text size="xs" c="red">
                  {t("result.facetNamesSync.rejectedList")}
                </Text>
                {rejected.map((item) => (
                  <Text key={`${item.old}->${item.new}`} size="xs" c="red">
                    {item.old} → {item.new}: {item.reason}
                  </Text>
                ))}
              </Stack>
            )}
            {multiple.length > 0 && (
              <Stack gap={2}>
                <Text size="xs" c="orange">
                  {t("result.facetNamesSync.stillMultiple", {
                    value: part.still_multiple_total ?? multiple.length,
                  })}
                </Text>
                {multiple.map((item) => (
                  <Text key={item.display} size="xs" c="orange">
                    {item.display}: {item.names.join(" / ")}
                  </Text>
                ))}
              </Stack>
            )}
            {removedTargets.length > 0 && (
              <Stack gap={2}>
                <Text size="xs" c="orange">
                  {t("result.facetNamesSync.removedTargets")}
                </Text>
                {removedTargets.map((item) => (
                  <Text key={item.source} size="xs" c="orange">
                    {item.source} → {item.target} ({item.films})
                  </Text>
                ))}
              </Stack>
            )}
            {manualBrands.length > 0 && (
              <Stack gap={2}>
                <Text size="xs" c="dimmed">
                  {t("result.facetNamesSync.manualDisplay", {
                    value: part.manual_display_total ?? manualBrands.length,
                  })}
                </Text>
                {manualBrands.map((brand) => (
                  <Text
                    key={`${brand.display}:${brand.names.join("|")}`}
                    size="xs"
                    c={brand.conflict ? "orange" : "dimmed"}
                  >
                    {brand.names.join(" / ")} → {brand.display}
                    {brand.conflict ? ` (${t("result.facetNamesSync.manualConflict")})` : ""}
                  </Text>
                ))}
              </Stack>
            )}
          </Stack>
        );
      })}
    </Stack>
  );
}

/** 没被采用的站给出的反证 (旁证不一致): 不挡规则, 默认折叠, 点开才列. */
function SideEvidenceList({
  items,
  total,
}: {
  items: NonNullable<
    NonNullable<Extract<TaskResult, { type: "facet_names_sync" }>["studio"]>["side_evidence"]
  >;
  total: number;
}) {
  const { t } = useTranslation("tasks");
  const [opened, setOpened] = useState(false);
  return (
    <Stack gap={2}>
      <Button variant="subtle" size="compact-xs" onClick={() => setOpened((value) => !value)}>
        {t("result.facetNamesSync.sideEvidenceList", { value: total })}
      </Button>
      <Collapse expanded={opened}>
        <Stack gap={2}>
          {items.map((item) => (
            <Text key={`${item.name}:${item.site}`} size="xs" c="dimmed">
              {t("result.facetNamesSync.sideEvidenceItem", {
                name: item.name,
                target: item.target,
                site: item.site,
                films: item.films,
              })}
              {(item.samples ?? []).length > 0 &&
                ` (${t("result.facetNamesSync.samples", { value: (item.samples ?? []).join(", ") })})`}
            </Text>
          ))}
        </Stack>
      </Collapse>
    </Stack>
  );
}

function FacetNamesRevertCounts({
  result,
  dryRun,
}: {
  result: NonNullable<Extract<TaskResult, { type: "facet_names_sync" }>["revert"]>;
  dryRun: boolean;
}) {
  const { t } = useTranslation("tasks");
  return (
    <Stack gap="xs">
      <Group gap="xs">
        {dryRun && (
          <Badge variant="filled" color="yellow">
            {t("result.facetNamesSync.preview")}
          </Badge>
        )}
        <Text size="sm" fw={500}>
          {t("result.facetNamesSync.revertTitle", { id: result.task_id })}
        </Text>
      </Group>
      {(["studio", "publisher"] as const).map((kind) => {
        const part = result[kind];
        if (!part) return null;
        const changedSince = part.changed_since_items ?? [];
        const lockedItems = part.locked_items ?? [];
        return (
          <Stack key={kind} gap={4}>
            <Group gap="xs">
              <Text size="sm" fw={500}>
                {t(`result.facetNamesSync.${kind}`)}
              </Text>
              <Badge variant="light" color="teal">
                {t("result.facetNamesSync.revertFilms", {
                  restored: part.films_restored ?? 0,
                  already: part.films_already ?? 0,
                  changedSince: part.films_changed_since ?? 0,
                })}
              </Badge>
              {(part.films_locked ?? 0) > 0 && (
                <Badge variant="light" color="yellow">
                  {t("result.facetNamesSync.revertLocked", { value: part.films_locked ?? 0 })}
                </Badge>
              )}
              <Badge variant="light" color="blue">
                {t("result.facetNamesSync.revertRules", {
                  deleted: (part.rules_deleted ?? []).length,
                  restored: (part.rules_restored ?? []).length,
                  recreated: (part.rules_recreated ?? []).length,
                  untouched: (part.rules_untouched ?? []).length,
                })}
              </Badge>
              {((part.film_rules_removed ?? 0) > 0 ||
                (part.film_rules_restored ?? 0) > 0 ||
                (part.film_rules_recovered ?? 0) > 0) && (
                <Badge variant="light" color="blue">
                  {t("result.facetNamesSync.revertFilmRules", {
                    removed: part.film_rules_removed ?? 0,
                    restored: part.film_rules_restored ?? 0,
                    recovered: part.film_rules_recovered ?? 0,
                  })}
                </Badge>
              )}
              {part.rules_recorded === false && (
                <Badge variant="light" color="yellow">
                  {t("result.facetNamesSync.revertNoRuleRecords")}
                </Badge>
              )}
            </Group>
            {(part.restored_items ?? []).map((item) => (
              <Text key={`${item.number}:${item.written}`} size="xs" c="dimmed">
                {item.number}: {item.current} → {item.restored_to}
              </Text>
            ))}
            {lockedItems.length > 0 && (
              <Stack gap={2}>
                <Text size="xs" c="orange">
                  {t("result.facetNamesSync.revertLockedList")}
                </Text>
                {lockedItems.map((item) => (
                  <Text key={`${item.number}:${item.written}`} size="xs" c="orange">
                    {item.number}: {item.current} → {item.restored_to}
                  </Text>
                ))}
              </Stack>
            )}
            {changedSince.length > 0 && (
              <Stack gap={2}>
                <Text size="xs" c="orange">
                  {t("result.facetNamesSync.revertChangedSince")}
                </Text>
                {changedSince.map((item) => (
                  <Text key={`${item.number}:${item.written}`} size="xs" c="orange">
                    {item.number}: {item.current} ({item.written} → {item.restored_to})
                  </Text>
                ))}
              </Stack>
            )}
          </Stack>
        );
      })}
      {(result.notes ?? []).map((note) => (
        <Text key={note} size="xs" c="dimmed">
          {note}
        </Text>
      ))}
    </Stack>
  );
}

function FacetDedupCounts({ result }: { result: Extract<TaskResult, { type: "facet_dedup" }> }) {
  const { t } = useTranslation("tasks");
  const autoMerged = result.auto_merged ?? 0;
  const pending = result.pending ?? 0;
  const skipped = result.skipped ?? 0;
  const nameCounts = [
    ["nameRenamed", result.name_renamed ?? 0, "teal"],
    ["nameMerged", result.name_merged ?? 0, "teal"],
    ["namePending", result.name_pending ?? 0, "blue"],
    ["nameNotFound", result.name_not_found ?? 0, "gray"],
    ["nameFailed", result.name_failed ?? 0, "red"],
  ] as const;
  // 开头连续失败时 name_checked 为 0, 失败数仍要看得到.
  const nameShown = nameCounts.filter(([, value]) => value > 0);
  const nameChecked = result.name_checked ?? 0;
  return (
    <Stack gap="xs">
      <Group gap="xs">
        <Badge variant="light" color="teal">
          {t("result.facetDedup.autoMerged", { value: autoMerged })}
        </Badge>
        <Badge variant="light" color="blue">
          {t("result.facetDedup.pending", { value: pending })}
        </Badge>
        {skipped > 0 && (
          <Badge variant="light" color="gray">
            {t("result.facetDedup.skipped", { value: skipped })}
          </Badge>
        )}
      </Group>
      {(nameChecked > 0 || nameShown.length > 0) && (
        <Group gap="xs">
          {nameChecked > 0 && (
            <Badge variant="light" color="gray">
              {t("result.facetDedup.nameChecked", { value: nameChecked })}
            </Badge>
          )}
          {nameShown.map(([key, value, color]) => (
            <Badge key={key} variant="light" color={color}>
              {t(`result.facetDedup.${key}`, { value })}
            </Badge>
          ))}
        </Group>
      )}
      {result.name_check_stopped === true && (
        <Text size="xs" c="dimmed">
          {t("result.facetDedup.nameCheckStopped")}
        </Text>
      )}
      {result.name_check_unavailable === true && (
        <Text size="xs" c="dimmed">
          {t("result.facetDedup.nameCheckUnavailable")}
        </Text>
      )}
      {result.llm_unconfigured === true && (
        <Text size="xs" c="dimmed">
          {t("result.facetDedup.llmUnconfigured")}
        </Text>
      )}
      {result.llm_failed === true && (
        <Text size="xs" c="dimmed">
          {t("result.facetDedup.llmFailed")}
        </Text>
      )}
    </Stack>
  );
}

function CompilationSyncCounts({
  result,
}: {
  result: Extract<TaskResult, { type: "compilation_sync" }>;
}) {
  const { t } = useTranslation("tasks");
  if (result.skipped) {
    return (
      <Text size="sm" c="dimmed">
        {t("result.compilationSync.skipped", { value: result.skipped })}
      </Text>
    );
  }
  return (
    <Stack gap={4}>
      {result.stopped && (
        <Text size="sm" c="yellow">
          {t("result.compilationSync.stopped", { value: result.stopped })}
        </Text>
      )}
      <Text size="sm">
        {t("result.compilationSync.judged", {
          films: result.films_judged ?? 0,
          links: result.links ?? 0,
          tags: result.tags_changed ?? 0,
        })}
      </Text>
      {(result.locked_skipped ?? 0) > 0 && (
        <Text size="sm" c="dimmed">
          {t("result.lockedSkipped", { value: result.locked_skipped ?? 0 })}
        </Text>
      )}
      <Text size="xs" c="dimmed">
        {t("result.compilationSync.lookup", {
          requests: result.requests ?? 0,
          works: result.works ?? 0,
          pending: result.pending ?? 0,
        })}
      </Text>
      {(result.covers ?? 0) > 0 && (
        <Text size="xs" c="dimmed">
          {t("result.compilationSync.covers", { films: result.covers })}
        </Text>
      )}
    </Stack>
  );
}

function PerformerFlagSyncCounts({
  result,
}: {
  result: Extract<TaskResult, { type: "performer_flag_sync" }>;
}) {
  const { t } = useTranslation("tasks");
  return (
    <Stack gap={4}>
      {result.skipped && (
        <Text size="sm" c="dimmed">
          {t("result.performerFlagSync.skipped", { value: result.skipped })}
        </Text>
      )}
      {result.stopped && (
        <Text size="sm" c="red">
          {t("result.performerFlagSync.stopped", { value: result.stopped })}
        </Text>
      )}
      {result.stopped_url && (
        <Text size="xs" c="dimmed" style={{ wordBreak: "break-all" }}>
          {result.stopped_url}
        </Text>
      )}
      {!result.skipped && (
        <Text size="xs" c="dimmed">
          {t("result.performerFlagSync.lists", {
            posts: result.av_somurie_posts ?? 0,
            fetched: result.nhpedia_fetched ?? 0,
            pending: result.nhpedia_pending ?? 0,
            requests: result.requests ?? 0,
          })}
        </Text>
      )}
      {result.recompute_queued && (
        <Text size="xs" c="dimmed">
          {t("result.performerFlagSync.recomputeQueued")}
        </Text>
      )}
    </Stack>
  );
}

function JavlibrarySyncCounts({
  result,
}: {
  result: Extract<TaskResult, { type: "javlibrary_sync" }>;
}) {
  const { t } = useTranslation("tasks");
  if (result.skipped) {
    return (
      <Text size="sm" c="dimmed">
        {t("result.javlibrarySync.skipped", { value: result.skipped })}
      </Text>
    );
  }
  const emby = result.emby_status != null && (
    <Text size="xs" c={result.emby_status === "ok" ? "dimmed" : "red"}>
      {t(`result.javlibrarySync.emby.${result.emby_status}` as never, {
        watched: result.emby_watched ?? 0,
        unrecognized: result.emby_unrecognized ?? 0,
        removed: result.emby_removed ?? 0,
        kept: result.emby_kept ?? 0,
        defaultValue: result.emby_status,
      })}
    </Text>
  );
  if (result.emby_only) {
    return <Stack gap={4}>{emby}</Stack>;
  }
  const failures = Object.entries(result.failures ?? {})
    .map(([category, count]) => `${javlibraryFailureLabel(t as never, category)} ${count}`)
    .join(", ");
  return (
    <Stack gap={4}>
      {result.stopped && (
        <Text size="sm" c={result.stopped === "budget_exhausted" ? "dimmed" : "red"}>
          {t(`result.javlibrarySync.stopped.${result.stopped}` as never, {
            defaultValue: result.stopped,
          })}
        </Text>
      )}
      <Text size="xs" c="dimmed">
        {t("result.javlibrarySync.listed", {
          owned: result.owned_listed ?? 0,
          watched: result.watched_listed ?? 0,
          wanted: result.wanted_listed ?? 0,
        })}
      </Text>
      <Text size="xs" c="dimmed">
        {t("result.javlibrarySync.planned", {
          add: result.planned_add ?? 0,
          remove: result.planned_remove ?? 0,
        })}
      </Text>
      <Text size="xs" c="dimmed">
        {t("result.javlibrarySync.done", {
          added: result.added ?? 0,
          removed: result.removed ?? 0,
          failed: result.failed ?? 0,
        })}
      </Text>
      <Text size="xs" c="dimmed">
        {t("result.javlibrarySync.wanted", {
          added: result.wanted_added ?? 0,
          removed: result.wanted_removed ?? 0,
        })}
      </Text>
      {emby}
      {failures && (
        <Text size="xs" c="red">
          {t("result.javlibrarySync.failures", { value: failures })}
        </Text>
      )}
    </Stack>
  );
}

function JavlibraryWantCounts({
  result,
}: {
  result: Extract<TaskResult, { type: "javlibrary_want" }>;
}) {
  const { t } = useTranslation("tasks");
  if (result.skipped) {
    return (
      <Text size="sm" c="dimmed">
        {t("result.javlibraryWant.skipped", { value: result.skipped })}
      </Text>
    );
  }
  const failures = Object.entries(result.failures ?? {})
    .map(([category, count]) => `${javlibraryFailureLabel(t as never, category)} ${count}`)
    .join(", ");
  return (
    <Stack gap={4}>
      {result.stopped && (
        <Text size="sm" c={result.stopped === "budget_exhausted" ? "dimmed" : "red"}>
          {t(`result.javlibraryWant.stopped.${result.stopped}` as never, {
            defaultValue: result.stopped,
          })}
        </Text>
      )}
      <Text size="xs" c="dimmed">
        {t("result.javlibraryWant.due", { count: result.due ?? 0 })}
      </Text>
      <Text size="xs" c="dimmed">
        {t("result.javlibraryWant.done", {
          added: result.added ?? 0,
          preexisting: result.preexisting ?? 0,
          removed: result.removed ?? 0,
          notOnSite: result.not_on_site ?? 0,
          failed: result.failed ?? 0,
        })}
      </Text>
      {failures && (
        <Text size="xs" c="red">
          {t("result.javlibraryWant.failures", { value: failures })}
        </Text>
      )}
      {result.test_mode && (
        <Text size="xs" c={toneColor("warning")}>
          {t("result.javlibraryWant.testMode")}
        </Text>
      )}
    </Stack>
  );
}

function ForumSearchCounts({ result }: { result: Extract<TaskResult, { type: "forum_search" }> }) {
  const { t } = useTranslation("tasks");
  if (result.skipped) {
    // 跳过不是故障: 登录窗口占着浏览器 / 用户在用电脑而推迟用黄色 (之后会重试), 其余 (总开关 / 额度为 0) 用灰色
    const tone =
      result.stopped === "browser_busy" ||
      result.stopped === "user_active" ||
      result.stopped === "screen_locked"
        ? "warning"
        : "neutral";
    return (
      <Text size="sm" c={toneColor(tone)}>
        {t("result.forumSearch.skipped", { value: result.skipped })}
      </Text>
    );
  }
  const failures = Object.entries(result.failures ?? {})
    .map(([category, count]) => `${forumFailureLabel(t as never, category)} ${count}`) // 类型同下面 JavLibrary 那处
    .join(", ");
  return (
    <Stack gap={4}>
      {result.stopped && (
        <Text size="sm" c={toneColor(result.stopped === "disabled" ? "neutral" : "danger")}>
          {t(`result.forumSearch.stopped.${result.stopped}` as never, {
            defaultValue: result.stopped,
          })}
        </Text>
      )}
      <Text size="xs" c="dimmed">
        {t("result.forumSearch.counts", {
          total: result.numbers_total ?? 0,
          searched: result.searched ?? 0,
          candidates: result.candidates ?? 0,
          downloaded: result.downloaded ?? 0,
          links: result.links ?? 0,
        })}
      </Text>
      {(result.skipped_quota ?? 0) > 0 && (
        <Text size="xs" c="dimmed">
          {t("result.forumSearch.skippedQuota", {
            count: result.skipped_quota,
          })}
        </Text>
      )}
      {(result.skipped_paid ?? 0) > 0 && (
        <Text size="xs" c="dimmed">
          {t("result.forumSearch.skippedPaid", { count: result.skipped_paid })}
        </Text>
      )}
      {(result.skipped_no_permission ?? 0) > 0 && (
        <Text size="xs" c="dimmed">
          {t("result.forumSearch.skippedNoPermission", {
            count: result.skipped_no_permission,
          })}
        </Text>
      )}
      {(result.found_numbers ?? []).length > 0 && (
        <Text size="xs" c="dimmed">
          {t("result.forumSearch.found", {
            numbers: (result.found_numbers ?? []).join(", "),
          })}
        </Text>
      )}
      {(result.boards ?? []).map((board) => (
        <Text key={board.board_id} size="xs" c="dimmed">
          {t(
            board.daily_limit == null
              ? "result.forumSearch.boardUnknown"
              : "result.forumSearch.board",
            {
              name: board.name || board.board_id,
              used: board.used,
              limit: board.daily_limit,
              remaining: board.remaining,
            },
          )}
        </Text>
      ))}
      {failures && (
        <Text size="xs" c={toneColor("danger")}>
          {t("result.forumSearch.failures", { value: failures })}
        </Text>
      )}
    </Stack>
  );
}

function ActorDupMergeCounts({
  result,
}: {
  result: Extract<TaskResult, { type: "actor_dup_merge" }>;
}) {
  const { t } = useTranslation("tasks");
  const groups = result.groups ?? [];
  return (
    <Stack gap={4}>
      <Group gap="xs">
        <Badge variant="light" color="teal">
          {t("result.actorDupMerge.strong", { value: result.strong ?? 0 })}
        </Badge>
        <Badge variant="light" color="yellow">
          {t("result.actorDupMerge.weak", { value: result.weak ?? 0 })}
        </Badge>
        {!result.dry_run && (
          <Badge variant="light" color="blue">
            {t("result.actorDupMerge.merged", {
              value: result.merged_actors ?? 0,
            })}
          </Badge>
        )}
        {!result.dry_run && (result.pending_added ?? 0) > 0 && (
          <Badge variant="light" color="gray">
            {t("result.actorDupMerge.pendingAdded", {
              value: result.pending_added,
            })}
          </Badge>
        )}
      </Group>
      {result.dry_run && (
        <Text size="xs" c="dimmed">
          {t("result.actorDupMerge.dryRun")}
        </Text>
      )}
      {groups.slice(0, 50).map((group) => (
        <Text key={`${group.primary.id}-${group.sources.map((s) => s.id).join("-")}`} size="xs">
          {t(`result.actorDupMerge.verdict.${group.verdict}`)} {group.primary.name} (#
          {group.primary.id}) ← {group.sources.map((s) => `${s.name} (#${s.id})`).join("、")}
          {(group.reasons ?? []).length > 0 ? `: ${(group.reasons ?? []).join("; ")}` : ""}
        </Text>
      ))}
    </Stack>
  );
}

function PerformerFlagRecomputeCounts({
  result,
}: {
  result: Extract<TaskResult, { type: "performer_flag_recompute" }>;
}) {
  const { t } = useTranslation("tasks");
  const films = Object.entries(result.films ?? {}).filter(([level]) => !level.endsWith(":silent"));
  return (
    <Stack gap={4}>
      {result.skipped && (
        <Text size="sm" c="dimmed">
          {t("result.performerFlagRecompute.skipped", {
            value: result.skipped,
          })}
        </Text>
      )}
      <Group gap="xs">
        {films.map(([level, value]) => (
          <Badge key={level} variant="light" color="teal">
            {t(`result.performerFlagSync.level.${level}`, {
              defaultValue: level,
            })}{" "}
            {value}
          </Badge>
        ))}
      </Group>
      <Text size="xs" c="dimmed">
        {t("result.performerFlagSync.judged", {
          films: result.films_judged ?? 0,
          actors: result.actors_judged ?? 0,
        })}
      </Text>
    </Stack>
  );
}

function SourcesBackfillCounts({
  result,
}: {
  result: Extract<TaskResult, { type: "sources_backfill" }>;
}) {
  const { t } = useTranslation("tasks");
  const byBasis = Object.entries(result.written_by_basis ?? {});
  return (
    <Stack gap={4}>
      <Group gap="xs">
        <Badge variant="light" color="teal">
          {t("result.sourcesBackfill.written", { value: result.written ?? 0 })}
        </Badge>
        <Badge variant="light" color="gray">
          {t("result.sourcesBackfill.duplicates", {
            value: result.duplicates ?? 0,
          })}
        </Badge>
        {(result.snapshots_empty ?? 0) > 0 && (
          <Badge variant="light" color="yellow">
            {t("result.sourcesBackfill.empty", {
              value: result.snapshots_empty ?? 0,
            })}
          </Badge>
        )}
        {byBasis.map(([basis, value]) => (
          <Badge key={basis} variant="outline" color="gray">
            {t(`result.sourcesBackfill.basis.${basis}`, {
              defaultValue: basis,
            })}{" "}
            {value}
          </Badge>
        ))}
      </Group>
      <Text size="xs" c="dimmed">
        {t("result.sourcesBackfill.scanned", {
          value: result.metadata_scanned ?? 0,
          snapshots: result.snapshots_seen ?? 0,
        })}
        {" · "}
        {t("result.sourcesBackfill.archive", {
          rows: result.archive_rows ?? 0,
          skipped: result.archive_skipped ?? 0,
        })}
      </Text>
      {result.backup ? (
        <Text size="xs" c="dimmed" style={{ wordBreak: "break-all" }}>
          {t("result.sourcesBackfill.backup", { path: result.backup })}
        </Text>
      ) : null}
    </Stack>
  );
}

function SourcesPagesCheckCounts({
  result,
}: {
  result: Extract<TaskResult, { type: "sources_pages_check" }>;
}) {
  const { t } = useTranslation("tasks");
  const totals = Object.entries(result.totals ?? {}).filter(([, value]) => value > 0);
  const bySite = result.by_site ?? {};
  return (
    <Stack gap={4}>
      {result.rescrape_submitted != null && (
        <Text size="xs">
          {t("result.sourcesPagesCheck.rescrapeSubmitted", { num: result.rescrape_submitted })}
        </Text>
      )}
      {result.pages_without_store ? (
        <Text size="xs" c="dimmed">
          {t("result.sourcesPagesCheck.withoutStore")}
        </Text>
      ) : totals.length === 0 ? (
        <Badge variant="light" color="teal">
          {t("result.sourcesPagesCheck.none")}
        </Badge>
      ) : (
        totals.map(([category, value]) => (
          <Stack key={category} gap={2}>
            <Badge variant="light" color={category === "lost" ? "red" : "yellow"}>
              {t("result.sourcesPagesCheck.totals", {
                category: t(`result.sourcesPagesCheck.category.${category}`, {
                  defaultValue: category,
                }),
                value,
              })}
            </Badge>
            <Text size="xs" c="dimmed">
              {Object.entries(bySite[category] ?? {})
                .map(([site, count]) => `${site} ${count}`)
                .join(" · ")}
            </Text>
            <PagesCheckRescrape category={category} sites={bySite[category] ?? {}} />
          </Stack>
        ))
      )}
    </Stack>
  );
}

// (fork) 「暂时找不到」盘点结果
function SourceGapScanCounts({
  result,
}: {
  result: Extract<TaskResult, { type: "source_gap_scan" }>;
}) {
  const { t } = useTranslation(["tasks", "metadata"]);
  const rows = (["nosource", "partial"] as const).flatMap((state) =>
    Object.entries(result[state] ?? {}).map(([item, count]) => ({ state, item, count })),
  );
  return (
    <Stack gap={4}>
      <Text size="sm">{t("result.sourceGapScan.films", { count: result.films ?? 0 })}</Text>
      {rows.map((row) => (
        <Text key={`${row.state}-${row.item}`} size="sm">
          {t(`result.sourceGapScan.${row.state}`, {
            item: t(`metadata:completeness.items.${row.item}` as never),
            count: row.count,
          })}
        </Text>
      ))}
    </Stack>
  );
}

function LineageBackfillCounts({
  result,
}: {
  result: Extract<TaskResult, { type: "lineage_backfill" }>;
}) {
  const { t } = useTranslation("tasks");
  return (
    <Stack gap={4}>
      <Group gap="xs">
        <Badge variant="light" color="teal">
          {t("result.lineageBackfill.groupSha", {
            value: result.group_sha_filled ?? 0,
          })}
        </Badge>
        <Badge variant="light" color="teal">
          {t("result.lineageBackfill.translations", {
            value: result.translations_matched ?? 0,
          })}
        </Badge>
        {(result.translations_ambiguous ?? 0) > 0 && (
          <Badge variant="light" color="yellow">
            {t("result.lineageBackfill.ambiguous", {
              value: result.translations_ambiguous ?? 0,
            })}
          </Badge>
        )}
        {(result.unmatched_fields ?? 0) > 0 && (
          <Badge variant="light" color="gray">
            {t("result.lineageBackfill.unmatched", {
              value: result.unmatched_fields ?? 0,
            })}
          </Badge>
        )}
        <Badge variant="outline" color="gray">
          {t("result.lineageBackfill.already", {
            value: result.already_recorded ?? 0,
          })}
        </Badge>
      </Group>
      <Text size="xs" c="dimmed">
        {t("result.lineageBackfill.scanned", {
          value: result.metadata_scanned ?? 0,
        })}
      </Text>
    </Stack>
  );
}

function RecomputeCounts({ result }: { result: Extract<TaskResult, { type: "recompute" }> }) {
  const { t } = useTranslation("tasks");
  // (fork) 内部写操作名换成说明, 并带上各自的片数.
  const blocked = Object.entries(result.blocked_side_effects ?? {}).map(
    ([name, n]) => `${t(`result.recompute.blockedName.${name}`, { defaultValue: name })} ${n}`,
  );
  return (
    <Stack gap={4}>
      {result.affected_only && (
        <Text size="xs">{t("result.recompute.affectedOnly", { value: result.total ?? 0 })}</Text>
      )}
      <Group gap="xs">
        <Badge variant="light" color="teal">
          {t("result.recompute.same", { value: result.same ?? 0 })}
        </Badge>
        {(result.differs ?? 0) > 0 && (
          <Badge variant="light" color="yellow">
            {t("result.recompute.differs", { value: result.differs ?? 0 })}
          </Badge>
        )}
        {(result.needs_model ?? 0) > 0 && (
          <Badge variant="light" color="gray">
            {t("result.recompute.needsModel", {
              value: result.needs_model ?? 0,
            })}
          </Badge>
        )}
        {(result.failed ?? 0) > 0 && (
          <Badge variant="light" color="red">
            {t("result.recompute.failed", { value: result.failed ?? 0 })}
          </Badge>
        )}
      </Group>
      <Text size="xs" c="dimmed">
        {t("result.recompute.done", { value: result.done ?? 0 })}
        {" / "}
        {t("result.recompute.total", { value: result.total ?? 0 })}
        {" · "}
        {t("result.recompute.duration", {
          value: (result.duration_s ?? 0).toFixed(1),
        })}
      </Text>
      {result.complete === false && (
        <Text size="xs" c="yellow">
          {t("result.recompute.incomplete")}
        </Text>
      )}
      {blocked.length > 0 && (
        <Text size="xs" c="dimmed">
          {t("result.recompute.blocked", { list: blocked.join(", ") })}
        </Text>
      )}
    </Stack>
  );
}

function OutputsCheckCounts({
  result,
}: {
  result: Extract<TaskResult, { type: "outputs_check" }>;
}) {
  const { t } = useTranslation("tasks");
  const roots = result.unreachable_roots ?? [];
  const problems = result.problems ?? [];
  return (
    <Stack gap={4}>
      <Group gap="xs">
        <Badge variant="light" color="teal">
          {t("result.outputsCheck.ok", { value: result.ok ?? 0 })}
        </Badge>
        {(result.missing ?? 0) > 0 && (
          <Badge variant="light" color="red">
            {t("result.outputsCheck.missing", { value: result.missing ?? 0 })}
          </Badge>
        )}
        {(result.modified ?? 0) > 0 && (
          <Badge variant="light" color="yellow">
            {t("result.outputsCheck.modified", { value: result.modified ?? 0 })}
          </Badge>
        )}
        {(result.replaced ?? 0) > 0 && (
          <Badge variant="light" color="red">
            {t("result.outputsCheck.replaced", { value: result.replaced ?? 0 })}
          </Badge>
        )}
        {(result.unreadable ?? 0) > 0 && (
          <Badge variant="light" color="yellow">
            {t("result.outputsCheck.unreadable", {
              value: result.unreadable ?? 0,
            })}
          </Badge>
        )}
      </Group>
      <Text size="xs" c="dimmed">
        {t("result.outputsCheck.scanned", { value: result.scanned ?? 0 })}
        {" · "}
        {t("result.outputsCheck.duration", {
          value: (result.duration_s ?? 0).toFixed(1),
        })}
      </Text>
      {(result.unrecorded ?? 0) > 0 && (
        <Text size="xs" c="red">
          {t("result.outputsCheck.unrecorded", {
            value: result.unrecorded ?? 0,
          })}
        </Text>
      )}
      {roots.length > 0 && (
        <Text size="xs" c="yellow" style={{ wordBreak: "break-all" }}>
          {t("result.outputsCheck.unreachableRoots", {
            roots: roots.join(", "),
          })}
        </Text>
      )}
      {problems.slice(0, 20).map((p) => (
        <Text key={p.id} size="xs" style={{ wordBreak: "break-all" }}>
          {t(`result.outputsCheck.status.${p.status}`, {
            defaultValue: p.status,
          })}
          : {p.path}
        </Text>
      ))}
      {result.truncated ? (
        <Text size="xs" c="dimmed">
          {t("result.outputsCheck.truncated")}
        </Text>
      ) : null}
    </Stack>
  );
}

function OutputsStaleCheckCounts({
  result,
}: {
  result: Extract<TaskResult, { type: "outputs_stale_check" }>;
}) {
  const { t } = useTranslation(["tasks", "dataUsage"]);
  const counts = result.counts ?? {};
  const problems = result.problems ?? [];
  const fields = Object.entries(result.by_field ?? {});
  // (fork) 字段名、状态与影片详情「已写到 NAS」用同一套文案.
  const fieldName = (name: string) =>
    t(`dataUsage:outputs.stale.fields.${name}`, { defaultValue: name });
  return (
    <Stack gap={4}>
      <Group gap="xs">
        {Object.entries(counts).map(([status, value]) => (
          <Badge
            key={status}
            variant="light"
            color={status === "stale_values" || status === "stale_settings" ? "yellow" : "teal"}
          >
            {t(`result.outputsStaleCheck.status.${status}`, {
              defaultValue: status,
            })}{" "}
            {value}
          </Badge>
        ))}
      </Group>
      <Text size="xs" c="dimmed">
        {t("result.outputsStaleCheck.checked", { value: result.checked ?? 0 })}
        {" · "}
        {t("result.outputsStaleCheck.duration", {
          value: (result.duration_s ?? 0).toFixed(1),
        })}
      </Text>
      {fields.length > 0 && (
        <Text size="xs">
          {t("result.outputsStaleCheck.byField", {
            list: fields.map(([name, n]) => `${fieldName(name)} ${n}`).join(", "),
          })}
        </Text>
      )}
      {problems.slice(0, 20).map((p) => (
        <Text key={p.id} size="xs" style={{ wordBreak: "break-all" }}>
          {p.number ?? p.path}:{" "}
          {(p.changed_fields ?? []).map(fieldName).join(", ") ||
            t(`dataUsage:outputs.stale.status.${p.status}`, { defaultValue: p.status })}
        </Text>
      ))}
      {result.truncated ? (
        <Text size="xs" c="dimmed">
          {t("result.outputsStaleCheck.truncated")}
        </Text>
      ) : null}
    </Stack>
  );
}

function VideoInfoCounts({
  result,
}: {
  result: Extract<TaskResult, { type: "video_info_backfill" }>;
}) {
  const { t } = useTranslation("tasks");
  const unreadable = result.unreadable ?? 0;
  const flagged = result.duration_flagged ?? 0;
  const untrusted = result.untrusted ?? 0;
  const subtitlesJudged = result.subtitles_judged ?? 0; // (fork) 只重判字幕的任务
  return (
    <Group gap="xs">
      {subtitlesJudged > 0 ? (
        <>
          <Badge variant="light" color="teal">
            {t("result.videoInfo.subtitlesJudged", { value: subtitlesJudged })}
          </Badge>
          <Badge variant="light" color="gray">
            {t("result.videoInfo.subtitlesChanged", {
              value: result.subtitles_changed ?? 0,
            })}
          </Badge>
        </>
      ) : (
        <>
          <Badge variant="light" color="teal">
            {t("result.videoInfo.probed", { value: result.probed ?? 0 })}
          </Badge>
          <Badge variant="light" color="gray">
            {t("result.videoInfo.skipped", { value: result.skipped ?? 0 })}
          </Badge>
        </>
      )}
      {unreadable > 0 && (
        <Badge variant="light" color="yellow">
          {t("result.videoInfo.unreadable", { value: unreadable })}
        </Badge>
      )}
      {untrusted > 0 && (
        <Badge variant="light" color="gray">
          {t("result.videoInfo.untrusted", { value: untrusted })}
        </Badge>
      )}
      {flagged > 0 && (
        <Badge variant="light" color="yellow">
          {t("result.videoInfo.flagged", { value: flagged })}
        </Badge>
      )}
    </Group>
  );
}

function RefreshDeferred({ count }: { count: number }) {
  const { t } = useTranslation("tasks");
  if (count <= 0) return null;
  return (
    <Text size="sm" c="dimmed">
      {t("result.fileMarksDeferred", { count })}
    </Text>
  );
}

/** (fork) 看不到但没删的文件记录: 库文件夹读不到, 或一次消失的数量异常. */
function MissingKept({ count }: { count: number }) {
  const { t } = useTranslation("tasks");
  if (count <= 0) return null;
  return (
    <Text size="sm" c="orange">
      {t("result.missingKept", { count })}
    </Text>
  );
}

function fileMarksColor(value: string) {
  if (value === "failed") return "red";
  return value.startsWith("skipped") || value === "no_nfo" ? "gray" : "teal";
}

function FileMarksSummary({ result }: { result: Extract<TaskResult, { type: "file_marks" }> }) {
  const { t } = useTranslation("tasks");
  const outcome = (value: string) =>
    t(`result.fileMarks.outcome.${value}`, { defaultValue: value });
  const parts: { key: "nfo" | "poster" | "thumb"; value: string }[] = [];
  if (result.nfo) parts.push({ key: "nfo", value: result.nfo });
  if (result.poster) parts.push({ key: "poster", value: result.poster });
  if (result.thumb) parts.push({ key: "thumb", value: result.thumb });
  return (
    <Stack gap={4}>
      {result.trigger && (
        <Text size="sm" c="dimmed">
          {t("result.fileMarks.trigger", { value: result.trigger })}
        </Text>
      )}
      {result.skipped && (
        <Text size="sm" c="dimmed">
          {t("result.fileMarks.skipped", { value: result.skipped })}
        </Text>
      )}
      {parts.length > 0 && (
        <Group gap="xs">
          {parts.map((part) => (
            <Badge key={part.key} variant="light" color={fileMarksColor(part.value)}>
              {t(`result.fileMarks.${part.key}`, {
                value: outcome(part.value),
              })}
            </Badge>
          ))}
        </Group>
      )}
      {(result.nfo_added ?? []).length > 0 && (
        <Text size="xs" c="dimmed">
          {t("result.fileMarks.added", {
            value: (result.nfo_added ?? []).join(", "),
          })}
        </Text>
      )}
      {(result.nfo_removed ?? []).length > 0 && (
        <Text size="xs" c="dimmed">
          {t("result.fileMarks.removed", {
            value: (result.nfo_removed ?? []).join(", "),
          })}
        </Text>
      )}
      {(result.notes ?? []).map((note) => (
        <Text key={note} size="xs" c="dimmed">
          {note}
        </Text>
      ))}
    </Stack>
  );
}

function NfoFieldSyncCounts({
  result,
}: {
  result: Extract<TaskResult, { type: "nfo_field_sync" }>;
}) {
  const { t } = useTranslation("tasks");
  const notFound = result.not_found ?? 0;
  const failed = result.failed ?? 0;
  const reorganize = result.reorganize_tasks ?? 0;
  const skipped = result.skipped_unorganized ?? 0;
  const problems = result.problems ?? []; // (fork) 没改成的逐项: 番号 路径: 原因
  return (
    <Stack gap={4}>
      <Group gap="xs">
        <Badge variant="light" color="teal">
          {t("result.nfoSync.patched", { value: result.patched ?? 0 })}
        </Badge>
        <Badge variant="light" color="gray">
          {t("result.nfoSync.unchanged", { value: result.unchanged ?? 0 })}
        </Badge>
        {notFound > 0 && (
          <Badge variant="light" color="yellow">
            {t("result.nfoSync.notFound", { value: notFound })}
          </Badge>
        )}
        {skipped > 0 && (
          <Badge variant="light" color="gray">
            {t("result.nfoSync.skippedUnorganized", { value: skipped })}
          </Badge>
        )}
        {failed > 0 && (
          <Badge variant="light" color="red">
            {t("result.nfoSync.failed", { value: failed })}
          </Badge>
        )}
        {reorganize > 0 && (
          <Badge variant="light" color="blue">
            {t("result.nfoSync.reorganize", { value: reorganize })}
          </Badge>
        )}
      </Group>
      {problems.slice(0, 20).map((p) => (
        <Text key={p} size="xs" c="orange" style={{ wordBreak: "break-all" }}>
          {p}
        </Text>
      ))}
    </Stack>
  );
}

export function GenreCanonicalizeCounts({
  result,
}: {
  result: Extract<TaskResult, { type: "genre_canonicalize" }>;
}) {
  const { t } = useTranslation("tasks");
  return (
    <Group gap="xs">
      {result.dry_run && (
        <Badge variant="filled" color="yellow">
          {t("result.genreCanonicalize.preview")}
        </Badge>
      )}
      <Badge variant="light" color="blue">
        {t("result.genreCanonicalize.filmsChanged", {
          value: result.films_changed ?? 0,
        })}
      </Badge>
      <Badge variant="light" color="gray">
        {t("result.genreCanonicalize.tagsBefore", {
          value: result.tags_before ?? 0,
        })}
      </Badge>
      <Badge variant="light" color="gray">
        {t("result.genreCanonicalize.tagsAfter", {
          value: result.tags_after ?? 0,
        })}
      </Badge>
      <Badge variant="light" color="teal">
        {t("result.genreCanonicalize.mapped", { value: result.mapped ?? 0 })}
      </Badge>
      <Badge variant="light" color="teal">
        {t("result.genreCanonicalize.attrDropped", {
          value: result.attr_dropped ?? 0,
        })}
      </Badge>
      <Badge variant="light" color="teal">
        {t("result.genreCanonicalize.kept", { value: result.kept ?? 0 })}
      </Badge>
      <Badge variant="light" color="yellow">
        {t("result.genreCanonicalize.pendingReview", {
          value: result.pending_review ?? 0,
        })}
      </Badge>
      {result.miss_rate != null &&
        (
          [
            ["hitTable", result.hit_table],
            ["hitSeed", result.hit_seed],
            ["hitManual", result.hit_manual],
            ["hitLlm", result.hit_llm],
            ["hitLearned", result.hit_learned],
            ["newLlm", result.new_llm],
          ] as const
        ).map(([key, value]) => (
          <Badge key={key} variant="light" color="blue">
            {t(`result.genreCanonicalize.${key}`, { value: value ?? 0 })}
          </Badge>
        ))}
      {result.backup && (
        <Text size="xs" c="dimmed">
          {t("result.genreCanonicalize.backup", { value: result.backup })}
        </Text>
      )}
      {result.miss_rate != null && (
        <Badge variant="light" color="yellow">
          {t("result.genreCanonicalize.missRate", {
            value: Math.round(result.miss_rate * 1000) / 10,
          })}
        </Badge>
      )}
      {(result.llm_decided ?? 0) > 0 && (
        <Badge variant="light" color="grape">
          {t("result.genreCanonicalize.llmDecided", {
            value: result.llm_decided ?? 0,
          })}
        </Badge>
      )}
      {(result.seeded ?? 0) > 0 && (
        <Badge variant="light" color="gray">
          {t("result.genreCanonicalize.seeded", { value: result.seeded ?? 0 })}
        </Badge>
      )}
      {(result.blocked ?? 0) > 0 && (
        <Badge variant="light" color="gray">
          {t("result.genreCanonicalize.blocked", {
            value: result.blocked ?? 0,
          })}
        </Badge>
      )}
      {(result.split ?? 0) > 0 && (
        <Badge variant="light" color="gray">
          {t("result.genreCanonicalize.split", { value: result.split ?? 0 })}
        </Badge>
      )}
      {(result.locked_skipped ?? 0) > 0 && (
        <Badge variant="light" color="yellow">
          {t("result.lockedSkipped", { value: result.locked_skipped ?? 0 })}
        </Badge>
      )}
      {(result.translation_failed ?? 0) > 0 && (
        <Badge variant="light" color="red">
          {t("result.genreCanonicalize.translationFailed", {
            value: result.translation_failed ?? 0,
          })}
        </Badge>
      )}
    </Group>
  );
}

function NfoTagRepairCounts({
  result,
}: {
  result: Extract<TaskResult, { type: "nfo_tag_repair" }>;
}) {
  const { t } = useTranslation("tasks");
  const skipped = result.glued_unknown_skipped ?? 0;
  return (
    <Group gap="xs">
      <Badge variant="light" color="blue">
        {t("result.nfoTagRepair.filmsChanged", {
          value: result.films_changed ?? 0,
        })}
      </Badge>
      <Badge variant="light" color="teal">
        {t("result.nfoTagRepair.marksRemoved", {
          value: result.marks_removed ?? 0,
        })}
      </Badge>
      <Badge variant="light" color="teal">
        {t("result.nfoTagRepair.prefixesRemoved", {
          value: result.prefixes_removed ?? 0,
        })}
      </Badge>
      <Badge variant="light" color="teal">
        {t("result.nfoTagRepair.promosRemoved", {
          value: result.promos_removed ?? 0,
        })}
      </Badge>
      <Badge variant="light" color="blue">
        {t("result.nfoTagRepair.gluedSplit", {
          value: result.glued_split ?? 0,
        })}
      </Badge>
      {(result.locked_skipped ?? 0) > 0 && (
        <Badge variant="light" color="yellow">
          {t("result.lockedSkipped", { value: result.locked_skipped ?? 0 })}
        </Badge>
      )}
      <Badge variant="light" color="gray">
        {t("result.nfoTagRepair.tagsDeleted", {
          value: result.tags_deleted ?? 0,
        })}
      </Badge>
      {(result.reviews_cleaned ?? 0) > 0 && (
        <Badge variant="light" color="gray">
          {t("result.nfoTagRepair.reviewsCleaned", {
            value: result.reviews_cleaned ?? 0,
          })}
        </Badge>
      )}
      {(result.glued_blocked ?? 0) > 0 && (
        <Badge variant="light" color="yellow">
          {t("result.nfoTagRepair.gluedBlocked", {
            value: result.glued_blocked ?? 0,
          })}
        </Badge>
      )}
      {(result.translations_deleted ?? 0) > 0 && (
        <Badge variant="light" color="gray">
          {t("result.nfoTagRepair.translationsDeleted", {
            value: result.translations_deleted ?? 0,
          })}
        </Badge>
      )}
      <Badge variant="light" color="gray">
        {t("result.nfoTagRepair.nfoSyncTasks", {
          value: result.nfo_sync_tasks ?? 0,
        })}
      </Badge>
      {skipped > 0 && (
        <Badge variant="light" color="yellow">
          {t("result.nfoTagRepair.gluedUnknownSkipped", { value: skipped })}
        </Badge>
      )}
    </Group>
  );
}

function TagTranslationRepairCounts({
  result,
}: {
  result: Extract<TaskResult, { type: "tag_translation_repair" }>;
}) {
  const { t } = useTranslation("tasks");
  const ambiguous = result.ambiguous_skipped ?? 0;
  const warnings = [
    ["unverifiable", result.unverifiable_skipped ?? 0],
    ["ruleSkipped", result.rule_skipped ?? 0],
    ["moveFailed", result.move_failed ?? 0],
  ] as const;
  return (
    <Group gap="xs">
      <Badge variant="light" color="teal">
        {t("result.tagRepair.translationsDeleted", {
          value: result.translations_deleted ?? 0,
        })}
      </Badge>
      <Badge variant="light" color="teal">
        {t("result.tagRepair.rulesDeleted", {
          value: result.alias_rules_deleted ?? 0,
        })}
      </Badge>
      {(result.kept_manual_alias_rules?.length ?? 0) > 0 && (
        <Tooltip multiline maw={320} label={result.kept_manual_alias_rules?.join("; ")}>
          <Badge variant="light" color="yellow">
            {t("result.tagRepair.manualRulesKept", {
              value: result.kept_manual_alias_rules?.length ?? 0,
            })}
          </Badge>
        </Tooltip>
      )}
      <Badge variant="light" color="blue">
        {t("result.tagRepair.tagsChanged", { value: result.tags_changed ?? 0 })}
      </Badge>
      <Badge variant="light" color="blue">
        {t("result.tagRepair.metadataAffected", {
          value: result.metadata_affected ?? 0,
        })}
      </Badge>
      <Badge variant="light" color="gray">
        {t("result.tagRepair.nfoSyncTasks", {
          value: result.nfo_sync_tasks ?? 0,
        })}
      </Badge>
      <Badge variant="light" color="blue">
        {t("result.tagRepair.filmsReverted", {
          value: result.films_reverted ?? 0,
        })}
      </Badge>
      <Badge variant="light" color="blue">
        {t("result.tagRepair.filmsDeduped", {
          value: result.films_deduped ?? 0,
        })}
      </Badge>
      {(result.locked_skipped ?? 0) > 0 && (
        <Badge variant="light" color="yellow">
          {t("result.lockedSkipped", { value: result.locked_skipped ?? 0 })}
        </Badge>
      )}
      {ambiguous > 0 && (
        <Badge variant="light" color="yellow">
          {t("result.tagRepair.ambiguous", { value: ambiguous })}
        </Badge>
      )}
      {warnings.map(
        ([key, value]) =>
          value > 0 && (
            <Badge key={key} variant="light" color="yellow">
              {t(`result.tagRepair.${key}`, { value })}
            </Badge>
          ),
      )}
    </Group>
  );
}

function ActorOverviewTranslateCounts({
  result,
}: {
  result: Extract<TaskResult, { type: "actor_overview_translate" }>;
}) {
  const { t } = useTranslation(["tasks", "metadata"]);
  const badges = [
    ["requested", result.requested ?? 0, "gray"],
    ["translated", result.translated ?? 0, "teal"],
    ["skipped", result.skipped ?? 0, "gray"],
    ["unchanged", result.unchanged ?? 0, "gray"],
    ["failed", result.failed ?? 0, "yellow"],
  ] as const;
  const failures = result.failures ?? [];
  return (
    <Stack gap="xs">
      <Group gap="xs">
        {badges.map(([key, value, color]) => (
          <Badge key={key} variant="light" color={color}>
            {t(`result.actorOverview.${key}`, { value })}
          </Badge>
        ))}
      </Group>
      {result.note && (
        <Text size="xs" c="dimmed">
          {result.note}
        </Text>
      )}
      {failures.map((line) => (
        <Text key={line} size="xs" c="yellow">
          {translationFailureLine(t as unknown as (key: string) => string, line)}
        </Text>
      ))}
    </Stack>
  );
}

function TagTranslateLeftoverCounts({
  result,
}: {
  result: Extract<TaskResult, { type: "tag_translate_leftover" }>;
}) {
  const { t } = useTranslation("tasks");
  const items = result.items ?? [];
  const badges = [
    ["candidates", result.candidates ?? 0, "gray"],
    ["translated", result.translated ?? 0, "teal"],
    ["merged", result.merged ?? 0, "teal"],
    ["tagsChanged", result.tags_changed ?? 0, "blue"],
    ["metadataAffected", result.metadata_affected ?? 0, "blue"],
    ["nfoSyncTasks", result.nfo_sync_tasks ?? 0, "gray"],
    ["failed", result.failed ?? 0, "yellow"],
    ["skipped", result.skipped ?? 0, "yellow"],
  ] as const;
  return (
    <Stack gap="xs">
      <Group gap="xs">
        {result.dry_run && (
          <Badge variant="light" color="yellow">
            {t("result.tagLeftover.dryRun")}
          </Badge>
        )}
        {badges.map(([key, value, color]) => (
          <Badge key={key} variant="light" color={color}>
            {t(`result.tagLeftover.${key}`, { value })}
          </Badge>
        ))}
        {(result.locked_skipped ?? 0) > 0 && (
          <Badge variant="light" color="yellow">
            {t("result.lockedSkipped", { value: result.locked_skipped ?? 0 })}
          </Badge>
        )}
      </Group>
      {result.nfo_sync_disabled && (
        <Text size="xs" c="yellow">
          {t("result.tagLeftover.nfoSyncDisabled")}
        </Text>
      )}
      {result.backup && (
        <Text size="xs" c="dimmed">
          {t("result.tagLeftover.backup", { value: result.backup })}
        </Text>
      )}
      {items.length > 0 && (
        <ScrollArea.Autosize mah={240}>
          <Stack gap={2}>
            {items.map((item) => (
              <Text key={item.source} size="xs">
                {item.source} → {item.new_name ?? item.translated ?? "?"} (
                {t("result.tagLeftover.films", { count: item.films ?? 0 })}
                {item.merged ? `, ${t("result.tagLeftover.merge")}` : ""}) ·{" "}
                {t(`result.tagLeftover.status.${item.status}`)}
                {item.reason ? `: ${item.reason}` : ""}
              </Text>
            ))}
          </Stack>
        </ScrollArea.Autosize>
      )}
    </Stack>
  );
}

function ReviewRejudgeCounts({
  result,
  taskId,
}: {
  result: Extract<TaskResult, { type: "review_rejudge" }>;
  taskId: number | undefined;
}) {
  const { t } = useTranslation("tasks");
  const undo = useUndoRejudgeTask();
  const applied = result.applied ?? {};
  const appliedTotal = Object.values(applied).reduce((sum, n) => sum + n, 0);
  if (result.stale === true) {
    const id = taskId ?? result.task_id;
    // (fork) 被打断后续做才发现过期: 上一轮已经写下的行照样给撤销
    return (
      <Group gap="xs">
        <Badge variant="light" color="yellow">
          {appliedTotal > 0
            ? t("result.reviewRejudge.staleWritten", { value: appliedTotal })
            : t("result.reviewRejudge.stale")}
        </Badge>
        {id != null && <FailedRejudgeUndo taskId={id} />}
      </Group>
    );
  }
  if (result.preview != null) {
    // 只预估的任务 (没写库): 不显示「自动 0 / 撤回 0」这种像是执行过的数字, 只列预估各结果的计数.
    const counts = result.preview.counts;
    return (
      <Group gap="xs">
        <Badge variant="light" color="blue">
          {t("result.reviewRejudge.previewOnly", {
            total: result.preview.total,
          })}
        </Badge>
        {Object.entries(counts)
          .filter(([, n]) => n > 0)
          .map(([name, n]) => (
            <Badge key={name} variant="light" color="gray">
              {t(`result.reviewRejudge.outcome.${name}`, { defaultValue: name })} {n}
            </Badge>
          ))}
      </Group>
    );
  }
  return (
    <Group gap="xs">
      <Badge variant="light" color="teal">
        {t("result.reviewRejudge.auto", { value: applied.auto ?? 0 })}
      </Badge>
      <Badge variant="light" color="gray">
        {t("result.reviewRejudge.withdraw", { value: applied.withdraw ?? 0 })}
      </Badge>
      <Badge variant="light" color="gray">
        {t("result.reviewRejudge.retag", { value: applied.retag ?? 0 })}
      </Badge>
      {(result.skipped_changed ?? 0) > 0 && (
        <Badge variant="light" color="yellow">
          {t("result.reviewRejudge.skipped", { value: result.skipped_changed })}
        </Badge>
      )}
      {(result.skipped_groups ?? []).length > 0 && (
        <Text size="xs" c="dimmed">
          {t("result.reviewRejudge.groupsSkipped", {
            num: (result.skipped_groups ?? []).length,
          })}
        </Text>
      )}
      {appliedTotal > 0 && (taskId ?? result.task_id) != null && (
        <Tooltip label={t("result.reviewRejudge.undoHint")} multiline maw={320}>
          <Button
            size="compact-xs"
            variant="light"
            color={toneColor("neutral")}
            loading={undo.undoing}
            onClick={() => {
              const id = taskId ?? result.task_id;
              if (id != null) undo.undoTask(id);
            }}
          >
            {t("result.reviewRejudge.undo", { num: appliedTotal })}
          </Button>
        </Tooltip>
      )}
    </Group>
  );
}

function PosterUpscaleCounts({
  result,
}: {
  result: Extract<TaskResult, { type: "poster_upscale" }>;
}) {
  const { t } = useTranslation("tasks");
  const failedTotal =
    (result.failed ?? 0) + (result.place_failed ?? 0) + (result.repair_failed ?? 0);
  if (result.enabled === false) {
    return (
      <Badge variant="light" color="yellow">
        {t("result.posterUpscale.disabled")}
      </Badge>
    );
  }
  return (
    <Group gap="xs">
      {(result.remaining ?? 0) > 0 && (
        <Badge variant="light" color="yellow">
          {t("result.posterUpscale.stopped", { value: result.remaining })}
        </Badge>
      )}
      {(result.repaired ?? 0) > 0 && (
        <Badge variant="light" color="grape">
          {t("result.posterUpscale.repaired", { value: result.repaired })}
        </Badge>
      )}
      {(result.recropped ?? 0) > 0 && (
        <Badge variant="light" color="grape">
          {t("result.posterUpscale.recropped", { value: result.recropped })}
        </Badge>
      )}
      {(result.place_pending ?? 0) > 0 && (
        <Badge variant="light" color="yellow">
          {t("result.posterUpscale.placePending", {
            value: result.place_pending,
          })}
        </Badge>
      )}
      {result.stop_reason === "outside_window" && (
        <Badge variant="light" color="gray">
          {t("result.posterUpscale.outsideWindow")}
        </Badge>
      )}
      {result.stop_reason === "repair_aborted" && (
        <Badge variant="light" color="red">
          {t("result.posterUpscale.repairAborted")}
        </Badge>
      )}
      {result.stop_reason === "gpu_busy" && (
        <Badge variant="light" color="yellow">
          {t("result.posterUpscale.gpuBusy")}
        </Badge>
      )}
      {result.stop_reason === "sr_disabled" && (
        <Badge variant="light" color="gray">
          {t("result.posterUpscale.switchedOff")}
        </Badge>
      )}
      <Badge variant="light" color="teal">
        {t("result.posterUpscale.upscaled", { value: result.upscaled ?? 0 })}
      </Badge>
      <Badge variant="light" color="blue">
        {t("result.posterUpscale.placed", { value: result.placed ?? 0 })}
      </Badge>
      {(result.skipped ?? 0) > 0 && (
        <Badge variant="light" color="gray">
          {t("result.posterUpscale.skipped", { value: result.skipped ?? 0 })}
        </Badge>
      )}
      {failedTotal > 0 && (
        <Badge variant="light" color="red">
          {t("result.posterUpscale.failed", { value: failedTotal })}
        </Badge>
      )}
    </Group>
  );
}

function SeriesRefreshCounts({
  result,
}: {
  result: Extract<TaskResult, { type: "series_refresh" }>;
}) {
  const { t } = useTranslation("tasks");
  return (
    <Group gap="xs">
      <Badge variant="light" color="teal">
        {t("result.seriesRefreshed", { value: result.refreshed })}
      </Badge>
      <Badge variant="light" color="blue">
        {t("result.seriesNewWorks", { value: result.new_works })}
      </Badge>
      {result.resolved > 0 && (
        <Badge variant="light" color="gray">
          {t("result.seriesResolved", { value: result.resolved })}
        </Badge>
      )}
      {result.unresolved > 0 && (
        <Badge variant="light" color="yellow">
          {t("result.seriesUnresolved", { value: result.unresolved })}
        </Badge>
      )}
      {result.failed > 0 && (
        <Badge variant="light" color="red">
          {t("result.seriesFailed", { value: result.failed })}
        </Badge>
      )}
    </Group>
  );
}

function ActorPushSummary({ result }: { result: Extract<TaskResult, { type: "actor_push" }> }) {
  const { t } = useTranslation("tasks");
  return (
    <Stack gap="xs">
      <Group gap="xs">
        <Badge variant="light" color="blue">
          {t("result.actorPushMatched", { value: result.matched })}
        </Badge>
        <Badge variant="light" color="teal">
          {t("result.actorPushUpdated", { value: result.updated })}
        </Badge>
        <Badge variant="light" color="teal">
          {t("result.actorPushImages", { value: result.images })}
        </Badge>
        {result.skipped > 0 && (
          <Badge variant="light" color="gray">
            {t("result.actorPushSkipped", { value: result.skipped })}
          </Badge>
        )}
        {result.not_found > 0 && (
          <Badge variant="light" color="yellow">
            {t("result.actorPushNotFound", { value: result.not_found })}
          </Badge>
        )}
        {result.no_image > 0 && (
          <Badge variant="light" color="gray">
            {t("result.actorPushNoImage", { value: result.no_image })}
          </Badge>
        )}
        {result.missing > 0 && (
          <Badge variant="light" color="yellow">
            {t("result.actorPushMissing", { value: result.missing })}
          </Badge>
        )}
        {result.failed > 0 && (
          <Badge variant="light" color="red">
            {t("result.actorPushFailed", { value: result.failed })}
          </Badge>
        )}
      </Group>
      {result.failures.map((failure, index) => (
        <Text key={`${failure}-${index}`} size="sm" c="red">
          {failure}
        </Text>
      ))}
    </Stack>
  );
}

function BenchmarkFigures({
  result,
}: {
  result: Extract<TaskResult, { type: "semantic_benchmark" }>;
}) {
  const { t } = useTranslation("tasks");
  return (
    <>
      <Text size="sm">
        {t("benchmark.imagesPerSecond", {
          value: result.images_per_second.toFixed(1),
        })}
      </Text>
      <Text size="sm">{t("benchmark.queryMs", { value: result.query_ms.toFixed(1) })}</Text>
      <Text size="sm" c="dimmed">
        {t("benchmark.samples", { count: result.samples })}
      </Text>
    </>
  );
}

function ResultHeadline({
  headline,
  failed,
}: {
  headline: string | null | undefined;
  failed: boolean;
}) {
  const { t } = useTranslation("tasks");

  if (headline == null) {
    return null;
  }

  return failed ? (
    <Alert
      color="red"
      variant="light"
      icon={<IconAlertCircle size={16} />}
      title={t("result.headline")}
    >
      <Text size="sm" style={{ whiteSpace: "pre-wrap" }}>
        {headline}
      </Text>
    </Alert>
  ) : (
    <Text size="sm" style={{ whiteSpace: "pre-wrap" }}>
      {headline}
    </Text>
  );
}

function MetadataLink({ metadataId }: { metadataId: number | null }) {
  const { t } = useTranslation("tasks");

  if (metadataId == null) {
    return null;
  }

  return (
    <Group gap="sm" wrap="nowrap">
      <ThemeIcon size="md" radius="md" variant="light" color="teal">
        <IconExternalLink size={14} />
      </ThemeIcon>
      <div style={{ minWidth: 0 }}>
        <Text size="xs" c="dimmed" lh={1.3}>
          {t("result.metadata")}
        </Text>
        <OriginLink kind="meta" id={metadataId} style={{ textDecoration: "none" }}>
          <Text component="span" size="sm" fw={600} c="var(--mantine-color-anchor)">
            {t("result.viewMetadata", { id: metadataId })}
          </Text>
        </OriginLink>
      </div>
    </Group>
  );
}

function ActorLink({ actorId }: { actorId: number | null | undefined }) {
  const { t } = useTranslation("tasks");

  if (actorId == null) {
    return null;
  }

  return (
    <Group gap="sm" wrap="nowrap">
      <ThemeIcon size="md" radius="md" variant="light" color="teal">
        <IconUser size={14} />
      </ThemeIcon>
      <div style={{ minWidth: 0 }}>
        <Text size="xs" c="dimmed" lh={1.3}>
          {t("result.actor")}
        </Text>
        <OriginLink kind="actor" id={actorId} style={{ textDecoration: "none" }}>
          <Text component="span" size="sm" fw={600} c="var(--mantine-color-anchor)">
            {t("result.viewActor", { id: actorId })}
          </Text>
        </OriginLink>
      </div>
    </Group>
  );
}

function EmptyHint({ visible }: { visible: boolean }) {
  const { t } = useTranslation("tasks");

  if (!visible) {
    return null;
  }

  return (
    <Text size="sm" c="dimmed">
      {t("result.successEmpty")}
    </Text>
  );
}

function LegacyCleanupCounts({
  result,
}: {
  result: Extract<TaskResult, { type: "legacy_cleanup" }>;
}) {
  const { t } = useTranslation(["tasks", "library"]);
  const [trashOpen, setTrashOpen] = useState(false);
  const libraryId = result.library_id ?? 0;
  const libraryQuery = useQuery({
    ...getLibraryOptions({ path: { library_id: libraryId } }),
    enabled: libraryId > 0 && (result.moved ?? 0) > 0,
  });
  const skips = result.skips ?? [];
  const batches = result.batches ?? [];
  return (
    <Stack gap="xs">
      <Group gap="xs">
        <Badge color="teal" variant="light">
          {t("result.legacyCleanup.moved", {
            count: result.moved ?? 0,
            size: formatFileSize(result.moved_bytes ?? 0),
          })}
        </Badge>
        {(result.films ?? 0) > 0 ? (
          <Badge color="blue" variant="light">
            {t("result.legacyCleanup.films", { count: result.films })}
          </Badge>
        ) : null}
        {(result.dirs_removed ?? 0) > 0 ? (
          <Badge color="gray" variant="light">
            {t("result.legacyCleanup.dirsRemoved", {
              count: result.dirs_removed,
            })}
          </Badge>
        ) : null}
        {(result.excluded ?? 0) > 0 ? (
          <Badge color="gray" variant="light">
            {t("result.legacyCleanup.excluded", { count: result.excluded })}
          </Badge>
        ) : null}
        {(result.skipped ?? 0) > 0 ? (
          <Badge color="yellow" variant="light">
            {t("result.legacyCleanup.skipped", { count: result.skipped })}
          </Badge>
        ) : null}
        {(result.failed ?? 0) > 0 ? (
          <Badge color="red" variant="light">
            {t("result.legacyCleanup.failed", { count: result.failed })}
          </Badge>
        ) : null}
      </Group>
      {batches.length > 0 ? (
        <Group gap="xs">
          <Text size="xs" c="dimmed">
            {t("result.legacyCleanup.batches", { batches: batches.join(", ") })}
          </Text>
          {libraryQuery.data ? (
            <>
              <Button size="compact-xs" variant="light" onClick={() => setTrashOpen(true)}>
                {t("result.legacyCleanup.openTrash")}
              </Button>
              <ImageTrashPanel
                library={libraryQuery.data}
                opened={trashOpen}
                onClose={() => setTrashOpen(false)}
              />
            </>
          ) : null}
        </Group>
      ) : null}
      {skips.length > 0 ? (
        <ScrollArea.Autosize mah={200}>
          <Stack gap={2}>
            {skips.map((skip) => (
              <Text key={`${skip.reason}:${skip.number}:${skip.path}`} size="xs" c="orange">
                {skip.number ?? ""} {skip.path ?? ""} -{" "}
                {t(`library:legacyCleanup.reasons.${skip.reason}`)}
                {skip.detail ? ` (${skip.detail})` : ""}
              </Text>
            ))}
          </Stack>
        </ScrollArea.Autosize>
      ) : null}
    </Stack>
  );
}

function OrganizeCounts({ result }: { result: OrganizeResult }) {
  const { t } = useTranslation("tasks");

  return (
    <Group gap="xs">
      <Badge color="teal" variant="light">
        {t("result.organize.organized", { count: result.organized })}
      </Badge>
      {(result.misfit ?? 0) > 0 ? (
        <Badge color="grape" variant="light">
          {t("result.organize.misfit", { count: result.misfit })}
        </Badge>
      ) : null}
      {result.skipped > 0 ? (
        <Badge color="gray" variant="light">
          {t("result.organize.skipped", { count: result.skipped })}
        </Badge>
      ) : null}
      {result.conflicted > 0 ? (
        <Badge color="yellow" variant="light">
          {t("result.organize.conflicted", { count: result.conflicted })}
        </Badge>
      ) : null}
      {result.failed > 0 ? (
        <Badge color="red" variant="light">
          {t("result.organize.failed", { count: result.failed })}
        </Badge>
      ) : null}
      {result.pruned_dirs > 0 ? (
        <Badge color="gray" variant="light">
          {t("result.organize.prunedDirs", { count: result.pruned_dirs })}
        </Badge>
      ) : null}
      {(result.legacy_cleaned ?? 0) > 0 ? (
        <Badge color="teal" variant="light">
          {t("result.organize.legacyCleaned", { count: result.legacy_cleaned })}
        </Badge>
      ) : null}
      {(result.legacy_cleanup_problems ?? 0) > 0 ? (
        <Badge color="yellow" variant="light">
          {t("result.organize.legacyProblems", {
            count: result.legacy_cleanup_problems,
          })}
        </Badge>
      ) : null}
      {result.cancelled_after_finish ? (
        <Badge color="gray" variant="light">
          {t("result.organize.cancelledAfterFinish")}
        </Badge>
      ) : null}
    </Group>
  );
}

function OrganizeConflicts({ result }: { result: OrganizeResult }) {
  const { t } = useTranslation("tasks");
  const conflicts = result.conflicts;

  if (conflicts.length === 0) {
    return null;
  }

  // 结果里的条目是 conflicted 计数的前缀, 差额只留在任务日志里.
  const dropped = result.conflicted - conflicts.length;

  return (
    <Stack gap={6}>
      <Group gap={6} wrap="nowrap">
        <ThemeIcon size={22} radius="sm" variant="light" color="yellow">
          <IconAlertTriangle size={14} />
        </ThemeIcon>
        <Text size="sm" fw={600}>
          {t("result.organize.conflicts")}
        </Text>
      </Group>
      <Stack gap="xs">
        {conflicts.map((conflict) => (
          <div key={`${conflict.path}\u0000${conflict.target}`} style={{ minWidth: 0 }}>
            <Text size="xs" style={{ wordBreak: "break-all" }}>
              {conflict.path}
            </Text>
            <Text size="xs" c="dimmed" style={{ wordBreak: "break-all" }}>
              {conflict.target}
            </Text>
            <Text size="xs" c="orange">
              {t(`result.organize.reason.${conflict.reason}`)}
            </Text>
            {conflict.detail ? (
              <Text size="xs" c="dimmed" style={{ wordBreak: "break-all" }}>
                {conflict.detail}
              </Text>
            ) : null}
          </div>
        ))}
      </Stack>
      {dropped > 0 ? (
        <Text size="xs" c="dimmed">
          {t("result.organize.conflictsTruncated", { count: dropped })}
        </Text>
      ) : null}
    </Stack>
  );
}

function excludedKey(item: ExcludedSource, disputed: boolean) {
  switch (item.reason) {
    case "rescue_conflict":
      return "result.rescue.rescue_conflict";
    case "rescue_unsure":
      return "result.rescue.rescue_unsure";
    case "rescue_no_reference":
      return "result.rescue.rescue_no_reference";
    default:
      return disputed ? "result.disputed" : "result.excluded";
  }
}

/** 站级身份核对排除的站: 它与多数来源认成了不同的片, 取值里不含它; 带 `reason` 的是被丢弃的兜底来源结果 (比不出或不同片). */
function ExcludedSources({
  items,
  disputed = false,
}: {
  items: ExcludedSource[];
  disputed?: boolean;
}) {
  const { t } = useTranslation("tasks");
  if (items.length === 0) return null;
  return (
    <Stack gap={4}>
      {items.map((item) => (
        <Text key={item.site} size="sm" c="orange">
          {t(excludedKey(item, disputed), {
            site: item.site,
            main: (item.conflicts_with ?? [])
              // 没有主群时参照是前两段已定值合成的内部视图, 不显示内部名.
              .map((name) => (name === "resolved" ? t("result.resolvedReference") : name))
              .join(", "),
            dimensions: (item.dimensions ?? [])
              .map((d) => t(`result.excludedDimension.${d}`, { defaultValue: d }))
              .join(t("result.excludedSeparator")),
          })}
        </Text>
      ))}
    </Stack>
  );
}

const TRANSLATION_FIELDS = ["title", "plot", "tags"] as const;

function translationFieldLabel(t: TFunction<"tasks">, field: string): string {
  const known = TRANSLATION_FIELDS.find((name) => name === field);
  return known == null ? field : t(`result.translationFailed.field.${known}`);
}

function translationKindLabel(t: TFunction<"tasks">, failure: TranslationFailure): string {
  return t(`result.translationFailed.kind.${failure.kind}`, {
    status: failure.status_code ?? "",
  });
}

/** 翻译服务出错、影片仍是原文: 醒目提示, 列出失败字段与原因类别、次数. */
function TranslationFailedAlert({
  fields,
  failures,
}: {
  fields: string[];
  failures: TranslationFailure[];
}) {
  const { t } = useTranslation("tasks");
  if (fields.length === 0) return null;
  const separator = t("result.translationFailed.separator");
  const reasons = [...new Set(failures.map((f) => translationKindLabel(t, f)))];
  const summary = t("result.translationFailed.summary", {
    fields: fields.map((f) => translationFieldLabel(t, f)).join(separator),
    reasons: (reasons.length > 0 ? reasons : [t("result.translationFailed.kind.other")]).join(
      separator,
    ),
  });
  return (
    <Alert
      color="yellow"
      variant="light"
      icon={<IconLanguageOff size={16} />}
      title={t("result.translationFailed.title")}
    >
      <Stack gap={4}>
        <Text size="sm" fw={500}>
          {summary}
        </Text>
        {failures.map((f) => (
          <Text key={`${f.field}:${f.kind}:${f.status_code ?? ""}`} size="sm">
            {t("result.translationFailed.item", {
              field: translationFieldLabel(t, f.field),
              reason: translationKindLabel(t, f),
            })}
            {(f.count ?? 1) > 1 ? t("result.translationFailed.times", { count: f.count }) : ""}
          </Text>
        ))}
        <Text size="xs" c="dimmed">
          {t("result.translationFailed.hint")}
        </Text>
      </Stack>
    </Alert>
  );
}

/** 一条兜底来源失败的显示项: 固定失败 (不自动重试) 与暂时失败 (按退避自动重试) 分开标. */
interface RescueFailureLine {
  key: string;
  site: string;
  reason: string | null;
  permanent: boolean;
  /** 暂时失败的下次自动重试时刻 (ISO); 固定失败、次数用完、没开自动补抓时为空. */
  nextRetryAt: string | null;
}

function rescueFailureLines(
  report: RescueSiteReport[],
  failures: TaskRescueFailure[],
): RescueFailureLine[] {
  // 库里这个任务还没解决的失败行最准 (带下次自动重试时间, 也含「存档页不是该作品」这类答复后转成固定失败的); 没有就用任务结果里的失败项.
  if (failures.length > 0) {
    return failures.map((f) => ({
      key: f.site,
      site: f.site,
      reason: f.reason ?? null,
      permanent: f.permanent === true,
      nextRetryAt: f.next_retry_at ?? null,
    }));
  }
  // 只统计有失败原因的: 没有原因的 failed / timeout 后端按「查无此片」处理, 不提示.
  return report
    .filter(
      (item) => (item.status === "failed" || item.status === "timeout") && Boolean(item.reason),
    )
    .map((item) => ({
      key: item.key,
      site: item.site,
      reason: item.reason ?? null,
      permanent: item.permanent === true,
      nextRetryAt: null,
    }));
}

/**
 * 兜底来源请求失败: 固定失败 (重试也不会变好, 不自动重试, 可手动重试) 与暂时失败 (按退避自动重试, 显示下次时间) 分开列.
 * 手动补抓的入口是影片页「更多刮削方式 › 只补指定站」 (兜底站也在可选之列), 说明文字指到那里.
 */
function RescueFailedAlert({
  report,
  failures,
}: {
  report: RescueSiteReport[];
  failures: TaskRescueFailure[];
}) {
  const { t } = useTranslation("tasks");
  const lines = rescueFailureLines(report, failures);
  if (lines.length === 0) return null;
  const hasPermanent = lines.some((line) => line.permanent);
  const hasTemporary = lines.some((line) => !line.permanent);
  return (
    <Alert
      color="yellow"
      variant="light"
      icon={<IconPlugConnectedX size={16} />}
      title={t("result.rescueFailed.title", { count: lines.length })}
    >
      <Stack gap={4}>
        {lines.map((line) => {
          const reason = line.reason
            ? t(`result.rescueFailed.reason.${line.reason}`, {
                defaultValue: line.reason,
              })
            : t("result.rescueFailed.unknownReason");
          return (
            <Text key={line.key} size="sm">
              {line.permanent
                ? t("result.rescueFailed.permanentItem", {
                    site: line.site,
                    reason,
                  })
                : t("result.rescueFailed.item", { site: line.site, reason })}
              {!line.permanent && line.nextRetryAt != null
                ? t("result.rescueFailed.nextRetry", {
                    time: new Date(line.nextRetryAt).toLocaleString(),
                  })
                : ""}
            </Text>
          );
        })}
        {hasTemporary && (
          <Text size="xs" c="dimmed">
            {t("result.rescueFailed.hint")}
          </Text>
        )}
        {hasPermanent && (
          <Text size="xs" c="dimmed">
            {t("result.rescueFailed.permanentHint")}
          </Text>
        )}
      </Stack>
    </Alert>
  );
}

function rescueFieldName(t: TFunction<"tasks">, field: string): string {
  return t(`result.rescueField.${field}`, { defaultValue: field });
}

function rescueReportText(t: TFunction<"tasks">, item: RescueSiteReport): string {
  const text = rescueReportBase(t, item) + rescueTriggersText(t, item);
  // 在存档门前排队的时间不计入取回时限, 单独列出.
  return item.queue_seconds
    ? `${text}${t("result.rescueReport.queued", { seconds: item.queue_seconds })}`
    : text;
}

/** 这次为什么请求了这个第三段来源 (按需站尤其要看): 触发条件列表. */
function rescueTriggersText(t: TFunction<"tasks">, item: RescueSiteReport): string {
  const triggers = item.triggers ?? [];
  if (triggers.length === 0 || item.status === "skipped") return "";
  return t("result.rescueReport.triggers", {
    triggers: triggers
      .map((trigger) => t(`result.rescueReport.trigger.${trigger}`, { defaultValue: trigger }))
      .join("、"),
  });
}

function rescueReportBase(t: TFunction<"tasks">, item: RescueSiteReport): string {
  const site = item.site;
  switch (item.status) {
    case "accepted":
      return t("result.rescueReport.accepted", {
        site,
        fields: (item.fields ?? []).map((field) => rescueFieldName(t, field)).join("、"),
      });
    case "unused":
      return t(
        item.reason === "narrowed" ? "result.rescueReport.narrowed" : "result.rescueReport.unused",
        {
          site,
        },
      );
    case "skipped":
      return t("result.rescueReport.skipped", {
        site,
        reason: t(`result.rescueReport.skipReason.${item.reason ?? "nothing_to_fill"}`, {
          defaultValue: item.reason ?? "",
        }),
      });
    case "timeout":
      return t(
        item.reason === "queue_timeout"
          ? "result.rescueReport.queueTimeout"
          : item.reason === "fetch_timeout"
            ? "result.rescueReport.fetchTimeout"
            : "result.rescueReport.timeout",
        { site },
      );
    default:
      return t(`result.rescueReport.${item.status}`, { site });
  }
}

/** 提示里的取值可能是整段简介: 截断到 80 字. */
function clip(text: string, limit = 80): string {
  const chars = Array.from(text);
  return chars.length > limit ? `${chars.slice(0, limit).join("")}...` : text;
}

function rescueNoteText(t: TFunction<"tasks">, note: RescueNote): string {
  const field = rescueFieldName(t, note.field);
  const chosen = note.chosen ?? (note.sites ?? [])[0] ?? "";
  const values = (note.sites ?? [])
    .map((site) => `${site}: ${clip(JSON.stringify(note.values?.[site] ?? null))}`)
    .join("; ");
  switch (note.kind) {
    case "single_source":
      return t("result.rescueNote.single_source", { field, site: chosen });
    case "actors_contradict":
      return t("result.rescueNote.actors_contradict", { values });
    case "actors_replaced":
      return t("result.rescueNote.actors_replaced", { values });
    case "field_disagreement":
      return t("result.rescueNote.field_disagreement", {
        field,
        site: chosen,
        values,
      });
    default:
      return assertNever(note.kind);
  }
}

/** 聚合期的数据质量提示 (如「演员可能不全」)、多源合并补入的演员及其来源, 以及第三段兜底来源的请求与采用情况. */
function ScrapeNotes({
  warnings,
  actorSources,
  rescueRequested,
  rescueAccepted,
  rescueReport,
  rescueNotes,
}: {
  warnings: string[];
  actorSources: Record<string, string[]>;
  rescueRequested: string[];
  rescueAccepted: string[];
  rescueReport: RescueSiteReport[];
  rescueNotes: RescueNote[];
}) {
  const { t } = useTranslation("tasks");
  const added = Object.entries(actorSources);
  // 身份核对没过的站已在「排除的来源」里逐条说明, 这里只列其余结果.
  const reports = rescueReport.filter((item) => item.status !== "discarded");
  if (
    warnings.length === 0 &&
    added.length === 0 &&
    rescueRequested.length === 0 &&
    reports.length === 0 &&
    rescueNotes.length === 0
  ) {
    return null;
  }
  return (
    <Stack gap={4}>
      {rescueRequested.length > 0 ? (
        <Text size="sm" c="dimmed">
          {t("result.rescueSummary", {
            requested: rescueRequested.join(", "),
            accepted:
              rescueAccepted.length > 0 ? rescueAccepted.join(", ") : t("result.rescueNone"),
          })}
        </Text>
      ) : null}
      {reports.map((item) => (
        <Text key={item.key} size="sm" c="dimmed">
          {rescueReportText(t, item)}
        </Text>
      ))}
      {rescueNotes.map((note) => (
        <Text key={`${note.kind}:${note.field}`} size="sm" c="orange">
          {rescueNoteText(t, note)}
        </Text>
      ))}
      {warnings.length > 0 ? (
        <Text size="sm" fw={500}>
          {t("result.warningsTitle")}
        </Text>
      ) : null}
      {warnings.map((text) => (
        <Text key={text} size="sm" c="orange">
          {text}
        </Text>
      ))}
      {added.map(([name, sources]) => (
        <Text key={name} size="sm" c="dimmed">
          {t("result.actorAdded", { name, sources: sources.join(", ") })}
        </Text>
      ))}
    </Stack>
  );
}

function OutcomeGroups({
  outcomes,
  staleFallback,
}: {
  outcomes: SiteOutcomeRecord[];
  staleFallback: string[];
}) {
  return (
    <>
      {groupByOutcome(outcomes).map(({ kind, rows }) => (
        <OutcomeGroup key={kind} kind={kind} rows={rows} staleFallback={staleFallback} />
      ))}
    </>
  );
}

/** (fork) 核对模式下所有站内容都没变. */
function UnchangedBadge() {
  const { t } = useTranslation("tasks");
  return (
    <Badge size="sm" variant="light" color="gray" w="fit-content" radius="sm">
      {t("result.unchanged")}
    </Badge>
  );
}

/** 本次没取到、库里保留旧快照并标了「旧数据」的站 (含失败后退回旧快照的). */
function StaleSites({ sites }: { sites: string[] }) {
  const { t } = useTranslation("tasks");
  if (sites.length === 0) return null;
  return (
    <Group gap={6}>
      <Text size="xs" c="dimmed">
        {t("result.staleSites")}
      </Text>
      {sites.map((site) => (
        <Badge key={site} size="sm" variant="light" color="yellow" radius="sm">
          {site}
        </Badge>
      ))}
    </Group>
  );
}

function OutcomeGroup({
  kind,
  rows,
  staleFallback,
}: {
  kind: SiteOutcomeKind;
  rows: SiteOutcomeRecord[];
  staleFallback: string[];
}) {
  const { t } = useTranslation("tasks");
  const color = outcomeColor(kind);

  return (
    <Stack gap={6}>
      <Group gap={6} wrap="nowrap">
        <ThemeIcon size={22} radius="sm" variant="light" color={color}>
          {outcomeIcon(kind)}
        </ThemeIcon>
        <Text size="sm" fw={600}>
          {t(`result.group.${kind}`)}
        </Text>
        <Text size="xs" c="dimmed">
          {rows.length}
        </Text>
      </Group>

      {kind === "failed" ? (
        <Stack gap={4}>
          {rows.map((row) => (
            <FailedSiteRow key={row.site} row={row} fallback={staleFallback.includes(row.site)} />
          ))}
        </Stack>
      ) : (
        <Group gap={6}>
          {rows.map((row) => (
            <Badge key={row.site} size="sm" variant="light" color={color} radius="sm">
              {row.site}
            </Badge>
          ))}
        </Group>
      )}
    </Stack>
  );
}

function FailedSiteRow({ row, fallback }: { row: SiteOutcomeRecord; fallback: boolean }) {
  const { t } = useTranslation("tasks");
  // 原因/状态码/详情均为结构化字段, 不做任何文本解析.
  const reasonText = row.reason != null ? t(`reason.${row.reason}`) : null;
  const statusText = row.http_status != null ? `HTTP ${row.http_status}` : null;
  const primary = reasonText ?? statusText ?? row.detail ?? t("result.detail.unknown");
  const suffix = row.detail && (reasonText || statusText) ? ` · ${row.detail}` : "";

  return (
    <Group gap="xs" wrap="nowrap" align="baseline">
      <Text size="sm" ff="monospace" style={{ flexShrink: 0, minWidth: "4.5rem" }}>
        {row.site}
      </Text>
      <Text size="sm" c="dimmed" style={{ wordBreak: "break-word" }}>
        {primary}
        {suffix}
      </Text>
      {fallback ? (
        <Badge size="xs" variant="light" color="yellow" style={{ flexShrink: 0 }}>
          {t("result.staleFallback")}
        </Badge>
      ) : null}
      {row.detail_truncated ? (
        <Badge size="xs" variant="light" color="gray" style={{ flexShrink: 0 }}>
          {t("result.detailTruncated")}
        </Badge>
      ) : null}
    </Group>
  );
}

function groupByOutcome(
  outcomes: SiteOutcomeRecord[],
): { kind: SiteOutcomeKind; rows: SiteOutcomeRecord[] }[] {
  const buckets: Record<SiteOutcomeKind, SiteOutcomeRecord[]> = {
    failed: [],
    ok: [],
    cache_hit: [],
  };
  for (const row of outcomes) {
    buckets[row.outcome].push(row);
  }
  return SITE_OUTCOME_KINDS.filter((kind) => buckets[kind].length > 0).map((kind) => ({
    kind,
    rows: buckets[kind].toSorted((a, b) => a.site.localeCompare(b.site)),
  }));
}

function outcomeColor(outcome: SiteOutcomeKind): string {
  switch (outcome) {
    case "failed":
      return "red";
    case "ok":
      return "green";
    case "cache_hit":
      return "gray";
    default:
      return assertNever(outcome);
  }
}

function outcomeIcon(outcome: SiteOutcomeKind) {
  switch (outcome) {
    case "failed":
      return <IconAlertCircle size={12} />;
    case "ok":
      return <IconCheck size={12} />;
    case "cache_hit":
      return <IconDatabase size={12} />;
    default:
      return assertNever(outcome);
  }
}
