import { Box, Tooltip, UnstyledButton } from "@mantine/core";
import { useTranslation } from "react-i18next";
import type { CompilationLinkItem } from "@/client/types.gen";
import { formatPlaybackTimestamp } from "@/lib/media/playback-timestamp";

/** 名单在合集里的先后分布: 一段一块, 没找到出处的留空. 全是推断、没有时间位置时不出. */
export function CompilationTimeline({
  sources,
  runtime,
  onPlayFrom,
}: {
  sources: readonly CompilationLinkItem[];
  /** 合集片长 (分钟). */
  runtime: number | null | undefined;
  onPlayFrom: ((seconds: number) => void) | null;
}) {
  const { t } = useTranslation("metadata");
  const spans = sources
    .flatMap((source, order) =>
      (source.spans ?? []).map((span) => ({ ...span, order, name: source.number || source.title })),
    )
    .toSorted((a, b) => a.start - b.start);
  const total = Math.max((runtime ?? 0) * 60, ...spans.map((span) => span.end));
  if (spans.length === 0 || total <= 0) return null;
  return (
    <Box
      pos="relative"
      h={36}
      bg="var(--mantine-color-default-hover)"
      style={{ borderRadius: "var(--mantine-radius-sm)", overflow: "hidden" }}
      role="group"
      aria-label={t("compilation.timeline")}
    >
      {spans.map((span) => {
        const label = `${span.name} ${formatPlaybackTimestamp(span.start)} – ${formatPlaybackTimestamp(span.end)}`;
        return (
          <Tooltip key={`${span.order}-${span.start}`} label={label}>
            <UnstyledButton
              aria-label={label}
              disabled={onPlayFrom === null}
              onClick={() => onPlayFrom?.(span.start)}
              pos="absolute"
              top={0}
              h="100%"
              px={4}
              left={`${(span.start / total) * 100}%`}
              w={`max(2px, calc(${((span.end - span.start) / total) * 100}% - 1px))`}
              bg={`var(--mantine-color-violet-${span.order % 2 === 0 ? 7 : 5})`}
              c="white"
              fz="xs"
              ff="monospace"
              ta="center"
              style={{
                overflow: "hidden",
                whiteSpace: "nowrap",
                cursor: onPlayFrom === null ? "default" : "pointer",
              }}
            >
              {span.name}
            </UnstyledButton>
          </Tooltip>
        );
      })}
    </Box>
  );
}
