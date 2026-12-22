// (fork) 加入下载前先看 115 上是不是已有这部片: 有就列出来, 由用户决定还要不要去找. 只查本机索引.
import { Anchor, Badge, Group, ScrollArea, Stack, Text } from "@mantine/core";
import { useTranslation } from "react-i18next";
import { cloud115Originals } from "@/client/sdk.gen";
import type { Cloud115NumberOriginals } from "@/client/types.gen";
import { confirm } from "@/lib/confirm";
import { toneColor } from "@/lib/ui-colors";
import { formatFileSize } from "@/lib/utils";

/** 返回 ``(numbers) => 是否继续``. 115 上一部都没有时直接继续, 不弹窗. */
export function useConfirmOriginals(): (numbers: string[]) => Promise<boolean> {
  const { t } = useTranslation("cloud115");
  return async (numbers) => {
    // 查询失败不挡下载: 这只是提示
    const found = await cloud115Originals({ body: { numbers } }).then(
      ({ data }) => data ?? [],
      () => [],
    );
    if (found.length === 0) return true;
    return confirm({
      title: t("originals.title"),
      message: <OriginalsList found={found} />,
      confirmLabel: t("originals.continue"),
      danger: false,
    });
  };
}

function OriginalsList({ found }: { found: Cloud115NumberOriginals[] }) {
  const { t } = useTranslation("cloud115");
  return (
    <Stack gap="sm" data-testid="cloud115-originals">
      <Text size="sm">{t("originals.message", { count: found.length })}</Text>
      <ScrollArea.Autosize mah="40vh">
        <Stack gap="xs">
          {found.flatMap(({ files }) =>
            files.map((file) => (
              <Stack key={file.id} gap={0}>
                <Group gap={6} wrap="wrap">
                  <Anchor
                    size="sm"
                    href={file.folder_url}
                    target="_blank"
                    rel="noopener noreferrer"
                    style={{ overflowWrap: "anywhere" }}
                  >
                    {file.path}
                  </Anchor>
                  <Badge
                    size="sm"
                    variant="light"
                    color={toneColor(file.verified ? "success" : "warning")}
                  >
                    {t(file.verified ? "scope.trusted" : "scope.untrusted")}
                  </Badge>
                </Group>
                <Text size="xs" c="dimmed">
                  {[t(`category.${file.category}`), formatFileSize(file.size)].join(" · ")}
                </Text>
              </Stack>
            )),
          )}
        </Stack>
      </ScrollArea.Autosize>
    </Stack>
  );
}
