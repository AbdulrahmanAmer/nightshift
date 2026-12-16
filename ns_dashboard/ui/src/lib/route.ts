/* The address (location.hash) as the pages use it: which page, which tab, which video. The address is the one place that says it, so a link from another
   page, the back button and a click on a tab all end up in the same state. */

export const ROUTES: Record<string, string> = { "": "queue", queue: "queue", create: "create", library: "library", assistant: "assistant", channels: "channels", results: "results", settings: "settings", design: "design", "design/ref12": "design-ref12" };

export function parseHash(hash: string): { name: string; query: URLSearchParams } {
  const [n, q] = hash.replace(/^#\/?/, "").split("?");
  return { name: ROUTES[n ?? ""] ?? "queue", query: new URLSearchParams(q || "") };
}

/** The tab the address names when it is one of `valid`, else `fallback`. */
export const tabFromQuery = <T extends string>(tab: string | null, valid: readonly T[], fallback: T): T => (tab && (valid as readonly string[]).includes(tab) ? (tab as T) : fallback);

export const libraryHash = (tab: string) => `#/library?tab=${encodeURIComponent(tab)}`;

/** The Queue's address: the tab (the first one, "ready", is the default and is left out) and the video on screen. */
export function queueHash(tab: string, id: string | null): string {
  const p: string[] = [];
  if (tab !== "ready") p.push(`tab=${encodeURIComponent(tab)}`);
  if (id) p.push(`id=${encodeURIComponent(id)}`);
  return p.length ? `#/?${p.join("&")}` : "#/";
}
