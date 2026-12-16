/* Lists the pages cut, and how they say so: never silently. */

/** What the dashboard server sends when a page does not ask for more (ns_dashboard/server.py: /jobs 50, /outputs 100, /library/stories 50, /library/footage 60, /library/ideas 200).
 *  A list that has this many items may have more behind it. */
export const SERVER_CAPS = { jobs: 50, outputs: 100, stories: 50, footage: 60, ideas: 200 } as const;

/** The first `limit` items and how many were left out. */
export const capList = <T>(items: readonly T[], limit: number): { shown: T[]; more: number } => ({ shown: items.slice(0, limit), more: Math.max(0, items.length - limit) });
export const moreWords = (more: number) => (more > 0 ? `and ${more} more` : "");

/** A list the server cut to its limit, with how many there are in all: GET /jobs, /outputs, /library/stories and /library/footage send the list as always and the count in the `X-Total-Count` header.
 *  `total` is null when the server did not say (an older engine, the sample data): the page then reads the list as it did before. */
export type Listed<T> = T[] & { total: number | null };
export const withTotal = <T>(items: T[], header: string | null | undefined): Listed<T> => {
  const n = header == null || header.trim() === "" ? NaN : Number(header);
  return Object.assign(items, { total: Number.isInteger(n) && n >= 0 ? n : null });
};
export const emptyList = <T>(): Listed<T> => withTotal<T>([], null);

/** "12 stories", or "50 of 80 stories" when the server says how many there are in all; without that, "50 or more stories" when the count is all the server sends. */
export const countWords = (n: number, cap: number, noun: string, total?: number | null) => (total != null ? (total > n ? `${n} of ${total} ${noun}` : `${total} ${noun}`) : n >= cap ? `${cap} or more ${noun}` : `${n} ${noun}`);

/** The line under a cut list: "Only the newest 50 of 80 jobs are listed" ("" when the list is whole). */
export const cutNote = (items: Listed<unknown> | readonly unknown[], cap: number, noun: string): string => {
  const total = (items as Listed<unknown>).total ?? null; const n = items.length;
  if (total != null) return total > n ? `Only the newest ${n} of ${total} ${noun} are listed` : "";
  return n >= cap ? `Only the newest ${cap} ${noun} are listed` : "";
};
