// (fork) 片库筛选里的「合集」一组, 与筛选生效后的标签.
import { Switch } from "@mantine/core";
import { IconStack2 } from "@tabler/icons-react";
import { useTranslation } from "react-i18next";
import type {
  CompilationFilterKind,
  CompilationOverlapFilter,
  FilmForm,
  LinkLevel,
  SourcePresence,
} from "@/client/types.gen";
import { BrowseFilterSection } from "@/components/common/browse-filter-panel";
import { BrowseFilterChip } from "@/components/common/browse-filter-summary";
import { EnumFilter } from "@/components/media/facet-filter-controls";
import {
  COMPILATION_FILTER_KINDS,
  COMPILATION_OVERLAP_FILTERS,
  LINK_LEVELS,
  SOURCE_PRESENCES,
} from "@/lib/exhaustive-maps";
import classes from "@/components/media/facet-filter-controls.module.css";

export interface CompilationFilters {
  kind: CompilationFilterKind | null;
  presence: SourcePresence | null;
  level: LinkLevel | null;
  /** 这两项与是不是合集无关. */
  overlap: CompilationOverlapFilter | null;
  form: FilmForm | null;
}

export const NO_COMPILATION_FILTER: CompilationFilters = {
  kind: null,
  presence: null,
  level: null,
  overlap: null,
  form: null,
};

interface CompilationSearch {
  compilation_kind?: CompilationFilterKind;
  compilation_presence?: SourcePresence;
  compilation_level?: LinkLevel;
  compilation_overlap?: CompilationOverlapFilter;
  compilation_form?: FilmForm;
}

/** 地址参数 -> 筛选状态. */
export function compilationFiltersOf(search: CompilationSearch): CompilationFilters {
  return {
    kind: search.compilation_kind ?? null,
    presence: search.compilation_presence ?? null,
    level: search.compilation_level ?? null,
    overlap: search.compilation_overlap ?? null,
    form: search.compilation_form ?? null,
  };
}

/** 筛选状态 -> 地址参数. */
export function compilationSearchOf(value: CompilationFilters): CompilationSearch {
  return {
    compilation_kind: value.kind ?? undefined,
    compilation_presence: value.presence ?? undefined,
    compilation_level: value.level ?? undefined,
    compilation_overlap: value.overlap ?? undefined,
    compilation_form: value.form ?? undefined,
  };
}

/** 名单里只有可能的不计入部数, 因此不会成为一部合集的依据. */
const LEVEL_OPTIONS = LINK_LEVELS.filter((level) => level !== "candidate");

export function isCompilationFilterActive(value: CompilationFilters): boolean {
  return Object.values(value).some((item) => item !== null);
}

export function CompilationFilterSection({
  value,
  onChange,
}: {
  value: CompilationFilters;
  onChange: (value: CompilationFilters) => void;
}) {
  const { t } = useTranslation("metadata");
  return (
    <BrowseFilterSection label={t("compilation.filter.title")} icon={<IconStack2 size={16} />}>
      <div className={classes.compactFields}>
        <EnumFilter
          label={t("compilation.columns.kind")}
          options={COMPILATION_FILTER_KINDS}
          getLabel={(kind) => t(`compilation.filter.kinds.${kind}`)}
          value={value.kind}
          onChange={(kind) =>
            // 「不是合集」与「组成它的片」「可靠程度」不能同时成立.
            onChange(
              kind === "none"
                ? { ...value, kind, presence: null, level: null }
                : { ...value, kind },
            )
          }
        />
        <EnumFilter
          label={t("compilation.filter.presence")}
          options={SOURCE_PRESENCES}
          getLabel={(presence) => t(`compilation.presence.${presence}`)}
          value={value.presence}
          onChange={(presence) => onChange({ ...withoutNone(value), presence })}
        />
        <EnumFilter
          label={t("compilation.filter.level")}
          options={LEVEL_OPTIONS}
          getLabel={(level) => t(`compilation.levels.${level}`)}
          value={value.level}
          onChange={(level) => onChange({ ...withoutNone(value), level })}
        />
        <EnumFilter
          label={t("compilation.filter.overlap")}
          options={COMPILATION_OVERLAP_FILTERS}
          getLabel={(overlap) => t(`compilation.filter.overlaps.${overlap}`)}
          value={value.overlap}
          onChange={(overlap) => onChange({ ...value, overlap })}
        />
        <Switch
          size="sm"
          label={t("compilation.form.digital_short")}
          checked={value.form === "digital_short"}
          onChange={(event) =>
            onChange({ ...value, form: event.currentTarget.checked ? "digital_short" : null })
          }
        />
      </div>
    </BrowseFilterSection>
  );
}

export function CompilationFilterChip({
  value,
  onClear,
}: {
  value: CompilationFilters;
  onClear: () => void;
}) {
  const { t } = useTranslation("metadata");
  if (!isCompilationFilterActive(value)) return null;
  const parts = [
    value.kind && t(`compilation.filter.kinds.${value.kind}`),
    value.presence && t(`compilation.presence.${value.presence}`),
    value.level && t(`compilation.levels.${value.level}`),
    value.overlap && t(`compilation.filter.overlaps.${value.overlap}`),
    value.form && t(`compilation.form.${value.form}`),
  ].filter(Boolean);
  return (
    <BrowseFilterChip
      color="violet"
      label={`${t("compilation.filter.title")}: ${parts.join(" / ")}`}
      onRemove={onClear}
    />
  );
}

function withoutNone(value: CompilationFilters): CompilationFilters {
  return value.kind === "none" ? { ...value, kind: null } : value;
}
