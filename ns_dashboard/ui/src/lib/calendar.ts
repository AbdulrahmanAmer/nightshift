/* The Queue's posting calendar: which day a ready video belongs to, and keys for the slots. */
import { isoDayOf } from "./createDraft";
import { fmtClock } from "./format";

/** Where a video goes: the day its `publish_after` allows (a time that has passed is today), and whether the page knows it at all.
 *  `undefined` is a list that did not say (GET /outputs carries publish_after for each video whose sheet can be read; an older engine's does not): it is placed today and marked unknown, never turned into "any time". */
export function placement(publishAfter: string | null | undefined, today: Date): { day: string; known: boolean; time: string | null } {
  const t = isoDayOf(today);
  if (publishAfter === undefined) return { day: t, known: false, time: null };
  if (!publishAfter) return { day: t, known: true, time: null };
  const at = new Date(publishAfter);
  if (isNaN(+at)) return { day: t, known: false, time: null };
  const day = isoDayOf(at);
  return day < t ? { day: t, known: true, time: null } : { day, known: true, time: fmtClock(publishAfter) || null };
}

/** A key for a slot: its channel when it has one (two channels can share one posting window), else its time. */
export const slotKey = (s: { id?: string; time: string }, i: number) => `${s.id ?? s.time}#${i}`;
