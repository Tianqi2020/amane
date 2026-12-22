import { MantineProvider } from "@mantine/core";
import { useForm } from "@tanstack/react-form";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { client } from "@/client/client.gen";
import { countryName, nodeOptions } from "@/components/proxy-exits/surfshark-node-label";
import { SurfsharkNodePicker } from "@/components/proxy-exits/surfshark-node-picker";
import i18n from "@/i18n";

const NODES = [
  { code: "us-nyc", country_code: "US", city: "New York", load: 20, virtual: false },
  { code: "ch-zur", country_code: "CH", city: "Zurich", load: 10, virtual: false },
  { code: "us-atl", country_code: "US", city: "Atlanta", load: 30, virtual: false },
  { code: "in-vir", country_code: "IN", city: "Delhi", load: 5, virtual: true },
];

// jsdom 没有这个 API, 下拉的滚动区要用.
class NoopResizeObserver implements ResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}

const reply = vi.fn<(path: string) => Response>();

function Picker({ saved }: { saved: string[] | string }) {
  const form = useForm({ defaultValues: { node: saved } });
  return (
    <QueryClientProvider client={new QueryClient()}>
      <MantineProvider env="test">
        <SurfsharkNodePicker
          name="node"
          schema={{
            type: Array.isArray(saved) ? "array" : "string",
            "x-widget": "SurfsharkNodePicker",
          }}
          label="节点"
          form={form}
          i18nPath="node"
          i18nPrefix="settings:fields"
        />
        <form.Subscribe selector={(s) => JSON.stringify(s.values.node)}>
          {(value) => <output>{value}</output>}
        </form.Subscribe>
      </MantineProvider>
    </QueryClientProvider>
  );
}

beforeAll(async () => {
  vi.stubGlobal("ResizeObserver", NoopResizeObserver);
  await i18n.changeLanguage("zh-CN");
});

beforeEach(() => {
  reply.mockReset();
  client.setConfig({
    baseUrl: "http://test.local",
    fetch: async (input) => reply(new URL(new Request(input).url).pathname),
  });
});

afterEach(cleanup);

describe("Surfshark 节点的选项", () => {
  it.each([
    ["US", "zh-CN", "美国"],
    ["US", "en", "United States"],
    ["", "zh-CN", ""],
    ["??", "zh-CN", "??"],
  ])("国家代码 %j (%s) 显示为 %j", (code, language, name) => {
    expect(countryName(code, language)).toBe(name);
  });

  it("按国家、城市排列, 不在列表里的已选节点保留在最后", () => {
    const options = nodeOptions(NODES, ["us-nyc", "xx-old"], "zh-CN", "虚拟位置");
    expect(options.at(-1)).toEqual({ value: "xx-old", label: "xx-old" });
    expect(options.map((o) => o.value).filter((v) => v.startsWith("us-"))).toEqual([
      "us-atl",
      "us-nyc",
    ]);
    expect(options.find((o) => o.value === "in-vir")?.label).toBe(
      "印度 · Delhi (in-vir) · 虚拟位置",
    );
    expect(options).toHaveLength(NODES.length + 1);
  });
});

describe("节点选择框", () => {
  it.each([
    ["多选", [], '["ch-zur"]'],
    ["单选", "", '"ch-zur"'],
  ])("%s: 没有选过节点时, 展开后才取列表", async (_, saved, chosen) => {
    reply.mockImplementation(() => Response.json({ nodes: NODES }));
    render(<Picker saved={saved} />);
    expect(reply).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("combobox"));
    fireEvent.click(await screen.findByText("瑞士 · Zurich (ch-zur)"));
    expect(screen.getByRole("status").textContent).toBe(chosen);
  });

  it.each([
    ["多选", ["us-bos"], '["us-bos"]'],
    ["单选", "us-bos", '"us-bos"'],
  ])("%s: 取不到列表时显示原因, 已选的节点不丢", async (_, saved, kept) => {
    reply.mockImplementation(() =>
      Response.json({ detail: "取不到 Surfshark 服务器列表: HTTP 403" }, { status: 502 }),
    );
    render(<Picker saved={saved} />);
    await screen.findByText("取不到 Surfshark 服务器列表: HTTP 403");
    expect(screen.getByRole("status").textContent).toBe(kept);
  });

  it("单选清空后存成空字符串", async () => {
    reply.mockImplementation(() => Response.json({ nodes: NODES }));
    const { container } = render(<Picker saved="us-nyc" />);
    await screen.findByDisplayValue("美国 · New York (us-nyc)");
    const clear = container.querySelector<HTMLElement>(".mantine-InputClearButton-root");
    if (clear === null) throw new Error("没有清除按钮");
    fireEvent.click(clear);
    expect(screen.getByRole("status").textContent).toBe('""');
  });
});
