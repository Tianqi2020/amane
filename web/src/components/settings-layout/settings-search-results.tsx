/** (fork) 设置搜索的结果: 按所在的页分组, 点一项跳到那里并标出来. */
import { Button, Group, Loader, Paper, Stack, Text, UnstyledButton } from "@mantine/core";
import { IconChevronRight } from "@tabler/icons-react";
import { useNavigate } from "@tanstack/react-router";
import { useDeferredValue, useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import { EmptyState } from "@/components/common/empty-state";
import {
  groupHits,
  searchSettings,
  type SettingEntry,
  type SettingsHitGroup,
  type SettingsHitTarget,
} from "./settings-search";
import classes from "./settings-search-results.module.css";
import { useSettingsIndex } from "./use-settings-index";

/** 每页先列几项, 其余点「还有 N 项」. */
const PER_PAGE = 6;

/** 跳到一条搜索结果. */
export function useOpenSetting(): (target: SettingsHitTarget) => void {
  const navigate = useNavigate();
  return (target) => {
    if (target.to === "/settings") void navigate({ to: "/settings", search: target.search });
    else void navigate({ to: "/forum-links", search: target.search });
  };
}

export function SettingsSearchResults({ query }: { query: string }) {
  const { t } = useTranslation("settings");
  const index = useSettingsIndex();
  const wanted = useDeferredValue(query);
  const hits = useMemo(() => searchSettings(index, wanted), [index, wanted]);
  const groups = useMemo(() => groupHits(hits), [hits]);
  if (index.length === 0) return <Loader size="sm" />;
  if (groups.length === 0) {
    return (
      <Paper withBorder p="md">
        <EmptyState
          message={
            <>
              {t("search.none", { query: wanted })}
              <br />
              {t("search.noneHint")}
            </>
          }
        />
      </Paper>
    );
  }
  return (
    <Stack gap="md" data-testid="settings-search-results">
      <Text size="sm" c="dimmed">
        {t("search.found", { count: hits.length })}
      </Text>
      {groups.map((group) => (
        <HitGroup key={`${group.pageId}:${wanted}`} group={group} />
      ))}
    </Stack>
  );
}

function HitGroup({ group }: { group: SettingsHitGroup }) {
  const { t } = useTranslation("settings");
  const [all, setAll] = useState(false);
  const shown = all ? group.hits : group.hits.slice(0, PER_PAGE);
  const rest = group.hits.length - shown.length;
  return (
    <Paper withBorder p={0}>
      <Text fw={600} px="md" py="sm">
        {group.pageLabel}
      </Text>
      {shown.map((hit) => (
        <HitRow key={hit.id} hit={hit} />
      ))}
      {rest > 0 && (
        <Group px="md" py="xs" className={classes.row}>
          <Button size="compact-sm" variant="subtle" onClick={() => setAll(true)}>
            {t("search.more", { count: rest })}
          </Button>
        </Group>
      )}
    </Paper>
  );
}

function HitRow({ hit }: { hit: SettingEntry }) {
  const { t } = useTranslation("settings");
  const open = useOpenSetting();
  return (
    <UnstyledButton
      className={`${classes.row} ${classes.hit}`}
      onClick={() => open(hit.target)}
      data-testid="settings-hit"
    >
      <Stack gap={2} style={{ flex: 1, minWidth: 0 }}>
        <Text size="sm" fw={500}>
          {hit.whole ? t("search.wholePage") : [...hit.trail, hit.label].join(" › ")}
        </Text>
        {hit.description !== "" && (
          <Text size="xs" c="dimmed" lineClamp={2}>
            {hit.description}
          </Text>
        )}
      </Stack>
      <Group gap={2} wrap="nowrap" className={classes.go}>
        <Text size="xs">{t("search.go")}</Text>
        <IconChevronRight size={14} />
      </Group>
    </UnstyledButton>
  );
}
