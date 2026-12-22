import { Badge, Button, Card, Group, Stack, Text, Title } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  ExportKeysModal,
  ImportKeysModal,
  RetirePacksModal,
} from "@/components/metadata/discard-key-dialogs";
import {
  deleteDiscardKeyMutation,
  listDiscardKeysOptions,
} from "@/client/@tanstack/react-query.gen";
import type { DiscardPackKind } from "@/client/types.gen";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";

const KIND_KEYS = {
  video: "discardKeys.kind.video",
  data: "discardKeys.kind.data",
  internal: "discardKeys.kind.internal",
  archive: "discardKeys.kind.archive",
} as const satisfies Record<DiscardPackKind, string>;

/** (fork) 弃置压缩包用过的钥匙 (只读): 编号、启用时间、谁在用; 不再用的可以删. 不显示密码. */
export function DiscardKeysCard() {
  const { t } = useTranslation(["settings", "common"]);
  const queryClient = useQueryClient();
  const { data } = useQuery(listDiscardKeysOptions());
  const mutation = useMutation({
    ...deleteDiscardKeyMutation(),
    onSettled: () => void queryClient.invalidateQueries(),
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  });
  const items = data?.items ?? [];
  const [retiring, setRetiring] = useState<string | null>(null);
  const [transfer, setTransfer] = useState<"export" | "import" | null>(null);

  async function handleDelete(id: string) {
    const ok = await confirm({
      title: t("discardKeys.deleteTitle"),
      message: t("discardKeys.deleteBody", { id }),
      confirmLabel: t("discardKeys.delete"),
    });
    if (ok) mutation.mutate({ path: { key_id: id } });
  }

  return (
    <Card withBorder radius="md" p="md">
      <Stack gap="xs">
        <Group justify="space-between" align="center">
          <Title order={5}>{t("discardKeys.title")}</Title>
          <Group gap="xs">
            <Button
              size="compact-xs"
              variant="light"
              disabled={items.length === 0}
              onClick={() => setTransfer("export")}
            >
              {t("discardKeys.export")}
            </Button>
            <Button size="compact-xs" variant="light" onClick={() => setTransfer("import")}>
              {t("discardKeys.import")}
            </Button>
          </Group>
        </Group>
        <Text size="xs" c="dimmed">
          {t("discardKeys.note")}
        </Text>
        {items.map((key) => {
          const current = key.current_for ?? [];
          const inUse = current.length > 0 || (key.packs ?? 0) > 0;
          return (
            <Group key={key.id} gap="xs" data-testid={`discard-key-${key.id}`}>
              <Text size="sm" ff="monospace">
                {key.id}
              </Text>
              <Text size="xs" c="dimmed">
                {new Date(key.added_at).toLocaleString()}
              </Text>
              {current.map((kind) => (
                <Badge key={kind} variant="light" color="teal">
                  {t(KIND_KEYS[kind])}
                </Badge>
              ))}
              <Text size="xs" style={{ flex: 1 }}>
                {t("discardKeys.packs", { count: key.packs ?? 0 })}
              </Text>
              {(key.packs ?? 0) > 0 && (
                <Button size="compact-xs" variant="subtle" onClick={() => setRetiring(key.id)}>
                  {t("discardKeys.retire.title")}
                </Button>
              )}
              <Button
                size="compact-xs"
                variant="subtle"
                color="red"
                disabled={inUse}
                onClick={() => void handleDelete(key.id)}
              >
                {t("discardKeys.delete")}
              </Button>
            </Group>
          );
        })}
      </Stack>
      {retiring !== null && <RetirePacksModal keyId={retiring} onClose={() => setRetiring(null)} />}
      {transfer === "export" && <ExportKeysModal onClose={() => setTransfer(null)} />}
      {transfer === "import" && <ImportKeysModal onClose={() => setTransfer(null)} />}
    </Card>
  );
}
