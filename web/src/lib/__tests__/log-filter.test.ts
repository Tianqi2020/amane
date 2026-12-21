import { describe, expect, it } from "vitest";
import { filterLogEntries } from "@/lib/log-filter";
import { DEFAULT_SHOWN_LOG_LEVELS, shownLogLevels } from "@/lib/log-levels";
import type { LogLevel } from "@/lib/exhaustive-maps";
import { normalizeLogEntry, type LogEntry } from "@/stores/logs";

const ALL: LogLevel[] = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"];

function entry(id: number, level: string, source: string, message: string, extra = {}): LogEntry {
  return normalizeLogEntry({ level, source, message, timestamp: 0, ...extra }, id);
}

// 形状取自真实的 WebSocket 日志: 嵌套对象、数组、null 字段都有.
const ENTRIES: LogEntry[] = [
  entry(1, "DEBUG", "worker", "debug detail", { task_id: 7 }),
  entry(2, "INFO", "worker", "task completed", { duration_s: 1.03, followups: [], task_id: 7 }),
  entry(3, "INFO", "recorder", "scraping started", {
    crawlers: ["official", "dmm"],
    payload: { number: "ABC-001", media_file_id: null },
  }),
  entry(4, "WARNING", "profiling", "slow db commit", { statements: "BEGIN IMMEDIATE | SELECT" }),
  entry(5, "ERROR", "worker", "task failed", { witness: null }),
  entry(6, "CRITICAL", "server", "worker crashed"),
];

const ids = (items: readonly LogEntry[]) => items.map((e) => e.id);

describe("shownLogLevels", () => {
  it.each<[string, unknown, LogLevel[]]>([
    ["missing value falls back to the default", undefined, [...DEFAULT_SHOWN_LOG_LEVELS]],
    [
      "old empty selection (meant show all) falls back to the default",
      [],
      [...DEFAULT_SHOWN_LOG_LEVELS],
    ],
    ["non-array falls back to the default", "INFO", [...DEFAULT_SHOWN_LOG_LEVELS]],
    ["object falls back to the default", { INFO: true }, [...DEFAULT_SHOWN_LOG_LEVELS]],
    [
      "only unknown items falls back to the default",
      ["info", "TRACE", 3, null],
      [...DEFAULT_SHOWN_LOG_LEVELS],
    ],
    ["unknown items are dropped, valid ones kept", ["ERROR", "TRACE", "debug"], ["ERROR"]],
    ["kept in level order and deduplicated", ["ERROR", "DEBUG", "ERROR"], ["DEBUG", "ERROR"]],
    ["every level is a valid selection", ALL, ALL],
  ])("%s", (_name, raw, expected) => {
    expect(shownLogLevels(raw)).toEqual(expected);
  });

  it("defaults to info and above, without debug", () => {
    expect(DEFAULT_SHOWN_LOG_LEVELS).toEqual(["INFO", "WARNING", "ERROR", "CRITICAL"]);
  });
});

describe("filterLogEntries", () => {
  it.each<[string, LogLevel[], string, number[]]>([
    ["default levels hide debug", [...DEFAULT_SHOWN_LOG_LEVELS], "", [2, 3, 4, 5, 6]],
    ["no level selected shows nothing", [], "", []],
    ["unselected levels are hidden", ["WARNING"], "", [4]],
    ["all levels show everything", ALL, "", [1, 2, 3, 4, 5, 6]],
    ["whitespace-only query is no query", ALL, "   ", [1, 2, 3, 4, 5, 6]],
    ["field query combined with AND", ALL, "level:ERROR AND source:worker", [5]],
    ["field query is case-insensitive", ALL, "level:error", [5]],
    ["query and levels intersect", ["INFO"], "source:worker", [2]],
    ["query for a hidden level finds nothing", ["INFO"], "level:DEBUG", []],
    ["OR across fields", ALL, "level:CRITICAL OR source:profiling", [4, 6]],
    ["NOT excludes", ["INFO", "WARNING"], "NOT source:recorder", [2, 4]],
    ["free text searches message", ALL, "crashed", [6]],
    ["nested payload fields are queryable", ALL, "payload.number:ABC-001", [3]],
    ["numeric extra field", ALL, "task_id:7", [1, 2]],
  ])("%s", (_name, levels, query, expected) => {
    const result = filterLogEntries(ENTRIES, levels, query, "error");
    expect(result.queryError).toBeNull();
    expect(ids(result.items)).toEqual(expected);
  });

  it.each(["level:(", "AND", "source:worker AND"])(
    "syntax error %j reports the error and filters by level only",
    (query) => {
      const result = filterLogEntries(ENTRIES, ["ERROR"], query, "error");
      expect(result.queryError).toEqual(expect.any(String));
      expect(result.queryError).not.toBe("");
      expect(ids(result.items)).toEqual([5]);
    },
  );

  it("leaves the input untouched", () => {
    const before = ids(ENTRIES);
    filterLogEntries(ENTRIES, ["ERROR"], "source:worker", "error");
    expect(ids(ENTRIES)).toEqual(before);
  });
});
