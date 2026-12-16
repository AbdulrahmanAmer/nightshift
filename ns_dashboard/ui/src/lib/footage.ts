/* The Library's footage request: how many clips and which way up, chosen by the owner (the server takes 1 to 5; svc_library.py FOOTAGE_MAX). */

export const FOOTAGE_MAX = 5;
export type Orientation = "landscape" | "portrait";

export function footageRequest(q: string, count: number | undefined, orientation: Orientation | undefined): { q: string; count: number; orientation: Orientation } {
  const n = typeof count === "number" && Number.isFinite(count) ? Math.max(1, Math.min(FOOTAGE_MAX, Math.round(count))) : 2;
  return { q: q.trim(), count: n, orientation: orientation === "portrait" ? "portrait" : "landscape" };
}
export const fetchLabel = (count: number) => `Fetch ${count} clip${count === 1 ? "" : "s"}`;
