import { MantineProvider } from "@mantine/core";
import { useForm } from "@tanstack/react-form";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import { ModelField } from "@/components/schema-form/fields/model-field";
import i18n from "@/i18n";
import { latestClaudeLine, latestResolver } from "@/lib/claude-models";

interface Section {
  provider?: string;
  api_type: string;
  model: string;
}

function Harness({ section }: { section: Section }) {
  const form = useForm({ defaultValues: { section } });
  return (
    <MantineProvider env="test">
      <ModelField
        name="section.model"
        schema={{ type: "string", "x-widget": "ModelPicker" }}
        label="模型"
        form={form}
        i18nPath="section.model"
        i18nPrefix="settings:fields"
      />
      <form.Subscribe selector={(s) => JSON.stringify(s.values)}>
        {(values) => <output>{values}</output>}
      </form.Subscribe>
    </MantineProvider>
  );
}

// jsdom 没有这个 API, 下拉的滚动区要用.
class NoopResizeObserver implements ResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}

const values = () => screen.getByRole("status").textContent;

beforeAll(async () => {
  vi.stubGlobal("ResizeObserver", NoopResizeObserver);
  await i18n.changeLanguage("zh-CN");
});

afterEach(cleanup);

describe("模型名输入框", () => {
  it.each([
    ["claude-opus-latest", "Opus"],
    [" Claude-Haiku-Latest ", "Haiku"],
    ["claude-opus-5-6", undefined],
    ["claude-gpt-latest", undefined],
    ["", undefined],
  ])("%s 是哪一档的最新型号", (model, line) => {
    expect(latestClaudeLine(model)).toBe(line);
  });

  it.each([
    ["claude_cli", "chat", "claude_code"],
    ["api", "anthropic", "anthropic"],
    [undefined, "anthropic", "anthropic"],
    ["api", "chat", null],
    [undefined, undefined, null],
  ])("provider=%s api_type=%s 时由谁换成具体型号", (provider, apiType, expected) => {
    expect(latestResolver(provider, apiType)).toBe(expected);
  });

  it("已填着具体型号也能从下拉里选「最新 Opus」, 选完说明由谁决定型号", () => {
    render(
      <Harness
        section={{ provider: "claude_cli", api_type: "anthropic", model: "claude-opus-5-5" }}
      />,
    );
    const input = screen.getByLabelText<HTMLInputElement>("模型");
    fireEvent.click(input);
    expect(screen.getAllByRole("option")).toHaveLength(4);
    fireEvent.click(screen.getByRole("option", { name: /最新 Opus/ }));
    expect(input.value).toBe("claude-opus-latest");
    expect(values()).toContain('"model":"claude-opus-latest"');
    expect(screen.queryByText(/由本机 Claude Code 决定/)).not.toBeNull();
  });

  it("别的接口: 没有这些选项, 仍可填任意名字, 也不往设置里多写东西", () => {
    render(<Harness section={{ api_type: "chat", model: "" }} />);
    const input = screen.getByLabelText<HTMLInputElement>("模型");
    fireEvent.click(input);
    expect(screen.queryAllByRole("option")).toHaveLength(0);
    fireEvent.change(input, { target: { value: "qwen3:14b" } });
    expect(values()).toBe('{"section":{"api_type":"chat","model":"qwen3:14b"}}');
  });

  it("选了「最新」又换成不认识它的接口: 提示", () => {
    render(<Harness section={{ api_type: "chat", model: "claude-opus-latest" }} />);
    expect(screen.queryByText(/当前接口类型不认识这种写法/)).not.toBeNull();
  });
});
