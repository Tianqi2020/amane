import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import * as schemas from "@/client/schemas.gen";
import { markRemovedEntries } from "@/components/schema-form/encode";
import { type JSONSchemaObject, resolveSchema } from "@/components/schema-form/schema";
import {
  AddSiteAccount,
  SiteAccountForm,
  siteAccountSchema,
} from "@/components/settings-layout/site-accounts";
import { renderAt } from "./route-harness";

// 测试环境的 i18n 是假的, 整张表单渲染不了; 这里只看按钮提交什么.
vi.mock("@/components/schema-form/schema-form", () => ({ SchemaForm: () => null }));

// 用生成的真实 schema: 后端字段改名或标注变了时这里直接报出来.
const root = resolveSchema(
  schemas.HotSettingsSchema as unknown as JSONSchemaObject,
  {
    components: {
      schemas: Object.fromEntries(
        Object.entries(schemas).map(([name, schema]) => [name.replace(/Schema$/, ""), schema]),
      ),
    },
  } as unknown as JSONSchemaObject,
);
const values = {
  site_config: {
    javdb: { accounts: { b: { enabled: true, exits: ["direct"], login_username: "***" } } },
  },
};
const base = { root, site: "javdb", values, saving: false, serverErrors: {} };

function wrap(node: React.ReactNode) {
  return <QueryClientProvider client={new QueryClient()}>{node}</QueryClientProvider>;
}

describe("账号站的其他账号", () => {
  it("只有 javdb 能加", () => {
    const schema = siteAccountSchema(root, "javdb");
    expect(Object.keys(schema?.properties ?? {})).toEqual([
      "enabled",
      "exits",
      "login_username",
      "login_password",
      "cookie",
      "hourly_limit",
      "daily_limit",
    ]);
    expect(siteAccountSchema(root, "dmm")).toBeNull();
  });

  it("添加: 名字不合规或重复不能加; 只提交新账号, 默认直连", async () => {
    const onSave = vi.fn();
    await renderAt("/page", wrap(<AddSiteAccount {...base} onSave={onSave} />));
    const input = await screen.findByLabelText("siteAccounts.name");
    const button = screen.getByText("siteAccounts.add").closest("button");
    for (const [name, error] of [
      ["B 2", "siteAccounts.badName"],
      ["b", "siteAccounts.duplicate"],
    ] as const) {
      fireEvent.change(input, { target: { value: name } });
      expect(screen.getByText(error)).toBeTruthy();
      expect(button?.disabled).toBe(true);
    }
    fireEvent.change(input, { target: { value: "c" } });
    fireEvent.click(button as HTMLButtonElement);
    expect(onSave).toHaveBeenCalledWith("scraping", {
      site_config: { javdb: { accounts: { c: { exits: ["direct"] } } } },
    });
  });

  it("删除: 给这个账号明确的 null, 不动别的账号", async () => {
    const onSave = vi.fn();
    await renderAt("/page", wrap(<SiteAccountForm {...base} account="b" onSave={onSave} />));
    fireEvent.click(await screen.findByText("siteAccounts.remove"));
    expect(onSave).toHaveBeenCalledWith(
      "scraping",
      {
        site_config: { javdb: { accounts: { b: null } } },
      },
      undefined,
    );
  });
});

describe("markRemovedEntries", () => {
  const schema = (extra: object = {}) =>
    ({
      type: "object",
      additionalProperties: {
        type: "object",
        properties: { url: { type: "string" }, cookie: { type: "object" } },
      },
      ...extra,
    }) as unknown as JSONSchemaObject;
  const before = { a: { url: "1" }, b: { url: "2" } };

  it("删掉的条目明确给 null, 留下的不变", () => {
    expect(markRemovedEntries(schema(), before, { a: { url: "1" } })).toEqual({
      a: { url: "1" },
      b: null,
    });
  });

  it("键固定的字典和值是标量的字典照原样", () => {
    const kept = { a: { url: "1" } };
    expect(markRemovedEntries(schema({ "x-frozen-keys": true }), before, kept)).toEqual(kept);
    const scalars = { type: "object", additionalProperties: { type: "string" } };
    expect(markRemovedEntries(scalars, { a: "1", b: "2" }, { a: "1" })).toEqual({ a: "1" });
  });
});
