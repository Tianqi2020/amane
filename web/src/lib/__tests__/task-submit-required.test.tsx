// (fork) 提交任务缺必填项: 前端先拦下, 不发请求.
import { act, cleanup, render, screen } from "@testing-library/react";
import { MantineProvider } from "@mantine/core";
import { afterEach, describe, expect, it, vi } from "vitest";
import { SchemaForm } from "@/components/schema-form/schema-form";
import type { JSONSchemaObject } from "@/components/schema-form/schema";
import i18n from "@/i18n";

const SCHEMA: JSONSchemaObject = {
  type: "object",
  required: ["library_id"],
  properties: {
    library_id: { type: "integer" },
    number: { type: "string", nullable: true },
    media_id: { type: "integer", nullable: true },
  },
};

async function submit(values: Record<string, unknown>) {
  const onSave = vi.fn();
  render(
    <MantineProvider>
      <SchemaForm
        schema={SCHEMA}
        prefix="x"
        i18nPrefix="tasks:submit"
        values={values}
        onSave={onSave}
        saving={false}
        mode="create"
        submitLabel="go"
        requireOneOf={{ keys: ["number", "media_id"], message: "one-of" }}
      />
    </MantineProvider>,
  );
  await act(async () => {
    screen.getByRole("button", { name: "go" }).click();
  });
  return onSave;
}

describe("新建任务表单的必填项", () => {
  afterEach(cleanup);

  it("必填项与二选一都空着: 不提交, 字段上写明", async () => {
    const onSave = await submit({ library_id: null, number: "", media_id: null });
    expect(onSave).not.toHaveBeenCalled();
    expect(screen.getByText(i18n.t("common:validation.required"))).toBeTruthy();
    expect(screen.getAllByText("one-of")).toHaveLength(2);
  });

  it("填齐了照常提交", async () => {
    const onSave = await submit({ library_id: 1, number: "ABC-001", media_id: null });
    expect(onSave).toHaveBeenCalledOnce();
  });
});
