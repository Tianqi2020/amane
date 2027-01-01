// (fork) 设置页「声纹」块顶部: 取过多少、占多大、现在在做什么.
import { Text } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { compilationSoundStatusOptions } from "@/client/@tanstack/react-query.gen";
import { QueryError } from "@/components/common/query-error";
import { formatFileSize } from "@/lib/utils";

export function SoundCard() {
  const { t } = useTranslation("metadata");
  const { data, error, refetch } = useQuery({
    ...compilationSoundStatusOptions(),
    refetchInterval: 10_000,
  });
  if (data == null) {
    return error ? <QueryError error={error} onRetry={() => void refetch()} /> : null;
  }
  const parts = [t(`compilation.sound.phase.${data.phase}`, { number: data.number ?? "" })];
  if (data.waiting > 0) parts.push(t("compilation.sound.waiting", { count: data.waiting }));
  if (data.films > 0) {
    parts.push(
      t("compilation.sound.taken", { count: data.films, size: formatFileSize(data.size) }),
    );
  }
  const failed = data.failed ?? [];
  return (
    <Text size="sm" c="dimmed" mb="xs" data-testid="sound-status" component="div">
      {parts.join(" · ")}
      {failed.length > 0 && (
        <details>
          <summary>{t("compilation.sound.failed", { count: failed.length })}</summary>
          {failed.map((item) => (
            <div key={`${item.number}-${item.part}`}>
              {item.number}: {item.reason}
            </div>
          ))}
        </details>
      )}
    </Text>
  );
}
