import { describe, expect, it } from "vitest";
import { readinessBadge } from "../src/readiness";

const v = (to_plug: boolean | null, plugged_on: string | null = null) => ({ to_plug, plugged_on });

describe("readinessBadge", () => {
  it("plugged in wins over the level", () => {
    expect(readinessBadge(v(true, "c"), "charging")).toBe("charging_badge");
    expect(readinessBadge(v(false, "c"), "plugged")).toBe("plugged_badge");
  });
  it("follows to_plug when not plugged in", () => {
    expect(readinessBadge(v(true))).toBe("plug_tonight");
    expect(readinessBadge(v(false))).toBe("no_need");
  });
  it("no badge without a level", () => {
    expect(readinessBadge(v(null))).toBeNull();
  });
});
