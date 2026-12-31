import { Accordion, Box, Button, Checkbox, Group, Stack, Text } from "@mantine/core";
import type { ParseKeys } from "i18next";
import { useTranslation } from "react-i18next";
import { useResettingState } from "@/hooks/use-resetting-state";
import type { RejudgeKind, RejudgePreviewItem } from "@/client/types.gen";
import { FormModal } from "@/components/common/form-modal";
import type { RejudgeOptions } from "./use-rejudge";

/** 预估结果的展示顺序与文案. */
const OUTCOMES = [
  ["auto", "rejudge.outcome.auto"],
  ["withdraw", "rejudge.outcome.withdraw"],
  ["retag", "rejudge.outcome.retag"],
  ["keep", "rejudge.outcome.keep"],
  ["needs_rescrape", "rejudge.outcome.needs_rescrape"],
  ["needs_model", "rejudge.outcome.needs_model"],
  ["skipped", "rejudge.outcome.skipped"],
] as const satisfies readonly (readonly [string, ParseKeys<"nfoReviews">])[];

export interface RejudgePreviewModalProps {
  opened: boolean;
  onClose: () => void;
  kind: RejudgeKind;
  /** 说明文字 (随重审范围变). */
  hint: string;
  preview: RejudgePreviewItem | null;
  submitting: boolean;
  /** 正在重新预估 (展开全部). */
  expanding: boolean;
  error: string | null;
  /** 重新预估并列出每种结果的全部行. */
  onExpandAll: () => void;
  onConfirm: (opts: RejudgeOptions) => void;
}

/** 重审的确认框: 预估计数, 每种结果的样例, 可选项, 确认执行. */
export function RejudgePreviewModal({
  opened,
  onClose,
  kind,
  hint,
  preview,
  submitting,
  expanding,
  error,
  onExpandAll,
  onConfirm,
}: RejudgePreviewModalProps) {
  const { t } = useTranslation("nfoReviews");
  // 关掉再开回到默认, 不带上次的勾选.
  const [rescrape, setRescrape] = useResettingState(() => false, opened);
  const [syncNfo, setSyncNfo] = useResettingState(() => false, opened);
  const counts = preview?.counts ?? {};
  const total = preview?.total ?? 0;
  const needsRescrape = counts.needs_rescrape ?? 0;
  const rescrapeFilms = preview?.rescrape_films ?? 0;
  const reducesBlockers = (counts.auto ?? 0) + (counts.withdraw ?? 0) > 0;

  return (
    <FormModal
      opened={opened}
      onClose={onClose}
      title={t("rejudge.title")}
      size="simple"
      onSubmit={() => onConfirm({ rescrapeNeeded: rescrape && needsRescrape > 0, syncNfo })}
      submitting={submitting}
      submitDisabled={preview == null || total === 0}
      submitLabel={t("rejudge.confirm")}
      error={error}
    >
      <Stack gap="sm">
        <Text size="sm" c="dimmed">
          {hint}
        </Text>
        {total === 0 ? (
          <Text size="sm">{t("rejudge.noRows")}</Text>
        ) : (
          <>
            <Text size="sm">{t("rejudge.total", { num: total })}</Text>
            <Group gap="md" wrap="wrap">
              {OUTCOMES.map(([key, label]) => {
                const n = counts[key] ?? 0;
                return (
                  <Text key={key} size="sm" c={n === 0 ? "dimmed" : undefined}>
                    {t(label)} {n}
                  </Text>
                );
              })}
            </Group>
            <Accordion multiple variant="contained">
              {OUTCOMES.filter(([key]) => (preview?.samples[key] ?? []).length > 0).map(
                ([key, label]) => {
                  const samples = preview?.samples[key] ?? [];
                  return (
                    <Accordion.Item key={key} value={key}>
                      <Accordion.Control>
                        {samples.length < (counts[key] ?? 0)
                          ? t("rejudge.samples", { outcome: t(label), num: counts[key] ?? 0 })
                          : t("rejudge.samplesAll", { outcome: t(label), num: counts[key] ?? 0 })}
                      </Accordion.Control>
                      <Accordion.Panel>
                        <Stack gap={6}>
                          {samples.map((s) => (
                            <Box key={s.id} style={{ minWidth: 0 }}>
                              <Text size="sm" fw={500} style={{ wordBreak: "break-word" }}>
                                {s.subject}
                              </Text>
                              <Text size="xs" c="dimmed" style={{ wordBreak: "break-word" }}>
                                {s.reason}
                              </Text>
                            </Box>
                          ))}
                        </Stack>
                        {samples.length < (counts[key] ?? 0) && (
                          <Button
                            mt="xs"
                            size="compact-xs"
                            variant="default"
                            loading={expanding}
                            onClick={onExpandAll}
                          >
                            {t("rejudge.expandAll", { num: counts[key] ?? 0 })}
                          </Button>
                        )}
                      </Accordion.Panel>
                    </Accordion.Item>
                  );
                },
              )}
            </Accordion>
            {kind === "unresolved" && (
              <Text size="sm" c="dimmed">
                {t("rejudge.combinedNote")}
              </Text>
            )}
            {reducesBlockers && (
              <Text size="sm" c="dimmed">
                {t("rejudge.reducesBlockers")}
              </Text>
            )}
            {needsRescrape > 0 && (
              <Checkbox
                checked={rescrape}
                onChange={(e) => setRescrape(e.currentTarget.checked)}
                label={t("rejudge.rescrape", { films: rescrapeFilms, num: needsRescrape })}
              />
            )}
            {kind === "facet_dedup" && (
              <Checkbox
                checked={syncNfo}
                onChange={(e) => setSyncNfo(e.currentTarget.checked)}
                label={t("rejudge.syncNfo")}
              />
            )}
          </>
        )}
      </Stack>
    </FormModal>
  );
}
