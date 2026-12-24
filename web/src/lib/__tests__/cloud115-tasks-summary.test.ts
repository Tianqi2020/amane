import { describe, expect, it } from "vitest";
import type { Cloud115JobsStatus, Cloud115RepackStatus } from "@/client/types.gen";
import { repackMatters, transfersMatter } from "@/components/cloud115/tasks-summary";

type Counts = Cloud115JobsStatus["counts"];

/** 任务页顶上那一栏什么时候出现: 只看这几个字段, 其余不影响. */
describe("任务页的 115 一栏", () => {
  it.each<[string, Counts, boolean]>([
    ["什么都没有", {}, false],
    ["全部做完或取消", { done: 5, canceled: 2 }, false],
    ["计数是 0", { pending: 0, problem: 0 }, false],
    ["有排队的", { pending: 1 }, true],
    ["在等空闲", { waiting: 1 }, true],
    ["只剩有问题的", { done: 5, problem: 1 }, true],
  ])("传输: %s", (_, counts, shown) => {
    // 只填判断用到的字段.
    expect(transfersMatter({ counts } as Cloud115JobsStatus)).toBe(shown);
  });

  it.each<[string, Partial<Cloud115RepackStatus>, boolean]>([
    ["从没开过, 只有待做的", { running: false, stopped: null, counts: { pending: 9 } }, false],
    ["在做", { running: true, stopped: null, counts: {} }, true],
    ["自己停下了", { running: false, stopped: "trial_done", counts: {} }, true],
    ["有问题的", { running: false, stopped: null, counts: { problem: 1 } }, true],
  ])("重新打包: %s", (_, status, shown) => {
    expect(repackMatters(status as Cloud115RepackStatus)).toBe(shown);
  });
});
