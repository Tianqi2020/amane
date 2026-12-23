import { MantineProvider } from "@mantine/core";
import { useForm } from "@tanstack/react-form";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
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

const chosen = () => screen.getByRole("status").textContent;
const listed = () => screen.queryAllByRole("checkbox").length;

describe("节点选择框", () => {
  const ZURICH = "瑞士 · 苏黎世 Zurich (ch-zur)";
  const openList = async (role: "checkbox" | "radio") => {
    fireEvent.click(screen.getByRole("button", { name: "选择节点" }));
    await screen.findByRole(role, { name: ZURICH });
  };

  it.each([
    ["多选", [], "checkbox", '["ch-zur"]', "[]"],
    ["多选", ["us-nyc"], "checkbox", '["us-nyc","ch-zur"]', '["us-nyc"]'],
    ["单选", "", "radio", '"ch-zur"', '""'],
    ["单选", "us-nyc", "radio", '"ch-zur"', '""'],
  ] as const)(
    "%s (已选 %j): 打勾后显示标签, 去掉标签后恢复",
    async (_, saved, role, after, removed) => {
      reply.mockImplementation(() => Response.json({ nodes: NODES }));
      const { container } = render(
        <Picker saved={typeof saved === "string" ? saved : [...saved]} />,
      );
      await openList(role);
      fireEvent.click(screen.getByRole(role, { name: ZURICH }));
      expect(chosen()).toBe(after);
      const tag = [...container.querySelectorAll(".mantine-Pill-root")].at(-1);
      expect(tag?.textContent).toBe(ZURICH);
      const remove = tag?.querySelector("button");
      if (!remove) throw new Error("标签上没有去掉的按钮");
      fireEvent.click(remove);
      expect(chosen()).toBe(removed);
    },
  );

  it("没有选过节点时, 展开后才取列表", async () => {
    reply.mockImplementation(() => Response.json({ nodes: NODES }));
    render(<Picker saved={[]} />);
    expect(screen.getByText("没有选节点")).toBeTruthy();
    expect(reply).not.toHaveBeenCalled();
    await openList("checkbox");
    expect(reply).toHaveBeenCalledOnce();
    fireEvent.click(screen.getByRole("button", { name: "收起列表" }));
    expect(listed()).toBe(0);
  });

  it.each([
    [" “苏黎世”\n", 1, '["ch-zur"]'],
    ["zurich", 1, '["ch-zur"]'],
    ["美国", 2, "[]"],
    ["没有这个城市", 0, "[]"],
    ["“”", 4, "[]"],
  ])("输入 %j 列出 %i 个; 只剩一个时按回车选中, 再按不取消", async (typed, count, after) => {
    reply.mockImplementation(() => Response.json({ nodes: NODES }));
    render(<Picker saved={[]} />);
    await openList("checkbox");
    const input = screen.getByRole("textbox");
    fireEvent.change(input, { target: { value: typed } });
    fireEvent.blur(input);
    expect(listed()).toBe(count);
    expect(screen.queryAllByText("没有匹配的节点")).toHaveLength(count === 0 ? 1 : 0);
    for (let press = 0; press < 2; press += 1) {
      expect(fireEvent.keyDown(input, { key: "Enter", code: "Enter" })).toBe(false); // 没有提交表单
      expect(chosen()).toBe(after);
    }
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
    expect(screen.getByText("us-bos")).toBeTruthy();
    expect(chosen()).toBe(kept);
  });
});
