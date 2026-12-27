import { QueryClient, QueryObserver } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { listMediaQueryKey, listSeriesCatalogsQueryKey } from "@/client/@tanstack/react-query.gen";
import { initConnection } from "@/lib/connection";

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

function emit(type: string, data: Record<string, unknown>) {
  FakeSocket.last.onmessage?.({
    data: JSON.stringify({ type, data, timestamp: "2026-01-01T00:00:00Z" }),
  });
}

function completed(type: string, groupId: number | null = 7) {
  emit("task.completed", { task_id: 1, type, group_id: groupId });
}

/** `settled` 是这次推送里已经做完的组. */
function groupUpdated(settled: number[], ids: number[] = [7]) {
  emit("task_group.updated", { group_ids: ids, settled_group_ids: settled });
}

function invalidations(spy: { mock: { calls: unknown[][] } }, key: unknown) {
  return spy.mock.calls.filter(
    ([filters]) =>
      JSON.stringify((filters as { queryKey?: unknown }).queryKey) === JSON.stringify(key),
  ).length;
}

describe("任务完成后的列表重取", () => {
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

  it("组里 100 个刮削陆续完成, 组结束才重取一次", async () => {
    const spy = vi.spyOn(client, "invalidateQueries");
    for (let i = 0; i < 100; i++) {
      completed("scrape");
      groupUpdated([]);
      await vi.advanceTimersByTimeAsync(2000);
    }
    expect(invalidations(spy, seriesKey)).toBe(0);
    expect(invalidations(spy, listMediaQueryKey())).toBe(0);
    groupUpdated([7]);
    groupUpdated([7]);
    expect(invalidations(spy, seriesKey)).toBe(1);
    expect(invalidations(spy, detailKey)).toBe(1);
    expect(invalidations(spy, listMediaQueryKey())).toBe(1);
  });

  it("组里有任务失败待重试 (组还没做完) 不重取", () => {
    const spy = vi.spyOn(client, "invalidateQueries");
    completed("scrape");
    emit("task.failed", { task_id: 2, type: "scrape" });
    groupUpdated([]);
    groupUpdated([8], [7, 8]);
    expect(invalidations(spy, seriesKey)).toBe(0);
    expect(invalidations(spy, listMediaQueryKey())).toBe(0);
  });

  it("「已做完」早于最后一个完成事件到达时, 下一次推送补上", () => {
    const spy = vi.spyOn(client, "invalidateQueries");
    groupUpdated([7]);
    completed("scrape");
    groupUpdated([7]);
    expect(invalidations(spy, seriesKey)).toBe(1);
  });

  it("演员刮削组结束不重取系列, 影片列表照常", () => {
    const spy = vi.spyOn(client, "invalidateQueries");
    completed("actor_scrape");
    completed("actor_scrape");
    groupUpdated([7]);
    expect(invalidations(spy, seriesKey)).toBe(0);
    expect(invalidations(spy, detailKey)).toBe(0);
    expect(invalidations(spy, listMediaQueryKey())).toBe(1);
  });

  it.each(["scrape", "series_refresh", "some_new_type"])("单个 %s 完成重取一次", (type) => {
    const spy = vi.spyOn(client, "invalidateQueries");
    completed(type);
    groupUpdated([7]);
    expect(invalidations(spy, seriesKey)).toBe(1);
    expect(invalidations(spy, detailKey)).toBe(1);
  });

  it("不带组号的任务当场重取", () => {
    const spy = vi.spyOn(client, "invalidateQueries");
    completed("scrape", null);
    expect(invalidations(spy, seriesKey)).toBe(1);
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

    completed("scrape");
    groupUpdated([7]);
    await vi.advanceTimersByTimeAsync(60_000);
    expect(signals).toHaveLength(1);
    expect(signals[0]?.aborted).toBe(false);

    resolvers[0]?.();
    await vi.advanceTimersByTimeAsync(10);
    expect(signals).toHaveLength(2);
    resolvers[1]?.();
    await vi.advanceTimersByTimeAsync(10);
    expect(signals).toHaveLength(2);
    unsubscribe();
  });
});
