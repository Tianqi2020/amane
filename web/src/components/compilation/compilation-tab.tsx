// (fork) 影片详情的「收录」与「被收录」页签.
import {
  Alert,
  Badge,
  Button,
  Card,
  Center,
  Collapse,
  Group,
  Loader,
  Menu,
  Stack,
  Table,
  Text,
  Title,
  Tooltip,
  UnstyledButton,
} from "@mantine/core";
import { useDisclosure } from "@mantine/hooks";
import {
  IconArrowBackUp,
  IconCheck,
  IconChevronDown,
  IconChevronRight,
  IconDots,
  IconPlayerPlay,
  IconPlus,
  IconWaveSine,
  IconX,
} from "@tabler/icons-react";
import { useQuery } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import type { ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { getMovieCompilationOptions } from "@/client/@tanstack/react-query.gen";
import type {
  CompilationBadge,
  CompilationLinkItem,
  LinkBasis,
  LinkDecision,
  LinkLevel,
  MovieCompilationDetail,
} from "@/client/types.gen";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";
import { extractErrorMessage } from "@/lib/api-error";
import { LINK_BASES } from "@/lib/exhaustive-maps";
import { useShownTitle } from "@/lib/localized-names";
import { formatPlaybackTimestamp } from "@/lib/media/playback-timestamp";
import { useInheritedFrom } from "@/lib/origin";
import { toneColor, type StatusTone } from "@/lib/ui-colors";
import { AddSourceModal } from "./add-source-modal";
import { useLinkEdit, useSoundRecheck } from "./compilation-queries";
import { CompilationTimeline } from "./compilation-timeline";

const LEVEL_TONE: Record<LinkLevel, StatusTone> = {
  confirmed: "success",
  stated: "progress",
  inferred: "warning",
  candidate: "neutral",
};

/** 一行里最多列几段位置, 其余只写段数. */
const MAX_SPANS = 4;
/** 正在用声纹核对时多久刷新一次. */
const LISTENING_REFRESH_MS = 5_000;

export function CompilationSources({
  metadataId,
  runtime,
  onPlayFrom,
}: {
  metadataId: number;
  runtime: number | null | undefined;
  /** 播放器不能定位时为空. */
  onPlayFrom: ((seconds: number) => void) | null;
}) {
  const { t } = useTranslation("metadata");
  const [adding, add] = useDisclosure(false);
  const { edit, pending } = useLinkEdit(metadataId);
  const sound = useSoundRecheck(metadataId);
  return (
    <Loaded metadataId={metadataId}>
      {({ badge, sources, candidates, removed, listening }) => (
        <>
          <Group justify="space-between" align="flex-start" gap="sm">
            <Stack gap={2} style={{ flex: "1 1 280px" }}>
              <Title order={5}>
                {badge != null && sources.length > 0
                  ? t(`compilation.headline.${badge.kind}`, { count: sources.length })
                  : badge == null && sources.length + candidates.length + removed.length > 0
                    ? t("compilation.listedSources")
                    : t("compilation.unknownSources")}
              </Title>
              {(badge != null || sources.length > 0) && <Summary badge={badge} sources={sources} />}
            </Stack>
            <Group gap="xs">
              <Button
                size="xs"
                variant="default"
                leftSection={<IconWaveSine size={16} />}
                loading={sound.pending}
                disabled={listening}
                onClick={sound.recheck}
              >
                {t(listening ? "compilation.sound.listening" : "compilation.sound.recheck")}
              </Button>
              <Button
                size="xs"
                variant="default"
                leftSection={<IconPlus size={16} />}
                onClick={add.open}
              >
                {t("compilation.add.action")}
              </Button>
            </Group>
          </Group>
          <CompilationTimeline sources={sources} runtime={runtime} onPlayFrom={onPlayFrom} />
          {sources.length > 0 && (
            <LinkTable
              items={sources}
              onPlayFrom={onPlayFrom}
              actions={(item) => <SourceMenu item={item} disabled={pending} onEdit={edit} />}
            />
          )}
          <Folded
            label={t("compilation.candidates", { count: candidates.length })}
            items={candidates}
          >
            <LinkTable
              items={candidates}
              actions={(item) => (
                <Group gap={4} wrap="nowrap" justify="flex-end">
                  <HintedActionIcon
                    label={t("compilation.actions.keep")}
                    variant="subtle"
                    color={toneColor("success")}
                    disabled={pending}
                    onClick={() => edit(item.key, "keep")}
                  >
                    <IconCheck size={16} />
                  </HintedActionIcon>
                  <HintedActionIcon
                    label={t("compilation.actions.remove")}
                    variant="subtle"
                    color={toneColor("neutral")}
                    disabled={pending}
                    onClick={() => edit(item.key, "remove")}
                  >
                    <IconX size={16} />
                  </HintedActionIcon>
                </Group>
              )}
            />
          </Folded>
          <Folded label={t("compilation.removed", { count: removed.length })} items={removed}>
            <LinkTable
              items={removed}
              actions={(item) => (
                <HintedActionIcon
                  label={t("compilation.actions.restore")}
                  variant="subtle"
                  disabled={pending}
                  onClick={() => edit(item.key, "clear")}
                >
                  <IconArrowBackUp size={16} />
                </HintedActionIcon>
              )}
            />
          </Folded>
          <AddSourceModal metadataId={metadataId} opened={adding} onClose={add.close} />
        </>
      )}
    </Loaded>
  );
}

export function CompilationContainers({ metadataId }: { metadataId: number }) {
  const { t } = useTranslation("metadata");
  return (
    <Loaded metadataId={metadataId}>
      {({ containers }) => (
        <>
          <Title order={5}>{t("compilation.containers", { count: containers.length })}</Title>
          <LinkTable items={containers} />
        </>
      )}
    </Loaded>
  );
}

function Loaded({
  metadataId,
  children,
}: {
  metadataId: number;
  children: (detail: MovieCompilationDetail) => ReactNode;
}) {
  const { t } = useTranslation("common");
  const query = useQuery({
    ...getMovieCompilationOptions({ path: { metadata_id: metadataId } }),
    refetchInterval: ({ state }) => (state.data?.listening ? LISTENING_REFRESH_MS : false),
  });
  return (
    <Card withBorder radius="md" p="md">
      <Stack gap="sm">
        {query.data != null ? (
          children(query.data)
        ) : query.isError ? (
          <Alert color={toneColor("danger")} variant="light">
            <Group justify="space-between">
              {extractErrorMessage(query.error, t("toast.operationFailed"))}
              <Button size="compact-xs" variant="light" onClick={() => void query.refetch()}>
                {t("actions.retry")}
              </Button>
            </Group>
          </Alert>
        ) : (
          <Center mih={80}>
            <Loader size="sm" />
          </Center>
        )}
      </Stack>
    </Card>
  );
}

/** 「2 部已证实, 3 部网站写明」; 没有名单时说明可以手动添加. */
function Summary({
  badge,
  sources,
}: {
  badge: CompilationBadge | null;
  sources: CompilationLinkItem[];
}) {
  const { t } = useTranslation("metadata");
  const parts = (["confirmed", "stated", "inferred"] as const).flatMap((level) => {
    const count = sources.filter((item) => item.level === level).length;
    return count > 0 ? [t(`compilation.levelCounts.${level}`, { count })] : [];
  });
  if (badge != null && badge.total > 0) {
    parts.push(t("compilation.owned", { owned: badge.in_library, total: badge.total }));
  }
  return (
    <Text size="sm" c="dimmed">
      {parts.length > 0 ? parts.join(", ") : t("compilation.unknownHint")}
    </Text>
  );
}

function LinkTable({
  items,
  onPlayFrom = null,
  actions,
}: {
  items: CompilationLinkItem[];
  onPlayFrom?: ((seconds: number) => void) | null;
  actions?: (item: CompilationLinkItem) => ReactNode;
}) {
  const { t } = useTranslation("metadata");
  const placed = items.some((item) => (item.spans ?? []).length > 0);
  const kinds = items.some((item) => item.kind != null);
  return (
    <Table.ScrollContainer minWidth={placed ? 640 : 420}>
      <Table verticalSpacing="xs">
        <Table.Thead>
          <Table.Tr>
            <Table.Th>{t("compilation.columns.film")}</Table.Th>
            {kinds && <Table.Th>{t("compilation.columns.kind")}</Table.Th>}
            {placed && <Table.Th>{t("compilation.columns.position")}</Table.Th>}
            {placed && <Table.Th>{t("compilation.columns.sourcePosition")}</Table.Th>}
            <Table.Th>{t("compilation.columns.library")}</Table.Th>
            <Table.Th>{t("compilation.columns.basis")}</Table.Th>
            {actions != null && <Table.Th w={80} />}
          </Table.Tr>
        </Table.Thead>
        <Table.Tbody>
          {items.map((item) => (
            <Table.Tr key={item.key}>
              <Table.Td maw={320}>
                <FilmCell item={item} />
              </Table.Td>
              {kinds && (
                <Table.Td>
                  {item.kind != null && (
                    <Badge size="sm" variant="light" color="violet">
                      {t(`compilation.kinds.${item.kind}`)}
                    </Badge>
                  )}
                </Table.Td>
              )}
              {placed && (
                <Table.Td>
                  <Positions item={item} onPlayFrom={onPlayFrom} />
                </Table.Td>
              )}
              {placed && (
                <Table.Td>
                  {(item.spans ?? []).slice(0, MAX_SPANS).map((span) => (
                    <Text key={span.start} size="sm" ff="monospace">
                      {t("compilation.from", { time: formatPlaybackTimestamp(span.source_start) })}
                    </Text>
                  ))}
                </Table.Td>
              )}
              <Table.Td>
                <Badge
                  size="sm"
                  variant="light"
                  color={toneColor(item.movie != null ? "success" : "neutral")}
                >
                  {t(item.movie != null ? "compilation.inLibrary" : "compilation.notInLibrary")}
                </Badge>
              </Table.Td>
              <Table.Td>
                <BasisBadge bases={item.bases} level={item.level} />
                {item.unheard && (
                  <Text size="xs" c="dimmed">
                    {t("compilation.sound.unheard")}
                  </Text>
                )}
              </Table.Td>
              {actions != null && <Table.Td ta="right">{actions(item)}</Table.Td>}
            </Table.Tr>
          ))}
        </Table.Tbody>
      </Table>
    </Table.ScrollContainer>
  );
}

function FilmCell({ item }: { item: CompilationLinkItem }) {
  const inheritedFrom = useInheritedFrom();
  const title = useShownTitle(item.movie?.title ?? item.title).text;
  const number = item.movie?.number ?? item.number;
  return (
    <Stack gap={0}>
      {item.movie != null ? (
        <Link
          to="/meta/$metadataId"
          params={{ metadataId: String(item.movie.id) }}
          search={inheritedFrom}
          style={{ textDecoration: "none" }}
        >
          <Text component="span" size="sm" ff="monospace">
            {number}
          </Text>
        </Link>
      ) : (
        number && (
          <Text size="sm" ff="monospace">
            {number}
          </Text>
        )
      )}
      {title && (
        <Text size="xs" c="dimmed" lineClamp={2}>
          {title}
        </Text>
      )}
    </Stack>
  );
}

function Positions({
  item,
  onPlayFrom,
}: {
  item: CompilationLinkItem;
  onPlayFrom: ((seconds: number) => void) | null;
}) {
  const { t } = useTranslation("metadata");
  const spans = item.spans ?? [];
  if (spans.length === 0) {
    return (
      <Text size="sm" c="dimmed">
        {t("compilation.unknownPosition")}
      </Text>
    );
  }
  return (
    <>
      {spans.slice(0, MAX_SPANS).map((span) => {
        const range = `${formatPlaybackTimestamp(span.start)} – ${formatPlaybackTimestamp(span.end)}`;
        return onPlayFrom === null ? (
          <Text key={span.start} size="sm" ff="monospace">
            {range}
          </Text>
        ) : (
          <Button
            key={span.start}
            size="compact-xs"
            variant="light"
            leftSection={<IconPlayerPlay size={12} />}
            aria-label={t("compilation.playFrom", { time: formatPlaybackTimestamp(span.start) })}
            onClick={() => onPlayFrom(span.start)}
            display="block"
            mb={2}
          >
            {range}
          </Button>
        );
      })}
      {spans.length > MAX_SPANS && (
        <Text size="xs" c="dimmed">
          {t("compilation.moreSpans", { count: spans.length - MAX_SPANS })}
        </Text>
      )}
    </>
  );
}

/** 显示最可靠的一种依据, 悬浮列出全部. */
function BasisBadge({ bases, level }: { bases: readonly LinkBasis[]; level: LinkLevel }) {
  const { t } = useTranslation("metadata");
  const names = LINK_BASES.filter((basis) => bases.includes(basis)).map((basis) =>
    t(`compilation.bases.${basis}`),
  );
  return (
    <Tooltip label={names.join(", ")} disabled={names.length < 2}>
      <Badge size="sm" variant="light" color={toneColor(LEVEL_TONE[level])}>
        {level === "candidate" ? t("compilation.levels.candidate") : names[0]}
      </Badge>
    </Tooltip>
  );
}

function SourceMenu({
  item,
  disabled,
  onEdit,
}: {
  item: CompilationLinkItem;
  disabled: boolean;
  onEdit: (source: string, decision: LinkDecision) => void;
}) {
  const { t } = useTranslation("metadata");
  const decided = item.bases.includes("user");
  return (
    <Menu position="bottom-end">
      <Menu.Target>
        <HintedActionIcon
          label={t("compilation.actions.menu", { number: item.number || item.title })}
          variant="subtle"
          color="gray"
          disabled={disabled}
        >
          <IconDots size={16} />
        </HintedActionIcon>
      </Menu.Target>
      <Menu.Dropdown>
        {decided ? (
          <Menu.Item
            leftSection={<IconArrowBackUp size={14} />}
            onClick={() => onEdit(item.key, "clear")}
          >
            {t("compilation.actions.clear")}
          </Menu.Item>
        ) : (
          <Menu.Item leftSection={<IconCheck size={14} />} onClick={() => onEdit(item.key, "keep")}>
            {t("compilation.actions.keep")}
          </Menu.Item>
        )}
        <Menu.Item leftSection={<IconX size={14} />} onClick={() => onEdit(item.key, "remove")}>
          {t("compilation.actions.remove")}
        </Menu.Item>
      </Menu.Dropdown>
    </Menu>
  );
}

function Folded({
  label,
  items,
  children,
}: {
  label: string;
  items: readonly CompilationLinkItem[];
  children: ReactNode;
}) {
  const [opened, { toggle }] = useDisclosure(false);
  if (items.length === 0) return null;
  return (
    <Stack gap="xs">
      <UnstyledButton onClick={toggle} aria-expanded={opened}>
        <Group gap={4} wrap="nowrap">
          {opened ? <IconChevronDown size={16} /> : <IconChevronRight size={16} />}
          <Text size="sm" c="dimmed">
            {label}
          </Text>
        </Group>
      </UnstyledButton>
      <Collapse expanded={opened}>{children}</Collapse>
    </Stack>
  );
}
