/**
 * (fork) 重审日志按页批量取: 同一轮渲染里各行要的日志合成一个请求, 再按行分回去.
 * 每行仍是自己的查询键, 作废与重取照旧.
 */
import { listRejudgeLog } from "@/client/sdk.gen";
import type { RejudgeKind, RejudgeLogItem } from "@/client/types.gen";

/** 接口单次上限 (行号个数与条数都是 200). */
const LIMIT = 200;

type Waiter = {
  rowId: number;
  resolve: (items: RejudgeLogItem[]) => void;
  reject: (error: unknown) => void;
};

const queues = new Map<RejudgeKind, Waiter[]>();

export function loadRejudgeLog(kind: RejudgeKind, rowId: number): Promise<RejudgeLogItem[]> {
  return new Promise((resolve, reject) => {
    let queue = queues.get(kind);
    if (queue === undefined) {
      queue = [];
      queues.set(kind, queue);
      setTimeout(() => void flush(kind), 0);
    }
    queue.push({ rowId, resolve, reject });
  });
}

async function flush(kind: RejudgeKind): Promise<void> {
  const waiters = queues.get(kind) ?? [];
  queues.delete(kind);
  for (let i = 0; i < waiters.length; i += LIMIT) {
    const chunk = waiters.slice(i, i + LIMIT);
    try {
      const items = await fetchAll(
        kind,
        chunk.map((w) => w.rowId),
      );
      for (const w of chunk) w.resolve(items.filter((item) => item.row_id === w.rowId));
    } catch (error) {
      for (const w of chunk) w.reject(error);
    }
  }
}

async function fetchAll(kind: RejudgeKind, rowIds: number[]): Promise<RejudgeLogItem[]> {
  const items: RejudgeLogItem[] = [];
  for (;;) {
    const { data } = await listRejudgeLog({
      query: { kind, row_ids: rowIds, include_undone: false, offset: items.length, limit: LIMIT },
      throwOnError: true,
    });
    items.push(...data.items);
    if (data.items.length === 0 || items.length >= data.total) return items;
  }
}
