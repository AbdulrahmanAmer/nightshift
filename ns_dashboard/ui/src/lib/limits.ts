/* Lists the pages cut, and how they say so: never silently. */

/** What the dashboard server sends when a page does not ask for more (ns_dashboard/server.py: /jobs 50, /outputs 100, /library/stories 50, /library/footage 60, /library/ideas 200).
 *  A list that has this many items may have more behind it. */
export const SERVER_CAPS = { jobs: 50, outputs: 100, stories: 50, footage: 60, ideas: 200 } as const;

/** The first `limit` items and how many were left out. */
export const capList = <T>(items: readonly T[], limit: number): { shown: T[]; more: number } => ({ shown: items.slice(0, limit), more: Math.max(0, items.length - limit) });
export const moreWords = (more: number) => (more > 0 ? `and ${more} more` : "");

/** "12 stories", or "50 or more stories" when the count is all the server sends. */
export const countWords = (n: number, cap: number, noun: string) => (n >= cap ? `${cap} or more ${noun}` : `${n} ${noun}`);
