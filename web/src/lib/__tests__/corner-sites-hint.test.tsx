import { screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { JSONSchemaObject } from "@/components/schema-form/schema";
import i18n from "@/i18n";
import { SchemaForm } from "@/components/schema-form/schema-form";
import { renderAt } from "./route-harness";

vi.mock("@/components/schema-form/hooks", async (original) => ({
  ...(await original<object>()),
  useSchemaI18n: (path: string) => ({ label: path, description: undefined }),
}));

// jsdom 没有 ResizeObserver.
globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};

const schema = {
  type: "object",
  properties: {
    browser: {
      type: "object",
      properties: {
        corner_window: {
          type: "object",
          properties: { sites: { type: "array", items: { type: "string" } } },
        },
      },
    },
  },
} as unknown as JSONSchemaObject;

async function renderSites(sites: string[]) {
  await renderAt(
    "/page",
    <SchemaForm
      schema={schema}
      prefix="network"
      values={{ browser: { corner_window: { sites } } }}
      i18nPrefix="settings:fields"
      onSave={() => {}}
      saving={false}
    />,
  );
  await screen.findByText("network.browser.corner_window.sites");
}

describe("角落小窗名单 (fork)", () => {
  it("没有 xslist 时在下面提示可以自己加", async () => {
    await renderSites(["javlibrary", "javdb"]);
    expect(await screen.findByText(i18n.t("settings:cornerXslistHint"))).toBeTruthy();
  });

  it("已经有 xslist 时不提示", async () => {
    await renderSites(["javlibrary", "javten", "xslist"]);
    expect(screen.queryByText(i18n.t("settings:cornerXslistHint"))).toBeNull();
  });
});
