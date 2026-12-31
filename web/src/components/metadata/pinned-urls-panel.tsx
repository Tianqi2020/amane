/**
 * (fork) 按指定网址刮削: 给这部片的某个站指定详情页, 重刮时这个站不搜索、直接取这一页 (见 src/amane/aggregate/pinned.py).
 * 折叠面板, 放在影片详情的来源追溯旁边.
 */
import {
  Anchor,
  Badge,
  Button,
  Card,
  Collapse,
  Group,
  Select,
  Stack,
  Table,
  Text,
  TextInput,
  Title,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconTrash } from "@tabler/icons-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  deletePinnedUrlMutation,
  listPinnedUrlsOptions,
  listPinnedUrlsQueryKey,
  setPinnedUrlMutation,
} from "@/client/@tanstack/react-query.gen";
import { QueryError } from "@/components/common/query-error";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";
import { extractErrorMessage } from "@/lib/api-error";

export function PinnedUrlsPanel({ metadataId }: { metadataId: number }) {
  const { t } = useTranslation(["metadata", "common"]);
  const queryClient = useQueryClient();
  const [open, setOpen] = useState(false);
  const [site, setSite] = useState<string | null>(null);
  const [url, setUrl] = useState("");
  const path = { metadata_id: metadataId };
  const query = useQuery({ ...listPinnedUrlsOptions({ path }), retry: false });
  const { data } = query;
  const refresh = () =>
    queryClient.invalidateQueries({ queryKey: listPinnedUrlsQueryKey({ path }) });
  const onError = (err: unknown) =>
    notifications.show({
      message: extractErrorMessage(err, t("common:toast.operationFailed")),
      color: "red",
    });
  const save = useMutation({
    ...setPinnedUrlMutation(),
    onSuccess: () => {
      setUrl("");
      setSite(null);
      notifications.show({ message: t("pinnedUrls.saved"), color: "blue" });
      void refresh();
    },
    onError,
  });
  const remove = useMutation({
    ...deletePinnedUrlMutation(),
    onSuccess: () => void refresh(),
    onError,
  });
  if (query.isError && data === undefined) {
    return (
      <QueryError
        error={query.error}
        title={`${t("pinnedUrls.title")}: ${t("common:status.error")}`}
        onRetry={() => void query.refetch()}
      />
    );
  }
  if (data === undefined || (data.items.length === 0 && data.pinnable_sites.length === 0))
    return null;

  return (
    <Card withBorder padding="md" data-testid="pinned-urls-panel">
      <Group
        justify="space-between"
        onClick={() => setOpen((v) => !v)}
        style={{ cursor: "pointer" }}
      >
        <Title order={4}>{t("pinnedUrls.title")}</Title>
        {data.items.length > 0 ? (
          <Badge variant="light" color="blue">
            {t("pinnedUrls.count", { value: data.items.length })}
          </Badge>
        ) : null}
      </Group>
      <Collapse expanded={open}>
        <Stack gap="xs" mt="sm">
          <Text size="xs" c="dimmed">
            {t("pinnedUrls.hint")}
          </Text>
          {data.items.length > 0 ? (
            <Table withRowBorders={false} fz="xs">
              <Table.Tbody>
                {data.items.map((item) => (
                  <Table.Tr key={item.site}>
                    <Table.Td w={110}>{item.site}</Table.Td>
                    <Table.Td style={{ wordBreak: "break-all" }}>
                      <Anchor href={item.url} target="_blank" rel="noreferrer" size="xs">
                        {item.url}
                      </Anchor>
                    </Table.Td>
                    <Table.Td w={120}>
                      <Badge variant="light" size="xs" color={item.in_use ? "teal" : "gray"}>
                        {item.in_use ? t("pinnedUrls.inUse") : t("pinnedUrls.pending")}
                      </Badge>
                    </Table.Td>
                    <Table.Td w={40}>
                      <HintedActionIcon
                        label={t("pinnedUrls.remove")}
                        variant="subtle"
                        color="red"
                        size="sm"
                        loading={remove.isPending}
                        onClick={() => remove.mutate({ path: { ...path, site: item.site } })}
                      >
                        <IconTrash size={14} />
                      </HintedActionIcon>
                    </Table.Td>
                  </Table.Tr>
                ))}
              </Table.Tbody>
            </Table>
          ) : null}
          <Group gap="xs" align="flex-end" wrap="nowrap">
            <Select
              size="xs"
              w={140}
              label={t("pinnedUrls.site")}
              data={data.pinnable_sites}
              value={site}
              onChange={setSite}
              searchable
            />
            <TextInput
              size="xs"
              style={{ flex: 1 }}
              label={t("pinnedUrls.url")}
              placeholder="https://"
              value={url}
              onChange={(e) => setUrl(e.currentTarget.value)}
            />
            <Button
              size="xs"
              disabled={site === null || url.trim() === ""}
              loading={save.isPending}
              onClick={() => {
                if (site !== null)
                  save.mutate({ path: { ...path, site }, body: { url: url.trim() } });
              }}
            >
              {t("pinnedUrls.save")}
            </Button>
          </Group>
        </Stack>
      </Collapse>
    </Card>
  );
}
