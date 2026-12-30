import { Box, Select, SimpleGrid, Stack, Text } from "@mantine/core";
import type { AnyFieldApi } from "@tanstack/react-form";
import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { getConfigOptions } from "@/client/@tanstack/react-query.gen";
import { LlmTaskSchema } from "@/client/schemas.gen";
import { FALLBACK_AUTO, latestResolver } from "@/lib/claude-models";
import { isRecord } from "@/lib/utils";
import type { FieldProps, ObjectJSONSchema } from "../schema";
import { FieldChrome } from "./field-chrome";
import { fieldError } from "./field-error";
import { ModelInput } from "./model-input";

type Task = (typeof LlmTaskSchema.enum)[number];
type Provider = "api" | "claude_cli";

/** 一项任务的覆盖 (后端 `config/manager.py::TaskModel`): 缺省值 = 跟随统一. */
interface Entry {
  provider: Provider | null;
  model: string;
  fallback_model: string | null;
}

/** 统一设置 (`nfo_import`) 里决定每行显示什么的几项. */
interface Unified {
  provider: string;
  apiType: string;
  model: string;
  fallback: string;
}

const FOLLOW = "follow";

function readEntry(value: unknown): Entry {
  const raw = isRecord(value) ? value : {};
  return {
    provider: raw.provider === "api" || raw.provider === "claude_cli" ? raw.provider : null,
    model: typeof raw.model === "string" ? raw.model : "",
    fallback_model: typeof raw.fallback_model === "string" ? raw.fallback_model : null,
  };
}

const followsAll = (entry: Entry) =>
  entry.provider === null && entry.model === "" && entry.fallback_model === null;

/**
 * (fork) 各项大模型任务用的模型 (x-widget: "TaskModelTable"): 一项任务一行, 方式、型号、备用型号各自可以跟随统一.
 * 全跟随的任务不写进设置.
 */
export function TaskModelTable({
  name,
  label,
  description,
  form,
  variant,
}: FieldProps<ObjectJSONSchema>) {
  // 本块的表单里只有 task_models, 统一那几项从已保存的设置读.
  const { data } = useQuery(getConfigOptions());
  const saved = data?.nfo_import;
  const unified: Unified = {
    provider: saved?.provider ?? "api",
    apiType: saved?.api_type ?? "anthropic",
    model: saved?.model ?? "",
    fallback: saved?.fallback_model ?? FALLBACK_AUTO,
  };

  return (
    <form.Field name={name}>
      {(field: AnyFieldApi) => {
        const value: unknown = field.state.value;
        const entries = isRecord(value) ? value : {};
        const update = (task: Task, change: Partial<Entry>) => {
          const entry = { ...readEntry(entries[task]), ...change };
          const next: Record<string, unknown> = { ...entries, [task]: entry };
          if (followsAll(entry)) delete next[task];
          field.handleChange(next);
        };
        return (
          <FieldChrome
            variant={variant}
            label={label}
            description={description}
            error={fieldError(field)}
          >
            <Stack gap="md">
              {LlmTaskSchema.enum.map((task) => (
                <TaskRow
                  key={task}
                  task={task}
                  entry={readEntry(entries[task])}
                  unified={unified}
                  onChange={(change) => update(task, change)}
                />
              ))}
            </Stack>
          </FieldChrome>
        );
      }}
    </form.Field>
  );
}

function TaskRow({
  task,
  entry,
  unified,
  onChange,
}: {
  task: Task;
  entry: Entry;
  unified: Unified;
  onChange: (change: Partial<Entry>) => void;
}) {
  const { t } = useTranslation("settings");
  const taskName = t(`taskModels.tasks.${task}`);
  const provider = entry.provider ?? unified.provider;
  const resolver = latestResolver(provider, unified.apiType);
  const primary = entry.model || unified.model;
  // 「指定」是选出来的: 填着的字删空时输入框还要在.
  const [picked, setPicked] = useState(false);
  const mode =
    entry.fallback_model === null
      ? FOLLOW
      : entry.fallback_model !== "" || picked
        ? "custom"
        : "none";

  const columns = {
    provider: t("fields.nfo_import.task_models.$.provider.label"),
    model: t("fields.nfo_import.task_models.$.model.label"),
    fallback: t("fields.nfo_import.task_models.$.fallback_model.label"),
  };
  const providerName = (value: string) =>
    value === "claude_cli"
      ? t("fields.nfo_import.task_models.$.provider.options.claude_cli")
      : t("fields.nfo_import.task_models.$.provider.options.api");
  const unifiedFallback =
    unified.fallback === ""
      ? t("modelField.fallbackNone")
      : unified.fallback === FALLBACK_AUTO
        ? t("modelField.fallbackAuto")
        : unified.fallback;
  const aria = (column: string) => `${taskName} ${column}`;

  return (
    <Box role="group" aria-label={taskName}>
      <Text size="sm" fw={500} mb={4}>
        {taskName}
      </Text>
      <SimpleGrid cols={{ base: 1, sm: 3 }} spacing="sm" verticalSpacing="xs">
        <Select
          label={columns.provider}
          aria-label={aria(columns.provider)}
          allowDeselect={false}
          value={entry.provider ?? FOLLOW}
          data={[
            {
              value: FOLLOW,
              label: t("taskModels.followValue", { value: providerName(unified.provider) }),
            },
            { value: "api", label: providerName("api") },
            { value: "claude_cli", label: providerName("claude_cli") },
          ]}
          onChange={(next) =>
            onChange({ provider: next === "api" || next === "claude_cli" ? next : null })
          }
          comboboxProps={{ withinPortal: true }}
        />
        <div>
          <ModelInput
            label={columns.model}
            aria-label={aria(columns.model)}
            value={entry.model}
            onChange={(model) => onChange({ model })}
            resolver={resolver}
            placeholder={t("taskModels.followValue", { value: unified.model })}
          />
        </div>
        <Stack gap={4}>
          <Select
            label={columns.fallback}
            aria-label={aria(columns.fallback)}
            allowDeselect={false}
            value={mode}
            data={[
              { value: FOLLOW, label: t("taskModels.followValue", { value: unifiedFallback }) },
              { value: "none", label: t("modelField.fallbackNone") },
              { value: "custom", label: t("taskModels.custom") },
            ]}
            onChange={(next) => {
              setPicked(next === "custom");
              if (next === "custom") onChange({ fallback_model: FALLBACK_AUTO });
              else onChange({ fallback_model: next === "none" ? "" : null });
            }}
            comboboxProps={{ withinPortal: true }}
          />
          {mode === "custom" && (
            <div>
              <ModelInput
                aria-label={aria(t("taskModels.customFallback"))}
                value={entry.fallback_model ?? ""}
                onChange={(fallback_model) => {
                  setPicked(true);
                  onChange({ fallback_model });
                }}
                resolver={resolver}
                fallbackOf={primary}
                allowNone={false}
              />
            </div>
          )}
        </Stack>
      </SimpleGrid>
    </Box>
  );
}
