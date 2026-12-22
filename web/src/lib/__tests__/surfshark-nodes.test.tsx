import { MantineProvider } from "@mantine/core";
import { useForm } from "@tanstack/react-form";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { client } from "@/client/client.gen";
import type { ExitStatusResponse, NodeLineItem } from "@/client/types.gen";
import { countryName, nodeOptions } from "@/components/proxy-exits/surfshark-node-label";
import { SurfsharkNodePicker } from "@/components/proxy-exits/surfshark-node-picker";
import { SurfsharkStatusCard } from "@/components/proxy-exits/surfshark-status-card";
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

function App({ children }: { children: ReactNode }) {
  return (
    <QueryClientProvider client={new QueryClient()}>
      <MantineProvider env="test">{children}</MantineProvider>
    </QueryClientProvider>
  );
}

function Picker({ saved }: { saved: string[] }) {
  const form = useForm({ defaultValues: { skip_nodes: saved } });
  return (
    <App>
      <SurfsharkNodePicker
        name="skip_nodes"
        schema={{ type: "array", "x-widget": "SurfsharkNodePicker" }}
        label="不使用的节点"
        form={form}
        i18nPath="skip_nodes"
        i18nPrefix="settings:fields"
      />
      <form.Subscribe selector={(s) => JSON.stringify(s.values.skip_nodes)}>
        {(values) => <output>{values}</output>}
      </form.Subscribe>
    </App>
  );
}

function stubStatus(surfshark: NodeLineItem, paused: Record<string, number> = {}) {
  const body = { exits: [], buckets: [], surfshark, paused } satisfies ExitStatusResponse;
  reply.mockImplementation(() => Response.json(body));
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
  it("没有选过节点时, 展开后才取列表", async () => {
    reply.mockImplementation(() => Response.json({ nodes: NODES }));
    render(<Picker saved={[]} />);
    expect(reply).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("combobox"));
    fireEvent.click(await screen.findByText("瑞士 · Zurich (ch-zur)"));
    expect(screen.getByRole("status").textContent).toBe('["ch-zur"]');
  });

  it("取不到列表时显示原因, 已选的节点不丢", async () => {
    reply.mockImplementation(() =>
      Response.json({ detail: "取不到 Surfshark 服务器列表: HTTP 403" }, { status: 502 }),
    );
    render(<Picker saved={["us-bos"]} />);
    await screen.findByText("取不到 Surfshark 服务器列表: HTTP 403");
    expect(screen.getAllByText("us-bos").length).toBeGreaterThan(0);
    expect(screen.getByRole("status").textContent).toBe('["us-bos"]');
  });
});

describe("节点状态卡", () => {
  it("列出节点、不用此节点的网站与整站暂停", async () => {
    stubStatus(
      {
        state: "running",
        nodes: [
          {
            code: "ch-zur",
            country_code: "CH",
            city: "Zurich",
            state: "ready",
            barred_sites: ["archive"],
          },
        ],
      },
      { "web.archive.org": 601 },
    );
    render(
      <App>
        <SurfsharkStatusCard />
      </App>,
    );
    await screen.findByText("网页存档 (archive.org) 不用此节点");
    await screen.findByText("web.archive.org 整站暂停, 约 11 分钟后恢复");
    expect(screen.getByText("瑞士 · Zurich (ch-zur)")).toBeTruthy();
  });

  it("连接不上时给出原因与重试时间", async () => {
    stubStatus({ state: "failed", problem: "4 个节点都连接不上", retry_in_s: 540 });
    render(
      <App>
        <SurfsharkStatusCard />
      </App>,
    );
    await waitFor(() => expect(screen.getByText("4 个节点都连接不上")).toBeTruthy());
    expect(screen.getByText("9 分钟后重试")).toBeTruthy();
  });
});
