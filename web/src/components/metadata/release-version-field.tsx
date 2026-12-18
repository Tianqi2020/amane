import { Badge, Group, Select, Stack, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import {
  getMetadataQueryKey,
  getReleaseVersionOptions,
  getReleaseVersionQueryKey,
  lineageMovieQueryKey,
  setReleaseVersionMutation,
} from "@/client/@tanstack/react-query.gen";
import { extractErrorMessage } from "@/lib/api-error";

/** 选择框里「自动识别」一项的值; 版本名由用户在登记表里起, 不会是这个. */
const AUTO = "\u0000auto";

/** (fork) 影片详情「版本」: 自动识别结果与依据, 可手动改选 (登记表在设置「片库显示与检索」页). 不写进 NFO. */
export function ReleaseVersionField({ metadataId }: { metadataId: number }) {
  const { t } = useTranslation(["metadata", "common"]);
  const queryClient = useQueryClient();
  const path = { metadata_id: metadataId };
  const query = useQuery(getReleaseVersionOptions({ path }));
  const choose = useMutation({
    ...setReleaseVersionMutation(),
    onSuccess: (data) => {
      queryClient.setQueryData(getReleaseVersionQueryKey({ path }), data);
      void queryClient.invalidateQueries({ queryKey: getMetadataQueryKey({ path }) });
      void queryClient.invalidateQueries({ queryKey: lineageMovieQueryKey({ path }) });
      notifications.show({
        color: "teal",
        message: data.manual
          ? t("releaseVersion.saved", { name: data.manual })
          : t("releaseVersion.cleared"),
      });
    },
    onError: (err) =>
      notifications.show({
        color: "red",
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
      }),
  });
  const data = query.data;
  if (!data) return null;
  const names =
    data.manual && !data.manual_known ? [...data.categories, data.manual] : data.categories;
  const options = [
    {
      value: AUTO,
      label: data.detected
        ? t("releaseVersion.auto", { name: data.detected })
        : t("releaseVersion.autoUnknown"),
    },
    ...names.map((name) => ({ value: name, label: name })),
  ];
  return (
    <Stack gap={2}>
      <Text size="xs" c="dimmed">
        {t("releaseVersion.label")}
      </Text>
      <Group gap="xs" wrap="nowrap">
        <Select
          size="xs"
          w={240}
          data={options}
          value={data.manual ?? AUTO}
          allowDeselect={false}
          disabled={choose.isPending}
          onChange={(value) =>
            choose.mutate({ path, body: { name: value === null || value === AUTO ? null : value } })
          }
        />
        {data.manual && (
          <Badge size="sm" variant="light">
            {t("releaseVersion.manual")}
          </Badge>
        )}
        {data.manual && !data.manual_known && (
          <Badge size="sm" variant="light" color="yellow">
            {t("releaseVersion.missing")}
          </Badge>
        )}
      </Group>
      <Text size="xs" c="dimmed">
        {data.basis}
      </Text>
      {data.alternatives.length > 0 && (
        <Text size="xs" c="dimmed">
          {t("releaseVersion.alternatives", { names: data.alternatives.join("、") })}
        </Text>
      )}
      <Text size="xs" c="dimmed">
        {t("releaseVersion.note")}
      </Text>
    </Stack>
  );
}
