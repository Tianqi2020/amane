// (fork) 设置 › 封面标记: 每种封面上的标记显示与否、放在哪、什么样子. 登记表见 lib/cover-marks/registry.ts.
import {
  Button,
  Center,
  Group,
  Loader,
  Paper,
  Stack,
  Tabs,
  Text,
  UnstyledButton,
  VisuallyHidden,
} from "@mantine/core";
import { IconArrowBackUp, IconEye, IconEyeOff } from "@tabler/icons-react";
import { useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import type { CoverMarkPosition } from "@/client/types.gen";
import { EnumToggle } from "@/components/common/enum-toggle";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";
import { QueryError } from "@/components/common/query-error";
import { ScrollTabsList } from "@/components/common/scroll-tabs-list";
import { useCoverMarkSettings } from "@/hooks/use-cover-mark-settings";
import { confirm } from "@/lib/confirm";
import {
  applyToSurface,
  moveMark,
  resetMark,
  setMark,
  setRow,
  shiftMark,
  slotsAround,
} from "@/lib/cover-marks/edit";
import { COVER_SURFACES, type CoverMarkKey, type CoverSurface } from "@/lib/cover-marks/registry";
import { type ResolvedMark, resolveMarks } from "@/lib/cover-marks/resolve";
import { CoverMarkChip } from "../cover-mark-chip";
import { CoverMarkBands } from "../cover-marks";
import classes from "./cover-mark-settings.module.css";
import { MarkEditor } from "./mark-editor";
import { MarkPreview } from "./mark-preview";
import { SampleCover, useSampleImages } from "./sample-cover";
import { USUAL, WALL } from "./samples";

const PREVIEW_MODES = ["all", "usual"] as const;
type PreviewMode = (typeof PREVIEW_MODES)[number];

export function CoverMarksPage() {
  const { t } = useTranslation(["coverMarks", "settings", "common"]);
  const { overrides, scheme, ready, error, retry, apply } = useCoverMarkSettings();
  const [surface, setSurface] = useState<CoverSurface>("movie");
  const [picked, setPicked] = useState<CoverMarkKey | null>(null);
  const [mode, setMode] = useState<PreviewMode>("all");
  const [said, setSaid] = useState("");
  const editor = useRef<HTMLDivElement>(null);
  const images = useSampleImages(surface);

  // 刷新失败时设置还在手头, 照常能编辑, 错误摆在上面.
  const failure = error != null && (
    <QueryError title={t("preview.loadError")} error={error} onRetry={retry} />
  );
  if (!ready)
    return (
      failure || (
        <Center py="xl">
          <Loader size="sm" />
        </Center>
      )
    );

  const marks = resolveMarks(surface, overrides, scheme);
  const current = marks.find((mark) => mark.key === picked) ?? marks[0];
  const name = (key: CoverMarkKey) => t(`marks.${key}.name`);
  const placeName = (position: CoverMarkPosition) =>
    t(`settings:fields.ui.cover_marks.$.position.options.${position}`);
  const usual: readonly string[] = USUAL[surface];
  const { slots, at } = slotsAround(overrides, current.key, scheme);
  const rows = slots.flatMap((slot) => {
    const others = slot.marks.filter((mark) => mark.key !== current.key);
    if (others.length === 0) return [];
    return [{ value: others[0].key, names: others.map((mark) => name(mark.key)).join("、") }];
  });
  const sharing = slots[at].marks.find((mark) => mark.key !== current.key)?.key ?? null;
  const changeRow = (target: CoverMarkKey | null) => {
    apply((before, now) => setRow(before, current.key, target, now));
    const names = rows.find((item) => item.value === target)?.names;
    setSaid(
      names === undefined
        ? t("said.alone", { name: name(current.key) })
        : t("said.shared", { name: name(current.key), names }),
    );
  };

  const move = (key: CoverMarkKey, position: CoverMarkPosition) => {
    apply((before, now) => moveMark(before, key, position, now));
    setSaid(t("said.moved", { name: name(key), position: placeName(position) }));
  };
  const reset = (key: CoverMarkKey) => {
    apply((before) => resetMark(before, key));
    setSaid(t("said.reset", { name: name(key) }));
  };
  const resetAll = async () => {
    const ok = await confirm({
      title: t("resetAll.title"),
      message: t("resetAll.message", { count: overrides.length }),
      confirmLabel: t("resetAll.confirm"),
    });
    if (!ok) return;
    apply(() => []);
    setSaid(t("said.resetAll"));
  };
  /** 窄屏上编辑区在清单上方, 从清单点选后带过去. */
  const pickFromList = (key: CoverMarkKey) => {
    setPicked(key);
    requestAnimationFrame(() =>
      editor.current?.scrollIntoView({ block: "nearest", behavior: "smooth" }),
    );
  };

  return (
    <Stack gap="md" className={classes.page} data-testid="cover-marks-page">
      {failure}
      <Group justify="space-between" align="flex-start" gap="sm">
        <Text size="sm" c="dimmed" flex="1 1 18rem">
          {t("intro")}
        </Text>
        <Button
          size="sm"
          variant="default"
          leftSection={<IconArrowBackUp size={16} />}
          disabled={overrides.length === 0}
          onClick={() => void resetAll()}
        >
          {t("resetAll.action")}
        </Button>
      </Group>
      <Tabs
        value={surface}
        onChange={(next) => {
          const found = COVER_SURFACES.find((item) => item === next);
          if (found) setSurface(found);
        }}
      >
        <ScrollTabsList>
          {COVER_SURFACES.map((item) => (
            <Tabs.Tab key={item} value={item}>
              {t(`surfaces.${item}`)}
            </Tabs.Tab>
          ))}
        </ScrollTabsList>
      </Tabs>
      <VisuallyHidden role="status">{said}</VisuallyHidden>

      <div className={classes.columns}>
        <Paper withBorder p="md" className={classes.preview}>
          <Group justify="space-between" mb="xs" gap="xs">
            <Text fw={600}>{t("preview.title")}</Text>
            <EnumToggle
              options={PREVIEW_MODES}
              value={mode}
              getLabel={(option) => t(`preview.${option}`)}
              ariaLabel={t("preview.mode")}
              onChange={setMode}
            />
          </Group>
          <Text size="xs" c="dimmed" mb="sm">
            {t("preview.hint")}
          </Text>
          <MarkPreview
            surface={surface}
            marks={marks.filter((mark) => mark.style.visible)}
            usual={usual}
            onlyUsual={mode === "usual"}
            current={current.key}
            image={images[0]}
            onPick={setPicked}
            onMove={move}
          />
        </Paper>

        <div className={classes.side}>
          <div
            ref={editor}
            style={{ scrollMargin: "calc(var(--app-shell-header-height, 0px) + 12px)" }}
          >
            <MarkEditor
              mark={current}
              rows={rows}
              row={sharing}
              onRow={changeRow}
              canShift={{ earlier: at > 0, later: at < slots.length - 1 }}
              onPatch={(patch) => apply((before, now) => setMark(before, current.key, patch, now))}
              onMove={(position) => move(current.key, position)}
              onShift={(step) => apply((before, now) => shiftMark(before, current.key, step, now))}
              onReset={() => reset(current.key)}
              onApplyToAll={() => {
                const { size, font, bold } = current.style;
                apply((before, now) => applyToSurface(before, surface, { size, font, bold }, now));
                setSaid(t("said.same"));
              }}
            />
          </div>
          <Paper withBorder p="md">
            <Group gap="sm" mb="sm" align="baseline">
              <Text fw={600}>{t("list.title")}</Text>
              <Text size="sm" c="dimmed">
                {t("list.count", {
                  total: marks.length,
                  shown: marks.filter((mark) => mark.style.visible).length,
                })}
              </Text>
            </Group>
            <div className={classes.marks}>
              {marks.map((mark) => (
                <MarkItem
                  key={mark.key}
                  mark={mark}
                  place={placeName(mark.style.position)}
                  current={mark === current}
                  onPick={() => pickFromList(mark.key)}
                  onToggle={() =>
                    apply((before, now) =>
                      setMark(before, mark.key, { visible: !mark.style.visible }, now),
                    )
                  }
                  onReset={() => reset(mark.key)}
                />
              ))}
            </div>
          </Paper>
        </div>
      </div>

      <Paper withBorder p="md">
        <Text fw={600}>{t("wall.title")}</Text>
        <Text size="sm" c="dimmed" mb="sm">
          {t("wall.hint")}
        </Text>
        <div className={classes.wall} data-surface={surface} data-testid="cover-marks-wall">
          {WALL[surface].map((ids: readonly string[], index) => (
            <SampleCover key={index} surface={surface} index={index} image={images[index]}>
              <CoverMarkBands
                marks={marks.filter((mark) => mark.style.visible)}
                render={(mark) =>
                  ids.includes(mark.def.id) ? (
                    <CoverMarkChip
                      key={mark.key}
                      inert
                      mark={mark}
                      content={{ label: t(`marks.${mark.key}.sample`) }}
                    />
                  ) : null
                }
              />
            </SampleCover>
          ))}
        </div>
      </Paper>
    </Stack>
  );
}

/** 清单里的一个标记: 点名字去改, 眼睛切换显示, 改过的可以还原. */
function MarkItem({
  mark,
  place,
  current,
  onPick,
  onToggle,
  onReset,
}: {
  mark: ResolvedMark;
  place: string;
  current: boolean;
  onPick: () => void;
  onToggle: () => void;
  onReset: () => void;
}) {
  const { t } = useTranslation("coverMarks");
  const name = t(`marks.${mark.key}.name`);
  // 说明可有可无, 只有要解释的标记才写.
  const note = t(`marks.${mark.key}.note` as never, { defaultValue: "" });
  const { visible } = mark.style;
  return (
    <div
      className={classes.item}
      data-mark={mark.key}
      data-current={current || undefined}
      data-hidden={!visible || undefined}
    >
      <UnstyledButton className={classes.pick} aria-pressed={current} onClick={onPick}>
        <Text size="sm" truncate>
          {name}
          {mark.changed && (
            <span className={classes.dot} role="img" aria-label={t("list.changed")} />
          )}
        </Text>
        <Text size="xs" c="dimmed" truncate>
          {[visible ? place : t("list.hidden"), note].filter(Boolean).join(" · ")}
        </Text>
      </UnstyledButton>
      {mark.changed && (
        <HintedActionIcon
          variant="subtle"
          color="gray"
          label={t("list.reset", { name })}
          onClick={onReset}
        >
          <IconArrowBackUp size={16} />
        </HintedActionIcon>
      )}
      <HintedActionIcon
        variant="subtle"
        color={visible ? undefined : "gray"}
        label={t(visible ? "list.hide" : "list.show", { name })}
        aria-pressed={visible}
        onClick={onToggle}
      >
        {visible ? <IconEye size={16} /> : <IconEyeOff size={16} />}
      </HintedActionIcon>
    </div>
  );
}
