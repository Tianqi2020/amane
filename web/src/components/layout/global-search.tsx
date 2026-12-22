// (fork) 顶栏搜索: 输入时列出名字对得上的演员、系列、标签等分类, 选中直接进它的详情页; 回车或选第一项仍是在片库搜番号 / 标题.
import { Box, Combobox, Group, Loader, Text, TextInput, useCombobox } from "@mantine/core";
import { useDebouncedValue } from "@mantine/hooks";
import { IconSearch } from "@tabler/icons-react";
import { useQueries } from "@tanstack/react-query";
import { useNavigate } from "@tanstack/react-router";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { listFacetsOptions } from "@/client/@tanstack/react-query.gen";
import type { FacetKind, FacetResponse } from "@/client/types.gen";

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

type SuggestKind = (typeof SUGGEST_KINDS)[number];
type SuggestGroup = { kind: SuggestKind; items: FacetResponse[] };

function optionValue(kind: SuggestKind, id: number): string {
  return `${kind}:${id}`;
}

function parseOption(value: string): { kind: SuggestKind; id: number } | null {
  const [rawKind, rawId] = value.split(":");
  const kind = SUGGEST_KINDS.find((k) => k === rawKind);
  const id = Number(rawId);
  return kind !== undefined && Number.isInteger(id) ? { kind, id } : null;
}

export function GlobalSearch() {
  const { t } = useTranslation("metadata");
  const navigate = useNavigate();
  const [value, setValue] = useState("");
  const combobox = useCombobox({ onDropdownClose: () => combobox.resetSelectedOption() });

  const term = value.trim();
  const [debounced] = useDebouncedValue(term, DEBOUNCE_MS);
  const settled = term === debounced;
  const { groups, pending } = useQueries({
    queries: SUGGEST_KINDS.map((kind) => ({
      ...listFacetsOptions({
        path: { kind },
        query: { search: debounced, limit: PER_KIND, sort_by: "count", order: "desc" },
      }),
      enabled: debounced !== "",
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

  function reset() {
    setValue("");
    combobox.closeDropdown();
  }

  function searchFilms() {
    reset();
    // (fork) 在片库页里搜也当作从别处进入: 不改掉记住的筛选, 见 lib/last-view.ts
    void navigate({
      to: "/meta",
      search: { q: term || undefined },
      state: { lastView: "arrive" },
    });
  }

  function submit(option: string) {
    const target = parseOption(option);
    if (target === null) {
      searchFilms();
      return;
    }
    reset();
    if (target.kind === "actor") {
      void navigate({ to: "/actors/$actorId", params: { actorId: String(target.id) } });
    } else {
      void navigate({
        to: "/catalog/$kind/$facetId",
        params: { kind: target.kind, facetId: String(target.id) },
      });
    }
  }

  const showSuggestions = term !== "" && settled;

  return (
    // 窄屏顶栏放不下搜索框, 入口回退到片库页内搜索.
    <Box
      component="form"
      visibleFrom="sm"
      style={{ flex: 1, minWidth: 0, maxWidth: 480, marginLeft: 24 }}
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
            placeholder={t("search.placeholder")}
            aria-label={t("search.globalLabel")}
            leftSection={<IconSearch size={16} />}
            rightSection={pending || !settled ? <Loader size="xs" /> : null}
            radius="md"
          />
        </Combobox.Target>
        <Combobox.Dropdown hidden={term === ""}>
          <Combobox.Options mah={420} style={{ overflowY: "auto" }}>
            <Combobox.Option value={FILMS_OPTION}>
              <Group gap={6} wrap="nowrap">
                <IconSearch size={14} />
                <Text size="sm" truncate>
                  {t("search.globalFilms", { term })}
                </Text>
              </Group>
            </Combobox.Option>
            {showSuggestions &&
              groups.map((group) => (
                <Combobox.Group key={group.kind} label={t(`browse.kinds.${group.kind}`)}>
                  {group.items.map((item) => (
                    <Combobox.Option key={item.id} value={optionValue(group.kind, item.id)}>
                      <Group justify="space-between" gap="xs" wrap="nowrap">
                        <Text size="sm" truncate>
                          {item.name}
                        </Text>
                        <Text size="xs" c="dimmed" style={{ flexShrink: 0 }}>
                          {t("search.globalCount", { count: item.count })}
                        </Text>
                      </Group>
                    </Combobox.Option>
                  ))}
                </Combobox.Group>
              ))}
            {showSuggestions && !pending && groups.length === 0 && (
              <Combobox.Empty>{t("search.globalNoFacet")}</Combobox.Empty>
            )}
          </Combobox.Options>
        </Combobox.Dropdown>
      </Combobox>
    </Box>
  );
}
