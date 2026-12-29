// (fork) 改一个封面标记: 显示、位置、先后、内容、大小、字体与颜色. 每一项改了就生效.
import {
  Button,
  Checkbox,
  ColorInput,
  Group,
  Paper,
  Select,
  Slider,
  Stack,
  Switch,
  Text,
  Tooltip,
  UnstyledButton,
} from "@mantine/core";
import { IconArrowBackUp } from "@tabler/icons-react";
import { type ReactNode, useId } from "react";
import { useTranslation } from "react-i18next";
import type { CoverMarkContent, CoverMarkFont, CoverMarkPosition } from "@/client/types.gen";
import { EnumToggle } from "@/components/common/enum-toggle";
import { useResettingState } from "@/hooks/use-resetting-state";
import type { MarkPatch } from "@/lib/cover-marks/edit";
import {
  BOTTOM_POSITIONS,
  type CoverMarkKey,
  FONT_STACKS,
  MARK_SIZE,
  TOP_POSITIONS,
} from "@/lib/cover-marks/registry";
import type { ResolvedMark } from "@/lib/cover-marks/resolve";
import { CoverMarkChip } from "../cover-mark-chip";
import classes from "./cover-mark-settings.module.css";

const CONTENTS = ["both", "icon", "text"] as const satisfies readonly CoverMarkContent[];
const FONTS = [
  "interface",
  "mono",
  "hei",
  "song",
  "kai",
  "round",
] as const satisfies readonly CoverMarkFont[];

const SWATCHES = [
  "#ffffff",
  "#ffd43b",
  "#ffa94d",
  "#ff8787",
  "#faa2c1",
  "#e599f7",
  "#74c0fc",
  "#66d9e8",
  "#63e6be",
  "#000000",
];

function Field({ label, children }: { label: string; children: ReactNode }) {
  return (
    <>
      <Text size="sm" c="dimmed">
        {label}
      </Text>
      <div>{children}</div>
    </>
  );
}

/** 手打到一半的颜色先不用, 写完整了才生效. */
function ColorField({
  label,
  value,
  onChange,
}: {
  label: string;
  value: string;
  onChange: (color: string) => void;
}) {
  const [text, setText] = useResettingState(() => value, value);
  return (
    <ColorInput
      aria-label={label}
      maw={220}
      format="hex"
      swatches={SWATCHES}
      swatchesPerRow={5}
      value={text}
      onChange={(next) => {
        setText(next);
        const color = next.toLowerCase();
        if (/^#[0-9a-f]{6}$/.test(color) && color !== value) onChange(color);
      }}
      onBlur={() => setText(value)}
    />
  );
}

/** 「同一行」里能并过去的行: `value` 是那一行的某个标记. */
export interface RowChoice {
  value: CoverMarkKey;
  names: string;
}

export function MarkEditor({
  mark,
  rows,
  row,
  onRow,
  canShift,
  onPatch,
  onMove,
  onShift,
  onReset,
  onApplyToAll,
}: {
  mark: ResolvedMark;
  /** 同一个角里的其它行. */
  rows: readonly RowChoice[];
  /** 现在和它同一行的那一项; 单独一行时为 null. */
  row: CoverMarkKey | null;
  onRow: (target: CoverMarkKey | null) => void;
  canShift: { earlier: boolean; later: boolean };
  onPatch: (patch: MarkPatch) => void;
  onMove: (position: CoverMarkPosition) => void;
  onShift: (step: -1 | 1) => void;
  onReset: () => void;
  onApplyToAll: () => void;
}) {
  const { t } = useTranslation(["coverMarks", "settings"]);
  const field = "settings:fields.ui.cover_marks.$" as const;
  const sizeId = useId();
  const { style, def } = mark;
  const placeName = (position: CoverMarkPosition) => t(`${field}.position.options.${position}`);
  const place = (position: CoverMarkPosition) => (
    <Tooltip key={position} label={placeName(position)}>
      <UnstyledButton
        className={classes.place}
        aria-label={placeName(position)}
        aria-pressed={style.position === position}
        data-place={position}
        onClick={() => onMove(position)}
      />
    </Tooltip>
  );
  return (
    <Paper withBorder p="md" data-testid="cover-mark-editor">
      <Group justify="space-between" mb="md" gap="sm">
        <Group gap="sm">
          <Text fw={600}>{t(`marks.${mark.key}.name`)}</Text>
          <CoverMarkChip inert mark={mark} content={{ label: t(`marks.${mark.key}.sample`) }} />
        </Group>
        <Button
          size="xs"
          variant="default"
          leftSection={<IconArrowBackUp size={16} />}
          disabled={!mark.changed}
          onClick={onReset}
        >
          {t("editor.reset")}
        </Button>
      </Group>
      <div className={classes.fields}>
        <Field label={t(`${field}.visible.label`)}>
          <Switch
            label={t("editor.show")}
            checked={style.visible}
            onChange={(event) => onPatch({ visible: event.currentTarget.checked })}
          />
        </Field>
        <Field label={t(`${field}.position.label`)}>
          <Group gap="md">
            <div className={classes.places} role="group" aria-label={t(`${field}.position.label`)}>
              {TOP_POSITIONS.map(place)}
              <div className={classes.gap} />
              {BOTTOM_POSITIONS.map(place)}
            </div>
            <Stack gap={6}>
              <Text size="sm" fw={600}>
                {placeName(style.position)}
              </Text>
              <Group gap="xs">
                <Button
                  size="xs"
                  variant="default"
                  disabled={!canShift.earlier}
                  onClick={() => onShift(-1)}
                >
                  {t("editor.earlier")}
                </Button>
                <Button
                  size="xs"
                  variant="default"
                  disabled={!canShift.later}
                  onClick={() => onShift(1)}
                >
                  {t("editor.later")}
                </Button>
              </Group>
              <Text size="xs" c="dimmed">
                {t("editor.orderHint")}
              </Text>
            </Stack>
          </Group>
        </Field>
        <Field label={t(`${field}.slot.label`)}>
          <Select
            w={280}
            maw="100%"
            allowDeselect={false}
            aria-label={t(`${field}.slot.label`)}
            data={[
              { value: "", label: t("editor.alone") },
              ...rows.map(({ value, names }) => ({
                value,
                label: t("editor.shared", { names }),
              })),
            ]}
            value={row ?? ""}
            onChange={(value) => onRow(rows.find((item) => item.value === value)?.value ?? null)}
          />
        </Field>
        {def.icon && (
          <Field label={t(`${field}.content.label`)}>
            <EnumToggle
              options={CONTENTS}
              value={style.content}
              getLabel={(option) => t(`${field}.content.options.${option}`)}
              ariaLabel={t(`${field}.content.label`)}
              onChange={(content) => onPatch({ content })}
            />
          </Field>
        )}
        <Field label={t(`${field}.size.label`)}>
          <Group gap="sm" wrap="nowrap">
            <Slider
              flex={1}
              maw={260}
              min={MARK_SIZE.min}
              max={MARK_SIZE.max}
              label={null}
              value={style.size}
              thumbLabel={t(`${field}.size.label`)}
              aria-describedby={sizeId}
              onChange={(size) => onPatch({ size })}
            />
            <Text id={sizeId} size="sm" w={24} ta="end">
              {style.size}
            </Text>
          </Group>
        </Field>
        <Field label={t(`${field}.font.label`)}>
          <Group gap="md">
            <Select
              w={160}
              allowDeselect={false}
              aria-label={t(`${field}.font.label`)}
              data={FONTS.map((font) => ({
                value: font,
                label: t(`${field}.font.options.${font}`),
              }))}
              value={style.font}
              renderOption={({ option }) => (
                <span
                  style={{
                    fontFamily: FONT_STACKS[FONTS.find((f) => f === option.value) ?? "interface"],
                  }}
                >
                  {option.label}
                </span>
              )}
              onChange={(value) => {
                const font = FONTS.find((item) => item === value);
                if (font) onPatch({ font });
              }}
            />
            <Checkbox
              label={t(`${field}.bold.label`)}
              checked={style.bold}
              onChange={(event) => onPatch({ bold: event.currentTarget.checked })}
            />
          </Group>
        </Field>
        <Field label={t(`${field}.text_color.label`)}>
          <ColorField
            key={mark.key}
            label={t(`${field}.text_color.label`)}
            value={style.text_color}
            onChange={(text_color) => onPatch({ text_color })}
          />
        </Field>
        {def.icon && (
          <Field label={t(`${field}.icon_color.label`)}>
            <ColorField
              key={mark.key}
              label={t(`${field}.icon_color.label`)}
              value={style.icon_color}
              onChange={(icon_color) => onPatch({ icon_color })}
            />
          </Field>
        )}
        <Field label={t(`${field}.background.label`)}>
          <ColorField
            key={mark.key}
            label={t(`${field}.background.label`)}
            value={style.background}
            onChange={(background) => onPatch({ background })}
          />
        </Field>
        <Field label={t(`${field}.opacity.label`)}>
          <Group gap="sm" wrap="nowrap">
            <Slider
              flex={1}
              maw={260}
              min={0}
              max={100}
              label={null}
              value={style.opacity}
              thumbLabel={t(`${field}.opacity.label`)}
              onChange={(opacity) => onPatch({ opacity })}
            />
            <Text size="sm" w={40} ta="end">
              {style.opacity}%
            </Text>
          </Group>
        </Field>
      </div>
      <Button size="xs" variant="default" mt="md" onClick={onApplyToAll}>
        {t("editor.same")}
      </Button>
    </Paper>
  );
}
