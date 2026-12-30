import { MantineProvider } from "@mantine/core";
import { useForm } from "@tanstack/react-form";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import { getConfigOptions } from "@/client/@tanstack/react-query.gen";
import { LlmTaskSchema } from "@/client/schemas.gen";
import { TaskModelTable } from "@/components/schema-form/fields/task-model-table";
import i18n from "@/i18n";

const unified = {
  provider: "claude_cli",
  api_type: "anthropic",
  model: "claude-opus-latest",
  fallback_model: "auto",
};

function Harness({ entries }: { entries: Record<string, unknown> }) {
  const form = useForm({ defaultValues: { nfo_import: { task_models: entries } } });
  return (
    <>
      <TaskModelTable
        name="nfo_import.task_models"
        schema={{ type: "object", "x-widget": "TaskModelTable" }}
        label="各项任务"
        form={form}
        i18nPath="nfo_import.task_models"
        i18nPrefix="settings:fields"
      />
      <form.Subscribe selector={(s) => JSON.stringify(s.values.nfo_import.task_models)}>
        {(values) => <output>{values}</output>}
      </form.Subscribe>
    </>
  );
}

function show(entries: Record<string, unknown> = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity } } });
  client.setQueryData(getConfigOptions().queryKey, { nfo_import: unified } as never);
  render(
    <QueryClientProvider client={client}>
      <MantineProvider env="test">
        <Harness entries={entries} />
      </MantineProvider>
    </QueryClientProvider>,
  );
}

class NoopResizeObserver implements ResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}

const saved = () => JSON.parse(screen.getByRole("status").textContent ?? "") as unknown;
const row = (name: string) => within(screen.getByRole("group", { name }));
const pick = (control: HTMLElement, option: RegExp) => {
  fireEvent.click(control);
  // 收起的下拉仍在页面里, 只在这个框自己的列表里找.
  const list = document.getElementById(control.getAttribute("aria-controls") ?? "");
  fireEvent.click(within(list!).getByRole("option", { name: option, hidden: true }));
};

beforeAll(async () => {
  vi.stubGlobal("ResizeObserver", NoopResizeObserver);
  Element.prototype.scrollIntoView = () => {};
  await i18n.changeLanguage("zh-CN");
});

afterEach(cleanup);

describe("各项任务用的模型", () => {
  it("每个任务一行, 默认全部跟随统一", () => {
    show();
    expect(screen.getAllByRole("group")).toHaveLength(LlmTaskSchema.enum.length);
    const genre = row("标签类别判定");
    expect(genre.getByRole<HTMLInputElement>("combobox", { name: "标签类别判定 方式" }).value).toBe(
      "跟随统一: 本机 Claude Code",
    );
    expect(
      genre.getByRole<HTMLInputElement>("combobox", { name: "标签类别判定 模型" }).placeholder,
    ).toBe("跟随统一: claude-opus-latest");
    expect(saved()).toEqual({});
  });

  it("改一项只写这一项; 改回跟随就删掉", () => {
    show();
    const name = "标签类别判定 模型";
    const model = screen.getByRole("combobox", { name });
    fireEvent.change(model, { target: { value: "claude-sonnet-latest" } });
    expect(saved()).toEqual({
      genre: { provider: null, model: "claude-sonnet-latest", fallback_model: null },
    });
    fireEvent.change(model, { target: { value: "" } });
    expect(saved()).toEqual({});
  });

  it("备用型号: 跟随 / 不用 / 指定三种分得开", () => {
    show({ unmask: { provider: null, model: "", fallback_model: "" } });
    const mode = screen.getByRole<HTMLInputElement>("combobox", { name: "打码还原 备用型号" });
    expect(mode.value).toBe("不用备用");
    pick(mode, /^指定$/);
    expect(saved()).toEqual({ unmask: { provider: null, model: "", fallback_model: "auto" } });
    const custom = screen.getByRole("combobox", { name: "打码还原 指定的备用型号" });
    fireEvent.change(custom, { target: { value: "" } });
    // 删空时输入框还在, 好接着打字.
    expect(screen.getByRole("combobox", { name: "打码还原 指定的备用型号" })).toBeTruthy();
    pick(mode, /^跟随统一/);
    expect(saved()).toEqual({});
  });
});
