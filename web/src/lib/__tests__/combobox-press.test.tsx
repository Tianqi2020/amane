import { MantineProvider, MultiSelect, Select } from "@mantine/core";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { theme } from "@/theme";

beforeEach(() => {
  window.matchMedia ??= ((query: string) => ({
    matches: false,
    media: query,
    addEventListener: () => {},
    removeEventListener: () => {},
    addListener: () => {},
    removeListener: () => {},
  })) as never;
  globalThis.ResizeObserver ??= class {
    observe() {}
    unobserve() {}
    disconnect() {}
  } as never;
});
afterEach(cleanup);

const DATA = [
  { value: "a", label: "甲" },
  { value: "b", label: "乙" },
];

function open(kind: "single" | "multi", onChange: (value: unknown) => void) {
  render(
    <MantineProvider theme={theme}>
      {kind === "single" ? (
        <Select aria-label="框" searchable data={DATA} onChange={(value) => onChange(value)} />
      ) : (
        <MultiSelect aria-label="框" searchable data={DATA} onChange={onChange} />
      )}
    </MantineProvider>,
  );
  const input = screen.getByRole("combobox", { name: "框" });
  input.focus();
  fireEvent.click(input);
  return { input, option: screen.getByRole("option", { name: "乙" }) };
}

describe("按下选项后输入框被弄失焦", () => {
  it.each([
    ["single", "b"],
    ["multi", ["b"]],
  ] as const)("%s: 仍选上按住的那一项, 只选一次", (kind, expected) => {
    const onChange = vi.fn();
    const { input, option } = open(kind, onChange);
    fireEvent.pointerDown(option, { pointerType: "mouse", button: 0 });
    input.blur();
    expect(onChange.mock.calls).toEqual([[expected]]);
  });

  it("没失焦时按下不选, 点击才选", () => {
    const onChange = vi.fn();
    const { option } = open("single", onChange);
    fireEvent.pointerDown(option, { pointerType: "mouse", button: 0 });
    expect(onChange).not.toHaveBeenCalled();
    fireEvent.click(option);
    expect(onChange.mock.calls).toEqual([["b"]]);
  });

  it("点击选中时 onChange 里同步移走焦点, 不再选第二次", () => {
    const box: { input?: HTMLElement } = {};
    const onChange = vi.fn(() => box.input?.blur());
    const { input, option } = open("multi", onChange);
    box.input = input;
    fireEvent.pointerDown(option, { pointerType: "mouse", button: 0 });
    fireEvent.click(option);
    expect(onChange.mock.calls).toEqual([[["b"]]]);
  });

  it("触屏按下 (多半在滑动列表) 与右键不选", () => {
    const onChange = vi.fn();
    const { input, option } = open("single", onChange);
    fireEvent.pointerDown(option, { pointerType: "touch", button: 0 });
    fireEvent.pointerDown(option, { pointerType: "mouse", button: 2 });
    input.blur();
    expect(onChange).not.toHaveBeenCalled();
  });

  it("松开之后再失焦不选", () => {
    vi.useFakeTimers();
    const onChange = vi.fn();
    const { input, option } = open("single", onChange);
    fireEvent.pointerDown(option, { pointerType: "mouse", button: 0 });
    fireEvent.pointerUp(option, { pointerType: "mouse", button: 0 });
    vi.runAllTimers();
    vi.useRealTimers();
    input.blur();
    expect(onChange).not.toHaveBeenCalled();
  });
});
