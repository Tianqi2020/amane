import { MantineProvider } from "@mantine/core";
import { useForm } from "@tanstack/react-form";
import { cleanup, render, renderHook, screen } from "@testing-library/react";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import { FieldRouter } from "@/components/schema-form/fields/field-router";
import { useDictKeyI18n } from "@/components/schema-form/hooks";
import type { JSONSchemaObject } from "@/components/schema-form/schema";
import i18n from "@/i18n";
import { devLog } from "@/lib/dev-logger";

// (fork) 对象数组的子字段按不带下标的路径取译文; `.$` 本身没有译文时用父级的, 不告警.
function Harness({ name, schema }: { name: string; schema: JSONSchemaObject }) {
  const form = useForm({
    defaultValues: { cloud115: { sources: [{ name: "a" }] }, scraping: { x: "" } },
  });
  return (
    <MantineProvider env="test">
      <FieldRouter name={name} schema={schema} form={form} />
    </MantineProvider>
  );
}

beforeAll(async () => {
  await i18n.changeLanguage("zh-CN");
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

const label = (key: string) => i18n.t(`settings:fields.${key}.label` as never) as string;

function Item() {
  const form = useForm({ defaultValues: { v: "" } });
  return (
    <MantineProvider env="test">
      <FieldRouter
        name="v"
        i18nPath="scraping.preferred_sites.$"
        schema={{ type: "string" } as JSONSchemaObject}
        form={form}
      />
    </MantineProvider>
  );
}

describe("表单译文路径", () => {
  it("对象数组的子字段用 `.$.` 路径", () => {
    const warn = vi.spyOn(devLog, "warn");
    render(
      <Harness
        name="cloud115.sources"
        schema={
          {
            type: "array",
            items: { type: "object", properties: { name: { type: "string" } } },
          } as JSONSchemaObject
        }
      />,
    );
    expect(screen.getByLabelText(label("cloud115.sources.$.name"))).toBeTruthy();
    expect(warn).not.toHaveBeenCalled();
  });

  it("字典的键没有译文时照原样显示, 不告警", () => {
    const warn = vi.spyOn(devLog, "warn");
    const { result } = renderHook(() => useDictKeyI18n("network.proxy_exits", "settings:fields"));
    expect(result.current("my_exit")).toBe("my_exit");
    expect(warn).not.toHaveBeenCalled();
  });

  it("`.$` 路径退回父级标签, 不告警", () => {
    const warn = vi.spyOn(devLog, "warn");
    render(<Item />);
    expect(screen.getByLabelText(label("scraping.preferred_sites"))).toBeTruthy();
    expect(warn).not.toHaveBeenCalled();
  });
});
