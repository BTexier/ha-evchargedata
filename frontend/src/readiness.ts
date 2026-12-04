import type { ChargerState, OverviewVehicle } from "./api";

export type Badge = "plug_tonight" | "no_need" | "plugged_badge" | "charging_badge";

/** What the vehicle card's badge says: plugged in first, then the battery threshold. */
export function readinessBadge(
  v: Pick<OverviewVehicle, "to_plug" | "plugged_on">,
  chargerState?: ChargerState,
): Badge | null {
  if (v.plugged_on) return chargerState === "charging" ? "charging_badge" : "plugged_badge";
  if (v.to_plug === true) return "plug_tonight";
  if (v.to_plug === false) return "no_need";
  return null;
}
