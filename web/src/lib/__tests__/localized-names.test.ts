import { describe, expect, it } from "vitest";

import type { LocalizedNameItem, NameDisplay } from "@/client/types.gen";
import { nameKindOfFacet, shownName } from "../localized-names";

const ok = (value: string, origin: LocalizedNameItem["origin"] = "rule"): LocalizedNameItem => ({
  value,
  origin,
  status: "ok",
});

describe("shownName", () => {
  const cases: Array<{
    name: string;
    item: LocalizedNameItem | null;
    display: NameDisplay;
    text: string;
    machine: boolean;
  }> = [
    {
      name: "dual joins zh and original",
      item: ok("三上悠亚"),
      display: "dual",
      text: "三上悠亚（三上悠亜）",
      machine: false,
    },
    { name: "zh only", item: ok("三上悠亚"), display: "zh", text: "三上悠亚", machine: false },
    {
      name: "original only ignores zh",
      item: ok("三上悠亚"),
      display: "original",
      text: "三上悠亜",
      machine: false,
    },
    {
      name: "no row falls back to original",
      item: null,
      display: "zh",
      text: "三上悠亜",
      machine: false,
    },
    {
      name: "failed machine row falls back to original",
      item: { value: null, origin: "machine", status: "failed" },
      display: "dual",
      text: "三上悠亜",
      machine: false,
    },
    {
      name: "zh equal to original is shown once",
      item: ok("三上悠亜"),
      display: "dual",
      text: "三上悠亜",
      machine: false,
    },
    {
      name: "blank zh is ignored",
      item: ok("  "),
      display: "zh",
      text: "三上悠亜",
      machine: false,
    },
    {
      name: "machine origin is flagged",
      item: ok("三上悠亚", "machine"),
      display: "zh",
      text: "三上悠亚",
      machine: true,
    },
  ];
  it.each(cases)("$name", ({ item, display, text, machine }) => {
    const shown = shownName("三上悠亜", item, display);
    expect(shown.text).toBe(text);
    expect(shown.machine).toBe(machine);
    expect(shown.original).toBe("三上悠亜");
  });
});

describe("nameKindOfFacet", () => {
  it("only the four localized kinds map to a name kind", () => {
    expect(nameKindOfFacet("actor")).toBe("actor");
    expect(nameKindOfFacet("series")).toBe("series");
    expect(nameKindOfFacet("studio")).toBe("studio");
    expect(nameKindOfFacet("publisher")).toBe("publisher");
    expect(nameKindOfFacet("tag")).toBeNull();
    expect(nameKindOfFacet("director")).toBeNull();
    expect(nameKindOfFacet("user_tag")).toBeNull();
  });
});
