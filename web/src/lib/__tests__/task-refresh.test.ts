import { QueryClient, QueryObserver } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { listMediaQueryKey, listSeriesCatalogsQueryKey } from "@/client/@tanstack/react-query.gen";
import { initConnection } from "@/lib/connection";
import { TASK_REFRESH_WINDOW_MS } from "@/lib/task-refresh";

class FakeSocket {
  static readonly CONNECTING = 0;
  static readonly OPEN = 1;
  static last: FakeSocket;
  readyState = 0;
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  onclose: (() => void) | null = null;
  onerror: (() => void) | null = null;
  constructor() {
    FakeSocket.last = this;
  }
  close() {}
}

const seriesKey = listSeriesCatalogsQueryKey();
const detailKey = [{ _id: "getSeriesCatalogBySeries" }];

function completed(type: string) {
  FakeSocket.last.onmessage?.({
    data: JSON.stringify({
      type: "task.completed",
      data: { task_id: 1, type },
      timestamp: "2026-01-01T00:00:00Z",
    }),
  });
}

const invalidations = (spy: { mock: { calls: unknown[][] } }, key: unknown) =>
  spy.mock.calls.filter(
    ([filters]) =>
      JSON.stringify((filters as { queryKey?: unknown }).queryKey) === JSON.stringify(key),
  ).length;

describe("task.completed 之后的列表刷新", () => {
  let client: QueryClient;
  let cleanup: () => void;

  beforeEach(() => {
    vi.useFakeTimers();
    vi.stubGlobal("WebSocket", FakeSocket);
    client = new QueryClient();
    cleanup = initConnection(client);
    FakeSocket.last.onopen?.();
  });

  afterEach(() => {
    cleanup();
    client.clear();
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it("演员刮削完成不让系列总览与详情失效, 影片列表照常", async () => {
    const spy = vi.spyOn(client, "invalidateQueries");
    completed("actor_scrape");
    await vi.advanceTimersByTimeAsync(TASK_REFRESH_WINDOW_MS);
    expect(invalidations(spy, seriesKey)).toBe(0);
    expect(invalidations(spy, detailKey)).toBe(0);
    expect(invalidations(spy, listMediaQueryKey())).toBe(1);
  });

  it.each(["scrape", "series_refresh", "some_new_type"])("%s 完成让系列失效", async (type) => {
    const spy = vi.spyOn(client, "invalidateQueries");
    completed(type);
    await vi.advanceTimersByTimeAsync(TASK_REFRESH_WINDOW_MS);
    expect(invalidations(spy, seriesKey)).toBe(1);
    expect(invalidations(spy, detailKey)).toBe(1);
  });

  it("窗口内多次完成只失效一次", async () => {
    const spy = vi.spyOn(client, "invalidateQueries");
    for (let i = 0; i < 20; i++) {
      completed("scrape");
      await vi.advanceTimersByTimeAsync(100);
    }
    await vi.advanceTimersByTimeAsync(TASK_REFRESH_WINDOW_MS * 2);
    expect(invalidations(spy, seriesKey)).toBe(1);
    expect(invalidations(spy, listMediaQueryKey())).toBe(1);
  });

  it("不取消在途请求, 等它返回后再取一次", async () => {
    const signals: AbortSignal[] = [];
    const resolvers: (() => void)[] = [];
    const observer = new QueryObserver(client, {
      queryKey: seriesKey,
      queryFn: ({ signal }) => {
        signals.push(signal);
        return new Promise<number>((resolve) => resolvers.push(() => resolve(signals.length)));
      },
    });
    const unsubscribe = observer.subscribe(() => {});
    resolvers[0]?.();
    await vi.advanceTimersByTimeAsync(0);

    completed("scrape");
    await vi.advanceTimersByTimeAsync(TASK_REFRESH_WINDOW_MS);
    expect(signals).toHaveLength(2);

    // 第二次请求在途时又有任务完成: 不取消, 也不叠发.
    completed("scrape");
    await vi.advanceTimersByTimeAsync(TASK_REFRESH_WINDOW_MS * 3);
    expect(signals).toHaveLength(2);
    expect(signals[1]?.aborted).toBe(false);

    resolvers[1]?.();
    await vi.advanceTimersByTimeAsync(TASK_REFRESH_WINDOW_MS);
    expect(signals).toHaveLength(3);
    unsubscribe();
  });
});
