/* The channel the owner works on, chosen in the top bar and followed by every page. "" means All channels.

   Only decisions live here (what is kept, what a page shows, where Create starts), so each one is tested with node and the
   pages stay thin. The choice is a slug kept in the browser. Whether the slug still names a channel is decided from the
   status each time it is read and never written back: while the status is loading, or after a failed load that kept the old
   one, the kept choice stays as it was. */

export const ALL = "";
/** The value of the switch's last entry: it opens the new-channel editor and never becomes the choice. */
export const ADD = "__add__";
export const CHANNEL_KEY = "ns-channel";
export const ADD_HASH = "#/channels?edit=new";

export interface ChoiceStorage { getItem(k: string): string | null; setItem(k: string, v: string): void; removeItem(k: string): void }
export interface ChanLike { slug: string; display_name?: string; status?: string }
export interface ChoiceOption { value: string; label: string }

/** The kept choice, or All channels when nothing (or something unreadable) is kept. */
export function loadChoice(st: ChoiceStorage): string {
  try { const v = st.getItem(CHANNEL_KEY); return typeof v === "string" && v !== ADD ? v : ALL; } catch { return ALL; }
}
export function saveChoice(st: ChoiceStorage, slug: string): void {
  try { if (slug) st.setItem(CHANNEL_KEY, slug); else st.removeItem(CHANNEL_KEY); } catch { /* storage blocked: the choice lives in this page only */ }
}

/** The choice the pages use. `channels` is null while no status has arrived: the kept choice stands. Once the channels are known a
 *  slug that is not one of them (the channel was deleted) is All channels. */
export function effectiveChoice(kept: string, channels: readonly ChanLike[] | null | undefined): string {
  if (!kept) return ALL;
  if (!channels) return kept;
  return channels.some((c) => c.slug === kept) ? kept : ALL;
}

/** What the switch lists: All channels, each channel (a paused one says so), then Add a channel. */
export function choiceOptions(channels: readonly ChanLike[] | null | undefined): ChoiceOption[] {
  return [
    { value: ALL, label: "All channels" },
    ...(channels || []).map((c) => ({ value: c.slug, label: `${c.display_name || c.slug}${c.status === "paused" ? " (paused)" : ""}` })),
    { value: ADD, label: "Add a channel" },
  ];
}

/** What picking `value` in the switch does. */
export const fromSwitch = (value: string): { add: true } | { add: false; slug: string } => (value === ADD ? { add: true } : { add: false, slug: value });

/** The items of the chosen channel; everything for All channels. Items without a channel never match a chosen channel. */
export function filterByChannel<T extends { channel?: string | null }>(items: readonly T[], choice: string): T[] {
  return choice ? items.filter((x) => x.channel === choice) : [...items];
}

/** The jobs a page lists for the choice: the chosen channel's, the ones that belong to no channel (a learn import) and every job that is
 *  waiting or running, whatever channel it is for: a running job stays in view. */
export function filterJobs<T extends { channel?: string | null; status: string }>(jobs: readonly T[], choice: string): T[] {
  return choice ? jobs.filter((j) => j.status === "queued" || j.status === "running" || !j.channel || j.channel === choice) : [...jobs];
}

/** `path` with the server's `channel` filter when a channel is chosen. */
export function withChannel(path: string, choice: string): string {
  if (!choice) return path;
  return `${path}${path.includes("?") ? "&" : "?"}channel=${encodeURIComponent(choice)}`;
}

/** The tab counts to show: the chosen channel's own counts (null while they load, so no wrong number is shown) or the whole install's. */
export function pickCounts<T>(all: T | undefined, mine: T | null | undefined, choice: string): T | undefined {
  return choice ? (mine ?? undefined) : all;
}

/** Where a Create form starts. A link's ?channel= wins, then the chosen channel, then what the form remembered, then `fallback` (as before). */
export function startChannel(o: { link: string | null; chosen: string; remembered: string; fallback: string }): string {
  return o.link || o.chosen || o.remembered || o.fallback;
}

/** The channel a Create form moves to when the top bar changes to `chosen`: that channel, or, for All channels, wherever the form is. */
export const followSwitch = (chosen: string, current: string): string => chosen || current;

/** The context the Assistant is sent: the page's own channel wins; else the chosen one; All channels adds nothing. */
export function assistantContext(base: Record<string, unknown>, chosen: string): Record<string, unknown> {
  return chosen && !base.channel ? { ...base, channel: chosen } : base;
}

/** The channel cards with the chosen one first (the others keep their order). */
export function chosenFirst<T extends { slug: string }>(cards: readonly T[], choice: string): T[] {
  return choice ? [...cards.filter((c) => c.slug === choice), ...cards.filter((c) => c.slug !== choice)] : [...cards];
}
