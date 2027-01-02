import { Badge, Button, Collapse, Group, Paper, Stack, Text } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { organizeChecklistOptions } from "@/client/@tanstack/react-query.gen";
import { toneColor } from "@/lib/ui-colors";

/** (fork, Q124) 整理前后的待办和现状, 只读. */
export function OrganizeChecklist() {
  const { t } = useTranslation("nfoReviews");
  const [open, setOpen] = useState(false);
  const { data } = useQuery({ ...organizeChecklistOptions(), enabled: open });
  return (
    <Stack gap="xs" align="flex-start">
      <Button size="compact-xs" variant="default" onClick={() => setOpen(!open)}>
        {t("unresolved.checklist")}
      </Button>
      <Collapse expanded={open}>
        <Paper withBorder p="xs" radius="md">
          <Stack gap={4}>
            {(data?.items ?? []).map((item) => (
              <Group key={item.key} gap="xs" wrap="nowrap">
                <Badge
                  variant="light"
                  color={toneColor(item.done === false ? "warning" : "neutral")}
                >
                  {item.done == null
                    ? t("unresolved.checklistManual")
                    : item.done
                      ? t("unresolved.checklistDone")
                      : t("unresolved.checklistTodo")}
                </Badge>
                <Text size="sm">
                  {item.title}: {item.detail}
                </Text>
              </Group>
            ))}
          </Stack>
        </Paper>
      </Collapse>
    </Stack>
  );
}
