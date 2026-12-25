import { fireEvent, screen } from "@testing-library/react";
import { useState } from "react";
import { describe, expect, it, vi } from "vitest";
import type { JSONSchemaObject } from "@/components/schema-form/schema";
import { SchemaForm } from "@/components/schema-form/schema-form";
import { renderAt } from "./route-harness";

vi.mock("@/components/schema-form/hooks", async (original) => ({
  ...(await original<object>()),
  useSchemaI18n: (path: string) => ({ label: path, description: undefined }),
  useDictKeyI18n: () => (key: string) => key,
  useDictTagI18n: () => ({ tagLabel: (key: string) => key, groupLabel: (key: string) => key }),
}));

globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};

const MASK = "__REDACTED__";

const site = {
  type: "object",
  properties: { rate: { type: "string" }, cookie: { type: "string" } },
};
const schema = {
  type: "object",
  properties: {
    timeout: { type: "string" },
    retries: { type: "string" },
    sites: { type: "object", additionalProperties: site },
  },
} as unknown as JSONSchemaObject;

type Values = {
  timeout: string;
  retries: string;
  sites: Record<string, { rate: string; cookie: string }>;
};

const initial: Values = {
  timeout: "30",
  retries: "3",
  sites: { a: { rate: "1", cookie: MASK }, b: { rate: "2", cookie: MASK } },
};

const elsewhere: Values = {
  timeout: "99",
  retries: "3",
  sites: { a: { rate: "1", cookie: MASK }, b: { rate: "7", cookie: MASK } },
};

function Harness({
  onSave,
  next = elsewhere,
}: {
  onSave: (patch: Record<string, unknown>) => void;
  next?: Values;
}) {
  const [values, setValues] = useState<Values>(initial);
  return (
    <>
      <button type="button" onClick={() => setValues(next)}>
        别处改了
      </button>
      <SchemaForm
        schema={schema}
        prefix="network"
        values={values}
        i18nPrefix="settings:fields"
        onSave={onSave}
        saving={false}
        deepPatch
      />
    </>
  );
}

const input = (value: string) => screen.getByDisplayValue(value) as HTMLInputElement;
const submit = () => fireEvent.submit(document.querySelector("form") as HTMLFormElement);

async function saved(onSave: ReturnType<typeof vi.fn>) {
  await vi.waitFor(() => expect(onSave).toHaveBeenCalled());
  return onSave.mock.calls[0][0];
}

describe("设置表单: 页面开着期间别处改了设置", () => {
  it("字典字段只提交改了的条目与子字段, 遮蔽占位不带回去", async () => {
    const onSave = vi.fn();
    await renderAt("/page", <Harness onSave={onSave} />);
    await screen.findByDisplayValue("30");
    fireEvent.change(input("1"), { target: { value: "5" } });
    submit();
    expect(await saved(onSave)).toEqual({ sites: { a: { rate: "5" } } });
  });

  it("重新取到新值后, 没动过的项跟新值走, 保存只带自己改的", async () => {
    const onSave = vi.fn();
    await renderAt("/page", <Harness onSave={onSave} />);
    await screen.findByDisplayValue("30");
    fireEvent.change(input("3"), { target: { value: "6" } });
    fireEvent.click(screen.getByText("别处改了"));
    await screen.findByDisplayValue("99");
    expect(screen.queryByRole("status")).toBeNull();
    submit();
    expect(await saved(onSave)).toEqual({ retries: "6" });
  });

  it("两边都改了同一项: 按页面上的值提交, 并提示", async () => {
    const onSave = vi.fn();
    await renderAt("/page", <Harness onSave={onSave} />);
    await screen.findByDisplayValue("30");
    fireEvent.change(input("30"), { target: { value: "45" } });
    fireEvent.click(screen.getByText("别处改了"));
    expect(await screen.findByRole("status")).toBeTruthy();
    expect(input("45")).toBeTruthy();
    submit();
    expect(await saved(onSave)).toEqual({ timeout: "45" });
  });
});
