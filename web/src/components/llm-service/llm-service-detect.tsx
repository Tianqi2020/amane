import { Alert, Button, Code, Group, Stack, Text } from "@mantine/core";
import { IconSearch } from "@tabler/icons-react";
import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { detectLlmServiceOptions } from "@/client/@tanstack/react-query.gen";
import type { DetectResult } from "@/client/types.gen";
import { useConfig, useUpdateConfig } from "@/hooks/use-config";
import { extractErrorMessage } from "@/lib/api-error";
import { toneColor } from "@/lib/ui-colors";

/**
 * 启停管理还没启用时的入口: 点「自动检测」找本机翻译服务的可执行文件 (占端口的进程 / PATH / 常见安装位置),
 * 选一个即可一键填好并启用. 只读探测; 写配置要用户点「使用并启用」.
 */
export function LlmServiceDetect() {
  const { t } = useTranslation("settings");
  const queryClient = useQueryClient();
  const { data: config } = useConfig();
  const save = useUpdateConfig();
  const [result, setResult] = useState<DetectResult | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  const detect = async () => {
    setLoading(true);
    setError(null);
    try {
      setResult(await queryClient.fetchQuery({ ...detectLlmServiceOptions(), staleTime: 0 }));
    } catch (e) {
      setResult(null);
      setError(extractErrorMessage(e, t("llmService.detect.failed")));
    } finally {
      setLoading(false);
    }
  };

  const apply = (command: string) => {
    const env = result?.env ?? {};
    const existing = config?.llm?.local_service?.env ?? {};
    const localService: Record<string, unknown> = { enabled: true, command };
    // 只在原来没配环境变量时带上探测到的 (已有的不覆盖).
    if (Object.keys(existing).length === 0 && Object.keys(env).length > 0) localService.env = env;
    save.mutate({ body: { llm: { local_service: localService } } });
  };

  return (
    <Stack gap="xs" mt="xs">
      <Group>
        <Button
          size="xs"
          variant="light"
          leftSection={<IconSearch size={14} />}
          loading={loading}
          onClick={() => void detect()}
        >
          {t("llmService.detect.button")}
        </Button>
      </Group>
      {error ? (
        <Alert color={toneColor("danger")} variant="light">
          {error}
        </Alert>
      ) : null}
      {result ? (
        <Stack gap={6}>
          {(result.candidates ?? []).map((c) => (
            <Group key={c.path} gap="xs" wrap="nowrap">
              <Code style={{ wordBreak: "break-all" }}>{c.path}</Code>
              <Text size="xs" c="dimmed" style={{ whiteSpace: "nowrap" }}>
                {t(`llmService.detect.source.${c.source}`)}
              </Text>
              {c.confirmed ? null : (
                <Text size="xs" c={toneColor("warning")} style={{ whiteSpace: "nowrap" }}>
                  {t("llmService.detect.unconfirmed")}
                </Text>
              )}
              <Button size="compact-xs" loading={save.isPending} onClick={() => apply(c.path)}>
                {t("llmService.detect.use")}
              </Button>
            </Group>
          ))}
          {Object.entries(result.env ?? {}).map(([name, value]) => (
            <Text size="xs" c="dimmed" key={name}>
              {t("llmService.detect.env", { name, value })}
            </Text>
          ))}
          {(result.notes ?? []).map((note) => (
            <Text size="xs" c={toneColor("warning")} key={note}>
              {note}
            </Text>
          ))}
        </Stack>
      ) : null}
    </Stack>
  );
}
