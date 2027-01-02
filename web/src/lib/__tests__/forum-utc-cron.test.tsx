// (Q452 G10c-13) 论坛定时搜索按 UTC 存, 设置页与开启弹窗都按本机时间选, 不用手算时区.
import { MantineProvider } from "@mantine/core";
import { useForm } from "@tanstack/react-form";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeAll, describe, expect, it } from "vitest";
import { FieldRouter } from "@/components/schema-form/fields/field-router";
import type { JSONSchemaObject } from "@/components/schema-form/schema";
import i18n from "@/i18n";
import { localExpressionToUtc, utcExpressionToLocal } from "@/lib/cron";

globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};

beforeAll(async () => {
  await i18n.changeLanguage("zh-CN");
});
afterEach(cleanup);

function renderField(value: string) {
  const values: { forum: { cron: string } }[] = [];
  function Harness() {
    const form = useForm({ defaultValues: { forum: { cron: value } } });
    return (
      <MantineProvider env="test">
        <FieldRouter
          name="forum.cron"
          schema={{ type: "string", "x-widget": "UtcCron" } as JSONSchemaObject}
          form={form}
        />
        <form.Subscribe selector={(state) => state.values}>
          {(current) => {
            values.push(current);
            return null;
          }}
        </form.Subscribe>
      </MantineProvider>
    );
  }
  render(<Harness />);
  return () => values.at(-1)?.forum.cron;
}

describe("论坛定时搜索时间", () => {
  it("设置页按本机时间显示, 改了按 UTC 存", () => {
    const stored = renderField("10 16 * * *");
    const local = utcExpressionToLocal("10 16 * * *");
    expect(screen.getByText(local)).toBeTruthy();
    expect(screen.queryByDisplayValue("10 16 * * *")).toBeNull();
    fireEvent.click(screen.getByRole("radio", { name: i18n.t("schedules:cron.modes.weekly") }));
    const [minute, hour] = local.split(" ");
    expect(stored()).toBe(localExpressionToUtc(`${minute} ${hour} * * 1,2,3,4,5`));
  });

  it("每天 / 每周以外的写法照旧按 UTC 手填", () => {
    const stored = renderField("*/30 * * * *");
    const input = screen.getByDisplayValue("*/30 * * * *");
    fireEvent.change(input, { target: { value: "*/45 * * * *" } });
    expect(stored()).toBe("*/45 * * * *");
  });

  it("文案不再让用户按 UTC 写", () => {
    expect(i18n.t("settings:fields.forum.cron.label")).not.toContain("UTC");
  });
});
