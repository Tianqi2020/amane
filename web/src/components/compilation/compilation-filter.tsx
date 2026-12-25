// (fork) 片库筛选里的「合集」一组, 与筛选生效后的标签.
import { IconStack2 } from "@tabler/icons-react";
import { useTranslation } from "react-i18next";
import type { CompilationFilterKind, LinkLevel, SourcePresence } from "@/client/types.gen";
import { BrowseFilterSection } from "@/components/common/browse-filter-panel";
import { BrowseFilterChip } from "@/components/common/browse-filter-summary";
import { EnumFilter } from "@/components/media/facet-filter-controls";
import { COMPILATION_FILTER_KINDS, LINK_LEVELS, SOURCE_PRESENCES } from "@/lib/exhaustive-maps";
import classes from "@/components/media/facet-filter-controls.module.css";

export interface CompilationFilters {
  kind: CompilationFilterKind | null;
  presence: SourcePresence | null;
  level: LinkLevel | null;
}

export const NO_COMPILATION_FILTER: CompilationFilters = {
  kind: null,
  presence: null,
  level: null,
};

/** 名单里只有可能的不计入部数, 因此不会成为一部合集的依据. */
const LEVEL_OPTIONS = LINK_LEVELS.filter((level) => level !== "candidate");

export function isCompilationFilterActive(value: CompilationFilters): boolean {
  return value.kind !== null || value.presence !== null || value.level !== null;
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
            // 「不是合集」与另外两项不能同时成立.
            onChange(kind === "none" ? { ...NO_COMPILATION_FILTER, kind } : { ...value, kind })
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
          label={t("compilation.columns.basis")}
          options={LEVEL_OPTIONS}
          getLabel={(level) => t(`compilation.levels.${level}`)}
          value={value.level}
          onChange={(level) => onChange({ ...withoutNone(value), level })}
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
