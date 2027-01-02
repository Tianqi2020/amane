// (fork) 详情页片名下面: 本片内容是不是已经在库里、精选总集编的声纹对上多少、是不是配信短片.
import { Anchor, Badge, Button, Group, Stack, Text } from "@mantine/core";
import { IconArchive } from "@tabler/icons-react";
import { useQuery } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { Fragment, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { getMovieCompilationHeadlineOptions } from "@/client/@tanstack/react-query.gen";
import type { CompilationCoverage, ContentOverlapBrief } from "@/client/types.gen";
import { extractErrorMessage } from "@/lib/api-error";
import {
  DISCARD_REASON,
  discardComment,
  type OverlapLine,
  overlapLines,
} from "@/lib/compilation-overlap";
import { useInheritedFrom } from "@/lib/origin";
import { toneColor } from "@/lib/ui-colors";

/** 弃置对话框的预填内容; 用户仍要自己点确认. */
export interface DiscardDraft {
  reason: string;
  comment: string;
}

const SLOT = "%films%";
/** 声纹核对中隔这么久再看一次. */
const LISTENING_REFRESH_MS = 5000;

/** 把文案里的占位换成链接, 语序由各语言的文案决定. */
function fill(template: string, node: ReactNode): ReactNode {
  const [before, after = ""] = template.split(SLOT);
  return (
    <>
      {before}
      {node}
      {after}
    </>
  );
}

function join(parts: ReactNode[], separator: string): ReactNode {
  return parts.map((part, index) => (
    // 顺序固定, 用下标即可.
    <Fragment key={index}>
      {index > 0 && separator}
      {part}
    </Fragment>
  ));
}

export function ContentOverlapHeadline({
  metadataId,
  onDiscard,
  discarding = false,
}: {
  metadataId: number;
  /** 打开弃置对话框; 已弃置的片为空. */
  onDiscard: ((draft: DiscardDraft) => void) | null;
  discarding?: boolean;
}) {
  const { t } = useTranslation(["metadata", "common"]);
  const query = useQuery({
    ...getMovieCompilationHeadlineOptions({ path: { metadata_id: metadataId } }),
    refetchInterval: ({ state }) => (state.data?.listening ? LISTENING_REFRESH_MS : false),
  });
  if (query.isError && query.data == null) {
    return (
      <Group gap="xs">
        <Text size="sm" c={toneColor("danger")}>
          {t("compilation.overlap.loadFailed", {
            reason: extractErrorMessage(query.error, t("common:toast.operationFailed")),
          })}
        </Text>
        <Button size="compact-xs" variant="light" onClick={() => void query.refetch()}>
          {t("common:actions.retry")}
        </Button>
      </Group>
    );
  }
  const detail = query.data;
  if (detail == null) return null;
  const lines = overlapLines(detail);
  const coverage = detail.coverage;
  const short = detail.form === "digital_short";
  if (lines.length === 0 && coverage == null && !short) return null;
  return (
    <Stack gap={4}>
      {lines.map((line) => (
        <OverlapRow
          key={`${line.side}-${line.status}`}
          line={line}
          onDiscard={onDiscard}
          discarding={discarding}
        />
      ))}
      {coverage != null && <Coverage coverage={coverage} />}
      {short && (
        <Group gap={6}>
          <Badge variant="light" color={toneColor("neutral")}>
            {t("compilation.form.digital_short")}
          </Badge>
        </Group>
      )}
    </Stack>
  );
}

function OverlapRow({
  line,
  onDiscard,
  discarding,
}: {
  line: OverlapLine;
  onDiscard: ((draft: DiscardDraft) => void) | null;
  discarding: boolean;
}) {
  const { t } = useTranslation(["metadata", "common"]);
  const numberSeparator = t("common:settingsForm.nameSeparator");
  const phraseSeparator = t("compilation.overlap.phraseSeparator");
  const films = line.groups.flatMap((group) => group.films);
  const links = (items: ContentOverlapBrief[]) =>
    join(
      items.map((item) => <FilmNumber key={item.number} item={item} />),
      numberSeparator,
    );
  const { status, side } = line;
  let content: ReactNode;
  if (status === "same" || status === "twin") {
    content = fill(t(`compilation.overlap.line.${status}`, { films: SLOT }), links(films));
  } else {
    const phrases = join(
      line.groups.map((group) =>
        fill(
          side === "marked"
            ? t(`compilation.overlap.phrase.${group.relation}`, { films: SLOT })
            : t(`compilation.overlap.covering.${group.relation}`, { films: SLOT }),
          links(group.films),
        ),
      ),
      phraseSeparator,
    );
    content = fill(
      side === "marked"
        ? t(`compilation.overlap.line.${status}`, { films: SLOT })
        : status === "candidate"
          ? t("compilation.overlap.coveringLine.candidate", { films: SLOT })
          : t("compilation.overlap.coveringLine.possible", { films: SLOT }),
      phrases,
    );
  }
  const draft = (): DiscardDraft => ({ reason: DISCARD_REASON, comment: discardComment(line) });
  return (
    <Group gap="xs" wrap="wrap">
      <Text size="sm" fw={status === "candidate" ? 600 : undefined}>
        {content}
      </Text>
      {onDiscard != null && side === "marked" && (status === "candidate" || status === "same") && (
        <Button
          size="compact-xs"
          variant="light"
          color="yellow"
          leftSection={<IconArchive size={14} />}
          loading={discarding}
          onClick={() => onDiscard(draft())}
        >
          {t("compilation.overlap.discard")}
        </Button>
      )}
    </Group>
  );
}

function FilmNumber({ item }: { item: ContentOverlapBrief }) {
  const inheritedFrom = useInheritedFrom();
  return (
    <Anchor
      size="sm"
      renderRoot={(props) => (
        <Link
          {...props}
          to="/meta/$metadataId"
          params={{ metadataId: String(item.movie_id) }}
          search={inheritedFrom}
        />
      )}
    >
      {item.number}
    </Anchor>
  );
}

/** 「原片都在库, 声纹对上 99%, 没对上 1.2 分钟」. */
function Coverage({ coverage }: { coverage: CompilationCoverage }) {
  const { t } = useTranslation("metadata");
  const parts: string[] = [];
  const { sources_total: total, sources_in_library: owned } = coverage;
  if (total > 0) {
    parts.push(
      owned >= total
        ? t("compilation.coverage.allOwned")
        : t("compilation.coverage.owned", { owned, total }),
    );
  }
  if (coverage.matched_ratio != null) {
    // 向下取整: 还有没对上的就不写 100%.
    const percent = Math.floor(coverage.matched_ratio * 100 + 1e-9);
    parts.push(t("compilation.coverage.matched", { percent }));
  }
  if (coverage.unmatched_seconds != null) {
    const minutes = (coverage.unmatched_seconds / 60).toFixed(1);
    parts.push(t("compilation.coverage.unmatched", { minutes }));
  }
  if (parts.length === 0) return null;
  return (
    <Text size="sm" c="dimmed">
      {parts.join(t("compilation.overlap.phraseSeparator"))}
    </Text>
  );
}
