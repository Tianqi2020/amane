import { MantineProvider } from "@mantine/core";
import { fireEvent, screen } from "@testing-library/react";
import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";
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

// jsdom 没有 ResizeObserver, 下拉与标签页要用.
globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};

// jsdom 没有 scrollIntoView, Mantine 下拉打开时要调.
const scrollIntoView = Element.prototype.scrollIntoView;
beforeAll(() => {
  Element.prototype.scrollIntoView = vi.fn();
});
afterAll(() => {
  Element.prototype.scrollIntoView = scrollIntoView;
});

const schema = {
  type: "object",
  properties: {
    profiles: {
      type: "object",
      "x-renamable": true,
      additionalProperties: {
        type: "object",
        properties: {
          good_enough: { type: "number", default: 92, minimum: 60, maximum: 100 },
        },
      },
    },
    profile: { type: "string", "x-widget": "TranscodeProfilePicker" },
  },
} as unknown as JSONSchemaObject;

async function form(serverErrors?: Record<string, string>) {
  const onSave = vi.fn();
  await renderAt(
    "/page",
    <MantineProvider env="test">
      <SchemaForm
        schema={schema}
        prefix="transcode"
        values={{ profiles: { 小: { good_enough: 92 }, 大: { good_enough: 95 } }, profile: "小" }}
        i18nPrefix="settings:fields"
        onSave={onSave}
        saving={false}
        serverErrors={serverErrors}
        deepPatch
      />
    </MantineProvider>,
  );
  return onSave;
}

const picker = () => document.getElementById("transcode.profile") as HTMLInputElement;
const submit = () => fireEvent.submit(document.querySelector("form") as HTMLFormElement);
const options = () => {
  fireEvent.click(picker());
  return screen.getAllByRole("option").map((option) => option.textContent);
};

async function add(name: string) {
  const input = await screen.findByPlaceholderText(i18n.t("common:dictField.newKey"));
  fireEvent.change(input, { target: { value: name } });
  fireEvent.keyDown(input, { key: "Enter" });
}

function rename(from: string, to: string) {
  const input = screen.getByLabelText(i18n.t("common:dictField.rename", { name: from }));
  fireEvent.change(input, { target: { value: to } });
  fireEvent.blur(input);
}

describe("画质档位", () => {
  it("下拉的选项跟着表单里的档位, 新增的没改过也带缺省值提交", async () => {
    const onSave = await form();
    await add("中");
    expect(options()).toEqual(["小", "大", "中"]);
    fireEvent.click(screen.getByRole("option", { name: "中" }));
    submit();
    await vi.waitFor(() => expect(onSave).toHaveBeenCalled());
    expect(onSave.mock.calls[0][0]).toEqual({
      profiles: { 中: { good_enough: 92 } },
      profile: "中",
    });
  });

  it("改名保留内容; 改的是正在用的那个时提示另选", async () => {
    const onSave = await form();
    await screen.findByLabelText(i18n.t("common:dictField.rename", { name: "小" }));
    rename("小", "很小");
    const missing = i18n.t("settings:transcodeProfile.missing", { name: "小" });
    expect(screen.queryByText(missing)).not.toBeNull();
    expect(options()).toEqual(["很小", "大", "小"]);
    fireEvent.click(screen.getByRole("option", { name: "很小" }));
    expect(screen.queryByText(missing)).toBeNull();
    submit();
    await vi.waitFor(() => expect(onSave).toHaveBeenCalled());
    expect(onSave.mock.calls[0][0]).toEqual({
      profiles: { 小: null, 很小: { good_enough: 92 } },
      profile: "很小",
    });
  });

  it("重名与空名不改, 重名时说明", async () => {
    await form();
    await screen.findByLabelText(i18n.t("common:dictField.rename", { name: "小" }));
    rename("小", "  ");
    expect(screen.queryByText(i18n.t("common:dictField.duplicate"))).toBeNull();
    rename("小", " 大 ");
    expect(screen.queryByText(i18n.t("common:dictField.duplicate"))).not.toBeNull();
    expect(options()).toEqual(["小", "大"]);
  });

  it("名字去掉首尾空格", async () => {
    await form();
    await add(" 中 ");
    rename("中", " 适中 ");
    expect(options()).toEqual(["小", "大", "适中"]);
  });

  it("服务端指出的项在那个档位里标红", async () => {
    await form({ "transcode.profiles.小.good_enough": "超出范围" });
    const shown = await screen.findByText("超出范围");
    expect(shown.closest('[data-setting-path="transcode.profiles.小.good_enough"]')).not.toBeNull();
  });

  it("填了范围外的数当场标红, 不能保存", async () => {
    await form();
    await screen.findByLabelText(i18n.t("common:dictField.rename", { name: "小" }));
    const input = document.querySelector(
      '[data-setting-path="transcode.profiles.小.good_enough"] input',
    );
    fireEvent.change(input as Element, { target: { value: "5" } });
    const message = i18n.t("common:validation.minimum", { limit: 60 });
    await vi.waitFor(() => expect(screen.queryByText(message)).not.toBeNull());
    expect(screen.queryByText(`小: ${message}`)).not.toBeNull();
    const save = document.querySelector('button[type="submit"]') as HTMLButtonElement;
    expect(save.disabled).toBe(true);
  });
});
