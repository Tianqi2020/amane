// (fork) 共演待审每条记录的「依据」与「历史」展开 (Q336). 没有记录时不显示.
import { Button, Collapse, Group, Stack, Text } from "@mantine/core";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import type { CostarItem } from "@/client/types.gen";
import {
  CastEvidenceTags,
  CastReason,
  CertaintyBadge,
  useCostarStatusLabel,
} from "@/components/lineage/cast-changes-table";

export function CostarEvidence({ item }: { item: CostarItem }) {
  const { t } = useTranslation("lineage");
  const [open, setOpen] = useState<"evidence" | "history" | null>(null);
  const evidence = item.evidence;
  const history = item.history ?? [];
  const statusLabel = useCostarStatusLabel();
  if (!evidence && history.length === 0) return null;
  const toggle = (key: "evidence" | "history") => setOpen(open === key ? null : key);
  return (
    <Stack gap={4} mt={4}>
      <Group gap={4}>
        {evidence && (
          <Button
            size="compact-xs"
            variant="subtle"
            aria-expanded={open === "evidence"}
            onClick={() => toggle("evidence")}
          >
            {t("cast.costar.evidence")}
          </Button>
        )}
        {history.length > 0 && (
          <Button
            size="compact-xs"
            variant="subtle"
            aria-expanded={open === "history"}
            onClick={() => toggle("history")}
          >
            {t("cast.costar.history", { n: history.length })}
          </Button>
        )}
      </Group>
      {evidence && (
        <Collapse expanded={open === "evidence"}>
          <Stack gap={4}>
            <CastReason item={evidence} />
            <CastEvidenceTags item={evidence} />
            <Group>
              <CertaintyBadge certainty={evidence.certainty} />
            </Group>
          </Stack>
        </Collapse>
      )}
      {history.length > 0 && (
        <Collapse expanded={open === "history"}>
          <Stack gap={6}>
            {history.map((entry) => (
              <Stack key={entry.id} gap={0}>
                <Text size="xs">
                  {new Date(entry.occurred_at).toLocaleString()}
                  {" · "}
                  {statusLabel(entry.costar?.status_before)} →{" "}
                  {statusLabel(entry.costar?.status_after)}
                </Text>
                <Text size="xs" c="dimmed">
                  {entry.reason_text || t(`cast.reason.${entry.reason}`)}
                </Text>
              </Stack>
            ))}
          </Stack>
        </Collapse>
      )}
    </Stack>
  );
}
