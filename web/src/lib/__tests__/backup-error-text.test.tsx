// (fork) 备份操作被拒时给中文说明, 不露接口代号.
import { MantineProvider } from "@mantine/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import { BackupDetails } from "@/components/data-usage/backup-details";
import i18n from "@/i18n";
import { renderAt } from "./route-harness";

globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};

const sealed = {
  name: "amane-1.db",
  database: "amane",
  size_bytes: 1,
  sealed_at: "2026-01-01T00:00:00Z",
  cause: [],
  in_trash: false,
};
const list = {
  entries: [],
  warnings: [],
  recent: [],
  trash: [],
  sealed: [sealed],
  auto_enabled: true,
  cleanup_enabled: true,
};

async function refusedWith(code: string) {
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async (input: Request | string) => {
      const req = input instanceof Request ? input : new Request(input);
      const refused = req.method === "POST";
      return new Response(JSON.stringify(refused ? { detail: code } : list), {
        status: refused ? 409 : 200,
        headers: { "content-type": "application/json" },
      });
    }) as typeof fetch,
  });
  await renderAt(
    "/page",
    <QueryClientProvider client={new QueryClient()}>
      <MantineProvider>
        <BackupDetails />
      </MantineProvider>
    </QueryClientProvider>,
  );
  await act(async () => {
    fireEvent.click(await screen.findByText(i18n.t("dataUsage:backups.sealed.remove")));
  });
}

describe("备份页: 被拒的原因", () => {
  for (const [code, words] of [
    ["busy", "别的备份操作"],
    ["changed", "过时"],
    ["disk_full", "磁盘满了"],
    ["disk_full:2", "已经移走 2 份.*磁盘满了"],
  ] as const) {
    it(`${code} 显示中文说明`, async () => {
      await i18n.changeLanguage("zh-CN");
      await refusedWith(code);
      expect(await screen.findByText(new RegExp(words))).toBeTruthy();
      expect(screen.queryByText(code)).toBeNull();
    });
  }
});
