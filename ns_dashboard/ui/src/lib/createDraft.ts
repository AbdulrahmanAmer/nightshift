/* What the Create wizard keeps in the browser while the owner fills it in: the text fields and the choices, one draft per kind
   (a story, clips). It is read when the page opens, written on every change, and removed when the job is started or the owner
   clears it. A chosen video file is not kept (a browser cannot keep one): only its name, so the page can say that it must be
   chosen again. The rights confirmation is never kept: it is asked again for each start. */

export type DraftKind = "story" | "clips";
export interface CreateDraft {
  step: number;
  channel: string;
  /** Story: "master_first" (full video + Shorts) or "shorts_only". */
  format: "master_first" | "shorts_only";
  /** Story: the owner's own story title and text. */
  title: string; text: string;
  /** Clips. maxClips 0 = no limit of the owner's, the length of the video decides. */
  template: string; url: string; maxClips: number; minS: number; maxS: number; caption: string;
  /** The name of the video file that was chosen before the page was left or reloaded; null when none. */
  fileName: string | null;
  /** When: "now", or "later" with the local day (YYYY-MM-DD) and time (HH:MM). */
  whenMode: "now" | "later"; whenDay: string; whenTime: string;
}
export interface DraftStorage { getItem(k: string): string | null; setItem(k: string, v: string): void; removeItem(k: string): void }

/** The limits of the clip options: what POST /jobs/clip accepts (ns_common/models.py), so the page never clamps tighter than the server. */
export const CLIP_LIMITS = { maxClips: [1, 40], minS: [5, 178], maxS: [6, 179] } as const;
const KEY = (k: DraftKind) => `ns-create-draft-${k}`;

export const emptyDraft = (_kind: DraftKind): CreateDraft => ({
  step: 0, channel: "", format: "master_first", title: "", text: "", template: "auto", url: "", maxClips: 0, minS: 20, maxS: 60, caption: "",
  fileName: null, whenMode: "now", whenDay: "", whenTime: "",
});

const num = (v: unknown, lo: number, hi: number, fb: number) => (typeof v === "number" && Number.isFinite(v) ? Math.max(lo, Math.min(hi, Math.round(v))) : fb);
const str = (v: unknown, fb = "") => (typeof v === "string" ? v : fb);
const pad = (n: number) => String(n).padStart(2, "0");
export const isoDayOf = (d: Date) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
/** The picked day and time as a local Date; null when either is not a real day or time. */
export function pickedAt(day: string, time: string): Date | null {
  const d = /^(\d{4})-(\d{2})-(\d{2})$/.exec(day); const t = /^(\d{1,2}):(\d{2})$/.exec(time); if (!d || !t) return null;
  const at = new Date(Number(d[1]), Number(d[2]) - 1, Number(d[3]), Number(t[1]), Number(t[2]), 0, 0);
  return isNaN(+at) ? null : at;
}
/** Whole days from today to `day` (0 = today), or null when it is not a day. */
export function dayOffsetOf(day: string, now: Date): number | null {
  const d = /^(\d{4})-(\d{2})-(\d{2})$/.exec(day); if (!d) return null;
  const a = Date.UTC(Number(d[1]), Number(d[2]) - 1, Number(d[3])); const b = Date.UTC(now.getFullYear(), now.getMonth(), now.getDate());
  return Math.round((a - b) / 864e5);
}

/** Make anything that was stored into a draft the page can use: wrong types and out-of-range numbers fall back, a time that has passed becomes "now". */
export function cleanDraft(kind: DraftKind, raw: unknown, now: Date): CreateDraft {
  const r = raw && typeof raw === "object" ? (raw as Record<string, unknown>) : {};
  const e = emptyDraft(kind);
  const d: CreateDraft = {
    step: num(r.step, 0, 5, 0), channel: str(r.channel), format: r.format === "shorts_only" ? "shorts_only" : "master_first",
    title: str(r.title), text: str(r.text), template: str(r.template, e.template) || e.template, url: str(r.url),
    maxClips: num(r.maxClips, 0, CLIP_LIMITS.maxClips[1], e.maxClips), minS: num(r.minS, ...CLIP_LIMITS.minS, e.minS), maxS: num(r.maxS, ...CLIP_LIMITS.maxS, e.maxS),
    caption: str(r.caption), fileName: typeof r.fileName === "string" && r.fileName ? r.fileName : null,
    whenMode: "now", whenDay: "", whenTime: "",
  };
  if (r.whenMode === "later") {
    const at = pickedAt(str(r.whenDay), str(r.whenTime));
    if (at && at.getTime() > now.getTime() + 60_000) { d.whenMode = "later"; d.whenDay = str(r.whenDay); d.whenTime = str(r.whenTime); }
  }
  return d;
}

export function loadDraft(st: DraftStorage, kind: DraftKind, now: Date = new Date()): CreateDraft {
  let raw: unknown = null;
  try { const t = st.getItem(KEY(kind)); raw = t == null ? null : JSON.parse(t); } catch { /* storage blocked or not JSON: start empty */ }
  return cleanDraft(kind, raw, now);
}
export function saveDraft(st: DraftStorage, kind: DraftKind, d: CreateDraft): void {
  try { st.setItem(KEY(kind), JSON.stringify(d)); } catch { /* storage blocked or full: the draft lives in this page only */ }
}
export function clearDraft(st: DraftStorage, kind: DraftKind): void {
  try { st.removeItem(KEY(kind)); } catch { /* nothing to clear */ }
}

/** True when the owner typed or chose something worth clearing (the step and the channel alone are not: the page sets them itself). */
export function hasEntries(kind: DraftKind, d: CreateDraft): boolean {
  const e = emptyDraft(kind);
  const same = (["format", "title", "text", "template", "url", "maxClips", "minS", "maxS", "caption", "whenMode"] as const).every((k) => d[k] === e[k]);
  return !same || !!d.fileName;
}
