import { Group, Input, Text, TextInput } from "@mantine/core";
import { IconId, IconUser } from "@tabler/icons-react";
import { Fragment, useState } from "react";
import { useTranslation } from "react-i18next";
import type { ActorGender, ActorOverviewFilter } from "@/client/types.gen";
import { BrowseFilterPanel, BrowseFilterSection } from "@/components/common/browse-filter-panel";
import { EnumToggle } from "@/components/common/enum-toggle";
import { useResettingState } from "@/hooks/use-resetting-state";
import {
  ACTOR_GENDERS,
  type ActorFilmless,
  type ActorPresence,
  ACTOR_RANGE_FILTERS,
  type ActorFilterPatch,
  type ActorFilterValues,
  type ActorRangeFilter,
  birthdayBoundsFromAge,
  parseActorRangeInput,
} from "@/lib/actors/browse";
import { ACTOR_OVERVIEW_FILTERS } from "@/lib/exhaustive-maps";
import { BrowseFacetPicker } from "./browse-facet-picker";
import classes from "./actor-filter-controls.module.css";

type ActorFilterControlsProps = {
  opened: boolean;
  filters: ActorFilterValues;
  onChange: (patch: ActorFilterPatch) => void;
};

const rangeEnds: readonly ("min" | "max")[] = ["min", "max"];
type RangeInput = { min?: string; max?: string };

function RangeInputs({
  label,
  kind,
  values,
  resetKey,
  onCommit,
}: {
  label: string;
  kind: ActorRangeFilter["kind"] | "age";
  values: RangeInput;
  resetKey?: string;
  onCommit: (values: RangeInput) => void;
}) {
  const { t } = useTranslation("metadata");
  const initial = { min: values.min ?? "", max: values.max ?? "" };
  const [fields, setFields] = useResettingState(() => initial, resetKey ?? JSON.stringify(initial));
  const result =
    fields.min === initial.min && fields.max === initial.max
      ? undefined
      : parseActorRangeInput(kind, fields.min, fields.max);
  const issue = result && "error" in result ? result.error : undefined;
  const numeric = kind === "int" || kind === "age";
  const width = kind === "date" ? 118 : kind === "cup" ? 56 : 72;
  const minLabel = t(
    kind === "date"
      ? "actors.dateMinPlaceholder"
      : kind === "cup"
        ? "actors.cupMinPlaceholder"
        : "actors.rangeMin",
  );
  const maxLabel = t(
    kind === "date"
      ? "actors.dateMaxPlaceholder"
      : kind === "cup"
        ? "actors.cupMaxPlaceholder"
        : "actors.rangeMax",
  );
  const error =
    issue === "date"
      ? t("actors.rangeInvalidDate")
      : issue === "int"
        ? t(kind === "age" ? "actors.rangeInvalidAge" : "actors.rangeInvalidInteger")
        : issue === "order"
          ? t("actors.rangeInverted")
          : undefined;

  function commit() {
    if (result == null || "error" in result) return;
    setFields({ min: result.min ?? "", max: result.max ?? "" });
    if (result.min !== values.min || result.max !== values.max) onCommit(result);
  }

  return (
    <Input.Wrapper
      label={label}
      size="sm"
      error={error}
      style={{ width: width * 2 + 15 }}
      onBlur={(event) => {
        if (!event.currentTarget.contains(event.relatedTarget)) commit();
      }}
      onKeyDown={(event) => {
        if (
          event.key !== "Enter" ||
          event.nativeEvent.isComposing ||
          event.nativeEvent.keyCode === 229
        )
          return;
        event.preventDefault();
        commit();
      }}
    >
      <Group gap={4} wrap="nowrap">
        {rangeEnds.map((key) => (
          <Fragment key={key}>
            {key === "max" && (
              <Text size="sm" c="dimmed" aria-hidden>
                –
              </Text>
            )}
            <TextInput
              size="sm"
              w={width}
              aria-label={label + ": " + (key === "min" ? minLabel : maxLabel)}
              placeholder={key === "min" ? minLabel : maxLabel}
              inputMode={numeric ? "numeric" : undefined}
              error={error != null}
              value={fields[key]}
              onChange={(event) => setFields({ ...fields, [key]: event.currentTarget.value })}
            />
          </Fragment>
        ))}
      </Group>
    </Input.Wrapper>
  );
}

function BirthplaceInput({
  value,
  onCommit,
}: {
  value: string | undefined;
  onCommit: (value: string | undefined) => void;
}) {
  const { t } = useTranslation("metadata");
  const [text, setText] = useResettingState(() => value ?? "", value);
  function commit() {
    const next = text.trim() || undefined;
    setText(next ?? "");
    if (next !== value) onCommit(next);
  }
  return (
    <TextInput
      label={t("browse.person.birthplace")}
      size="sm"
      value={text}
      placeholder={t("actors.birthplacePlaceholder")}
      onChange={(event) => setText(event.currentTarget.value)}
      onBlur={commit}
      onKeyDown={(event) => {
        if (
          event.key !== "Enter" ||
          event.nativeEvent.isComposing ||
          event.nativeEvent.keyCode === 229
        )
          return;
        event.preventDefault();
        commit();
      }}
      w={160}
    />
  );
}

const GENDER_I18N = {
  female: "browse.person.genderFemale",
  male: "browse.person.genderMale",
  unknown: "browse.person.genderUnknown",
  virtual: "browse.person.genderVirtual",
} as const;

/** 不限 (缺省) / 只显示 / 不显示 三态, 与「没有作品的演员」同一套文案. */
function PresenceToggle({
  label,
  value,
  onChange,
}: {
  label: string;
  value: ActorPresence | undefined;
  onChange: (value: ActorPresence | undefined) => void;
}) {
  const { t } = useTranslation("metadata");
  return (
    <Input.Wrapper label={label} size="sm" maw="100%">
      <EnumToggle<"any" | ActorPresence>
        ariaLabel={label}
        options={["any", "only", "hide"]}
        value={value ?? "any"}
        onChange={(next) => onChange(next === "any" ? undefined : next)}
        getLabel={(next) => t(`actors.presence.${next}`)}
      />
    </Input.Wrapper>
  );
}

export function ActorFilterControls({ opened, filters, onChange }: ActorFilterControlsProps) {
  const { t } = useTranslation("metadata");
  const [ageInput, setAgeInput] = useState<RangeInput & { birthdays: string }>();
  const birthdays = JSON.stringify([filters.birthday_min, filters.birthday_max]);

  return (
    <BrowseFilterPanel opened={opened}>
      <BrowseFilterSection label={t("actors.filterBasics")} icon={<IconUser size={16} />}>
        <div className={classes.basics}>
          <Input.Wrapper label={t("browse.person.gender")} size="sm">
            <EnumToggle<ActorGender>
              multiple
              ariaLabel={t("browse.person.gender")}
              options={ACTOR_GENDERS.filter((gender) => gender !== "unknown")}
              value={filters.gender}
              getLabel={(gender) => t(GENDER_I18N[gender])}
              onChange={(gender) => onChange({ gender })}
            />
          </Input.Wrapper>
          {/* (fork) 无信息 / 无头像 / 未知性别 / 没有作品: 同一个三态控件 (不限 / 只显示 / 不显示) */}
          <PresenceToggle
            label={t("actors.filterNoInfo")}
            value={filters.no_info}
            onChange={(no_info) => onChange({ no_info })}
          />
          <PresenceToggle
            label={t("actors.filterNoImageTri")}
            value={filters.no_image}
            onChange={(no_image) => onChange({ no_image })}
          />
          <PresenceToggle
            label={t("actors.filterUnknownGender")}
            value={filters.unknown_gender}
            onChange={(unknown_gender) => onChange({ unknown_gender })}
          />
          {/* (fork) 没有作品的演员: 不限 / 只显示 / 不显示 (默认), 控件与同面板的头像筛选一致 */}
          <Input.Wrapper label={t("actors.filterFilmless")} size="sm" maw="100%">
            <EnumToggle<"hide" | ActorFilmless>
              ariaLabel={t("actors.filterFilmless")}
              options={["show", "only", "hide"]}
              value={filters.filmless ?? "hide"}
              onChange={(value) => onChange({ filmless: value === "hide" ? undefined : value })}
              getLabel={(value) => t(`actors.filmless.${value}`)}
            />
          </Input.Wrapper>
          {/* (fork) 枚举筛选统一用分段控件 */}
          <Input.Wrapper label={t("browse.overviewTranslation.filterLabel")} size="sm" maw="100%">
            <EnumToggle<"any" | ActorOverviewFilter>
              ariaLabel={t("browse.overviewTranslation.filterLabel")}
              options={["any", ...ACTOR_OVERVIEW_FILTERS]}
              value={filters.overview_translation ?? "any"}
              onChange={(value) =>
                onChange({ overview_translation: value === "any" ? undefined : value })
              }
              getLabel={(value) =>
                value === "any"
                  ? t("search.hasFilesAny")
                  : t(`browse.overviewTranslation.filter.${value}`)
              }
            />
          </Input.Wrapper>
          <div className={classes.userTags}>
            <BrowseFacetPicker
              kind="user_tag"
              label={t("detail.userTags")}
              ids={filters.user_tag_id ?? []}
              enabled={opened}
              match={{
                any: filters.user_tag_match === "any",
                onChange: (any) => onChange({ user_tag_match: any ? "any" : undefined }),
              }}
              onChange={(user_tag_id) => onChange({ user_tag_id })}
            />
          </div>
        </div>
      </BrowseFilterSection>
      <BrowseFilterSection label={t("actors.filterProfile")} icon={<IconId size={16} />}>
        <Group gap="md" align="flex-start" wrap="wrap">
          <RangeInputs
            label={t("actors.age")}
            kind="age"
            resetKey={birthdays}
            values={ageInput?.birthdays === birthdays ? ageInput : {}}
            onCommit={(values) => {
              const patch = birthdayBoundsFromAge(values.min, values.max);
              setAgeInput({
                ...values,
                birthdays: JSON.stringify([patch.birthday_min, patch.birthday_max]),
              });
              onChange(patch);
            }}
          />
          {ACTOR_RANGE_FILTERS.map((range) => (
            <RangeInputs
              key={range.min}
              label={t(range.labelKey)}
              kind={range.kind}
              values={{ min: filters[range.min]?.toString(), max: filters[range.max]?.toString() }}
              onCommit={({ min, max }) => {
                if (range.kind === "date") setAgeInput(undefined);
                onChange({
                  [range.min]: range.kind === "int" && min != null ? Number(min) : min,
                  [range.max]: range.kind === "int" && max != null ? Number(max) : max,
                });
              }}
            />
          ))}
          <BirthplaceInput
            value={filters.birthplace}
            onCommit={(birthplace) => onChange({ birthplace })}
          />
        </Group>
      </BrowseFilterSection>
    </BrowseFilterPanel>
  );
}
