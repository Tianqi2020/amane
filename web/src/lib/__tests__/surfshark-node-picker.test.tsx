import { MantineProvider } from "@mantine/core";
import { useForm } from "@tanstack/react-form";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { client } from "@/client/client.gen";
import { cityName } from "@/components/proxy-exits/surfshark-city-names";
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
  Element.prototype.scrollIntoView = () => {};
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
      "印度 · 德里 Delhi (in-vir) · 虚拟位置",
    );
    expect(options).toHaveLength(NODES.length + 1);
  });

  it.each([
    ["Montreal", "zh-CN", "蒙特利尔 Montreal"],
    ["Montreal", "en", "Montreal"],
    ["Somewhere New", "zh-CN", "Somewhere New"],
    ["", "zh-CN", ""],
    ["constructor", "zh-CN", "constructor"],
  ])("城市 %j (%s) 显示为 %j", (city, language, name) => {
    expect(cityName(city, language)).toBe(name);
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
    fireEvent.click(await screen.findByText("瑞士 · 苏黎世 Zurich (ch-zur)"));
    expect(screen.getByRole("status").textContent).toBe(chosen);
  });

  it.each([
    ["多选", [], " “苏黎世”\n", '["ch-zur"]', false],
    ["多选", ["us-nyc"], "zurich", '["us-nyc","ch-zur"]', false],
    ["多选", ["ch-zur"], "苏黎世", '["ch-zur"]', false],
    ["多选", [], "美国", "[]", true],
    ["多选", [], "没有这个城市", "[]", true],
    ["多选", [], "“”", "[]", true],
    ["单选", "", "苏黎世", '"ch-zur"', false],
    ["单选", "us-nyc", "苏黎世", '"ch-zur"', false],
    ["单选", "us-nyc", "美国", '"us-nyc"', false],
  ])(
    "%s (已选 %j): 输入 %j 后点别处, 得到 %s, 提示没有选中: %s",
    async (_, saved, typed, chosen, hint) => {
      reply.mockImplementation(() => Response.json({ nodes: NODES }));
      render(<Picker saved={saved} />);
      const input = screen.getByRole("combobox");
      act(() => input.focus());
      await screen.findByText("印度 · 德里 Delhi (in-vir) · 虚拟位置");
      fireEvent.change(input, { target: { value: typed } });
      act(() => input.blur());
      expect(screen.getByRole("status").textContent).toBe(chosen);
      expect(screen.queryAllByText(/^没有选中/)).toHaveLength(hint ? 1 : 0);
      act(() => input.focus());
      expect(screen.queryAllByText(/^没有选中/)).toHaveLength(0);
    },
  );

  it("打字时列表还没取到, 到了以后按回车也能选中", async () => {
    client.setConfig({
      fetch: async () => {
        await new Promise((resolve) => setTimeout(resolve, 30));
        return Response.json({ nodes: NODES });
      },
    });
    render(<Picker saved={[]} />);
    const input = screen.getByRole("combobox");
    act(() => input.focus());
    fireEvent.change(input, { target: { value: "苏黎世" } });
    expect(fireEvent.keyDown(input, { key: "Enter", code: "Enter" })).toBe(false); // 没有提交表单
    await screen.findByText("瑞士 · 苏黎世 Zurich (ch-zur)");
    fireEvent.keyDown(input, { key: "Enter", code: "Enter" });
    expect(screen.getByRole("status").textContent).toBe('["ch-zur"]');
  });

  it("选过的节点不再列出, 再点一次不会取消", async () => {
    reply.mockImplementation(() => Response.json({ nodes: NODES }));
    render(<Picker saved={["ch-zur"]} />);
    act(() => screen.getByRole("combobox").focus());
    await screen.findByText("印度 · 德里 Delhi (in-vir) · 虚拟位置");
    expect(screen.queryAllByRole("option").map((o) => o.textContent)).not.toContain(
      "瑞士 · 苏黎世 Zurich (ch-zur)",
    );
  });

  it.each([
    ["多选", [], "苏黎世", '["ch-zur"]'],
    ["多选", [], "Zurich", '["ch-zur"]'],
    ["多选", [], "没有这个城市", "[]"],
    ["单选", "", "瑞士", '"ch-zur"'],
  ])("%s (已选 %j): 输入 %j 后按回车", async (_, saved, typed, chosen) => {
    reply.mockImplementation(() => Response.json({ nodes: NODES }));
    render(<Picker saved={saved} />);
    const input = screen.getByRole("combobox");
    act(() => input.focus());
    await screen.findByText("瑞士 · 苏黎世 Zurich (ch-zur)");
    fireEvent.change(input, { target: { value: typed } });
    fireEvent.keyDown(input, { key: "Enter", code: "Enter" });
    expect(screen.getByRole("status").textContent).toBe(chosen);
    fireEvent.keyDown(input, { key: "Enter", code: "Enter" });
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
    await screen.findByDisplayValue("美国 · 纽约 New York (us-nyc)");
    const clear = container.querySelector<HTMLElement>(".mantine-InputClearButton-root");
    if (clear === null) throw new Error("没有清除按钮");
    fireEvent.click(clear);
    expect(screen.getByRole("status").textContent).toBe('""');
  });
});
