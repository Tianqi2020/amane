import { Badge, Collapse, List, Stack, Text, Tooltip, UnstyledButton } from "@mantine/core";
import { useDisclosure } from "@mantine/hooks";
import { IconAlertTriangle } from "@tabler/icons-react";
import type { TFunction } from "i18next";
import { useTranslation } from "react-i18next";
import type { PerformerFlagInfo } from "@/client/types.gen";

type FlagSubject = "movie" | "actor";

/** 类别取值 -> 中文名 (界面一律中文, 来源上的日文原文放在依据里). */
function categoryNames(flag: PerformerFlagInfo, t: TFunction<"metadata">): string {
  const names = flag.categories.map((category) => t(`performerFlag.categories.${category}`));
  return names.join(" / ");
}

function useCategoryNames(flag: PerformerFlagInfo): string {
  const { t } = useTranslation("metadata");
  return categoryNames(flag, t);
}

function useHeadline(flag: PerformerFlagInfo, subject: FlagSubject): string {
  const { t } = useTranslation("metadata");
  return t(`performerFlag.${subject}.${flag.level}`);
}

type Evidence = Record<string, unknown>;

function str(value: unknown): string {
  return typeof value === "string" ? value : String(value ?? "");
}

function EvidenceLine({ item }: { item: Evidence }) {
  const { t } = useTranslation("metadata");
  switch (item.kind) {
    case "dmm_category":
      // (fork) 原文是日文, 附上后端给的中文类别.
      return item.category ? (
        <>
          {t("performerFlag.evidence.dmmCategoryNamed", {
            name: str(item.name),
            category: t(`performerFlag.categories.${str(item.category)}`, {
              defaultValue: str(item.category),
            }),
          })}
        </>
      ) : (
        <>{t("performerFlag.evidence.dmmCategory", { name: str(item.name) })}</>
      );
    case "source_work":
      return (
        <>
          {t("performerFlag.evidence.sourceWork", {
            source: t(`performerFlag.sources.${str(item.source)}`, {
              defaultValue: str(item.source),
            }),
            actor: str(item.actor),
            number: str(item.number),
            by: t(`performerFlag.evidence.by.${str(item.by)}`, { defaultValue: str(item.by) }),
          })}{" "}
          <ExternalLink url={item.url} />
        </>
      );
    case "source_entry": {
      const numbers = Array.isArray(item.common_numbers) ? (item.common_numbers as string[]) : [];
      return (
        <>
          {t("performerFlag.evidence.sourceEntry", {
            source: t(`performerFlag.sources.${str(item.source)}`, {
              defaultValue: str(item.source),
            }),
            name: str(item.name),
            matched: str(item.matched_name),
          })}
          {numbers.length > 0 &&
            ` ${t("performerFlag.evidence.common", { total: Number(item.common_count ?? numbers.length), list: numbers.join(", ") })}`}
          {numbers.length === 0 && ` ${t("performerFlag.evidence.nameOnly")}`}{" "}
          <ExternalLink url={item.url} />
        </>
      );
    }
    case "r18dev_stats":
      return (
        <>
          {t("performerFlag.evidence.r18dev", {
            name: str(item.name),
            works: Number(item.works ?? 0),
            flagged: Number(item.flagged ?? 0),
          })}
        </>
      );
    case "unofficial_name":
      return (
        <>
          {t("performerFlag.evidence.unofficial", {
            name: str(item.name),
            sites: Array.isArray(item.sites) ? (item.sites as string[]).join(", ") : "",
          })}
        </>
      );
    case "actor":
      return (
        <>
          {t("performerFlag.evidence.actor", {
            name: str(item.name),
            level: t(`performerFlag.levels.${str(item.level)}`, { defaultValue: str(item.level) }),
          })}
        </>
      );
    default:
      return <>{JSON.stringify(item)}</>;
  }
}

function ExternalLink({ url }: { url: unknown }) {
  const { t } = useTranslation("metadata");
  if (typeof url !== "string" || !url.startsWith("https://")) return null;
  return (
    <a href={url} target="_blank" rel="noreferrer noopener">
      {t("performerFlag.evidence.open")}
    </a>
  );
}

function FlagDetailList({ flag }: { flag: PerformerFlagInfo }) {
  const { t } = useTranslation("metadata");
  return (
    <Stack gap={4}>
      <List size="xs" spacing={2}>
        {flag.evidence.map((item, index) => (
          <List.Item key={index}>
            <EvidenceLine item={item as Evidence} />
          </List.Item>
        ))}
      </List>
      {flag.category_bases.length > 0 && (
        <>
          <Text size="xs" fw={600}>
            {flag.category_conflict ? t("performerFlag.basesConflict") : t("performerFlag.bases")}
          </Text>
          <List size="xs" spacing={2}>
            {flag.category_bases.map((basis, index) => (
              <List.Item key={index}>
                {t(`performerFlag.sources.${basis.source}`, { defaultValue: basis.source })}:{" "}
                {basis.text} {"→"} {t(`performerFlag.categories.${basis.category}`)}
              </List.Item>
            ))}
          </List>
        </>
      )}
    </Stack>
  );
}

/** 海报上的标记: 悬停看依据. */
export function performerFlagMark(
  flag: PerformerFlagInfo | null | undefined,
  subject: FlagSubject,
  t: TFunction<"metadata">,
) {
  if (!flag) return null;
  const categories = categoryNames(flag, t);
  return {
    label: categories,
    title: (
      <Stack gap={2}>
        <Text size="xs" fw={600}>
          {t(`performerFlag.${subject}.${flag.level}`)} ({categories})
        </Text>
        <FlagDetailList flag={flag} />
      </Stack>
    ),
  };
}

/** 列表行内的标记. */
export function PerformerFlagBadge({
  flag,
  subject = "movie",
}: {
  flag: PerformerFlagInfo | null | undefined;
  subject?: FlagSubject;
}) {
  const headline = useHeadline(flag ?? EMPTY_FLAG, subject);
  const categories = useCategoryNames(flag ?? EMPTY_FLAG);
  if (!flag) return null;
  return (
    <Tooltip
      multiline
      w={360}
      label={
        <Stack gap={2}>
          <Text size="xs" fw={600}>
            {headline} ({categories})
          </Text>
          <FlagDetailList flag={flag} />
        </Stack>
      }
    >
      <Badge
        size="xs"
        color="yellow"
        variant="light"
        leftSection={<IconAlertTriangle size={10} />}
        style={{ flexShrink: 0 }}
      >
        {categories}
      </Badge>
    </Tooltip>
  );
}

/** 详情页提示: 「可能含变性/伪娘类演员: 依据 …」, 依据可展开. */
export function PerformerFlagNotice({
  flag,
  subject = "movie",
}: {
  flag: PerformerFlagInfo | null | undefined;
  subject?: FlagSubject;
}) {
  const { t } = useTranslation("metadata");
  const [opened, { toggle }] = useDisclosure(false);
  const headline = useHeadline(flag ?? EMPTY_FLAG, subject);
  const categories = useCategoryNames(flag ?? EMPTY_FLAG);
  if (!flag) return null;
  return (
    <Stack gap={4}>
      <UnstyledButton onClick={toggle} aria-expanded={opened}>
        <Text size="sm" c="yellow">
          {headline}: {categories}
          {flag.category_conflict ? ` (${t("performerFlag.conflict")})` : ""} ·{" "}
          {opened ? t("performerFlag.hideEvidence") : t("performerFlag.showEvidence")}
        </Text>
      </UnstyledButton>
      <Collapse expanded={opened}>
        <FlagDetailList flag={flag} />
      </Collapse>
    </Stack>
  );
}

const EMPTY_FLAG: PerformerFlagInfo = {
  level: "name_only",
  prompted: false,
  categories: [],
  category_conflict: false,
  evidence: [],
  category_bases: [],
};
