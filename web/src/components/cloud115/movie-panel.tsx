// (fork) 影片详情的「115 原档」: 115 上同番号的文件. 没盘点过时整块不显示.
import { Badge, Card, Group, Stack, Text, Title } from "@mantine/core";
import { IconExternalLink } from "@tabler/icons-react";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { cloud115MovieOptions } from "@/client/@tanstack/react-query.gen";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";
import { toneColor } from "@/lib/ui-colors";
import { formatFileSize } from "@/lib/utils";
import { useVideoInfo } from "./format";

export function Cloud115MoviePanel({ metadataId }: { metadataId: number }) {
  const { t } = useTranslation("cloud115");
  const videoInfo = useVideoInfo();
  const { data } = useQuery({
    ...cloud115MovieOptions({ path: { metadata_id: metadataId } }),
    retry: false,
  });
  if (data === undefined || !data.scanned) return null;
  return (
    <Card withBorder padding="md" data-testid="cloud115-movie-panel">
      <Stack gap="sm">
        <Group justify="space-between">
          <Title order={4}>{t("movie.title")}</Title>
          {data.files.length > 0 && (
            <Badge variant="light" color={toneColor("success")}>
              {t("movie.count", { count: data.files.length })}
            </Badge>
          )}
        </Group>
        {data.files.length === 0 && (
          <Text size="sm" c="dimmed">
            {t("movie.none")}
          </Text>
        )}
        {data.files.map((file) => (
          <Group key={file.id} gap="sm" wrap="nowrap" align="flex-start">
            <Stack gap={0} style={{ flex: 1, minWidth: 0 }}>
              <Group gap={6} wrap="wrap">
                <Text size="sm" style={{ overflowWrap: "anywhere" }}>
                  {file.path}
                </Text>
                {file.version != null && (
                  <Badge size="sm" variant="light" color={toneColor("neutral")}>
                    {file.version}
                  </Badge>
                )}
                <Badge
                  size="sm"
                  variant="light"
                  color={toneColor(
                    file.checked === true ? "success" : file.verified ? "progress" : "warning",
                  )}
                >
                  {t(
                    file.checked === true
                      ? "movie.checked"
                      : file.verified
                        ? "scope.trusted"
                        : "scope.untrusted",
                  )}
                </Badge>
              </Group>
              <Text size="xs" c="dimmed">
                {[t(`category.${file.category}`), formatFileSize(file.size), videoInfo(file)]
                  .filter(Boolean)
                  .join(" · ")}
              </Text>
            </Stack>
            <HintedActionIcon
              component="a"
              href={file.folder_url}
              target="_blank"
              rel="noopener noreferrer"
              variant="subtle"
              label={t("movie.open")}
            >
              <IconExternalLink size={16} />
            </HintedActionIcon>
          </Group>
        ))}
      </Stack>
    </Card>
  );
}
