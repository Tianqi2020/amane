import { Anchor, Badge, Button, Collapse, Group, Paper, Stack, Text } from "@mantine/core";
import type { ParseKeys } from "i18next";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import type { OrganizeGate, UnresolvedSummaryResponse } from "@/client/types.gen";
import { OriginLink } from "@/components/common/origin-link";
import { ShowAllFilmsButton } from "@/components/reviews/expandable-films";
import { exhaustiveRecord } from "@/lib/exhaustive";
import { toneColor } from "@/lib/ui-colors";

const GATE_I18N_KEY = exhaustiveRecord<OrganizeGate>()({
  identity: "unresolved.gate.identity",
  version_mismatch: "unresolved.gate.version_mismatch",
  duplicate: "unresolved.gate.duplicate",
  series_folder: "unresolved.gate.series_folder",
  missing_fields: "unresolved.gate.missing_fields",
} as const satisfies Record<OrganizeGate, ParseKeys<"nfoReviews">>);

const GATES = Object.keys(GATE_I18N_KEY) as OrganizeGate[];

const LOOSE_FILMS = 20;

/** 待审项以外的门 (身份、重复、系列文件夹…): 各拦几部、是哪些片; 以及不挡整理的写法待审提示. */
export function OrganizeGates({ summary }: { summary: UnresolvedSummaryResponse }) {
  const { t } = useTranslation(["nfoReviews", "common"]);
  const [open, setOpen] = useState<OrganizeGate | null>(null);
  const [allLoose, setAllLoose] = useState(false);
  const counts = summary.gate_films ?? {};
  const hits = (summary.gate_hits ?? []).filter((h) => h.gate === open);
  const loose = summary.nonblocking;
  const numberList = (numbers: string[]) => {
    const shown = allLoose ? numbers : numbers.slice(0, LOOSE_FILMS);
    return shown.join(t("common:settingsForm.nameSeparator"));
  };
  return (
    <Stack gap="xs">
      <Text size="sm">
        {t("unresolved.totals", {
          pending: summary.pending_films ?? 0,
          ready: summary.ready_films,
          held: summary.held_back_films ?? 0,
        })}
      </Text>
      <Group gap="xs" wrap="wrap">
        {GATES.filter((gate) => (counts[gate] ?? 0) > 0).map((gate) => (
          <Button
            key={gate}
            size="compact-xs"
            variant={open === gate ? "filled" : "default"}
            color={open === gate ? toneColor("warning") : undefined}
            onClick={() => setOpen(open === gate ? null : gate)}
          >
            {t(GATE_I18N_KEY[gate])}: {counts[gate]}
          </Button>
        ))}
      </Group>
      <Collapse expanded={open != null}>
        <Paper withBorder p="xs" radius="md" mah={320} style={{ overflow: "auto" }}>
          <Stack gap={4}>
            {open === "version_mismatch" && (
              <Text size="xs" c="dimmed">
                {t("unresolved.versionMismatchHint")}
              </Text>
            )}
            {hits.map((hit) => (
              <Group key={`${hit.gate}-${hit.media_file_id}`} gap="xs" wrap="wrap">
                <OriginLink kind="meta" id={hit.metadata_id}>
                  <Anchor component="span" size="sm">
                    {hit.number}
                  </Anchor>
                </OriginLink>
                <Text size="sm" style={{ wordBreak: "break-all" }}>
                  {hit.gate === "series_folder"
                    ? t("unresolved.folderVsSeries", {
                        folder: hit.folder ?? "",
                        series: hit.series ?? "-",
                      })
                    : hit.version != null && hit.name_version != null
                      ? t("unresolved.folderVsName", {
                          path: hit.path,
                          folder: t(`duplicates.version.${hit.version}`),
                          name: t(`duplicates.version.${hit.name_version}`),
                        })
                      : hit.detail || hit.path}
                </Text>
              </Group>
            ))}
          </Stack>
        </Paper>
      </Collapse>
      {loose != null && loose.reviews > 0 && (
        <Group gap="xs" wrap="wrap">
          <Badge variant="light" size="sm">
            {t("unresolved.nonblockingCount", { count: loose.reviews })}
          </Badge>
          <Text size="xs" c="dimmed">
            {t("unresolved.nonblockingHint", {
              films: loose.films,
              numbers: numberList(loose.film_numbers),
            })}
          </Text>
          {loose.film_numbers.length > LOOSE_FILMS && (
            <ShowAllFilmsButton
              all={allLoose}
              total={loose.film_numbers.length}
              onToggle={() => setAllLoose(!allLoose)}
            />
          )}
        </Group>
      )}
    </Stack>
  );
}
