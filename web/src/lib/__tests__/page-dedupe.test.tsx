import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import { SourcesPurgeModal } from "@/components/data-usage/sources-purge-modal";
import { renderAt } from "./route-harness";

const preview = {
  dry_run: true,
  blocked: null,
  page_fetches: 2,
  snapshots: 1,
  ids_digest: "d",
  samples: [{ id: 7, site_key: "r18dev:jp", subject_key: "ABC-001", url: "r18dev://movie/x" }],
};

const json = (body: unknown) =>
  new Response(JSON.stringify(body), {
    status: 200,
    headers: { "content-type": "application/json" },
  });

const tick = () =>
  act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 50));
  });

const button = (text: string) => screen.getByText(text).closest("button") as HTMLButtonElement;

describe("重复页面记录清理", () => {
  it("删除进行中锁住弹窗; 确认前写明回收包和保留期", async () => {
    let finish: (response: Response) => void = () => {};
    const sent: unknown[] = [];
    apiClient.setConfig({
      baseUrl: "http://localhost",
      fetch: (async (input: Request | string, init?: RequestInit) => {
        const req = input instanceof Request ? input : new Request(String(input), init);
        if (req.url.endsWith("/duplicate-pages/preview")) return json(preview);
        if (req.url.endsWith("/duplicate-pages/remove")) {
          sent.push(JSON.parse(await req.text()));
          return new Promise<Response>((resolve) => {
            finish = resolve;
          });
        }
        return json({ purges: [], trash_retention_days: 30, unrecorded_packages: [] });
      }) as typeof fetch,
    });
    const onClose = vi.fn();
    await renderAt(
      "/page",
      <QueryClientProvider client={new QueryClient()}>
        <SourcesPurgeModal opened onClose={onClose} />
      </QueryClientProvider>,
    );
    const click = async (text: string) => {
      await act(async () => {
        screen.getByText(text).click();
      });
      await tick();
    };

    await click("sourcesPurge.duplicates.preview");
    const found = screen.getByTestId("page-dedupe-preview").textContent;
    expect(found).toContain("ABC-001");
    expect(found).toContain("sourcesPurge.duplicates.recovery");
    expect(found).toContain("sourcesPurge.duplicates.keptDays");
    expect(button("sourcesPurge.preview").disabled).toBe(false);

    await click("sourcesPurge.duplicates.confirm");
    expect(sent).toEqual([{ page_fetches: 2, ids_digest: "d" }]);
    expect(button("sourcesPurge.preview").disabled).toBe(true);
    expect(button("sourcesPurge.duplicates.preview").disabled).toBe(true);
    await act(async () => {
      document.activeElement?.dispatchEvent(
        new KeyboardEvent("keydown", { key: "Escape", bubbles: true }),
      );
    });
    expect(onClose).not.toHaveBeenCalled();

    await act(async () => {
      finish(json({ ...preview, dry_run: false, purge_id: 1, archive_path: "purged-x.tar.zst" }));
    });
    await tick();
    expect(button("sourcesPurge.preview").disabled).toBe(false);
  });
});
