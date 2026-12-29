/**
 * (fork) 顶栏搜索, 每一页都有: 输入时依次列出影片、演员 (别名与中文名也算)、系列、标签等分类、设置与页面, 选中直接过去;
 * 回车或选第一项是在片库里找. 手机顶栏放不下搜索框, 只放图标, 点开后占满顶栏.
 */
import { Box, Combobox, Group, Loader, Text, TextInput, useCombobox } from "@mantine/core";
import { useDebouncedValue, useDisclosure } from "@mantine/hooks";
import { IconSearch, IconX } from "@tabler/icons-react";
import { useQueries, useQuery } from "@tanstack/react-query";
import { useNavigate } from "@tanstack/react-router";
import { useMemo, useState, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { listFacetsOptions, listMetadataOptions } from "@/client/@tanstack/react-query.gen";
import type { FacetKind, FacetResponse } from "@/client/types.gen";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";
import { APP_SHELL_HEADER_HEIGHT } from "@/components/layout/app-shell-metrics";
import { searchPages, type PageEntry } from "@/components/layout/page-search";
import { ShownName } from "@/components/localized-names/shown-name";
import { searchSettings } from "@/components/settings-layout/settings-search";
import { useOpenSetting } from "@/components/settings-layout/use-open-setting";
import { useSettingsIndex } from "@/components/settings-layout/use-settings-index";

/** 下拉里各类的先后; 每类只列作品最多的几个. */
const SUGGEST_KINDS = [
  "actor",
  "series",
  "tag",
  "studio",
  "publisher",
  "director",
  "user_tag",
] as const satisfies readonly FacetKind[];
const PER_KIND = 5;
const DEBOUNCE_MS = 200;
const FILMS_OPTION = "films";
const ALL_SETTINGS_OPTION = "settings";

type SuggestKind = (typeof SUGGEST_KINDS)[number];
type SuggestGroup = { kind: SuggestKind; items: FacetResponse[] };

/** 选项值写成「哪一类:编号」; 编号里可以有冒号. */
function optionValue(kind: string, id: string | number): string {
  return `${kind}:${id}`;
}

export function GlobalSearch({ pages }: { pages: readonly PageEntry[] }) {
  const { t } = useTranslation(["metadata", "common"]);
  const [opened, { open, close }] = useDisclosure(false);
  return (
    <>
      <Box visibleFrom="sm" style={{ flex: 1, minWidth: 0, maxWidth: 480, marginLeft: 24 }}>
        <SearchBox pages={pages} />
      </Box>
      <Group hiddenFrom="sm" justify="flex-end" flex={1}>
        <HintedActionIcon
          label={t("metadata:search.globalLabel")}
          variant="subtle"
          color="gray"
          onClick={open}
        >
          <IconSearch size={18} />
        </HintedActionIcon>
      </Group>
      {opened && (
        <Group
          hiddenFrom="sm"
          gap="xs"
          px="sm"
          wrap="nowrap"
          bg="var(--mantine-color-body)"
          pos="absolute"
          inset={0}
          h={APP_SHELL_HEADER_HEIGHT}
          // 顶栏铃铛的数字角标自带 app 层级, 要盖住它
          style={{ zIndex: "calc(var(--mantine-z-index-app) + 1)" }}
          data-testid="mobile-search"
        >
          <Box style={{ flex: 1, minWidth: 0 }}>
            <SearchBox pages={pages} autoFocus onDone={close} />
          </Box>
          <HintedActionIcon
            label={t("common:actions.close")}
            variant="subtle"
            color="gray"
            onClick={close}
          >
            <IconX size={18} />
          </HintedActionIcon>
        </Group>
      )}
    </>
  );
}

function SearchBox({
  pages,
  autoFocus = false,
  onDone,
}: {
  pages: readonly PageEntry[];
  autoFocus?: boolean;
  /** 选中一项或回车以后. */
  onDone?: () => void;
}) {
  const { t, i18n } = useTranslation(["metadata", "common", "settings"]);
  const navigate = useNavigate();
  const openSetting = useOpenSetting();
  const [value, setValue] = useState("");
  const combobox = useCombobox({ onDropdownClose: () => combobox.resetSelectedOption() });

  const term = value.trim();
  const [debounced] = useDebouncedValue(term, DEBOUNCE_MS);
  const settled = term === debounced;
  const enabled = debounced !== "";
  const films = useQuery({
    ...listMetadataOptions({ query: { search: debounced, limit: PER_KIND } }),
    enabled,
    staleTime: 30_000,
  });
  const { groups, pending } = useQueries({
    queries: SUGGEST_KINDS.map((kind) => ({
      ...listFacetsOptions({
        path: { kind },
        query: { search: debounced, limit: PER_KIND, sort_by: "count", order: "desc" },
      }),
      enabled,
      staleTime: 30_000,
    })),
    combine: (results) => ({
      groups: results.flatMap((result, index): SuggestGroup[] => {
        const items = result.data?.items ?? [];
        return items.length > 0 ? [{ kind: SUGGEST_KINDS[index], items }] : [];
      }),
      pending: results.some((result) => result.isFetching),
    }),
  });
  const settingsIndex = useSettingsIndex({ enabled });
  const settings = useMemo(
    () => (enabled ? searchSettings(settingsIndex, debounced) : []),
    [enabled, settingsIndex, debounced],
  );
  const pageHits = useMemo(
    () =>
      searchPages(pages, debounced, (page) => ({
        label: t(`common:${page.labelKey}` as never),
        aliases: i18n.exists(`nav.aliases.${page.id}`, { ns: "common" })
          ? t(`common:nav.aliases.${page.id}` as never)
          : "",
      })).slice(0, PER_KIND),
    [pages, debounced, t, i18n],
  );

  function finish() {
    setValue("");
    combobox.closeDropdown();
    onDone?.();
  }

  function searchFilms() {
    finish();
    // 在片库页里搜也当作从别处进入: 不改掉记住的筛选, 见 lib/last-view.ts
    void navigate({
      to: "/meta",
      search: { q: term || undefined },
      state: { lastView: "arrive" },
    });
  }

  function submit(option: string) {
    const colon = option.indexOf(":");
    const kind = colon < 0 ? option : option.slice(0, colon);
    const id = option.slice(colon + 1);
    if (kind === FILMS_OPTION) {
      searchFilms();
      return;
    }
    finish();
    const facetKind = SUGGEST_KINDS.find((candidate) => candidate === kind);
    if (kind === "film") {
      void navigate({ to: "/meta/$metadataId", params: { metadataId: id } });
    } else if (facetKind === "actor") {
      void navigate({ to: "/actors/$actorId", params: { actorId: id } });
    } else if (facetKind !== undefined) {
      void navigate({ to: "/catalog/$kind/$facetId", params: { kind: facetKind, facetId: id } });
    } else if (kind === "setting") {
      const hit = settings.find((item) => item.id === id);
      if (hit) openSetting(hit.target);
    } else if (kind === ALL_SETTINGS_OPTION) {
      void navigate({ to: "/settings", search: { q: term } });
    } else {
      const page = pageHits.find((item) => item.id === id);
      if (page) void navigate({ to: page.to, search: page.search ?? {} });
    }
  }

  const filmItems = films.data?.items ?? [];
  const loading = pending || films.isFetching;
  const nothing =
    filmItems.length === 0 && groups.length === 0 && settings.length === 0 && pageHits.length === 0;

  return (
    <form
      role="search"
      onSubmit={(e) => {
        e.preventDefault();
        searchFilms();
      }}
    >
      <Combobox store={combobox} onOptionSubmit={submit} withinPortal>
        <Combobox.Target>
          <TextInput
            value={value}
            onChange={(e) => {
              setValue(e.currentTarget.value);
              combobox.openDropdown();
              combobox.resetSelectedOption();
            }}
            onFocus={() => {
              if (term !== "") combobox.openDropdown();
            }}
            onBlur={() => combobox.closeDropdown()}
            autoFocus={autoFocus}
            placeholder={t("metadata:search.globalPlaceholder")}
            aria-label={t("metadata:search.globalLabel")}
            leftSection={<IconSearch size={16} />}
            rightSection={loading || !settled ? <Loader size="xs" /> : null}
            radius="md"
          />
        </Combobox.Target>
        <Combobox.Dropdown hidden={term === ""}>
          <Combobox.Options mah="min(480px, 70dvh)" style={{ overflowY: "auto" }}>
            <Combobox.Option value={FILMS_OPTION}>
              <Group gap={6} wrap="nowrap">
                <IconSearch size={14} style={{ flexShrink: 0 }} />
                <Text size="sm" truncate>
                  {t("metadata:search.globalFilms", { term })}
                </Text>
              </Group>
            </Combobox.Option>
            {settled && filmItems.length > 0 && (
              <Combobox.Group label={t("metadata:search.globalGroups.films")}>
                {filmItems.map((film) => (
                  <HitOption
                    key={film.id}
                    value={optionValue("film", film.id)}
                    text={`${film.number} ${film.title ?? ""}`}
                  />
                ))}
              </Combobox.Group>
            )}
            {settled &&
              groups.map((group) => (
                <Combobox.Group key={group.kind} label={t(`metadata:browse.kinds.${group.kind}`)}>
                  {group.items.map((item) => (
                    <HitOption
                      key={item.id}
                      value={optionValue(group.kind, item.id)}
                      text={<ShownName kind={group.kind} name={item.name} />}
                      extra={
                        item.matched_name
                          ? t("metadata:search.globalAlias", { name: item.matched_name })
                          : undefined
                      }
                      aside={
                        item.series_total
                          ? t("metadata:browse.countOfTotal", {
                              count: item.series_owned ?? 0,
                              total: item.series_total,
                            })
                          : t("metadata:search.globalCount", { count: item.count })
                      }
                    />
                  ))}
                </Combobox.Group>
              ))}
            {settled && settings.length > 0 && (
              <Combobox.Group label={t("common:nav.settings")}>
                {settings.slice(0, PER_KIND).map((hit) => (
                  <HitOption
                    key={hit.id}
                    value={optionValue("setting", hit.id)}
                    text={hit.whole ? hit.pageLabel : hit.label}
                    extra={hit.whole ? undefined : [hit.pageLabel, ...hit.trail].join(" › ")}
                  />
                ))}
                {settings.length > PER_KIND && (
                  <Combobox.Option value={ALL_SETTINGS_OPTION}>
                    <Text size="sm" c="dimmed">
                      {t("metadata:search.globalAllSettings", { count: settings.length })}
                    </Text>
                  </Combobox.Option>
                )}
              </Combobox.Group>
            )}
            {settled && pageHits.length > 0 && (
              <Combobox.Group label={t("metadata:search.globalGroups.pages")}>
                {pageHits.map((page) => (
                  <HitOption
                    key={page.id}
                    value={optionValue("page", page.id)}
                    text={t(`common:${page.labelKey}` as never)}
                    extra={page.ofKey ? t(`common:${page.ofKey}` as never) : undefined}
                  />
                ))}
              </Combobox.Group>
            )}
            {settled && !loading && nothing && (
              <Combobox.Empty>{t("metadata:search.globalNothing")}</Combobox.Empty>
            )}
          </Combobox.Options>
        </Combobox.Dropdown>
      </Combobox>
    </form>
  );
}

/** 一条建议: 名称, 后面淡色的说明 (对上的别名、所在位置), 最右边的数量. */
function HitOption({
  value,
  text,
  extra,
  aside,
}: {
  value: string;
  text: ReactNode;
  extra?: string;
  aside?: string;
}) {
  return (
    <Combobox.Option value={value}>
      <Group justify="space-between" gap="xs" wrap="nowrap">
        <Text size="sm" truncate style={{ minWidth: 0 }}>
          {text}
          {extra !== undefined && (
            <Text span size="xs" c="dimmed" ml={8}>
              {extra}
            </Text>
          )}
        </Text>
        {aside !== undefined && (
          <Text size="xs" c="dimmed" style={{ flexShrink: 0 }}>
            {aside}
          </Text>
        )}
      </Group>
    </Combobox.Option>
  );
}
