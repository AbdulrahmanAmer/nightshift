/* What a page's load is doing, as plain functions (useLoad in app.tsx runs them). A failed load never turns into an empty list:
   the last good data stays, and the failure is shown beside it (or alone when there was nothing to keep). */

export interface LoadState<T> { data: T; error: string | null; loading: boolean; /** What the data was loaded for (a tab, a search): another scope never inherits it. */ scope: string }
export type LoadEvent<T> =
  | { type: "start"; scope: string; fallback: T }
  | { type: "ok"; data: T }
  | { type: "fail"; error: string }
  | { type: "set"; data: T | ((d: T) => T) };

export function loadReduce<T>(s: LoadState<T>, e: LoadEvent<T>): LoadState<T> {
  switch (e.type) {
    // A new scope (another tab, another search) starts empty: its data is not the old scope's data, even when its load fails.
    case "start": return e.scope === s.scope ? { ...s, loading: true } : { data: e.fallback, error: null, loading: true, scope: e.scope };
    case "ok": return { ...s, data: e.data, error: null, loading: false };
    case "fail": return { ...s, error: e.error, loading: false };
    case "set": return { ...s, data: typeof e.data === "function" ? (e.data as (d: T) => T)(s.data) : e.data };
  }
}

/** What a page shows for a load: its list, its list with the failure beside it (stale), the failure alone (failed), the empty state or nothing yet. */
export type LoadView = "data" | "stale" | "failed" | "empty";
export const loadView = (error: string | null, count: number): LoadView => (error ? (count ? "stale" : "failed") : count ? "data" : "empty");

/** A failed call in the owner's words. A call that never got through (fetch's TypeError) is an engine that is not answering. */
export const errorWords = (e: unknown): string => {
  if (e instanceof TypeError) return "The engine did not answer";
  const m = e && typeof e === "object" && "message" in e ? String((e as { message: unknown }).message || "") : "";
  return m || "Something went wrong";
};
