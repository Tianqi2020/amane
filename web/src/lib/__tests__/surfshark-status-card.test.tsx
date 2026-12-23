import { MantineProvider } from "@mantine/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { client } from "@/client/client.gen";
import type { ExitStatusResponse, NodeLineItem } from "@/client/types.gen";
import { SurfsharkStatusCard } from "@/components/proxy-exits/surfshark-status-card";
import i18n from "@/i18n";

const reply = vi.fn<() => Response>();

function stubStatus(surfshark: NodeLineItem, paused: Record<string, number> = {}) {
  const body = { exits: [], buckets: [], surfshark, paused } satisfies ExitStatusResponse;
  reply.mockImplementation(() => Response.json(body));
}

function showCard() {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MantineProvider env="test">
        <SurfsharkStatusCard />
      </MantineProvider>
    </QueryClientProvider>,
  );
}

beforeAll(async () => {
  await i18n.changeLanguage("zh-CN");
});

beforeEach(() => {
  client.setConfig({ baseUrl: "http://test.local", fetch: async () => reply() });
});

afterEach(cleanup);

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
    showCard();
    await screen.findByText("网页存档 (archive.org) 不用此节点");
    await screen.findByText("web.archive.org 整站暂停, 约 11 分钟后恢复");
    expect(screen.getByText("瑞士 · Zurich (ch-zur)")).toBeTruthy();
  });

  it("连接不上时给出原因与重试时间", async () => {
    stubStatus({ state: "failed", problem: "4 个节点都连接不上", retry_in_s: 540 });
    showCard();
    await screen.findByText("4 个节点都连接不上");
    expect(screen.getByText("9 分钟后重试")).toBeTruthy();
  });
});
