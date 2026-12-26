import { Combobox, Input, InputBase, useCombobox } from "@mantine/core";
import { useDebouncedValue } from "@mantine/hooks";
import { IconCheck } from "@tabler/icons-react";
import { useInfiniteQuery, useQueries, useQueryClient } from "@tanstack/react-query";
import { useEffect, useId, useState } from "react";
import { useTranslation } from "react-i18next";
import { getFacetOptions, listFacetsInfiniteOptions } from "@/client/@tanstack/react-query.gen";
import type { FacetKind } from "@/client/types.gen";
import { FilterMatchToggle } from "@/components/common/browse-filter-controls";
import { InfiniteScrollSentinel } from "@/components/common/infinite-scroll-sentinel";
import { useNarrowViewport } from "@/hooks/use-narrow-viewport";
import { flattenUniquePages, nextOffsetPageParam } from "@/lib/infinite-list";
import classes from "./browse-facet-picker.module.css";

const PICKER_LIMIT = 40;

type PickerOption = { id: number; name: string };

type BrowseFacetPickerProps = {
  ids: readonly number[];
  label: string;
  enabled: boolean;
  onChange: (ids: number[]) => void;
  match?: { any: boolean; onChange: (any: boolean) => void };
} & ({ kind: FacetKind; options?: never } | { kind?: never; options: readonly PickerOption[] });

function renderOption({ id, name }: PickerOption, checked: boolean) {
  return (
    <Combobox.Option key={id} value={String(id)} aria-selected={checked} className={classes.option}>
      {checked ? <IconCheck size={16} aria-hidden /> : <span aria-hidden />}
      <span className={classes.optionName}>{name}</span>
    </Combobox.Option>
  );
}

export function BrowseFacetPicker({
  kind,
  options,
  ids,
  label,
  enabled,
  onChange,
  match,
}: BrowseFacetPickerProps) {
  const { t } = useTranslation(["metadata", "common"]);
  const inputId = useId();
  const summaryId = useId();
  const queryClient = useQueryClient();
  const inDrawer = useNarrowViewport("md");
  const [search, setSearch] = useState("");
  const combobox = useCombobox({
    onDropdownOpen: () => combobox.focusSearchInput(),
    onDropdownClose: (source) => {
      combobox.resetSelectedOption();
      setSearch("");
      if (source === "keyboard") combobox.focusTarget();
    },
  });
  const open = enabled && combobox.dropdownOpened;
  const close = combobox.closeDropdown;
  useEffect(() => {
    if (!enabled) close();
  }, [enabled, close]);

  const term = search.trim();
  const [debouncedTerm] = useDebouncedValue(term, 180);
  const settled = term === debouncedTerm;
  // 下拉里滚到底续取下一页, 不搜索也能浏览全部分类. 传入固定 options 时不查询, kind 的占位值不会发出请求.
  const facets = useInfiniteQuery({
    ...listFacetsInfiniteOptions({
      path: { kind: kind ?? "tag" },
      query: { search: debouncedTerm.trim() || undefined, limit: PICKER_LIMIT },
    }),
    enabled: kind !== undefined && open && settled,
    initialPageParam: 0,
    getNextPageParam: nextOffsetPageParam,
  });
  const facetItems = flattenUniquePages(facets.data?.pages);
  const selectedIds = [...new Set(ids)];
  const selectedSet = new Set(selectedIds);
  const visibleIds = open ? selectedIds : selectedIds.slice(0, 1);
  const { data: resolvedFacets } = useQueries({
    queries:
      kind === undefined
        ? []
        : visibleIds.map((id) => ({
            ...getFacetOptions({ path: { kind, facet_id: id } }),
            initialData: () => facetItems.find((facet) => facet.id === id),
            initialDataUpdatedAt: facets.dataUpdatedAt,
            enabled,
            retry: false,
          })),
    combine: (results) => ({ data: results.map((result) => result.data) }),
  });

  const names = new Map((options ?? facetItems).map(({ id, name }) => [id, name]));
  const selected = visibleIds.map((id, index) => ({
    id,
    name: resolvedFacets[index]?.name ?? names.get(id) ?? `#${id}`,
  }));
  const suggestions = (
    options !== undefined
      ? options.filter(({ name }) => name.toLocaleLowerCase().includes(term.toLocaleLowerCase()))
      : settled
        ? facetItems
        : []
  ).filter(({ id }) => !selectedSet.has(id));
  const missingMessage =
    kind !== undefined && (!settled || facets.isFetching)
      ? t("common:status.loading")
      : facets.isError
        ? t("common:status.error")
        : t("search.facetEmpty");

  function toggle(value: string) {
    const id = Number(value);
    if (selectedSet.has(id)) {
      onChange(selectedIds.filter((selectedId) => selectedId !== id));
    } else {
      if (kind !== undefined) {
        const facet = facetItems.find((item) => item.id === id);
        const { queryKey } = getFacetOptions({ path: { kind, facet_id: id } });
        if (facet && !queryClient.getQueryData(queryKey)) {
          queryClient.setQueryData(queryKey, facet, { updatedAt: facets.dataUpdatedAt });
        }
      }
      onChange([...selectedIds, id]);
    }
    combobox.resetSelectedOption();
  }

  return (
    <div className={classes.root}>
      <Input.Label htmlFor={inputId} size="sm" className={classes.label}>
        {label}
      </Input.Label>
      <Combobox
        store={combobox}
        width={280}
        position={inDrawer ? "top-start" : "bottom-start"}
        shadow="md"
        onOptionSubmit={toggle}
        classNames={{ dropdown: classes.dropdown }}
        middlewares={{
          size: {
            padding: 8,
            apply: ({ availableHeight, elements }) => {
              elements.floating.style.setProperty(
                "--browse-facet-available-height",
                `${Math.max(0, availableHeight)}px`,
              );
            },
          },
        }}
      >
        <Combobox.Target targetType="button">
          <InputBase
            id={inputId}
            component="button"
            type="button"
            size="sm"
            disabled={!enabled}
            aria-expanded={open}
            aria-describedby={summaryId}
            pointer
            rightSection={<Combobox.Chevron />}
            rightSectionPointerEvents="none"
            classNames={{ input: classes.trigger }}
            onClick={() => combobox.toggleDropdown()}
          >
            <span id={summaryId} className={classes.summary}>
              {selected.length > 0 ? (
                <span className={classes.summaryName}>{selected[0]?.name}</span>
              ) : (
                <Input.Placeholder className={classes.summaryName}>
                  {kind === undefined ? t("search.libraryAll") : t("search.any")}
                </Input.Placeholder>
              )}
              {selectedIds.length > 1 && (
                <span className={classes.more}>+{selectedIds.length - 1}</span>
              )}
            </span>
          </InputBase>
        </Combobox.Target>
        <Combobox.Dropdown
          onKeyDown={(event) => {
            if (
              event.key === "Escape" &&
              !event.nativeEvent.isComposing &&
              event.nativeEvent.keyCode !== 229
            ) {
              event.preventDefault();
              event.stopPropagation();
              combobox.closeDropdown("keyboard");
            }
          }}
        >
          <Combobox.Search
            aria-label={`${label}: ${t("search.facetPlaceholder")}`}
            placeholder={t("search.facetPlaceholder")}
            value={search}
            onChange={(event) => {
              setSearch(event.currentTarget.value);
              combobox.resetSelectedOption();
            }}
          />
          <div className={classes.selectionCount} role="status">
            {t("common:batch.selected", { count: selectedIds.length })}
          </div>
          <Combobox.Options aria-label={label} aria-multiselectable className={classes.options}>
            {selected.map((option) => renderOption(option, true))}
            {suggestions.map((option) => renderOption(option, false))}
            {suggestions.length === 0 &&
              (term !== "" || selectedIds.length === 0 || facets.isError) && (
                <Combobox.Empty role="status">{missingMessage}</Combobox.Empty>
              )}
            {kind !== undefined && settled && (
              <InfiniteScrollSentinel
                hasNextPage={facets.hasNextPage}
                isFetchingNextPage={facets.isFetchingNextPage}
                fetchNextPage={facets.fetchNextPage}
                loadedCount={facetItems.length}
              />
            )}
          </Combobox.Options>
          {match && selectedIds.length >= 2 && (
            <Combobox.Footer className={classes.footer}>
              <FilterMatchToggle
                any={match.any}
                onChange={match.onChange}
                label={t("search.matchMode")}
              />
            </Combobox.Footer>
          )}
        </Combobox.Dropdown>
      </Combobox>
    </div>
  );
}
