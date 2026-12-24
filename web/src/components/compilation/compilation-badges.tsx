// (fork) 合集识别: 片卡、表格与详情页头上的标记.
import { Badge, Group, type BadgeProps } from "@mantine/core";
import { IconCheck, IconStack2 } from "@tabler/icons-react";
import type { TFunction } from "i18next";
import { useTranslation } from "react-i18next";
import type { CompilationBadge as CompilationInfo } from "@/client/types.gen";
import type { MarkContent } from "@/components/cover-marks/cover-mark-chip";
import { toneColor } from "@/lib/ui-colors";

/** 「精选 6」「短片合并 4」; 没找到名单时只有种类. */
function shortLabel(info: CompilationInfo, t: TFunction<"metadata">): string {
  const kind = t(`compilation.shortKinds.${info.kind}`);
  return info.total > 0 ? `${kind} ${info.total}` : kind;
}

/** 封面标记: 种类与部数, 原片都在库里时带对勾. 位置与样子见 lib/cover-marks/registry.ts. */
export function compilationMark(
  info: CompilationInfo | null | undefined,
  t: TFunction<"metadata">,
): MarkContent | null {
  if (info == null) return null;
  const kind = t(`compilation.kinds.${info.kind}`);
  return {
    label: shortLabel(info, t),
    title:
      info.presence == null
        ? `${kind}: ${t("compilation.unknownSources")}`
        : `${kind}: ${t("compilation.owned", { owned: info.in_library, total: info.total })}`,
    trailing: info.presence === "all" && (
      <IconCheck size="1em" color="var(--mantine-color-teal-4)" />
    ),
  };
}

/** 列表行内的标记. */
export function CompilationInlineBadge({ info }: { info: CompilationInfo | null | undefined }) {
  const { t } = useTranslation("metadata");
  if (info == null) return null;
  return (
    <KindBadge size="xs" style={{ flexShrink: 0 }}>
      {shortLabel(info, t)}
    </KindBadge>
  );
}

/** 详情页片名下面: 是哪种合集、原片在不在库里, 或者被几部合集收录. */
export function CompilationHeadline({
  info,
  containedIn,
}: {
  info: CompilationInfo | null | undefined;
  containedIn: number;
}) {
  const { t } = useTranslation("metadata");
  if (info == null && containedIn === 0) return null;
  return (
    <Group gap={6}>
      {info != null && (
        <KindBadge>
          {t(`compilation.kinds.${info.kind}`)}
          {info.total > 0 && ` · ${t(`compilation.counts.${info.kind}`, { count: info.total })}`}
        </KindBadge>
      )}
      {info?.presence === "all" && (
        <Badge variant="light" color={toneColor("success")} leftSection={<IconCheck size={12} />}>
          {t("compilation.presence.all")}
        </Badge>
      )}
      {containedIn > 0 && (
        <KindBadge>{t("compilation.containedIn", { count: containedIn })}</KindBadge>
      )}
    </Group>
  );
}

function KindBadge(props: BadgeProps) {
  return <Badge variant="light" color="violet" leftSection={<IconStack2 size={12} />} {...props} />;
}
