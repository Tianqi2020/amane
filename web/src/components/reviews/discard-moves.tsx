// (fork) 落盘前确认: 这次整理会移进待弃置的片, 和标记已撤、会移回的片.
import { Anchor, Button, Collapse, Group, Paper, Stack, Text } from "@mantine/core";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import type { UnresolvedDiscard, UnresolvedDiscardFilm } from "@/client/types.gen";
import { OriginLink } from "@/components/common/origin-link";
import { toneColor } from "@/lib/ui-colors";

type Direction = "entering" | "leaving";

const DIRECTIONS: readonly Direction[] = ["entering", "leaving"];

/** 一部片有几个文件就有几条, 部数按影片数. */
function filmCount(items: readonly UnresolvedDiscardFilm[]): number {
  return new Set(items.map((item) => item.metadata_id)).size;
}

export function DiscardMoves({ discard }: { discard: UnresolvedDiscard | null | undefined }) {
  const { t } = useTranslation(["nfoReviews", "metadata"]);
  const [open, setOpen] = useState<Direction | null>(null);
  if (discard == null) return null;
  const shown = DIRECTIONS.filter((direction) => discard[direction].length > 0);
  const problem = discard.problem;
  if (shown.length === 0 && problem == null) return null;
  const items = open == null ? [] : discard[open];
  return (
    <Stack gap="xs">
      {problem != null && (
        <Text size="sm" c={toneColor("warning")}>
          {t(`unresolved.discard.problem.${problem}`, {
            libraries: discard.problem_libraries?.join(", ") ?? "",
          })}
        </Text>
      )}
      <Group gap="xs" wrap="wrap">
        {shown.map((direction) => (
          <Button
            key={direction}
            size="compact-xs"
            variant={open === direction ? "filled" : "default"}
            color={open === direction ? toneColor("warning") : undefined}
            aria-expanded={open === direction}
            onClick={() => setOpen(open === direction ? null : direction)}
          >
            {t(`unresolved.discard.${direction}`, { count: filmCount(discard[direction]) })}
          </Button>
        ))}
      </Group>
      <Collapse expanded={open != null}>
        <Paper withBorder p="xs" radius="md" mah={320} style={{ overflow: "auto" }}>
          <Stack gap={4}>
            {open === "leaving" && (
              <Text size="sm" c="dimmed">
                {t("unresolved.discard.leavingNote")}
              </Text>
            )}
            {items.map((item) => (
              <Group key={item.path} gap="xs" wrap="wrap">
                <OriginLink kind="meta" id={item.metadata_id}>
                  <Anchor component="span" size="sm">
                    {item.number}
                  </Anchor>
                </OriginLink>
                {item.relation != null && item.other_number != null && (
                  <Text size="sm">
                    {t(`metadata:compilation.overlap.phrase.${item.relation}`, {
                      films: item.other_number,
                    })}
                  </Text>
                )}
                <Text size="sm" c="dimmed" style={{ wordBreak: "break-all" }}>
                  {item.path}
                </Text>
                {open === "leaving" && (
                  <Text
                    size="sm"
                    c={item.home == null ? toneColor("warning") : undefined}
                    style={{ wordBreak: "break-all" }}
                  >
                    {item.home == null
                      ? t("unresolved.discard.noHome")
                      : t("unresolved.discard.backTo", { home: item.home })}
                  </Text>
                )}
              </Group>
            ))}
          </Stack>
        </Paper>
      </Collapse>
    </Stack>
  );
}
