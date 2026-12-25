import { fireEvent, screen } from "@testing-library/react";
import { useState } from "react";
import { describe, expect, it, vi } from "vitest";
import type { JSONSchemaObject } from "@/components/schema-form/schema";
import i18n from "@/i18n";
import { SchemaForm } from "@/components/schema-form/schema-form";
import { renderAt } from "./route-harness";

// 测试环境的 i18n 是假的: 标签直接用字段名与条目名.
vi.mock("@/components/schema-form/hooks", async (original) => ({
  ...(await original<object>()),
  useSchemaI18n: (path: string) => ({ label: path, description: undefined }),
  useDictKeyI18n: () => (key: string) => key,
  useDictTagI18n: () => ({ tagLabel: (key: string) => key, groupLabel: (key: string) => key }),
}));

// jsdom 没有 ResizeObserver, 标签页要用.
globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};

const schema = {
  type: "object",
  properties: {
    exits: {
      type: "object",
      additionalProperties: { type: "object", properties: { url: { type: "string" } } },
    },
  },
} as unknown as JSONSchemaObject;

const entry = (url: string) => ({ url });

function Harness({ onSave }: { onSave: (patch: Record<string, unknown>) => void }) {
  const [exits, setExits] = useState<Record<string, unknown>>({ a: entry("1"), b: entry("2") });
  return (
    <>
      <button type="button" onClick={() => setExits((old) => ({ ...old, elsewhere: entry("3") }))}>
        别处加了一个
      </button>
      <SchemaForm
        schema={schema}
        prefix="network"
        values={{ exits }}
        i18nPrefix="settings:fields"
        onSave={onSave}
        saving={false}
        deepPatch
      />
    </>
  );
}

describe("设置表单: 删掉字典里的一条", () => {
  it("只把用户在这张表单里删的条目标成删除, 期间别处加的留着", async () => {
    const onSave = vi.fn();
    await renderAt("/page", <Harness onSave={onSave} />);
    fireEvent.click(await screen.findByLabelText(i18n.t("common:form.removeNamed", { name: "a" })));
    fireEvent.click(screen.getByText("别处加了一个"));
    fireEvent.submit(document.querySelector("form") as HTMLFormElement);
    await vi.waitFor(() => expect(onSave).toHaveBeenCalled());
    expect(onSave).toHaveBeenCalledWith({ exits: { a: null } });
  });

  it("表单跟上了服务端的新值之后再删, 照常标成删除", async () => {
    const onSave = vi.fn();
    await renderAt("/page", <Harness onSave={onSave} />);
    fireEvent.click(await screen.findByText("别处加了一个"));
    fireEvent.click((await screen.findAllByText("elsewhere"))[0]);
    fireEvent.click(
      await screen.findByLabelText(i18n.t("common:form.removeNamed", { name: "elsewhere" })),
    );
    fireEvent.submit(document.querySelector("form") as HTMLFormElement);
    await vi.waitFor(() => expect(onSave).toHaveBeenCalled());
    expect(onSave).toHaveBeenCalledWith({
      exits: { elsewhere: null },
    });
  });
});
