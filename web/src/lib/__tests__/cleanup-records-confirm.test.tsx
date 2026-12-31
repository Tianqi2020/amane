// (fork) Q446: 「清理失效记录」先确认才提交.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import type { LibraryResponse } from "@/client/types.gen";
import { LibraryCleanupDialog } from "@/components/library/library-cleanup-dialog";
import i18n from "@/i18n";
import { ConfirmHost } from "@/lib/confirm";
import { renderAt } from "./route-harness";

globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};

const library = { id: 3, name: "样例库", path: "/lib" } as unknown as LibraryResponse;

describe("清理失效记录", () => {
  it("点了先问 (写明库名); 取消不提交, 确认才提交", async () => {
    await i18n.changeLanguage("zh-CN");
    const submitted: unknown[] = [];
    apiClient.setConfig({
      baseUrl: "http://localhost",
      fetch: (async (input: RequestInfo | URL, init?: RequestInit) => {
        const request = new Request(input, init);
        if (request.method === "POST") submitted.push(await request.json());
        return new Response("{}", { headers: { "content-type": "application/json" } });
      }) as typeof fetch,
    });
    await renderAt(
      "/page",
      <QueryClientProvider client={new QueryClient()}>
        <ConfirmHost />
        <LibraryCleanupDialog library={library} opened onClose={() => {}} />
      </QueryClientProvider>,
    );
    const label = i18n.t("library:scan.modes.remove.label");
    const message = i18n.t("library:cleanupDialog.removeConfirm", { name: "样例库" });
    const click = async (element: Element) => {
      await act(async () => {
        fireEvent.click(element);
      });
    };
    const confirmBox = async () =>
      within((await screen.findByText(message)).closest('[role="dialog"]') as HTMLElement);
    await click(screen.getByRole("button", { name: label }));
    await click(
      (await confirmBox()).getByRole("button", { name: i18n.t("common:actions.cancel") }),
    );
    expect(submitted).toEqual([]);
    await click(screen.getByRole("button", { name: label }));
    await click((await confirmBox()).getByRole("button", { name: label }));
    await waitFor(() =>
      expect(submitted).toEqual([{ type: "refresh", library_id: 3, scan: ["remove"] }]),
    );
  });
});
