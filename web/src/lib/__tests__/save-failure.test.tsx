import { MantineProvider } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, renderHook, screen } from "@testing-library/react";
import { type ReactNode, useEffect, useState } from "react";
import { describe, expect, it, vi } from "vitest";
import type { JSONSchemaObject } from "@/components/schema-form/schema";
import { SchemaForm } from "@/components/schema-form/schema-form";
import type { SaveError } from "@/components/schema-form/save-error";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { renderAt } from "./route-harness";

// 测试环境的 i18n 是假的: 标签直接用字段名.
vi.mock("@/components/schema-form/hooks", async (original) => ({
  ...(await original<object>()),
  useSchemaI18n: (path: string) => ({ label: path, description: undefined }),
}));

const schema = {
  type: "object",
  properties: { dsn: { type: "string", "x-secret": "dsn" } },
} as unknown as JSONSchemaObject;

type Fail = (saveError?: SaveError, serverErrors?: Record<string, string>) => void;
const host: { fail?: Fail } = {};

function Host(props: { saveError?: SaveError }) {
  const [state, setState] = useState<[SaveError?, Record<string, string>?]>([props.saveError]);
  useEffect(() => {
    host.fail = (...next) => act(() => setState(next));
  }, []);
  return (
    <SchemaForm
      schema={schema}
      prefix="r18"
      values={values}
      i18nPrefix="settings:fields"
      onSave={vi.fn()}
      saving={false}
      saveError={state[0]}
      serverErrors={state[1]}
      deepPatch
    />
  );
}

const values = { dsn: "postgresql://u:***@db:5432" };

async function form(saveError?: SaveError) {
  await renderAt(
    "/page",
    <MantineProvider env="test">
      <Host saveError={saveError} />
    </MantineProvider>,
  );
  return { rerender: ((...next) => host.fail?.(...next)) as Fail };
}

const edit = () =>
  fireEvent.change(document.getElementById("r18.dsn") as HTMLInputElement, {
    target: { value: "postgresql://u:***@other:5432" },
  });

describe("保存失败", () => {
  it("报错提示不自动消失", async () => {
    const show = vi.spyOn(notifications, "show");
    const client = new QueryClient();
    const { result } = renderHook(
      () =>
        useAppMutation({
          mutationOptions: { mutationFn: () => Promise.reject({ detail: "坏了" }) },
        }),
      {
        wrapper: ({ children }: { children: ReactNode }) => (
          <QueryClientProvider client={client}>{children}</QueryClientProvider>
        ),
      },
    );
    await act(() => result.current.mutateAsync(undefined as never).catch(() => {}));
    expect(show).toHaveBeenCalledWith(
      expect.objectContaining({ autoClose: false, message: "坏了" }),
    );
    show.mockRestore();
  });

  it("连接串里带 *** 时框下常驻提示", async () => {
    await form();
    expect(screen.getByText(/dsnMasked|\*\*\*/, { selector: "p" })).toBeTruthy();
  });

  it("字符串原因显示在保存栏里, 字段原因显示在字段下", async () => {
    const { rerender } = await form();
    edit(); // 保存栏只在有改动时出现
    rerender({ section: "r18", message: "整句原因" }, { "r18.dsn": "字段原因" });
    expect(screen.getByRole("alert").textContent).toContain("整句原因");
    expect(screen.getByText("字段原因")).toBeTruthy();
  });

  it("改过还没重新保存前, 别的段的原因不进本表单", async () => {
    await form({ section: "llm", message: "别段原因" });
    edit();
    expect(screen.queryByText("别段原因")).toBeNull();
  });
});
